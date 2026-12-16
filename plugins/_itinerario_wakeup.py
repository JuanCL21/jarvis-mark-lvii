"""Decoupled Wakeup Alarm engine for JARVIS + Itinerario.

Persists wakeup_* settings in the active profile.json, suppresses the boot
Morning Briefing when Windows/BIOS starts before wakeup_time, resolves
YouTube / YouTube Music queries via yt-dlp off-thread, and optionally ramps
Windows master volume via pycaw without blocking any UI or Live session thread.
"""
from __future__ import annotations

import re
import threading
import time
import webbrowser
from datetime import datetime
from typing import Any, Callable, Optional

DEFAULT_WAKEUP_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_DAY_TO_ISO = {
    "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6, "sun": 7,
}
_ISO_TO_DAY = {v: k for k, v in _DAY_TO_ISO.items()}
_YT_URL_RE = re.compile(
    r"^https?://(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/",
    re.IGNORECASE,
)
_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

_WAKEUP_LOCK = threading.RLock()
_ACTIVE_RAMP_STOP: Optional[threading.Event] = None


def _normalize_hhmm(raw: Any, default: str = "06:30") -> str:
    m = _HHMM_RE.match(str(raw or "").strip())
    if not m:
        return default
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"


def _normalize_days(raw: Any) -> list[str]:
    if not raw:
        return list(DEFAULT_WAKEUP_DAYS)
    items = raw if isinstance(raw, (list, tuple, set)) else str(raw).split(",")
    out: list[str] = []
    for item in items:
        tok = str(item or "").strip().lower()[:3]
        if tok in _DAY_TO_ISO and tok not in out:
            out.append(tok)
        elif str(item).strip().isdigit():
            d = _ISO_TO_DAY.get(int(str(item).strip()))
            if d and d not in out:
                out.append(d)
    return out or list(DEFAULT_WAKEUP_DAYS)


def _read_profile_dict() -> dict[str, Any]:
    try:
        from memory.config_manager import _use_profile_store, load_api_keys
        if _use_profile_store():
            from core.profiles import load_profile
            return dict(load_profile() or {})
        return dict(load_api_keys() or {})
    except Exception:
        return {}


def _write_profile_fields(fields: dict[str, Any]) -> None:
    try:
        from memory.config_manager import _use_profile_store, update_config
        if _use_profile_store():
            from core.profiles import patch_profile
            patch_profile(**fields)
            return
        update_config(**fields)
    except Exception:
        pass


def get_wakeup_config() -> dict[str, Any]:
    """Return wakeup alarm settings from profile.json with safe defaults."""
    raw = _read_profile_dict()
    return {
        "wakeup_enabled": bool(raw.get("wakeup_enabled", False)),
        "wakeup_time": _normalize_hhmm(raw.get("wakeup_time"), "06:30"),
        "wakeup_days": _normalize_days(raw.get("wakeup_days")),
        "wakeup_suppress_boot_briefing": bool(raw.get("wakeup_suppress_boot_briefing", True)),
        "wakeup_music_query": str(raw.get("wakeup_music_query") or "").strip(),
        "wakeup_progressive_volume": bool(raw.get("wakeup_progressive_volume", True)),
        "wakeup_last_fired_date": str(raw.get("wakeup_last_fired_date") or "").strip(),
    }


def save_wakeup_config(patch: dict[str, Any], *, sync_engine: bool = True) -> dict[str, Any]:
    """Validate and persist wakeup_* fields into profile.json, then sync RoutineEngine."""
    cur = get_wakeup_config()
    updates: dict[str, Any] = {}
    if "wakeup_enabled" in patch and patch["wakeup_enabled"] is not None:
        updates["wakeup_enabled"] = bool(patch["wakeup_enabled"])
    if "wakeup_time" in patch and patch["wakeup_time"] is not None:
        m = _HHMM_RE.match(str(patch["wakeup_time"]).strip())
        if not m:
            raise ValueError("wakeup_time must be HH:MM (00:00-23:59)")
        updates["wakeup_time"] = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
    if "wakeup_days" in patch and patch["wakeup_days"] is not None:
        updates["wakeup_days"] = _normalize_days(patch["wakeup_days"])
    if "wakeup_suppress_boot_briefing" in patch and patch["wakeup_suppress_boot_briefing"] is not None:
        updates["wakeup_suppress_boot_briefing"] = bool(patch["wakeup_suppress_boot_briefing"])
    if "wakeup_music_query" in patch and patch["wakeup_music_query"] is not None:
        updates["wakeup_music_query"] = str(patch["wakeup_music_query"]).strip()
    if "wakeup_progressive_volume" in patch and patch["wakeup_progressive_volume"] is not None:
        updates["wakeup_progressive_volume"] = bool(patch["wakeup_progressive_volume"])
    if "wakeup_last_fired_date" in patch and patch["wakeup_last_fired_date"] is not None:
        updates["wakeup_last_fired_date"] = str(patch["wakeup_last_fired_date"]).strip()

    if updates:
        _write_profile_fields(updates)
        cur.update(updates)

    if sync_engine:
        try:
            from core.routines import desktop as _routines_desktop
            eng = _routines_desktop.engine()
            if eng is not None:
                sync_wakeup_routine(eng, cur)
        except Exception:
            pass
    return cur


