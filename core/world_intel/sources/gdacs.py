"""core/world_intel/sources/gdacs.py — GDACS global disasters (GeoJSON primary, RSS fallback)."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

import httpx

from core.world_intel.countries import iso3_to_iso2, name_to_iso2
from core.world_intel.models import Event, to_utc_iso
from core.world_intel.sources.base import RequestFn, Source

GDACS_GEOJSON_URL = (
    "https://www.gdacs.org/gdacsapi/api/events/geteventlist/SEARCH"
    "?eventlist=EQ;TC;FL;VO;DR;WF&alertlevel=Red;Orange;Green"
)
GDACS_RSS_URL = "https://www.gdacs.org/xml/rss.xml"

_ALERT_SEVERITY = {
    "red": 1.0,
    "orange": 0.65,
    "green": 0.3,
}


def _alert_to_severity(level: str | None) -> float:
    return _ALERT_SEVERITY.get(str(level or "").strip().lower(), 0.2)


def parse_gdacs_geojson(payload: dict[str, Any]) -> list[Event]:
    """Normalize GDACS GeoJSON FeatureCollection into Event objects."""
    events: list[Event] = []
    for feat in payload.get("features") or []:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        lon = float(coords[0]) if len(coords) >= 1 and isinstance(coords[0], (int, float)) else None
        lat = float(coords[1]) if len(coords) >= 2 and isinstance(coords[1], (int, float)) else None

        ev_type = str(props.get("eventtype") or "").upper()
        ev_id = str(props.get("eventid") or "")
        alert = str(props.get("alertlevel") or "Green").strip()
        sev_data = props.get("severitydata") or {}
        sev_detail = str(sev_data.get("severitytext") or "").strip()
        sev_text = f"{alert} ({sev_detail})" if sev_detail else alert

        iso2 = iso3_to_iso2(props.get("iso3")) or name_to_iso2(props.get("country"))
        if not iso2:
            for ac in props.get("affectedcountries") or []:
                iso2 = iso3_to_iso2(ac.get("iso3")) or name_to_iso2(ac.get("countryname"))
                if iso2:
                    break

        url_obj = props.get("url")
        url = ""
        if isinstance(url_obj, dict):
            url = str(url_obj.get("report") or url_obj.get("details") or "")
        elif isinstance(url_obj, str):
            url = url_obj

        title = str(props.get("name") or props.get("eventname") or f"GDACS {ev_type} {ev_id}").strip()
        summary = str(props.get("description") or title).strip()
        if ev_type == "EQ":
            when = props.get("fromdate") or props.get("datemodified") or props.get("todate")
        else:
            when = props.get("datemodified") or props.get("fromdate") or props.get("todate")

        events.append(
            Event(
                id=f"gdacs:{ev_type}_{ev_id}",
                source="gdacs",
                kind="disaster",
                title=title,
                summary=summary,
                lat=lat,
                lon=lon,
                country_iso2=iso2,
                time=to_utc_iso(when),
                severity=_alert_to_severity(alert),
                severity_text=sev_text,
                url=url,
            )
        )
    events.sort(key=lambda e: e.time, reverse=True)
    return events


def parse_gdacs_rss(xml_bytes: bytes | str) -> list[Event]:
    """Normalize GDACS GeoRSS XML fallback feed into Event objects."""
    raw = xml_bytes.encode("utf-8") if isinstance(xml_bytes, str) else xml_bytes
    root = ET.fromstring(raw)
    ns = {
        "geo": "http://www.w3.org/2003/01/geo/wgs84_pos#",
        "gdacs": "http://www.gdacs.org",
    }
    events: list[Event] = []
    for idx, item in enumerate(root.findall(".//item")):
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or title).strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()

        lat_s = item.findtext("geo:lat", default="", namespaces=ns)
        lon_s = item.findtext("geo:long", default="", namespaces=ns)
        lat = float(lat_s) if lat_s else None
        lon = float(lon_s) if lon_s else None

        alert = (item.findtext("gdacs:alertlevel", default="Green", namespaces=ns) or "Green").strip()
        ev_type = (item.findtext("gdacs:eventtype", default="EV", namespaces=ns) or "EV").strip()
        ev_id = (item.findtext("gdacs:eventid", default=str(idx), namespaces=ns) or str(idx)).strip()
        country = (item.findtext("gdacs:country", default="", namespaces=ns) or "").strip()
        iso3 = (item.findtext("gdacs:iso3", default="", namespaces=ns) or "").strip()
        sev_el = item.find("gdacs:severity", namespaces=ns)
        sev_detail = (sev_el.text or "").strip() if sev_el is not None else ""
        sev_text = f"{alert} ({sev_detail})" if sev_detail else alert

        iso2 = iso3_to_iso2(iso3) or name_to_iso2(country)
        events.append(
            Event(
                id=f"gdacs:{ev_type}_{ev_id}",
                source="gdacs",
                kind="disaster",
                title=title or f"GDACS {ev_type} {ev_id}",
                summary=desc,
                lat=lat,
                lon=lon,
                country_iso2=iso2,
                time=to_utc_iso(pub),
                severity=_alert_to_severity(alert),
                severity_text=sev_text,
                url=link,
            )
        )
    events.sort(key=lambda e: e.time, reverse=True)
    return events


class GDACSSource(Source):
    """GDACS disaster alerts using GeoJSON API with automatic RSS fallback."""

    name = "gdacs"
    ttl_seconds = 600

    def __init__(
        self,
        geojson_url: str = GDACS_GEOJSON_URL,
        rss_url: str = GDACS_RSS_URL,
    ) -> None:
        self.geojson_url = geojson_url
        self.rss_url = rss_url

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        request_fn: RequestFn | None = None,
        **kwargs: Any,
    ) -> list[Event]:
        try:
            resp = await self._get(client, self.geojson_url, request_fn=request_fn)
            return parse_gdacs_geojson(resp.json())
        except Exception:
            resp_rss = await self._get(client, self.rss_url, request_fn=request_fn)
            return parse_gdacs_rss(resp_rss.content)
