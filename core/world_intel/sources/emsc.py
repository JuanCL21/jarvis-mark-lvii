"""core/world_intel/sources/emsc.py — EMSC SeismicPortal FDSNWS JSON fallback."""
from __future__ import annotations

from typing import Any

import httpx

from core.world_intel.countries import name_to_iso2
from core.world_intel.models import Event, to_utc_iso
from core.world_intel.sources.base import RequestFn, Source

EMSC_FDSN_URL = (
    "https://www.seismicportal.eu/fdsnws/event/1/query"
    "?format=json&limit=50&minmag=2.5&orderby=time"
)


def parse_emsc_geojson(payload: dict[str, Any]) -> list[Event]:
    """Normalize EMSC SeismicPortal FDSNWS JSON response into Event objects."""
    events: list[Event] = []
    for feat in payload.get("features") or []:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []

        lat = props.get("lat")
        lon = props.get("lon")
        if lat is None and len(coords) >= 2:
            lat = coords[1]
        if lon is None and len(coords) >= 1:
            lon = coords[0]
        lat_f = float(lat) if lat is not None else None
        lon_f = float(lon) if lon is not None else None

        mag = float(props.get("mag") or 0.0)
        depth = props.get("depth")
        region = str(props.get("flynn_region") or "Unknown region").strip()
        sev_norm = max(0.0, min(1.0, (mag - 2.0) / 6.0))
        sev_text = f"M{mag:.1f}"
        depth_str = f"Profundidad: {float(depth):.1f} km." if depth is not None else ""
        summary = f"Sismo {sev_text} en {region}. {depth_str}".strip()

        unid = str(feat.get("id") or props.get("unid") or props.get("source_id") or "")
        url = f"https://www.emsc-csem.org/Earthquake_information/earthquake.php?id={unid}" if unid else ""
        events.append(
            Event(
                id=f"emsc:{unid}",
                source="emsc",
                kind="quake",
                title=f"M {mag:.1f} - {region}",
                summary=summary,
                lat=lat_f,
                lon=lon_f,
                country_iso2=name_to_iso2(region),
                time=to_utc_iso(props.get("time")),
                severity=sev_norm,
                severity_text=sev_text,
                url=url,
            )
        )
    events.sort(key=lambda e: e.time, reverse=True)
    return events


class EMSCSource(Source):
    """Backup earthquake source via EMSC FDSNWS JSON API."""

    name = "emsc"
    ttl_seconds = 60

    def __init__(self, url: str = EMSC_FDSN_URL) -> None:
        self.url = url

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        request_fn: RequestFn | None = None,
        **kwargs: Any,
    ) -> list[Event]:
        resp = await self._get(client, self.url, request_fn=request_fn)
        return parse_emsc_geojson(resp.json())
