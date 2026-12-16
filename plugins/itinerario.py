"""Native JARVIS plugin for Itinerario (schedule CRUD, offline sync, wakeup alarm).

Connects to the local Itinerario HTTP service via plugins._itinerario_client
(with per-profile offline mirror cache) and wakeup engine via
plugins._itinerario_wakeup. External text is wrapped with outcome.untrusted(),
and destructive operations are gated through core.confirm.request().
"""
from __future__ import annotations

from typing import Any, Optional

from core import confirm, outcome
from plugins import _itinerario_client as client
from plugins import _itinerario_wakeup as wakeup


def test_connection(values: Optional[dict[str, Any]] = None) -> tuple[bool, str]:
    """Settings overlay action: verify connectivity to Itinerario."""
    try:
        cfg = client.load_config(overrides=values)
        state, err = client.fetch_state(config=cfg, timeout=2.5, allow_cache=False)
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
    "brief": "Itinerario schedule CRUD and wakeup alarm with music.",
    "description": (
        "Itinerario schedule & wakeup alarm: summary/next, create/update/delete blocks, "
        "complete, NL command, or set wakeup time & song/URL."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "summary|today|tomorrow|next|date|create_block|update_block|"
                    "delete_block|set_wakeup_alarm|delete_alarm|complete|command"
                ),
            },
            "date": {"type": "STRING", "description": "YYYY-MM-DD"},
            "time": {"type": "STRING", "description": "HH:MM"},
            "title": {"type": "STRING", "description": "Title or song/URL"},
            "task_id": {"type": "STRING", "description": "ID or title"},
            "text": {"type": "STRING", "description": "Command/note"},
            "enabled": {"type": "STRING", "description": "true|false"},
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
        state, _err = client.fetch_state(
            config=cfg, timeout=timeout, transport=transport, allow_cache=True
        )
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