def should_suppress_boot_briefing(
    now: Optional[datetime] = None,
    cfg: Optional[dict[str, Any]] = None,
) -> bool:
    """True when PC booted before wakeup_time and boot briefing should wait for wakeup."""
    c = cfg if cfg is not None else get_wakeup_config()
    if not c.get("wakeup_enabled") or not c.get("wakeup_suppress_boot_briefing", True):
        return False
    dt = now or datetime.now()
    today_str = dt.strftime("%Y-%m-%d")
    if c.get("wakeup_last_fired_date") == today_str:
        return False
    day_code = _ISO_TO_DAY.get(dt.isoweekday(), "")
    if day_code not in _normalize_days(c.get("wakeup_days")):
        return False
    hh, mm = (int(x) for x in _normalize_hhmm(c.get("wakeup_time")).split(":"))
    return (dt.hour, dt.minute) < (hh, mm)


def mark_wakeup_fired_today(now: Optional[datetime] = None) -> bool:
    """Return True and record today's date if wakeup has not yet fired today; else False."""
    today_str = (now or datetime.now()).strftime("%Y-%m-%d")
    with _WAKEUP_LOCK:
        cur = get_wakeup_config()
        if cur.get("wakeup_last_fired_date") == today_str:
            return False
        save_wakeup_config({"wakeup_last_fired_date": today_str}, sync_engine=False)
        return True


def sync_wakeup_routine(engine, cfg: Optional[dict[str, Any]] = None) -> bool:
    """Ensure RoutineEngine holds a single builtin='wakeup_alarm' routine matching cfg."""
    if engine is None:
        return False
    try:
        c = cfg if cfg is not None else get_wakeup_config()
        hhmm = _normalize_hhmm(c.get("wakeup_time"))
        iso_days = sorted({_DAY_TO_ISO[d] for d in _normalize_days(c.get("wakeup_days")) if d in _DAY_TO_ISO})
        trigger = {"type": "time", "rule": {"type": "weekly", "time": hhmm, "days": iso_days}}
        existing = engine.find_builtin("wakeup_alarm")
        if existing is not None:
            engine.update(
                existing["id"],
                name=f"Alarma de despertar ({hhmm})",
                trigger=trigger,
                enabled=bool(c.get("wakeup_enabled", False)),
                quiet=False,
            )
        else:
            engine.add(
                name=f"Alarma de despertar ({hhmm})",
                kind="builtin",
                builtin="wakeup_alarm",
                trigger=trigger,
                system=True,
                quiet=False,
                enabled=bool(c.get("wakeup_enabled", False)),
            )
        return True
    except Exception:
        return False


def resolve_music_url(query_or_url: str, *, timeout: float = 8.0) -> tuple[Optional[str], str]:
    """Resolve a YouTube/YouTube Music URL directly or via yt-dlp ytsearch1 (no download)."""
    raw = str(query_or_url or "").strip()
    if not raw:
        return None, ""
    if _YT_URL_RE.match(raw):
        return raw, ""

    try:
        import yt_dlp
    except Exception as exc:
        return None, f"yt-dlp unavailable: {exc}"

    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "socket_timeout": timeout,
        "noplaylist": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch1:{raw}", download=False)
        entries = (info or {}).get("entries") if isinstance(info, dict) else None
        first = entries[0] if isinstance(entries, list) and entries else info
        if isinstance(first, dict):
            url = first.get("webpage_url") or first.get("url") or ""
            if url and not url.startswith("http"):
                url = f"https://www.youtube.com/watch?v={url}"
            if url:
                return url, str(first.get("title") or "")
        return None, "no results"
    except Exception as exc:
        return None, str(exc)


