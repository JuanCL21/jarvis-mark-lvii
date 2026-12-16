"""Isolated HTTP client and safe projection layer for the Itinerario service.

Connects to the local Itinerario REST server (default http://127.0.0.1:3456)
with strict timeouts and optional read-only Google Apps Script fallback.
Strictly strips ``settings`` / secret fields from all responses.
"""
from __future__ import annotations

import os
import re
import unicodedata
from datetime import datetime, timedelta
from typing import Any, Optional

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:3456"
DEFAULT_TIMEOUT = 2.5

_DESTRUCTIVE_RE = re.compile(
    r"\b(cancela\w*|elimina\w*|borra\w*|quita\w*|anula\w*|silencia\w*|apaga\w*|desactiva\w*)\b",
    re.IGNORECASE,
)


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFD", str(text or ""))
    return "".join(ch for ch in nfkd if unicodedata.category(ch) != "Mn")


def is_destructive_command(text: str) -> bool:
    """Return True if a natural-language command may cancel/delete/mute items."""
    return bool(_DESTRUCTIVE_RE.search(_strip_accents(text)))


def load_config(overrides: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Load Itinerario plugin config from JARVIS config_manager + env fallbacks."""
    stored: dict[str, Any] = {}
    try:
        from memory.config_manager import get_plugin_config
        stored = get_plugin_config("itinerario") or {}
    except Exception:
        stored = {}

    merged = dict(stored)
    if overrides:
        merged.update(overrides)

    base_url = (
        str(merged.get("base_url") or "").strip()
        or os.environ.get("ITINERARIO_BASE_URL", "").strip()
        or DEFAULT_BASE_URL
    ).rstrip("/")
    cloud_url = (
        str(merged.get("cloud_url") or "").strip()
        or os.environ.get("ITINERARIO_CLOUD_URL", "").strip()
    )
    cloud_secret = (
        str(merged.get("cloud_secret") or "").strip()
        or os.environ.get("ITINERARIO_CLOUD_SECRET", "").strip()
    )
    include_in_briefing = merged.get("include_in_briefing", True)
    if isinstance(include_in_briefing, str):
        include_in_briefing = include_in_briefing.strip().lower() not in ("false", "0", "no", "off")
    else:
        include_in_briefing = bool(include_in_briefing)

    return {
        "base_url": base_url,
        "include_in_briefing": include_in_briefing,
        "cloud_url": cloud_url,
        "cloud_secret": cloud_secret,
    }


def _project_task(t: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(t.get("id") or ""),
        "time": str(t.get("time") or ""),
        "title": str(t.get("title") or ""),
        "category": str(t.get("category") or ""),
        "completed": bool(t.get("completed", False)),
        "effective_alarm": bool(t.get("effective_alarm", t.get("alarm_enabled", False))),
        "advance_minutes": int(t.get("advance_minutes") or 0),
        "note": str(t.get("note") or ""),
        "recurrence": str(t.get("recurrence") or ""),
    }


def _project_event(ev: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(ev.get("id") or ""),
        "time": str(ev.get("time") or "09:00"),
        "title": str(ev.get("title") or ""),
        "type": str(ev.get("type") or "EVENTO"),
        "date": str(ev.get("date") or ""),
        "annual": bool(ev.get("annual", False)),
        "alarm_enabled": bool(ev.get("alarm_enabled", False)),
        "note": str(ev.get("note") or ""),
    }


def _project_holiday(h: Any) -> Optional[dict[str, Any]]:
    if not isinstance(h, dict) or not h.get("name"):
        return None
    return {
        "date": str(h.get("date") or ""),
        "name": str(h.get("name") or ""),
        "annual": bool(h.get("annual", False)),
    }


def _project_alarm(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(a.get("id") or ""),
        "task_id": str(a.get("task_id") or ""),
        "title": str(a.get("title") or ""),
        "time": str(a.get("time") or ""),
        "category": str(a.get("category") or ""),
        "note": str(a.get("note") or ""),
        "is_advance": bool(a.get("is_advance", False)),
        "advance_minutes": int(a.get("advance_minutes") or 0),
    }


def project_state(raw: dict[str, Any]) -> dict[str, Any]:
    """Extract only schedule fields from /api/state, discarding settings/secrets."""
    tasks = [_project_task(t) for t in (raw.get("tasks_for_date") or []) if isinstance(t, dict)]
    events = [_project_event(e) for e in (raw.get("events_for_date") or []) if isinstance(e, dict)]
    alarms = [_project_alarm(a) for a in (raw.get("active_alarms") or []) if isinstance(a, dict)]
    return {
        "today_date": str(raw.get("today_date") or ""),
        "selected_date": str(raw.get("selected_date") or raw.get("today_date") or ""),
        "server_time": str(raw.get("server_time") or ""),
        "pending_alarms_today": int(raw.get("pending_alarms_today") or 0),
        "tasks_for_date": tasks,
        "events_for_date": events,
        "holiday_for_date": _project_holiday(raw.get("holiday_for_date")),
        "active_alarms": alarms,
    }


def _project_cloud_state(cloud_state: dict[str, Any], target_date: str) -> dict[str, Any]:
    """Minimal read-only projection from GAS cloud snapshot (no secrets)."""
    completions = (cloud_state.get("completions") or {}).get(target_date) or {}
    cancelled = (cloud_state.get("cancelled_dates") or {}).get(target_date) or {}
    muted = (cloud_state.get("muted_dates") or {}).get(target_date) or {}

    raw_tasks = []
    for t in (cloud_state.get("tasks") or []):
        if not isinstance(t, dict) or cancelled.get(t.get("id")):
            continue
        rec = t.get("recurrence")
        if rec == "once" and t.get("date") != target_date:
            continue
        if rec in ("daily", "weekdays", "custom", "once"):
            item = dict(t)
            item["completed"] = bool(completions.get(t.get("id")))
            item["effective_alarm"] = bool(t.get("alarm_enabled") and not muted.get(t.get("id")))
            raw_tasks.append(item)

    raw_tasks.sort(key=lambda x: str(x.get("time") or "99:99"))
    mmdd = target_date[5:]
    raw_events = [
        e for e in (cloud_state.get("events") or [])
        if isinstance(e, dict) and (
            (e.get("annual") and str(e.get("date") or "")[5:] == mmdd)
            or e.get("date") == target_date
        )
    ]
    holiday = next(
        (
            h for h in (cloud_state.get("holidays") or [])
            if isinstance(h, dict) and (
                (h.get("annual") and str(h.get("date") or "")[5:] == mmdd)
                or h.get("date") == target_date
            )
        ),
        None,
    )
    return project_state({
        "today_date": target_date,
        "selected_date": target_date,
        "server_time": datetime.now().strftime("%H:%M"),
        "pending_alarms_today": sum(1 for t in raw_tasks if t["effective_alarm"] and not t["completed"]),
        "tasks_for_date": raw_tasks,
        "events_for_date": raw_events,
        "holiday_for_date": holiday,
        "active_alarms": [],
    })


def fetch_state(
    date_str: Optional[str] = None,
    *,
    config: Optional[dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Optional[httpx.BaseTransport] = None,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Fetch projected schedule state from local Itinerario (or GAS fallback).

    Returns ``(state_dict, None)`` on success or ``(None, error_msg)`` on failure.
    Never raises.
    """
    cfg = config or load_config()
    params = {"date": date_str} if date_str else None
    local_err: Optional[str] = None

    try:
        with httpx.Client(timeout=timeout, transport=transport) as client:
            resp = client.get(f"{cfg['base_url']}/api/state", params=params)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and "tasks_for_date" in data:
                return project_state(data), None
            local_err = "Invalid response payload from local Itinerario."
    except Exception as exc:
        local_err = str(exc)

    cloud_url = cfg.get("cloud_url") or ""
    if cloud_url:
        try:
            q = {"secret": cfg["cloud_secret"]} if cfg.get("cloud_secret") else None
            with httpx.Client(timeout=timeout, follow_redirects=True, transport=transport) as client:
                resp = client.get(cloud_url, params=q)
                resp.raise_for_status()
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("ok") and isinstance(payload.get("state"), dict):
                    target = date_str or datetime.now().strftime("%Y-%m-%d")
                    return _project_cloud_state(payload["state"], target), None
        except Exception as cloud_exc:
            return None, f"local={local_err}; cloud={cloud_exc}"

    return None, local_err or "Itinerario unreachable."


def post_toggle_complete(
    task_id: str,
    date_str: Optional[str] = None,
    *,
    config: Optional[dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Optional[httpx.BaseTransport] = None,
) -> tuple[bool, Any]:
    """Toggle task completion on local Itinerario server."""
    cfg = config or load_config()
    body: dict[str, Any] = {"task_id": task_id}
    if date_str:
        body["date"] = date_str
    try:
        with httpx.Client(timeout=timeout, transport=transport) as client:
            resp = client.post(f"{cfg['base_url']}/api/tasks/toggle-complete", json=body)
            resp.raise_for_status()
            return True, resp.json()
    except Exception as exc:
        return False, str(exc)


def post_command(
    text: str,
    *,
    config: Optional[dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Optional[httpx.BaseTransport] = None,
) -> tuple[bool, Any]:
    """Execute a natural-language command via local Itinerario POST /api/command."""
    cfg = config or load_config()
    try:
        with httpx.Client(timeout=timeout, transport=transport) as client:
            resp = client.post(f"{cfg['base_url']}/api/command", json={"text": text})
            resp.raise_for_status()
            return True, resp.json()
    except Exception as exc:
        return False, str(exc)


def find_task(state: dict[str, Any], query: str) -> tuple[Optional[str], Optional[str]]:
    """Match a task in state['tasks_for_date'] by exact id or title fragment."""
    q = _strip_accents(query).strip().lower()
    if not q:
        return None, None
    tasks = state.get("tasks_for_date") or []
    for t in tasks:
        if str(t.get("id") or "").lower() == q:
            return t["id"], t["title"]
    for t in tasks:
        if q in _strip_accents(t.get("title") or "").lower():
            return t["id"], t["title"]
    return None, None


def _time_to_min(hhmm: str) -> int:
    try:
        h, m = hhmm.split(":", 1)
        return int(h) * 60 + int(m)
    except Exception:
        return -1


def format_day(state: dict[str, Any], label: str = "Itinerario") -> str:
    date_str = state.get("selected_date") or state.get("today_date") or ""
    lines = [f"{label} ({date_str})"]
    hol = state.get("holiday_for_date")
    if hol:
        lines.append(f"Festivo: {hol['name']}")
    for ev in state.get("events_for_date") or []:
        lines.append(f"[EVENTO {ev['time']}] {ev['type']}: {ev['title']}")
    tasks = state.get("tasks_for_date") or []
    if tasks:
        for t in tasks:
            mark = "[x]" if t["completed"] else "[ ]"
            cat = f" ({t['category']})" if t["category"] else ""
            alarm = "" if t["effective_alarm"] else " [sin alarma]"
            lines.append(f"{mark} {t['time']} - {t['title']}{cat}{alarm}")
    elif not state.get("events_for_date") and not hol:
        lines.append("Sin bloques programados.")
    pending_alarms = state.get("pending_alarms_today", 0)
    if pending_alarms:
        lines.append(f"Alarmas pendientes hoy: {pending_alarms}")
    return "\n".join(lines)


def format_next_block(state: dict[str, Any]) -> str:
    now_str = state.get("server_time") or datetime.now().strftime("%H:%M")
    now_min = _time_to_min(now_str)
    for t in state.get("tasks_for_date") or []:
        t_min = _time_to_min(t.get("time") or "")
        if not t.get("completed") and t_min >= now_min:
            diff = t_min - now_min
            eta = f"en {diff // 60}h {diff % 60}m" if diff >= 60 else f"en {diff} min"
            cat = f" [{t['category']}]" if t.get("category") else ""
            note = f" — {t['note']}" if t.get("note") else ""
            return f"Próximo bloque ({eta}): {t['time']} {t['title']}{cat}{note}"
    return "No quedan bloques pendientes por hoy."


def format_briefing(state: dict[str, Any], max_items: int = 6) -> str:
    """Compact summary optimized for JARVIS Morning Briefing (voice + panel)."""
    date_str = state.get("selected_date") or state.get("today_date") or ""
    tasks = state.get("tasks_for_date") or []
    events = state.get("events_for_date") or []
    hol = state.get("holiday_for_date")
    pending = [t for t in tasks if not t.get("completed")]
    alarms = state.get("pending_alarms_today", 0)

    # Hoy: separar lo que falta por venir de lo que ya pasó sin marcarse (antes se listaban
    # bloques de la mañana como "pendientes" en un briefing nocturno).
    pasados: list[dict[str, Any]] = []
    if date_str and date_str == state.get("today_date"):
        now_min = _time_to_min(state.get("server_time") or datetime.now().strftime("%H:%M"))
        if now_min >= 0:
            pasados = [t for t in pending if 0 <= _time_to_min(t.get("time") or "") < now_min]
            pending = [t for t in pending if t not in pasados]

    header = f"Agenda {date_str}: {len(pending)}/{len(tasks)} bloques pendientes, {alarms} alarmas."
    if hol:
        header += f" Festivo: {hol['name']}."
    lines = [header]
    for ev in events[:3]:
        lines.append(f"- Evento {ev['time']}: {ev['title']} ({ev['type']})")
    for t in pending[:max_items]:
        lines.append(f"- {t['time']} {t['title']}")
    if len(pending) > max_items:
        lines.append(f"- (+{len(pending) - max_items} bloques más)")
    if not pending and tasks:
        lines.append("- No quedan bloques por hoy.")
    if pasados:
        lines.append(f"- {len(pasados)} bloque(s) de hoy ya pasaron sin marcarse como hechos.")
    return "\n".join(lines)


def tomorrow_date_str() -> str:
    return (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