def _parse_bool(raw: Any, default: Optional[bool] = None) -> Optional[bool]:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("true", "1", "yes", "si", "sí", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return default


def _resync_routines_best_effort() -> None:
    try:
        from core.routines import desktop as _rd
        eng = _rd.engine()
        if eng is not None:
            st, _ = client.fetch_state(timeout=2.0, allow_cache=True)
            if st:
                client.sync_routines_from_state(eng, st)
    except Exception:
        pass


def run(parameters: dict, player=None, session_memory=None) -> str:
    """JARVIS plugin entrypoint. Never raises."""
    try:
        params = parameters if isinstance(parameters, dict) else {}
        action = str(params.get("action") or "today").strip().lower()
        date_arg = str(params.get("date") or "").strip() or None
        time_arg = str(params.get("time") or "").strip()
        title_arg = str(params.get("title") or "").strip()
        text_arg = str(params.get("text") or "").strip()
        task_arg = str(params.get("task_id") or "").strip()
        enabled_arg = _parse_bool(params.get("enabled"), None)

        if action in ("summary", "today", "hoy"):
            state, err = client.fetch_state(allow_cache=True)
            if not state:
                return outcome.failed("itinerario", f"unreachable: {err}")
            body = client.format_day(state, "Itinerario de hoy")
            _show_panel(player, "ITINERARIO — HOY", body)
            return outcome.untrusted("itinerario", body)

        if action in ("tomorrow", "manana", "mañana"):
            d_str = client.tomorrow_date_str()
            state, err = client.fetch_state(date_str=d_str, allow_cache=True)
            if not state:
                return outcome.failed("itinerario", f"unreachable: {err}")
            body = client.format_day(state, "Itinerario de mañana")
            _show_panel(player, f"ITINERARIO — {d_str}", body)
            return outcome.untrusted("itinerario", body)

        if action == "date":
            if not date_arg:
                return outcome.failed("itinerario", "missing date (YYYY-MM-DD)")
            state, err = client.fetch_state(date_str=date_arg, allow_cache=True)
            if not state:
                return outcome.failed("itinerario", f"unreachable: {err}")
            body = client.format_day(state, f"Itinerario {date_arg}")
            _show_panel(player, f"ITINERARIO — {date_arg}", body)
            return outcome.untrusted("itinerario", body)

        if action in ("next", "proximo", "próximo"):
            state, err = client.fetch_state(allow_cache=True)
            if not state:
                return outcome.failed("itinerario", f"unreachable: {err}")
            return outcome.untrusted("itinerario", client.format_next_block(state))

        if action == "create_block":
            blk_title = title_arg or text_arg
            if not time_arg or not blk_title:
                return outcome.failed("itinerario_create_block", "missing time or title")
            ok, res, queued = client.create_block(
                time_arg,
                blk_title,
                date_str=date_arg,
                alarm_enabled=True if enabled_arg is None else enabled_arg,
                note=text_arg if title_arg and text_arg else "",
            )
            if not ok:
                return outcome.failed("itinerario_create_block", str(res))
            _resync_routines_best_effort()
            return outcome.done(
                "itinerario_create_block",
                time=time_arg,
                title=blk_title,
                queued_offline=queued,
            )

        if action == "update_block":
            query = task_arg or title_arg
            if not query:
                return outcome.failed("itinerario_update_block", "missing task_id")
            state, err = client.fetch_state(date_str=date_arg, allow_cache=True)
            if not state:
                return outcome.failed("itinerario_update_block", f"unreachable: {err}")
            resolved_id, resolved_title = client.find_task(state, query)
            if not resolved_id:
                return outcome.failed("itinerario_update_block", f"task not found: {query}")
            fields: dict[str, Any] = {}
            if time_arg:
                fields["time"] = time_arg
            if title_arg and task_arg:
                fields["title"] = title_arg
            if text_arg:
                fields["note"] = text_arg
            if enabled_arg is not None:
                fields["alarm_enabled"] = enabled_arg
            if not fields:
                return outcome.failed("itinerario_update_block", "no fields to update")
            ok, res, queued = client.update_block(resolved_id, fields, date_str=date_arg)
            if not ok:
                return outcome.failed("itinerario_update_block", str(res))
            _resync_routines_best_effort()
            return outcome.done(
                "itinerario_update_block",
                task_id=resolved_id,
                title=fields.get("title") or resolved_title or resolved_id,
                queued_offline=queued,
            )

        if action in ("delete_block", "delete_alarm"):
            target_q = task_arg or title_arg or text_arg
            if action == "delete_alarm" and target_q.lower() in ("", "wakeup", "despertar", "despertador"):
                def _disable_wakeup() -> str:
                    wakeup.save_wakeup_config({"wakeup_enabled": False})
                    return outcome.done("itinerario_delete_alarm", target="wakeup", enabled=False)

                return confirm.request(
                    "itinerario_delete_alarm",
                    "Desactivar alarma de despertar",
                    "Se desactivará la alarma de despertar programada en JARVIS.",
                    run=_disable_wakeup,
                )

            if not target_q:
                return outcome.failed("itinerario_delete_block", "missing task_id")
            state, err = client.fetch_state(date_str=date_arg, allow_cache=True)
            if not state:
                return outcome.failed("itinerario_delete_block", f"unreachable: {err}")
            resolved_id, resolved_title = client.find_task(state, target_q)
            if not resolved_id:
                return outcome.failed("itinerario_delete_block", f"task not found: {target_q}")

            def _exec_delete() -> str:
                ok, res, queued = client.delete_block(resolved_id, date_str=date_arg)
                if not ok:
                    return outcome.failed("itinerario_delete_block", str(res))
                _resync_routines_best_effort()
                return outcome.done(
                    "itinerario_delete_block",
                    task_id=resolved_id,
                    title=resolved_title or resolved_id,
                    queued_offline=queued,
                )

            return confirm.request(
                "itinerario_delete_block",
                f"Eliminar bloque: {resolved_title or resolved_id}",
                f"Se eliminará '{resolved_title or resolved_id}' de Itinerario.",
                run=_exec_delete,
            )

        if action == "set_wakeup_alarm":
            patch: dict[str, Any] = {}
            if time_arg:
                patch["wakeup_time"] = time_arg
            music = title_arg or text_arg
            if music:
                patch["wakeup_music_query"] = music
            if enabled_arg is not None:
                patch["wakeup_enabled"] = enabled_arg
            elif patch:
                patch["wakeup_enabled"] = True
            saved = wakeup.save_wakeup_config(patch)
            return outcome.done(
                "itinerario_wakeup",
                enabled=saved["wakeup_enabled"],
                time=saved["wakeup_time"],
                music=saved["wakeup_music_query"] or "none",
            )

        if action == "complete":
            if not task_arg:
                return outcome.failed("itinerario_complete", "missing task_id")
            state, err = client.fetch_state(date_str=date_arg, allow_cache=True)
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
