"""Isolated HTTP client, offline mirror cache, CRUD and RoutineEngine sync for Itinerario.

Connects to the local Itinerario REST server (default http://127.0.0.1:3456)
with strict timeouts, atomic per-profile offline mirror cache
(%APPDATA%\\Jarvis\\profiles\\<id>\\itinerario_cache.json), pending mutation queue,
and optional read-only Google Apps Script fallback.
Strictly strips ``settings`` / secret fields from all responses.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:3456"
DEFAULT_TIMEOUT = 2.5
ROUTINE_SOURCE_PREFIX = "itinerario:"

_CACHE_LOCK = threading.RLock()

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


# ── Per-profile atomic mirror cache & pending mutation queue ──────────────────

def _cache_path(override: Optional[Path] = None) -> Path:
    if override is not None:
        return Path(override)
    from config import paths as _paths
    return _paths.itinerario_cache_path()


def read_cache(cache_path: Optional[Path] = None) -> dict[str, Any]:
    """Read local mirror cache safely. Never raises."""
    p = _cache_path(cache_path)
    with _CACHE_LOCK:
        if not p.is_file():
            return {"version": 1, "updated_at": 0, "states": {}, "pending_mutations": []}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("version", 1)
                data.setdefault("updated_at", 0)
                data.setdefault("states", {})
                data.setdefault("pending_mutations", [])
                return data
        except Exception:
            pass
    return {"version": 1, "updated_at": 0, "states": {}, "pending_mutations": []}


def write_cache(doc: dict[str, Any], cache_path: Optional[Path] = None) -> None:
    """Write local mirror cache atomically. Never raises."""
    p = _cache_path(cache_path)
    with _CACHE_LOCK:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f"{p.name}.{os.getpid()}.{int(time.time() * 1000)}.tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
        except Exception:
            pass


def _save_state_to_cache(
    state: dict[str, Any],
    *,
    date_key: str,
    cache_path: Optional[Path] = None,
) -> None:
    doc = read_cache(cache_path)
    doc["updated_at"] = int(time.time() * 1000)
    states = dict(doc.get("states") or {})
    states[date_key] = state
    # Keep at most 14 cached dates to avoid unbounded growth
    if len(states) > 14:
        for old_k in sorted(states.keys())[:-14]:
            states.pop(old_k, None)
    doc["states"] = states
    write_cache(doc, cache_path)


def _enqueue_mutation(op: dict[str, Any], *, cache_path: Optional[Path] = None) -> None:
    doc = read_cache(cache_path)
    queue = list(doc.get("pending_mutations") or [])
    op_entry = dict(op)
    op_entry.setdefault("queued_at", int(time.time() * 1000))
    queue.append(op_entry)
    doc["pending_mutations"] = queue
    write_cache(doc, cache_path)


def _apply_optimistic_cache(
    action: str,
    payload: dict[str, Any],
    *,
    date_key: str,
    cache_path: Optional[Path] = None,
) -> None:
    """Keep local mirror coherent when a write is queued offline."""
    doc = read_cache(cache_path)
    states = dict(doc.get("states") or {})
    st = dict(states.get(date_key) or {
        "today_date": date_key,
        "selected_date": date_key,
        "server_time": datetime.now().strftime("%H:%M"),
        "pending_alarms_today": 0,
        "tasks_for_date": [],
        "events_for_date": [],
        "holiday_for_date": None,
        "active_alarms": [],
    })
    tasks = list(st.get("tasks_for_date") or [])

    if action == "create_block":
        tasks.append(_project_task(payload))
        tasks.sort(key=lambda x: str(x.get("time") or "99:99"))
    elif action == "update_block":
        tid = str(payload.get("task_id") or "")
        fields = payload.get("fields") or {}
        for idx, t in enumerate(tasks):
            if t.get("id") == tid:
                updated = dict(t)
                updated.update({k: v for k, v in fields.items() if v is not None})
                tasks[idx] = _project_task(updated)
                break
        tasks.sort(key=lambda x: str(x.get("time") or "99:99"))
    elif action == "delete_block":
        tid = str(payload.get("task_id") or "")
        tasks = [t for t in tasks if t.get("id") != tid]
    elif action == "toggle_complete":
        tid = str(payload.get("task_id") or "")
        for t in tasks:
            if t.get("id") == tid:
                t["completed"] = not bool(t.get("completed"))
                break

    st["tasks_for_date"] = tasks
    st["pending_alarms_today"] = sum(
        1 for t in tasks if t.get("effective_alarm") and not t.get("completed")
    )
    states[date_key] = st
    doc["states"] = states
    doc["updated_at"] = int(time.time() * 1000)
    write_cache(doc, cache_path)


def flush_pending_mutations(
    *,
    config: Optional[dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Optional[httpx.BaseTransport] = None,
    cache_path: Optional[Path] = None,
) -> int:
    """Replay queued offline mutations against local Itinerario server.

    Returns count of successfully pushed mutations. Never raises.
    """
    doc = read_cache(cache_path)
    queue = list(doc.get("pending_mutations") or [])
    if not queue:
        return 0

    cfg = config or load_config()
    pushed = 0
    remaining: list[dict[str, Any]] = []
    try:
        with httpx.Client(timeout=timeout, transport=transport) as client_http:
            for idx, item in enumerate(queue):
                op = item.get("op")
                try:
                    if op == "create_block":
                        r = client_http.post(f"{cfg['base_url']}/api/tasks", json=item.get("body") or {})
                    elif op == "update_block":
                        tid = item.get("task_id")
                        r = client_http.put(f"{cfg['base_url']}/api/tasks/{tid}", json=item.get("body") or {})
                    elif op == "delete_block":
                        tid = item.get("task_id")
                        r = client_http.delete(f"{cfg['base_url']}/api/tasks/{tid}")
                    elif op == "toggle_complete":
                        r = client_http.post(f"{cfg['base_url']}/api/tasks/toggle-complete", json=item.get("body") or {})
                    elif op == "command":
                        r = client_http.post(f"{cfg['base_url']}/api/command", json={"text": item.get("text") or ""})
                    else:
                        continue
                    if r.status_code in (200, 201, 404):
                        pushed += 1
                    else:
                        remaining.extend(queue[idx:])
                        break
                except Exception:
                    remaining.extend(queue[idx:])
                    break
    except Exception:
        return 0

    if pushed:
        doc = read_cache(cache_path)
        doc["pending_mutations"] = remaining
        write_cache(doc, cache_path)
    return pushed


# ── Projection (strict secret stripping) ──────────────────────────────────────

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


def project_state(
    raw: dict[str, Any],
    *,
    offline: bool = False,
    source: str = "local",
) -> dict[str, Any]:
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
        "offline": bool(offline),
        "source": source,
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
    return project_state(
        {
            "today_date": target_date,
            "selected_date": target_date,
            "server_time": datetime.now().strftime("%H:%M"),
            "pending_alarms_today": sum(
                1 for t in raw_tasks if t["effective_alarm"] and not t["completed"]
            ),
            "tasks_for_date": raw_tasks,
            "events_for_date": raw_events,
            "holiday_for_date": holiday,
            "active_alarms": [],
        },
        offline=False,
        source="cloud",
    )


# ── Read & Write API with offline mirror fallback ─────────────────────────────

def fetch_state(
    date_str: Optional[str] = None,
    *,
    config: Optional[dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Optional[httpx.BaseTransport] = None,
    allow_cache: bool = False,
    cache_path: Optional[Path] = None,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Fetch projected schedule state from local Itinerario (or GAS / cache fallback).

    When ``allow_cache=True``, falls back transparently to the per-profile atomic
    mirror cache if both local and cloud are unreachable (returning ``offline=True``).
    Never raises.
    """
    cfg = config or load_config()
    target_key = date_str or datetime.now().strftime("%Y-%m-%d")
    params = {"date": date_str} if date_str else None
    local_err: Optional[str] = None

    try:
        # Flush any queued offline mutations before reading fresh state
        flush_pending_mutations(
            config=cfg, timeout=timeout, transport=transport, cache_path=cache_path
        )
        with httpx.Client(timeout=timeout, transport=transport) as client_http:
            resp = client_http.get(f"{cfg['base_url']}/api/state", params=params)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and "tasks_for_date" in data:
                projected = project_state(data, offline=False, source="local")
                _save_state_to_cache(
                    projected,
                    date_key=projected.get("selected_date") or target_key,
                    cache_path=cache_path,
                )
                return projected, None
            local_err = "Invalid response payload from local Itinerario."
    except Exception as exc:
        local_err = str(exc)

    cloud_url = cfg.get("cloud_url") or ""
    if cloud_url:
        try:
            q = {"secret": cfg["cloud_secret"]} if cfg.get("cloud_secret") else None
            with httpx.Client(timeout=timeout, follow_redirects=True, transport=transport) as client_http:
                resp = client_http.get(cloud_url, params=q)
                resp.raise_for_status()
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("ok") and isinstance(payload.get("state"), dict):
                    projected = _project_cloud_state(payload["state"], target_key)
                    _save_state_to_cache(projected, date_key=target_key, cache_path=cache_path)
                    return projected, None
        except Exception as cloud_exc:
            local_err = f"local={local_err}; cloud={cloud_exc}"

    if allow_cache:
        cached = (read_cache(cache_path).get("states") or {}).get(target_key)
        if isinstance(cached, dict):
            fallback = dict(cached)
            fallback["offline"] = True
            fallback["source"] = "cache"
            return fallback, None

    return None, local_err or "Itinerario unreachable."


