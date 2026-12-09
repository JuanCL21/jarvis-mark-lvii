"""core/world_intel/models.py — Normalized schema for World Intelligence data."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

EventKind = Literal["quake", "disaster", "news", "conflict"]

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
MAX_SUMMARY_LEN = 300


def truncate_summary(text: str | None, max_len: int = MAX_SUMMARY_LEN) -> str:
    """Strip HTML tags, collapse whitespace, unescape entities, and clamp to <= max_len."""
    if not text:
        return ""
    cleaned = html.unescape(_TAG_RE.sub(" ", str(text)))
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(0, max_len - 1)].rstrip() + "…"


def normalize_iso2(code: str | None) -> str | None:
    """Normalize an ISO 3166-1 alpha-2 code to uppercase, or return None."""
    if not code:
        return None
    s = str(code).strip().upper()
    if len(s) == 2 and s.isalpha():
        return s
    return None


def to_utc_iso(value: str | int | float | datetime | None) -> str:
    """Convert epoch ms/s, datetime, or RFC/ISO date string into UTC ISO-8601 (Z)."""
    if value is None or value == "":
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, (int, float)):
        # USGS uses epoch milliseconds (> 1e11)
        ts = float(value) / 1000.0 if abs(float(value)) > 1e11 else float(value)
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    raw = str(value).strip()
    # Try ISO-8601 first
    try:
        iso_candidate = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        pass

    # Try RFC 2822 (RSS pubDate)
    try:
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        pass

    return raw


def clamp_severity(value: float) -> float:
    """Clamp normalized severity to [0.0, 1.0]."""
    return round(max(0.0, min(1.0, float(value))), 3)


@dataclass(slots=True)
class Event:
    """Normalized world intelligence event across all sources."""

    id: str
    source: str
    kind: EventKind
    title: str
    summary: str = ""
    lat: float | None = None
    lon: float | None = None
    country_iso2: str | None = None
    time: str = ""
    severity: float = 0.0
    severity_text: str = ""
    url: str = ""
    place: str = ""
    sources: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.title = truncate_summary(self.title, max_len=240)
        self.summary = truncate_summary(self.summary, max_len=MAX_SUMMARY_LEN)
        self.country_iso2 = normalize_iso2(self.country_iso2)
        self.severity = clamp_severity(self.severity)
        self.severity_text = str(self.severity_text or "").strip()
        self.time = to_utc_iso(self.time) if self.time else to_utc_iso(None)
        self.url = str(self.url or "").strip()
        self.place = str(self.place or "").strip()
        cleaned_sources: list[str] = []
        for s in self.sources or []:
            sv = str(s or "").strip().lower()
            if sv and sv not in cleaned_sources:
                cleaned_sources.append(sv)
        src_main = str(self.source or "").strip().lower()
        if src_main and src_main not in cleaned_sources:
            cleaned_sources.insert(0, src_main)
        self.sources = cleaned_sources

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "sources": list(self.sources),
            "kind": self.kind,
            "title": self.title,
            "summary": self.summary,
            "lat": self.lat,
            "lon": self.lon,
            "country_iso2": self.country_iso2,
            "time": self.time,
            "severity": self.severity,
            "severity_text": self.severity_text,
            "url": self.url,
            "place": self.place,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Event":
        return cls(
            id=str(data.get("id", "")),
            source=str(data.get("source", "")),
            kind=data.get("kind", "news"),
            title=str(data.get("title", "")),
            summary=str(data.get("summary", "")),
            lat=data.get("lat"),
            lon=data.get("lon"),
            country_iso2=data.get("country_iso2"),
            time=str(data.get("time", "")),
            severity=float(data.get("severity", 0.0)),
            severity_text=str(data.get("severity_text", "")),
            url=str(data.get("url", "")),
            place=str(data.get("place", "")),
            sources=list(data.get("sources") or []),
        )


@dataclass(slots=True)
class CountryBrief:
    """Aggregated country briefing for both the dashboard globe and JARVIS voice."""

    iso2: str
    name_es: str
    local_time: str
    news: list[dict[str, Any]] = field(default_factory=list)
    economy: dict[str, Any] = field(
        default_factory=lambda: {"gdp": None, "inflation": None, "year": None}
    )
    fx: dict[str, Any] = field(
        default_factory=lambda: {
            "currency": None,
            "rate_vs_usd": None,
            "updated": None,
            "source": None,
            "attribution": None,
        }
    )
    events: list[dict[str, Any]] = field(default_factory=list)
    events_pending: bool = False
    stale: bool = False
    sources: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "iso2": self.iso2,
            "name_es": self.name_es,
            "local_time": self.local_time,
            "news": self.news[:8],
            "economy": self.economy,
            "fx": self.fx,
            "events": self.events,
            "events_pending": self.events_pending,
            "stale": self.stale,
            "sources": self.sources,
        }
