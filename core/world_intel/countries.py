"""core/world_intel/countries.py — Country metadata, ISO lookup, local time, and distance."""
from __future__ import annotations

import json
import math
import unicodedata
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

DATA_FILE = Path(__file__).resolve().parent / "data" / "gnews_editions.json"


def _norm(text: str) -> str:
    nfd = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn").lower().strip()


@lru_cache(maxsize=1)
def load_country_table() -> dict[str, dict[str, Any]]:
    raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    out: dict[str, dict[str, Any]] = {}
    for iso2, meta in raw.items():
        entry = dict(meta)
        entry["iso2"] = iso2.upper()
        out[iso2.upper()] = entry
    return out


@lru_cache(maxsize=1)
def _indexes() -> tuple[dict[str, str], dict[str, str]]:
    table = load_country_table()
    by_iso3: dict[str, str] = {}
    by_name: dict[str, str] = {}
    for iso2, meta in table.items():
        if meta.get("iso3"):
            by_iso3[str(meta["iso3"]).upper()] = iso2
        for key in ("name_es", "name_en"):
            if meta.get(key):
                by_name[_norm(str(meta[key]))] = iso2
    # Common Spanish/English aliases
    aliases = {
        "usa": "US",
        "eeuu": "US",
        "ee.uu.": "US",
        "estados unidos de america": "US",
        "united states of america": "US",
        "uk": "GB",
        "gran bretana": "GB",
        "england": "GB",
        "holanda": "NL",
        "mexico": "MX",
        "peru": "PE",
        "espana": "ES",
        "japon": "JP",
        "corea": "KR",
    }
    by_name.update(aliases)
    return by_iso3, by_name


def get_country(identifier: str | None) -> dict[str, Any] | None:
    """Resolve a country entry by ISO2, ISO3, Spanish name, or English name."""
    if not identifier:
        return None
    s = str(identifier).strip()
    if not s:
        return None
    table = load_country_table()
    up = s.upper()
    if up in table:
        return table[up]
    by_iso3, by_name = _indexes()
    if up in by_iso3:
        return table[by_iso3[up]]
    normed = _norm(s)
    if normed in by_name:
        return table[by_name[normed]]
    return None


def iso3_to_iso2(iso3: str | None) -> str | None:
    if not iso3:
        return None
    by_iso3, _ = _indexes()
    return by_iso3.get(str(iso3).strip().upper())


def name_to_iso2(name: str | None) -> str | None:
    if not name:
        return None
    _, by_name = _indexes()
    normed = _norm(name)
    if normed in by_name:
        return by_name[normed]
    # Also try last comma-separated segment (e.g. "OFFSHORE OAXACA, MEXICO")
    if "," in name:
        tail = _norm(name.rsplit(",", 1)[-1])
        if tail in by_name:
            return by_name[tail]
    return None


def get_local_time(
    iso2: str, now_utc: datetime | None = None, *, tz_override: str | None = None
) -> str:
    """Return local HH:MM string for a country, using ZoneInfo with solar fallback."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    meta = get_country(iso2)
    tz_name = tz_override or (meta.get("tz") if meta else None)
    if tz_name:
        try:
            return now.astimezone(ZoneInfo(tz_name)).strftime("%H:%M")
        except Exception:
            pass
    lon = float(meta["lon"]) if (meta and meta.get("lon") is not None) else 0.0
    offset_h = round(lon / 15.0)
    return (now + timedelta(hours=offset_h)).strftime("%H:%M")


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometers between two WGS84 points."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))