def create_block(
    time_str: str,
    title: str,
    *,
    date_str: Optional[str] = None,
    recurrence: str = "once",
    category: str = "PERSONAL",
    alarm_enabled: bool = True,
    advance_minutes: int = 0,
    note: str = "",
    days_of_week: Optional[list[int]] = None,
    config: Optional[dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Optional[httpx.BaseTransport] = None,
    cache_path: Optional[Path] = None,
) -> tuple[bool, Any, bool]:
    """Create a task/block via POST /api/tasks. Returns (ok, payload_or_err, queued_offline)."""
    cfg = config or load_config()
    target_date = date_str or datetime.now().strftime("%Y-%m-%d")
    body: dict[str, Any] = {
        "time": str(time_str).strip(),
        "title": str(title).strip(),
        "recurrence": recurrence or "once",
        "category": str(category or "PERSONAL").strip().upper(),
        "alarm_enabled": bool(alarm_enabled),
        "advance_minutes": int(advance_minutes or 0),
        "note": str(note or "").strip(),
    }
    if body["recurrence"] == "once":
        body["date"] = target_date
    if days_of_week is not None:
        body["days_of_week"] = [int(d) for d in days_of_week]

    try:
        with httpx.Client(timeout=timeout, transport=transport) as client_http:
            resp = client_http.post(f"{cfg['base_url']}/api/tasks", json=body)
            resp.raise_for_status()
            data = resp.json()
            task = data.get("task") if isinstance(data, dict) else None
            if isinstance(task, dict):
                _apply_optimistic_cache(
                    "create_block", task, date_key=target_date, cache_path=cache_path
                )
            return True, data, False
    except Exception:
        temp_id = f"offline-{int(time.time() * 1000)}"
        _enqueue_mutation({"op": "create_block", "body": body}, cache_path=cache_path)
        _apply_optimistic_cache(
            "create_block",
            {"id": temp_id, **body, "effective_alarm": body["alarm_enabled"]},
            date_key=target_date,
            cache_path=cache_path,
        )
        return True, {"task": {"id": temp_id, **body}, "offline_queued": True}, True


def update_block(
    task_id: str,
    fields: dict[str, Any],
    *,
    date_str: Optional[str] = None,
    config: Optional[dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Optional[httpx.BaseTransport] = None,
    cache_path: Optional[Path] = None,
) -> tuple[bool, Any, bool]:
    """Update a task/block via PUT /api/tasks/:id. Returns (ok, payload_or_err, queued_offline)."""
    cfg = config or load_config()
    target_date = date_str or datetime.now().strftime("%Y-%m-%d")
    clean = {k: v for k, v in (fields or {}).items() if v is not None}
    try:
        with httpx.Client(timeout=timeout, transport=transport) as client_http:
            resp = client_http.put(f"{cfg['base_url']}/api/tasks/{task_id}", json=clean)
            if resp.status_code == 404:
                return False, "Tarea no encontrada.", False
            resp.raise_for_status()
            data = resp.json()
            _apply_optimistic_cache(
                "update_block",
                {"task_id": task_id, "fields": clean},
                date_key=target_date,
                cache_path=cache_path,
            )
            return True, data, False
    except Exception:
        _enqueue_mutation(
            {"op": "update_block", "task_id": task_id, "body": clean},
            cache_path=cache_path,
        )
        _apply_optimistic_cache(
            "update_block",
            {"task_id": task_id, "fields": clean},
            date_key=target_date,
            cache_path=cache_path,
        )
        return True, {"task": {"id": task_id, **clean}, "offline_queued": True}, True


def delete_block(
    task_id: str,
    *,
    date_str: Optional[str] = None,
    config: Optional[dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Optional[httpx.BaseTransport] = None,
    cache_path: Optional[Path] = None,
) -> tuple[bool, Any, bool]:
    """Delete a task/block via DELETE /api/tasks/:id. Returns (ok, payload_or_err, queued_offline)."""
    cfg = config or load_config()
    target_date = date_str or datetime.now().strftime("%Y-%m-%d")
    try:
        with httpx.Client(timeout=timeout, transport=transport) as client_http:
            resp = client_http.delete(f"{cfg['base_url']}/api/tasks/{task_id}")
            if resp.status_code == 404:
                return False, "Tarea no encontrada.", False
            resp.raise_for_status()
            _apply_optimistic_cache(
                "delete_block",
                {"task_id": task_id},
                date_key=target_date,
                cache_path=cache_path,
            )
            return True, resp.json(), False
    except Exception:
        _enqueue_mutation({"op": "delete_block", "task_id": task_id}, cache_path=cache_path)
        _apply_optimistic_cache(
            "delete_block",
            {"task_id": task_id},
            date_key=target_date,
            cache_path=cache_path,
        )
        return True, {"ok": True, "offline_queued": True}, True


def post_toggle_complete(
    task_id: str,
    date_str: Optional[str] = None,
    *,
    config: Optional[dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Optional[httpx.BaseTransport] = None,
    cache_path: Optional[Path] = None,
) -> tuple[bool, Any]:
    """Toggle task completion on local Itinerario server (queues offline on failure)."""
    cfg = config or load_config()
    target_date = date_str or datetime.now().strftime("%Y-%m-%d")
    body: dict[str, Any] = {"task_id": task_id}
    if date_str:
        body["date"] = date_str
    try:
        with httpx.Client(timeout=timeout, transport=transport) as client_http:
            resp = client_http.post(f"{cfg['base_url']}/api/tasks/toggle-complete", json=body)
            resp.raise_for_status()
            _apply_optimistic_cache(
                "toggle_complete", {"task_id": task_id}, date_key=target_date, cache_path=cache_path
            )
            return True, resp.json()
    except Exception as exc:
        if cache_path is not None:
            _enqueue_mutation({"op": "toggle_complete", "body": body}, cache_path=cache_path)
            _apply_optimistic_cache(
                "toggle_complete", {"task_id": task_id}, date_key=target_date, cache_path=cache_path
            )
            return True, {"offline_queued": True}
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
        with httpx.Client(timeout=timeout, transport=transport) as client_http:
            resp = client_http.post(f"{cfg['base_url']}/api/command", json={"text": text})
            resp.raise_for_status()
            return True, resp.json()
    except Exception as exc:
        return False, str(exc)


# ── RoutineEngine projection (deterministic itinerario:<id> source) ───────────

def sync_routines_from_state(engine, state: Optional[dict[str, Any]]) -> int:
    """Project today's active Itinerario alarms into JARVIS RoutineEngine without duplicates.

    Uses ``source="itinerario:<task_id>"`` to update existing mirrored routines
    and prune stale ones. Never raises.
    """
    if engine is None or not isinstance(state, dict):
        return 0

    try:
        date_str = state.get("selected_date") or state.get("today_date") or datetime.now().strftime("%Y-%m-%d")
        tasks = state.get("tasks_for_date") or []
        now = datetime.now().astimezone()

        desired: dict[str, dict[str, Any]] = {}
        for t in tasks:
            tid = str(t.get("id") or "").strip()
            t_time = str(t.get("time") or "").strip()
            title = str(t.get("title") or "").strip()
            if not tid or not t_time or not title:
                continue
            if not t.get("effective_alarm") or t.get("completed"):
                continue
            try:
                y, m, d = (int(x) for x in date_str.split("-"))
                hh, mm = (int(x) for x in t_time.split(":"))
                fire_dt = datetime(y, m, d, hh, mm, tzinfo=now.tzinfo)
            except Exception:
                continue
            if fire_dt <= now:
                continue
            src = f"{ROUTINE_SOURCE_PREFIX}{tid}"
            desired[src] = {
                "name": f"Itinerario: {title}"[:80],
                "text": f"Recordatorio de Itinerario ({t_time}): {title}",
                "at_ts": fire_dt.timestamp(),
            }

        existing = {
            r.get("source"): r
            for r in engine.list()
            if str(r.get("source") or "").startswith(ROUTINE_SOURCE_PREFIX)
        }

        synced = 0
        for src, spec in desired.items():
            trigger = {"type": "time", "rule": {"type": "once", "at_ts": spec["at_ts"]}}
            if src in existing:
                cur = existing[src]
                if (
                    cur.get("name") != spec["name"]
                    or cur.get("text") != spec["text"]
                    or abs(float(cur.get("next_ts") or 0) - spec["at_ts"]) > 30
                    or not cur.get("enabled")
                ):
                    engine.update(
                        cur["id"],
                        name=spec["name"],
                        text=spec["text"],
                        trigger=trigger,
                        enabled=True,
                    )
                synced += 1
            else:
                engine.add(
                    name=spec["name"],
                    kind="say",
                    text=spec["text"],
                    trigger=trigger,
                    quiet=False,
                    enabled=True,
                    source=src,
                )
                synced += 1

        for src, cur in existing.items():
            if src not in desired:
                try:
                    engine.remove(cur["id"])
                except Exception:
                    pass
        return synced
    except Exception:
        return 0


# ── Lookup & compact formatters ───────────────────────────────────────────────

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
    suffix = " [OFFLINE — espejo local]" if state.get("offline") else ""
    lines = [f"{label} ({date_str}){suffix}"]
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
            off = " [offline]" if state.get("offline") else ""
            return f"Próximo bloque ({eta}){off}: {t['time']} {t['title']}{cat}{note}"
    return "No quedan bloques pendientes por hoy."


def format_briefing(state: dict[str, Any], max_items: int = 6) -> str:
    """Compact summary optimized for JARVIS Morning Briefing (voice + panel)."""
    date_str = state.get("selected_date") or state.get("today_date") or ""
    tasks = state.get("tasks_for_date") or []
    events = state.get("events_for_date") or []
    hol = state.get("holiday_for_date")
    pending = [t for t in tasks if not t.get("completed")]
    alarms = state.get("pending_alarms_today", 0)
    off = " (espejo offline)" if state.get("offline") else ""

    pasados: list[dict[str, Any]] = []
    if date_str and date_str == state.get("today_date"):
        now_min = _time_to_min(state.get("server_time") or datetime.now().strftime("%H:%M"))
        if now_min >= 0:
            pasados = [t for t in pending if 0 <= _time_to_min(t.get("time") or "") < now_min]
            pending = [t for t in pending if t not in pasados]

    header = f"Agenda {date_str}{off}: {len(pending)}/{len(tasks)} bloques pendientes, {alarms} alarmas."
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
