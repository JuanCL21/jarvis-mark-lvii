"""core/world_intel/sources/gnews.py — Google News RSS (local edition + when:1d fallback + topic)."""
from __future__ import annotations

import hashlib
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import httpx

from core.world_intel.countries import get_country
from core.world_intel.models import Event, normalize_iso2, to_utc_iso
from core.world_intel.sources.base import RequestFn, Source

GNEWS_BASE = "https://news.google.com/rss"
MAX_ARTICLES = 8


def build_country_news_url(iso2: str, lang: str = "es-419") -> tuple[str, str]:
    """Return (url, mode) for country news: 'edition' if local edition exists else 'search'."""
    code = normalize_iso2(iso2) or iso2.strip().upper()
    meta = get_country(code)
    edition = (meta or {}).get("gnews")
    lang_clean = (lang or "es-419").strip()

    if isinstance(edition, dict) and edition.get("gl"):
        gl = str(edition["gl"]).upper()
        hl = lang_clean
        ceid = f"{gl}:{hl}"
        url = (
            f"{GNEWS_BASE}?hl={urllib.parse.quote(hl)}"
            f"&gl={urllib.parse.quote(gl)}"
            f"&ceid={urllib.parse.quote(ceid)}"
        )
        return url, "edition"

    country_name = (meta or {}).get("name_es") or (meta or {}).get("name_en") or code
    q = f"{country_name} when:1d"
    url = (
        f"{GNEWS_BASE}/search?q={urllib.parse.quote(q)}"
        f"&hl={urllib.parse.quote(lang_clean)}&gl=US&ceid=US:{urllib.parse.quote(lang_clean)}"
    )
    return url, "search"


def build_topic_news_url(topic: str, lang: str = "es-419") -> str:
    """Build Google News RSS topic search URL constrained to the last 24h (when:1d)."""
    lang_clean = (lang or "es-419").strip()
    q = f"{topic.strip()} when:1d"
    return (
        f"{GNEWS_BASE}/search?q={urllib.parse.quote(q)}"
        f"&hl={urllib.parse.quote(lang_clean)}&gl=US&ceid=US:{urllib.parse.quote(lang_clean)}"
    )


def parse_gnews_rss(
    xml_bytes: bytes | str,
    *,
    country_iso2: str | None = None,
    limit: int = MAX_ARTICLES,
) -> list[Event]:
    """Parse Google News RSS XML into normalized Event objects (max `limit`)."""
    raw = xml_bytes.encode("utf-8") if isinstance(xml_bytes, str) else xml_bytes
    root = ET.fromstring(raw)
    events: list[Event] = []

    for item in root.findall(".//item")[:limit]:
        raw_title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        source_el = item.find("source")
        outlet = (source_el.text or "").strip() if source_el is not None else ""

        clean_title = raw_title
        if " - " in raw_title:
            head, tail = raw_title.rsplit(" - ", 1)
            clean_title = head.strip()
            if not outlet:
                outlet = tail.strip()

        desc = (item.findtext("description") or "").strip()
        summary = f"{outlet}: {clean_title}" if outlet else (desc or clean_title)
        digest = hashlib.sha1(f"{clean_title}|{link}".encode("utf-8")).hexdigest()[:12]

        events.append(
            Event(
                id=f"gnews:{digest}",
                source="gnews",
                kind="news",
                title=clean_title or raw_title,
                summary=summary,
                lat=None,
                lon=None,
                country_iso2=country_iso2,
                time=to_utc_iso(pub),
                severity=0.0,
                severity_text=outlet,
                url=link,
            )
        )
    return events


class GoogleNewsSource(Source):
    """Google News RSS source supporting country editions, search fallback, and topics."""

    name = "gnews"
    ttl_seconds = 900  # 15 min

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        request_fn: RequestFn | None = None,
        country_iso2: str | None = None,
        topic: str | None = None,
        lang: str = "es-419",
        limit: int = MAX_ARTICLES,
        **kwargs: Any,
    ) -> list[Event]:
        if topic:
            url = build_topic_news_url(topic, lang=lang)
            iso = None
        elif country_iso2:
            iso = normalize_iso2(country_iso2)
            url, _ = build_country_news_url(country_iso2, lang=lang)
        else:
            raise ValueError("GoogleNewsSource.fetch requires country_iso2 or topic")

        resp = await self._get(client, url, request_fn=request_fn)
        return parse_gnews_rss(resp.content, country_iso2=iso, limit=limit)
