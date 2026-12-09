"""core/world_intel/sources/usgs.py — USGS Earthquake GeoJSON feeds (2.5_day + 4.5_week)."""
from __future__ import annotations

from typing import Any

import httpx

from core.world_intel.countries import name_to_iso2
from core.world_intel.models import Event, to_utc_iso
from core.world_intel.sources.base import RequestFn, Source

USGS_FEED_25_DAY = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_day.geojson"
USGS_FEED_45_WEEK = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_week.geojson"


def parse_usgs_geojson(payload: dict[str, Any]) -> list[Event]:
    """Normalize a USGS GeoJSON FeatureCollection into Event objects."""
    events: list[Event] = []
    for feat in payload.get("features") or []:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        lon = float(coords[0]) if len(coords) >= 1 and coords[0] is not None else None
        lat = float(coords[1]) if len(coords) >= 2 and coords[1] is not None else None
        depth = float(coords[2]) if len(coords) >= 3 and coords[2] is not None else None

        mag_raw = props.get("mag")
        mag = float(mag_raw) if mag_raw is not None else 0.0
        place = str(props.get("place") or "Unknown location").strip()
        title = str(props.get("title") or f"M {mag:.1f} - {place}").strip()
        tsunami = bool(props.get("tsunami"))

        sev_norm = max(0.0, min(1.0, (mag - 2.0) / 6.0))
        sev_text = f"M{mag:.1f}" + (" · Tsunami" if tsunami else "")
        depth_str = f"Profundidad: {depth:.1f} km." if depth is not None else ""
        alert_str = f" Alerta PAGER: {props['alert']}." if props.get("alert") else ""
        summary = f"Sismo {sev_text} en {place}. {depth_str}{alert_str}".strip()

        ev_id = str(feat.get("id") or props.get("code") or f"usgs_{props.get('time', '')}")
        events.append(
            Event(
                id=f"usgs:{ev_id}",
                source="usgs",
                kind="quake",
                title=title,
                summary=summary,
                lat=lat,
                lon=lon,
                country_iso2=name_to_iso2(place),
                time=to_utc_iso(props.get("time")),
                severity=sev_norm,
                severity_text=sev_text,
                url=str(props.get("url") or ""),
                place=place,
            )
        )
    return events


class USGSSource(Source):
    """Primary earthquake feed combining USGS 2.5_day and 4.5_week GeoJSON."""

    name = "usgs"
    ttl_seconds = 60

    def __init__(
        self,
        feeds: tuple[str, ...] = (USGS_FEED_25_DAY, USGS_FEED_45_WEEK),
    ) -> None:
        self.feeds = feeds

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        request_fn: RequestFn | None = None,
        **kwargs: Any,
    ) -> list[Event]:
        by_id: dict[str, Event] = {}
        errors: list[Exception] = []
        for url in self.feeds:
            try:
                resp = await self._get(client, url, request_fn=request_fn)
                for ev in parse_usgs_geojson(resp.json()):
                    by_id[ev.id] = ev
            except Exception as exc:
                errors.append(exc)

        if not by_id and errors:
            raise errors[0]

        merged = sorted(by_id.values(), key=lambda e: e.time, reverse=True)
        return merged