def _set_windows_volume_scalar(level: float) -> bool:
    """Set master volume scalar (0.0..1.0): pycaw on Windows, wpctl/pactl on Linux."""
    import os
    import shutil
    import subprocess
    import sys

    clamped = max(0.0, min(1.0, float(level)))
    if sys.platform == "win32":
        try:
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
            speakers = AudioUtilities.GetSpeakers()
            endpoint = getattr(speakers, "EndpointVolume", None)
            if endpoint is None and hasattr(speakers, "Activate"):
                from comtypes import CLSCTX_ALL
                iface = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                endpoint = iface.QueryInterface(IAudioEndpointVolume)
            if endpoint is not None:
                endpoint.SetMasterVolumeLevelScalar(clamped, None)
                return True
        except Exception:
            pass
        return False

    wpctl = shutil.which("wpctl")
    if wpctl:
        try:
            r = subprocess.run(
                [wpctl, "set-volume", "@DEFAULT_AUDIO_SINK@", f"{clamped:.2f}"],
                capture_output=True,
                timeout=3,
                check=False,
            )
            if r.returncode == 0:
                return True
        except Exception:
            pass

    pactl = shutil.which("pactl")
    if pactl:
        try:
            pct = f"{round(clamped * 100)}%"
            r = subprocess.run(
                [pactl, "set-sink-volume", "@DEFAULT_SINK@", pct],
                capture_output=True,
                timeout=3,
                check=False,
            )
            return r.returncode == 0
        except Exception:
            pass
    return False


def ramp_system_volume(
    start: float = 0.25,
    end: float = 0.70,
    duration_s: float = 20.0,
    steps: int = 20,
    *,
    set_volume_fn: Optional[Callable[[float], bool]] = None,
    stop_event: Optional[threading.Event] = None,
) -> bool:
    """Smoothly ramp master volume from start to end over duration_s."""
    setter = set_volume_fn or _set_windows_volume_scalar
    n = max(1, int(steps))
    interval = max(0.0, float(duration_s)) / n if n > 1 else 0.0
    ok_any = False
    for i in range(n + 1):
        if stop_event is not None and stop_event.is_set():
            break
        lvl = start + (end - start) * (i / n)
        if setter(lvl):
            ok_any = True
        if i < n and interval > 0:
            if stop_event is not None:
                if stop_event.wait(interval):
                    break
            else:
                time.sleep(interval)
    return ok_any


def trigger_wakeup_music(
    query_or_url: str,
    *,
    progressive_volume: bool = True,
    open_url_fn: Optional[Callable[[str], Any]] = None,
    set_volume_fn: Optional[Callable[[float], bool]] = None,
    ramp_duration_s: float = 20.0,
    on_done: Optional[Callable[[bool, str], None]] = None,
) -> threading.Thread:
    """Resolve and open wakeup music + optional volume ramp in a background daemon thread."""
    global _ACTIVE_RAMP_STOP
    if _ACTIVE_RAMP_STOP is not None:
        _ACTIVE_RAMP_STOP.set()
    stop_ev = threading.Event()
    _ACTIVE_RAMP_STOP = stop_ev

    def _worker() -> None:
        opener = open_url_fn or webbrowser.open
        raw = str(query_or_url or "").strip()
        if not raw:
            if on_done:
                on_done(False, "Sin canción o URL configurada.")
            return
        url, title_or_err = resolve_music_url(raw)
        if not url:
            if on_done:
                on_done(False, f"No se pudo resolver música: {title_or_err}")
            return
        try:
            opener(url)
            if progressive_volume:
                threading.Thread(
                    target=ramp_system_volume,
                    kwargs={
                        "start": 0.25,
                        "end": 0.70,
                        "duration_s": ramp_duration_s,
                        "set_volume_fn": set_volume_fn,
                        "stop_event": stop_ev,
                    },
                    daemon=True,
                    name="wakeup-volume-ramp",
                ).start()
            if on_done:
                label = title_or_err or url
                on_done(True, f"Reproduciendo: {label[:60]}")
        except Exception as exc:
            if on_done:
                on_done(False, f"Error abriendo música: {exc}")

    th = threading.Thread(target=_worker, daemon=True, name="wakeup-music")
    th.start()
    return th
