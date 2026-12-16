"""core/world_intel/alerts.py — Pure-Python standing world alert watcher (G4-B).

Runs in the background ONLY when at least one rule exists in config `world_alerts`.
Zero LLM wakeups during polling: evaluates rules in pure Python against
WorldIntelService cache (quakes every 2 min, disasters every 10 min), deduplicates
by event ID persisted in memory/world_cache/alerted.json (7-day retention), respects
quiet hours unless override_quiet_hours=True, and delivers via Windows toast
(winotify) and/or player.request_say.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from core.routines.rules import parse_hhmm
from core.world_intel.countries import haversine_km
from core.world_intel.geo import get_country_meta, is_near_country
from core.world_intel.models import normalize_iso2
from core.world_intel.service import (
    WorldIntelService,
    deduplicate_events,
    extract_event_magnitude,
    get_world_intel_service,
)
from memory import config_manager

from config import paths as _paths

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ALERTED_FILE: Path | None = None
DEFAULT_ROUTINES_FILE: Path | None = None

QUAKE_POLL_INTERVAL_SECS = 120.0     # 2 min
DISASTER_POLL_INTERVAL_SECS = 600.0  # 10 min
ALERTED_RETENTION_SECS = 7 * 86400   # 7 days

_VALID_KINDS = ("quake", "disaster")
_VALID_LEVELS = ("orange", "red")
_VALID_DELIVERS = ("voice", "notify", "both", "phone", "all")
_LEVEL_RANK = {"green": 1, "orange": 2, "red": 3}


def normalize_alert_rule(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a world alert rule dict."""
    kind = str(raw.get("kind") or "quake").strip().lower()
    if kind not in _VALID_KINDS:
        raise ValueError(f"Invalid alert kind: {kind!r} (expected 'quake' or 'disaster')")

    deliver = str(raw.get("deliver") or "both").strip().lower()
    if deliver not in _VALID_DELIVERS:
        deliver = "both"

    rule_id = str(raw.get("id") or "").strip() or f"alert-{secrets.token_hex(3)}"
    override_quiet = bool(raw.get("override_quiet_hours", False))

    countries_raw = raw.get("countries")
    countries: list[str] | None = None
    if isinstance(countries_raw, list):
        cleaned = []
        for c in countries_raw:
            code = normalize_iso2(c)
            if code and code not in cleaned:
                cleaned.append(code)
        countries = cleaned or None

    near_home_km: float | None = None
    home: dict[str, float] | None = None
    if raw.get("near_home_km") is not None and isinstance(raw.get("home"), dict):
        try:
            km = float(raw["near_home_km"])
            h_lat = float(raw["home"]["lat"])
            h_lon = float(raw["home"]["lon"])
            if km > 0 and -90.0 <= h_lat <= 90.0 and -180.0 <= h_lon <= 180.0:
                near_home_km = km
                home = {"lat": h_lat, "lon": h_lon}
        except (KeyError, TypeError, ValueError):
            pass

    rule: dict[str, Any] = {
        "id": rule_id,
        "kind": kind,
        "countries": countries,
        "deliver": deliver,
        "override_quiet_hours": override_quiet,
    }
    if near_home_km is not None and home is not None:
        rule["near_home_km"] = near_home_km
        rule["home"] = home

    if kind == "quake":
        try:
            min_mag = float(raw.get("min_mag") if raw.get("min_mag") is not None else 5.0)
        except (TypeError, ValueError):
            min_mag = 5.0
        rule["min_mag"] = round(max(1.0, min(9.5, min_mag)), 1)
    else:
        min_level = str(raw.get("min_level") or "orange").strip().lower()
        if min_level not in _VALID_LEVELS:
            min_level = "orange"
        rule["min_level"] = min_level

    return rule


