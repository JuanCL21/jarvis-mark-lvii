"""Native JARVIS plugin for Itinerario (daily schedule, routines, alarms).

Connects to the local Itinerario HTTP service via plugins._itinerario_client.
External schedule text is wrapped with core.outcome.untrusted() before returning
to the model, and destructive commands are gated through core.confirm.request().
"""
from __future__ import annotations

from typing import Any, Optional

from core import confirm, outcome
from plugins import _itinerario_client as client


def test_connection(values: Optional[dict[str, Any]] = None) -> tuple[bool, str]:
    """Settings overlay action: verify connectivity to Itinerario."""
    try:
        cfg = client.load_config(overrides=values)
        state, err = client.fetch_state(config=cfg, timeout=2.5)
        if state is None:
            return False, f"Sin conexión: {(err or 'error')[:80]}"
        tasks = len(state.get("tasks_for_date") or [])
        alarms = state.get("pending_alarms_today", 0)
        return True, f"Conectado ✓ ({tasks} bloques hoy, {alarms} alarmas)"
    except Exception as exc:
        return False, f"Error: {exc}"


PLUGIN = {
    "name": "itinerario",
    "tier": "core",
    "brief": (
        "Read or update the user's daily schedule, routines, next block, "
        "and alarms in Itinerario."
    ),
    "description": (
        "Read or update the user's schedule in Itinerario (daily timeline, "
        "next block, events/holidays, mark task complete, or run a schedule command)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "today | tomorrow | next | date | complete | command",
            },
            "date": {
                "type": "STRING",
                "description": "YYYY-MM-DD (optional, for action=date or complete)",
            },
            "text": {
                "type": "STRING",
                "description": "Natural-language Spanish command (for action=command)",
            },
            "task_id": {
                "type": "STRING",
                "description": "Task ID or title fragment (for action=complete)",
            },
        },
        "required": ["action"],
    },
}

PLUGIN_SETTINGS = {
    "namespace": "itinerario",
    "title": "ITINERARIO",
    "fields": [
        {
            "key": "base_url",
            "label": "Local Server URL",
            "type": "text",
            "default": client.DEFAULT_BASE_URL,
            "placeholder": client.DEFAULT_BASE_URL,
        },
        {
            "key": "include_in_briefing",
            "label": "Include in Morning Briefing",
            "type": "toggle",
            "default": True,
        },
        {
            "key": "cloud_url",
            "label": "Cloud Sync URL (optional fallback)",
            "type": "text",
            "default": "",
            "placeholder": "https://script.google.com/macros/s/.../exec",
        },
        {
            "key": "cloud_secret",
            "label": "Cloud Sync Secret (optional)",
            "type": "password",
            "default": "",
        },
    ],
    "action": {
        "label": "TEST CONNECTION",
        "run": test_connection,
    },
}


def get_briefing_summary(timeout: float = 2.5, transport=None) -> str:
    """Return compact unwrapped schedule summary for Morning Briefing, or '' on skip/error."""
    try:
        cfg = client.load_config()
        if not cfg.get("include_in_briefing", True):
            return ""
        state, _err = client.fetch_state(config=cfg, timeout=timeout, transport=transport)
        if not state:
            return ""
        return client.format_briefing(state)
    except Exception:
        return ""


def _show_panel(player, title: str, text: str) -> None:
    if player is None:
        return
    try:
        player.show_content(title, outcome.unwrap(text))
    except Exception:
        pass


def run(parameters: dict, player=None, session_memory=None) -> str:
    """JARVIS plugin entrypoint. Never raises."""
    try:
        params = parameters if isinstance(parameters, dict) else {}
        action = str(params.get("action") or "today").strip().lower()
        date_arg = str(params.get("date") or "").strip() or None
        text_arg = str(params.get("text") or "").strip()
        task_arg = str(params.get("task_id") or "").strip()

        if action in ("today", "hoy"):
            state, err = client.fetch_state()
            if not state:
                return outcome.failed("itinerario", f"unreachable: {err}")
            body = client.format_day(state, "Itinerario de hoy")
            _show_panel(player, "ITINERARIO — HOY", body)
            return outcome.untrusted("itinerario", body)

        if action in ("tomorrow", "manana", "mañana"):
            d_str = client.tomorrow_date_str()
            state, err = client.fetch_state(date_str=d_str)
            if not state:
                return outcome.failed("itinerario", f"unreachable: {err}")
            body = client.format_day(state, "Itinerario de mañana")
            _show_panel(player, f"ITINERARIO — {d_str}", body)
            return outcome.untrusted("itinerario", body)

        if action == "date":
            if not date_arg:
                return outcome.failed("itinerario", "missing date (YYYY-MM-DD)")
            state, err = client.fetch_state(date_str=date_arg)
            if not state:
                return outcome.failed("itinerario", f"unreachable: {err}")
            body = client.format_day(state, f"Itinerario {date_arg}")
            _show_panel(player, f"ITINERARIO — {date_arg}", body)
            return outcome.untrusted("itinerario", body)

        if action in ("next", "proximo", "próximo"):
            state, err = client.fetch_state()
            if not state:
                return outcome.failed("itinerario", f"unreachable: {err}")
            return outcome.untrusted("itinerario", client.format_next_block(state))

        if action == "complete":
            if not task_arg:
                return outcome.failed("itinerario_complete", "missing task_id")
            state, err = client.fetch_state(date_str=date_arg)
            if not state:
                return outcome.failed("itinerario_complete", f"unreachable: {err}")
            resolved_id, resolved_title = client.find_task(state, task_arg)
            if not resolved_id:
                return outcome.failed("itinerario_complete", f"task not found: {task_arg}")
            ok, res = client.post_toggle_complete(resolved_id, date_str=date_arg)
            if not ok:
                return outcome.failed("itinerario_complete", str(res))
            completed = bool(res.get("completed")) if isinstance(res, dict) else True
            return outcome.done(
                "itinerario_complete",
                task_id=resolved_id,
                completed=completed,
                title=resolved_title or resolved_id,
            )

        if action == "command":
            if not text_arg:
                return outcome.failed("itinerario_command", "missing text")

            def _exec_command() -> str:
                ok, res = client.post_command(text_arg)
                if not ok:
                    return outcome.failed("itinerario_command", str(res))
                msg = res.get("message") if isinstance(res, dict) else str(res)
                return outcome.untrusted("itinerario", str(msg or "Comando ejecutado."))

            if client.is_destructive_command(text_arg):
                return confirm.request(
                    "itinerario_command",
                    "Itinerario: confirmar modificación",
                    text_arg,
                    run=_exec_command,
                )
            return _exec_command()

        return outcome.failed("itinerario", f"unknown action: {action}")
    except Exception as exc:
        return outcome.failed("itinerario", str(exc))