def format_rule_spanish(rule: dict[str, Any]) -> str:
    """Format an alert rule in clear, human-readable Spanish (for A1.2 confirm banner & listing)."""
    kind = str(rule.get("kind") or "quake").lower()
    if kind == "quake":
        mag = float(rule.get("min_mag") or 5.0)
        what = f"un sismo de magnitud {mag:.1f} o superior"
    else:
        lvl = str(rule.get("min_level") or "orange").lower()
        lvl_es = "roja" if lvl == "red" else "naranja o roja"
        what = f"una alerta de desastre GDACS nivel {lvl_es}"

    countries = rule.get("countries") or []
    if countries:
        names = []
        for code in countries:
            meta = get_country_meta(code)
            names.append(meta["name_es"] if meta else code)
        where = "en " + ", ".join(names)
    elif rule.get("near_home_km") and rule.get("home"):
        km = int(round(float(rule["near_home_km"])))
        where = f"a menos de {km} km de casa"
    else:
        where = "en cualquier lugar del mundo"

    deliver_map = {
        "voice": "por voz",
        "notify": "con notificación de Windows",
        "both": "por voz y notificación",
        "phone": "al celular (ntfy)",
        "all": "por voz, notificación de Windows y celular (ntfy)",
    }
    how = deliver_map.get(str(rule.get("deliver") or "both").lower(), "por voz y notificación")
    quiet = (
        ", incluso en horas silenciosas"
        if rule.get("override_quiet_hours")
        else ", respetando las horas silenciosas"
    )
    return f"Avisar {how} si ocurre {what} {where}{quiet}."


def _extract_disaster_level(ev: dict[str, Any]) -> str:
    txt = str(ev.get("severity_text") or "").strip().lower()
    if txt.startswith("red") or " red" in txt:
        return "red"
    if txt.startswith("orange") or " orange" in txt:
        return "orange"
    if txt.startswith("green") or " green" in txt:
        return "green"
    sev = float(ev.get("severity") or 0.0)
    if sev >= 0.85:
        return "red"
    if sev >= 0.55:
        return "orange"
    return "green"


def event_matches_rule(ev: dict[str, Any], rule: dict[str, Any]) -> bool:
    """Pure-Python check whether an Event dict satisfies a standing alert rule."""
    rule_kind = str(rule.get("kind") or "").lower()
    ev_kind = str(ev.get("kind") or "").lower()
    ev_id = str(ev.get("id") or "")

    if rule_kind == "quake":
        is_quake = ev_kind == "quake" or (ev_kind == "disaster" and ev_id.startswith("gdacs:EQ_"))
        if not is_quake:
            return False
        mag = extract_event_magnitude(ev)
        min_mag = float(rule.get("min_mag") if rule.get("min_mag") is not None else 5.0)
        if mag is None or mag < min_mag:
            return False
    elif rule_kind == "disaster":
        if ev_kind != "disaster":
            return False
        min_lvl = str(rule.get("min_level") or "orange").lower()
        ev_lvl = _extract_disaster_level(ev)
        if _LEVEL_RANK.get(ev_lvl, 0) < _LEVEL_RANK.get(min_lvl, 2):
            return False
    else:
        return False

    # Location filter
    countries = rule.get("countries")
    ev_iso2 = normalize_iso2(ev.get("country_iso2"))
    ev_lat = ev.get("lat")
    ev_lon = ev.get("lon")
    has_coords = isinstance(ev_lat, (int, float)) and isinstance(ev_lon, (int, float))

    if isinstance(countries, list) and countries:
        norm_countries = [normalize_iso2(c) for c in countries]
        norm_countries = [c for c in norm_countries if c]
        if ev_iso2 and ev_iso2 in norm_countries:
            return True
        if has_coords:
            return any(
                is_near_country(c, float(ev_lat), float(ev_lon), 300.0)
                for c in norm_countries
            )
        return False

    near_km = rule.get("near_home_km")
    home = rule.get("home")
    if near_km is not None and isinstance(home, dict) and has_coords:
        try:
            d = haversine_km(
                float(home["lat"]),
                float(home["lon"]),
                float(ev_lat),
                float(ev_lon),
            )
            return d <= float(near_km)
        except (KeyError, TypeError, ValueError):
            return False

    return True


def is_quiet_hours(
    now: datetime | None = None,
    *,
    routines_file: Path | str | None = None,
) -> bool:
    """Return True if `now` falls inside the configured quiet_hours window (memory/routines.json)."""
    path = (
        Path(routines_file)
        if routines_file is not None
        else (DEFAULT_ROUTINES_FILE if DEFAULT_ROUTINES_FILE is not None else _paths.routines_path())
    )
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        spec = str((data or {}).get("quiet_hours") or "").strip()
    except Exception:
        return False
    if "-" not in spec:
        return False
    a, b = spec.split("-", 1)
    start, end = parse_hhmm(a), parse_hhmm(b)
    if start is None or end is None:
        return False
    ref = now or datetime.now()
    cur = (ref.hour, ref.minute)
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    # Overnight window (e.g. 23:00-07:00)
    return cur >= start or cur < end


class AlertDedupStore:
    """Persists alerted event IDs in memory/world_cache/alerted.json with 7-day retention."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        retention_seconds: float = ALERTED_RETENTION_SECS,
    ) -> None:
        self.path = (
            Path(path)
            if path is not None
            else (DEFAULT_ALERTED_FILE if DEFAULT_ALERTED_FILE is not None else _paths.alerted_path())
        )
        self.retention_seconds = float(retention_seconds)
        self._lock = threading.Lock()
        self._events: dict[str, float] = {}
        self._loaded = False

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            ev_map = raw.get("events") if isinstance(raw, dict) else None
            if isinstance(ev_map, dict):
                self._events = {
                    str(k): float(v)
                    for k, v in ev_map.items()
                    if isinstance(v, (int, float))
                }
        except Exception:
            self._events = {}

    def _prune_locked(self, now_ts: float) -> None:
        cutoff = now_ts - self.retention_seconds
        self._events = {k: v for k, v in self._events.items() if v >= cutoff}

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        payload = json.dumps({"events": self._events}, ensure_ascii=False, indent=2)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)

    def has(self, event_id: str, *, now_ts: float | None = None) -> bool:
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            self._load_locked()
            self._prune_locked(now)
            return str(event_id) in self._events

    def mark(self, event_id: str, *, now_ts: float | None = None) -> None:
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            self._load_locked()
            self._prune_locked(now)
            self._events[str(event_id)] = now
            self._save_locked()

    def remove(self, event_id: str) -> bool:
        with self._lock:
            self._load_locked()
            if str(event_id) in self._events:
                del self._events[str(event_id)]
                self._save_locked()
                return True
            return False


def send_toast(title: str, msg: str) -> bool:
    """Show a desktop toast notification (winotify on Windows, notify-send on Linux)."""
    import sys

    if sys.platform == "win32":
        try:
            from winotify import Notification

            toast = Notification(
                app_id="J.A.R.V.I.S",
                title=str(title)[:80],
                msg=str(msg)[:220],
            )
            toast.show()
            return True
        except Exception as exc:
            print(f"[WorldAlerts] Toast failed: {exc}")
            return False

    import shutil
    import subprocess

    notify_bin = shutil.which("notify-send")
    if not notify_bin:
        return False
    try:
        r = subprocess.run(
            [notify_bin, "-a", "J.A.R.V.I.S", str(title)[:80], str(msg)[:220]],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return r.returncode == 0
    except Exception as exc:
        print(f"[WorldAlerts] Linux toast failed: {exc}")
        return False


_SAFE_USGS_PLACE_RE = re.compile(r"^[A-Za-z\u00C0-\u024F0-9 ,\-]+$")
_URL_HINT_RE = re.compile(r"(?:https?|www\.|://|\.(?:com|net|org|io|co|gov|edu|ru|cn)\b)", re.IGNORECASE)
MAX_USGS_PLACE_LEN = 60


def sanitize_usgs_place(raw: Any) -> str | None:
    """Validate a USGS `place` string (<=60 chars, letters/digits/spaces/commas/hyphens, no URLs).

    Returns the cleaned string if safe, or None to fall back to the structured country name only.
    """
    if not isinstance(raw, str):
        return None
    cleaned = " ".join(raw.strip().split())
    if not cleaned or len(cleaned) > MAX_USGS_PLACE_LEN:
        return None
    if _URL_HINT_RE.search(cleaned):
        return None
    if not _SAFE_USGS_PLACE_RE.match(cleaned):
        return None
    return cleaned


def _format_alert_rel_time(
    iso_str: str | None,
    *,
    lang: str = "es",
    now: datetime | None = None,
) -> str:
    is_es = lang.startswith("es")
    if not iso_str:
        return "recién detectado" if is_es else "just detected"
    try:
        dt = datetime.fromisoformat(str(iso_str).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = now if now is not None else datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        diff = max(0.0, (ref - dt).total_seconds())
    except ValueError:
        return "recién detectado" if is_es else "just detected"
    mins = int(diff // 60)
    if mins < 1:
        return "hace menos de 1 min" if is_es else "less than 1 min ago"
    if mins < 60:
        return f"hace {mins} min" if is_es else f"{mins} min ago"
    hours = int(diff // 3600)
    if hours < 48:
        return f"hace {hours} h" if is_es else f"{hours} h ago"
    days = int(diff // 86400)
    return f"hace {days} d" if is_es else f"{days} d ago"


def _structured_place_for_event(ev: dict[str, Any]) -> str | None:
    """Return sanitized USGS `place` ONLY for USGS events; otherwise None."""
    src = str(ev.get("source") or "").strip().lower()
    srcs = [str(s or "").strip().lower() for s in (ev.get("sources") or [])]
    if src != "usgs" and "usgs" not in srcs:
        return None
    return sanitize_usgs_place(ev.get("place"))


def _extract_structured_magnitude(ev: dict[str, Any]) -> float | None:
    """Extract earthquake magnitude from structured severity_text only (never untrusted title/summary)."""
    sev = str(ev.get("severity_text") or "").strip()
    if sev:
        mag = extract_event_magnitude({"severity_text": sev})
        if mag is not None:
            return mag
    return extract_event_magnitude(ev)


def format_alert_sentence(
    ev: dict[str, Any],
    *,
    lang: str | None = None,
    now: datetime | None = None,
) -> str:
    """Format ONE concise alert sentence using EXCLUSIVELY structured fields (G4.3).

    NEVER uses untrusted `title` or `summary` from external feeds.
    """
    use_lang = (lang or config_manager.get_assistant_language() or "es").strip().lower()
    is_es = use_lang.startswith("es")
    ev_kind = str(ev.get("kind") or "").lower()
    iso2 = normalize_iso2(ev.get("country_iso2"))
    meta = get_country_meta(iso2) if iso2 else None
    country_name = (
        meta["name_es"] if (meta and is_es) else (meta["name_en"] if meta else "")
    )
    rel_time = _format_alert_rel_time(ev.get("time"), lang=use_lang, now=now)

    if ev_kind == "quake" or str(ev.get("id") or "").startswith("gdacs:EQ_"):
        mag = _extract_structured_magnitude(ev)
        mag_s = f"{mag:.1f}" if mag is not None else "?"
        safe_place = _structured_place_for_event(ev)
        if country_name and safe_place:
            loc = f" en {country_name} ({safe_place})" if is_es else f" in {country_name} ({safe_place})"
        elif country_name:
            loc = f" en {country_name}" if is_es else f" in {country_name}"
        elif safe_place:
            loc = f" en {safe_place}" if is_es else f" in {safe_place}"
        else:
            loc = ""
        if is_es:
            return f"Alerta sísmica: sismo magnitud {mag_s}{loc}, {rel_time}."
        return f"Earthquake alert: magnitude {mag_s} earthquake{loc}, {rel_time}."

    lvl = _extract_disaster_level(ev)
    if is_es:
        lvl_es = {"red": "roja", "orange": "naranja", "green": "verde"}.get(lvl, lvl)
        loc = f" en {country_name}" if country_name else ""
        return f"Alerta de desastre nivel {lvl_es}{loc}, {rel_time}."
    loc_en = f" in {country_name}" if country_name else ""
    return f"{lvl.title()} disaster alert{loc_en}, {rel_time}."


def format_toast_payload(
    ev: dict[str, Any],
    *,
    now: datetime | None = None,
) -> tuple[str, str]:
    """Return (title, message) for notifications using EXCLUSIVELY structured fields (G4.3)."""
    ev_kind = str(ev.get("kind") or "").lower()
    iso2 = normalize_iso2(ev.get("country_iso2"))
    meta = get_country_meta(iso2) if iso2 else None
    country_name = meta["name_es"] if meta else (iso2 or "Global")
    rel_time = _format_alert_rel_time(ev.get("time"), lang="es", now=now)

    if ev_kind == "quake" or str(ev.get("id") or "").startswith("gdacs:EQ_"):
        mag = _extract_structured_magnitude(ev)
        mag_s = f"{mag:.1f}" if mag is not None else "?"
        safe_place = _structured_place_for_event(ev)
        loc_detail = f"{country_name} ({safe_place})" if safe_place else country_name
        return (
            f"JARVIS · Sismo M{mag_s} ({country_name})",
            f"Sismo magnitud {mag_s} · {loc_detail} · {rel_time}",
        )

    lvl = _extract_disaster_level(ev)
    lvl_es = {"red": "roja", "orange": "naranja", "green": "verde"}.get(lvl, lvl)
    return (
        f"JARVIS · Alerta GDACS {lvl_es.upper()} ({country_name})",
        f"Desastre nivel {lvl_es} · {country_name} · {rel_time}",
    )


def _ascii_header(text: str) -> str:
    """Make an HTTP header value strictly ASCII-safe for httpx/ntfy."""
    import unicodedata

    normalized = unicodedata.normalize("NFKD", str(text or ""))
    ascii_only = normalized.replace("·", "-").encode("ascii", "ignore").decode("ascii")
    return " ".join(ascii_only.split())[:100] or "JARVIS"


def format_ntfy_payload(
    ev: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, str]:
    """Build structured ntfy notification payload (G4.3 + G5-A, zero personal data).

    Priority: quake >= 6.5 or GDACS red -> '5' (urgent); all others -> '4' (high).
    """
    title, message = format_toast_payload(ev, now=now)
    ev_kind = str(ev.get("kind") or "").lower()
    is_quake = ev_kind == "quake" or str(ev.get("id") or "").startswith("gdacs:EQ_")

    if is_quake:
        mag = _extract_structured_magnitude(ev)
        urgent = mag is not None and mag >= 6.5
        priority = "5" if urgent else "4"
        tags = "rotating_light,earthquake" if urgent else "warning,earthquake"
    else:
        lvl = _extract_disaster_level(ev)
        urgent = lvl == "red"
        priority = "5" if urgent else "4"
        tags = "rotating_light,warning" if urgent else "warning"

    return {
        "title": _ascii_header(title),
        "message": message,
        "priority": priority,
        "tags": tags,
    }


def send_ntfy(
    title: str,
    message: str,
    *,
    priority: str = "4",
    tags: str = "warning",
    server: str | None = None,
    topic: str | None = None,
    token: str | None = None,
    timeout: float = 5.0,
    max_retries: int = 2,
    backoff_base: float = 0.3,
    client: Any = None,
) -> bool:
    """Send a push notification via ntfy HTTP POST (timeout 5s, 2 retries).

    Never logs token values and never includes personal data.
    """
    import httpx

    base = (server if server is not None else config_manager.get_ntfy_server()).strip().rstrip("/")
    use_topic = (topic if topic is not None else config_manager.get_ntfy_topic(create=True)).strip()
    if not base or not use_topic:
        return False

    use_token = (token if token is not None else config_manager.get_ntfy_token()).strip()
    url = f"{base}/{use_topic}"
    headers: dict[str, str] = {
        "Title": _ascii_header(title),
        "Priority": str(priority or "4"),
        "Tags": _ascii_header(tags or "warning"),
        "Content-Type": "text/plain; charset=utf-8",
    }
    if use_token:
        headers["Authorization"] = f"Bearer {use_token}"

    body_bytes = str(message or "").encode("utf-8")
    owns_client = client is None
    http = client or httpx.Client(timeout=float(timeout))
    try:
        for attempt in range(max(0, int(max_retries)) + 1):
            try:
                resp = http.post(url, content=body_bytes, headers=headers, timeout=float(timeout))
                if 200 <= resp.status_code < 300:
                    return True
                if resp.status_code not in (429,) and not (500 <= resp.status_code < 600):
                    return False
            except Exception:
                pass
            if attempt < max_retries:
                time.sleep(float(backoff_base) * (2**attempt))
        return False
    finally:
        if owns_client:
            try:
                http.close()
            except Exception:
                pass


class WorldAlertWatcher:
    """Background pure-Python watcher for standing world alerts."""

    def __init__(
        self,
        *,
        service_fn: Callable[[], WorldIntelService] = get_world_intel_service,
        rules_fn: Callable[[], list[dict[str, Any]]] = config_manager.get_world_alerts,
        say_fn: Callable[[str], Any] | None = None,
        notify_fn: Callable[[str, str], Any] = send_toast,
        phone_fn: Callable[..., Any] = send_ntfy,
        dedup_store: AlertDedupStore | None = None,
        routines_file: Path | str | None = None,
        quake_interval: float = QUAKE_POLL_INTERVAL_SECS,
        disaster_interval: float = DISASTER_POLL_INTERVAL_SECS,
        max_alerts_per_cycle: int = 3,
        max_event_age_hours: float = 24.0,
    ) -> None:
        self._service_fn = service_fn
        self._rules_fn = rules_fn
        self._say_fn = say_fn
        self._notify_fn = notify_fn
        self._phone_fn = phone_fn
        self.dedup = dedup_store or AlertDedupStore()
        self._routines_file = routines_file
        self._quake_interval = float(quake_interval)
        self._disaster_interval = float(disaster_interval)
        self._max_alerts_per_cycle = max(1, int(max_alerts_per_cycle))
        self._max_event_age_secs = max(0.0, float(max_event_age_hours) * 3600.0)

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_quake_poll: float = 0.0
        self._last_disaster_poll: float = 0.0

    def set_say_fn(self, say_fn: Callable[[str], Any] | None) -> None:
        self._say_fn = say_fn

    @property
    def is_running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def start(self) -> bool:
        """Start the background thread ONLY if at least one alert rule exists."""
        with self._lock:
            if self.is_running:
                return True
            if not self._rules_fn():
                return False
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="world-alert-watcher",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self, timeout: float = 2.0) -> None:
        with self._lock:
            t = self._thread
            self._stop_event.set()
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            if self._thread is t:
                self._thread = None

    def refresh(self) -> bool:
        """Sync watcher running state with current configured rules."""
        if self._rules_fn():
            return self.start()
        self.stop()
        return False

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if not self._rules_fn():
                    break
                self.check_once_sync()
            except Exception as exc:
                print(f"[WorldAlerts] Poll error: {exc}")
            # Wake up every 15s to check stop_event or next due poll
            self._stop_event.wait(timeout=15.0)

    def _process_events(
        self,
        events: list[dict[str, Any]],
        rules: list[dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        events = deduplicate_events(events)
        events.sort(key=lambda e: e.get("time", ""), reverse=True)
        quiet_now = is_quiet_hours(now=now, routines_file=self._routines_file)
        delivered: list[dict[str, Any]] = []
        now_ts = (now.timestamp() if now is not None else time.time())

        for ev in events:
            ev_id = str(ev.get("id") or "")
            if not ev_id or self.dedup.has(ev_id, now_ts=now_ts):
                continue

            # Ignore historical backlog (> max_event_age_hours, e.g. 6-day-old quakes in 4.5_week)
            if self._max_event_age_secs > 0 and ev.get("time"):
                try:
                    ev_dt = datetime.fromisoformat(str(ev["time"]).replace("Z", "+00:00"))
                    if (now_ts - ev_dt.timestamp()) > self._max_event_age_secs:
                        continue
                except ValueError:
                    pass

            matched = [r for r in rules if event_matches_rule(ev, r)]
            if not matched:
                continue

            allowed = [
                r for r in matched if (not quiet_now or bool(r.get("override_quiet_hours")))
            ]
            if not allowed:
                continue

            if len(delivered) >= self._max_alerts_per_cycle:
                # Mark overflow matches as seen so historical swarms don't drip-spam next cycle
                self.dedup.mark(ev_id, now_ts=now_ts)
                continue

            delivers = [str(r.get("deliver") or "both").lower() for r in allowed]
            do_notify = any(d in ("notify", "both", "all") for d in delivers)
            do_voice = any(d in ("voice", "both", "all") for d in delivers)
            do_phone = any(d in ("phone", "all") for d in delivers)

            # Persist dedup BEFORE side effects so a crash never causes duplicate spam
            self.dedup.mark(ev_id, now_ts=now_ts)

            toast_sent = False
            voice_sent = False
            phone_sent = False
            if do_notify and self._notify_fn is not None:
                t_title, t_msg = format_toast_payload(ev, now=now)
                toast_sent = bool(self._notify_fn(t_title, t_msg))
            if do_voice and self._say_fn is not None:
                sentence = format_alert_sentence(ev, now=now)
                try:
                    self._say_fn(sentence)
                    voice_sent = True
                except Exception as exc:
                    print(f"[WorldAlerts] Voice delivery failed: {exc}")
            if do_phone and self._phone_fn is not None:
                ntfy_pl = format_ntfy_payload(ev, now=now)
                try:
                    phone_sent = bool(
                        self._phone_fn(
                            ntfy_pl["title"],
                            ntfy_pl["message"],
                            priority=ntfy_pl["priority"],
                            tags=ntfy_pl["tags"],
                        )
                    )
                except Exception as exc:
                    print(f"[WorldAlerts] Phone (ntfy) delivery failed: {exc}")

            delivered.append(
                {
                    "event_id": ev_id,
                    "title": ev.get("title", ""),
                    "rule_ids": [r.get("id") for r in allowed],
                    "toast": toast_sent,
                    "voice": voice_sent,
                    "phone": phone_sent,
                }
            )
        return delivered

    def check_once_sync(
        self,
        *,
        now: datetime | None = None,
        now_mono: float | None = None,
        force_all: bool = False,
    ) -> list[dict[str, Any]]:
        """Run one pure-Python evaluation cycle synchronously via WorldIntelService.call()."""
        rules = self._rules_fn()
        if not rules:
            return []

        mono = time.monotonic() if now_mono is None else float(now_mono)
        want_quakes = any(str(r.get("kind") or "").lower() == "quake" for r in rules)
        want_disasters = any(str(r.get("kind") or "").lower() == "disaster" for r in rules)

        due_quakes = want_quakes and (
            force_all or self._last_quake_poll == 0.0 or (mono - self._last_quake_poll) >= self._quake_interval
        )
        due_disasters = want_disasters and (
            force_all or self._last_disaster_poll == 0.0 or (mono - self._last_disaster_poll) >= self._disaster_interval
        )
        if not due_quakes and not due_disasters:
            return []

        svc = self._service_fn()
        call_fn = getattr(svc, "call", None)
        events: list[dict[str, Any]] = []
        if due_quakes:
            self._last_quake_poll = mono
            q_list, _ = (
                call_fn(lambda: svc.get_quakes(), timeout=20.0)
                if callable(call_fn)
                else asyncio.run(svc.get_quakes())
            )
            events.extend(q_list)
        if due_disasters:
            self._last_disaster_poll = mono
            d_list, _ = (
                call_fn(lambda: svc.get_disasters(), timeout=20.0)
                if callable(call_fn)
                else asyncio.run(svc.get_disasters())
            )
            events.extend(d_list)

        return self._process_events(events, rules, now=now)

    async def check_once(
        self,
        *,
        now: datetime | None = None,
        now_mono: float | None = None,
        force_all: bool = False,
    ) -> list[dict[str, Any]]:
        """Run one pure-Python evaluation cycle asynchronously (uses svc.acall when available)."""
        rules = self._rules_fn()
        if not rules:
            return []

        mono = time.monotonic() if now_mono is None else float(now_mono)
        want_quakes = any(str(r.get("kind") or "").lower() == "quake" for r in rules)
        want_disasters = any(str(r.get("kind") or "").lower() == "disaster" for r in rules)

        due_quakes = want_quakes and (
            force_all or self._last_quake_poll == 0.0 or (mono - self._last_quake_poll) >= self._quake_interval
        )
        due_disasters = want_disasters and (
            force_all or self._last_disaster_poll == 0.0 or (mono - self._last_disaster_poll) >= self._disaster_interval
        )
        if not due_quakes and not due_disasters:
            return []

        svc = self._service_fn()
        acall_fn = getattr(svc, "acall", None)
        events: list[dict[str, Any]] = []
        if due_quakes:
            self._last_quake_poll = mono
            q_list, _ = (
                await acall_fn(lambda: svc.get_quakes(), timeout=20.0)
                if callable(acall_fn)
                else await svc.get_quakes()
            )
            events.extend(q_list)
        if due_disasters:
            self._last_disaster_poll = mono
            d_list, _ = (
                await acall_fn(lambda: svc.get_disasters(), timeout=20.0)
                if callable(acall_fn)
                else await svc.get_disasters()
            )
            events.extend(d_list)

        return self._process_events(events, rules, now=now)


_WATCHER_LOCK = threading.Lock()
_DEFAULT_WATCHER: WorldAlertWatcher | None = None


def get_world_alert_watcher() -> WorldAlertWatcher:
    global _DEFAULT_WATCHER
    with _WATCHER_LOCK:
        if _DEFAULT_WATCHER is None:
            _DEFAULT_WATCHER = WorldAlertWatcher()
        return _DEFAULT_WATCHER


def attach_world_alert_watcher(*, say_fn: Callable[[str], Any] | None = None) -> WorldAlertWatcher:
    """Attach desktop voice channel and start watcher ONLY if rules exist."""
    watcher = get_world_alert_watcher()
    if say_fn is not None:
        watcher.set_say_fn(say_fn)
    watcher.start()
    return watcher
