"""core/world_intel/service.py — Unified async World Intelligence service.

Feeds both the local dashboard (/api/world/*) and JARVIS voice tools.
Features:
- Lazy execution (no network calls until requested).
- Shared httpx.AsyncClient (8 s timeout), global Semaphore(4), per-source Semaphore(1).
- Exponential backoff on HTTP 429 / 5xx.
- In-memory TTL cache + disk snapshots (memory/world_cache/) with stale-on-error fallback.
- Automatic USGS -> EMSC failover after 2 consecutive USGS failures.
- Optional background M4.5+ quake polling every 5 min ONLY when world_quake_alerts=True.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar

T = TypeVar("T")

import httpx

from core.world_intel.cache import WorldCache
from core.world_intel.countries import get_country, get_local_time, haversine_km
from core.world_intel.geo import (
    NEARBY_BORDER_KM,
    enrich_event_country,
    get_country_meta,
    is_near_country,
)
from core.world_intel.models import CountryBrief, Event, normalize_iso2
from core.world_intel.sources import (
    EMSCSource,
    FXSource,
    GDACSSource,
    GoogleNewsSource,
    Source,
    USGSSource,
    WorldBankSource,
)
from core.world_intel.sources.base import DEFAULT_HEADERS
from memory import config_manager

VALID_LAYER_KINDS = frozenset({"quake", "disaster", "conflict"})
QUAKE_ALERT_INTERVAL_SECS = 300.0
QUAKE_ALERT_MIN_MAG = 4.5
DEDUP_MAX_DIST_KM = 50.0
DEDUP_MAX_TIME_DIFF_SECS = 600.0
DEDUP_MAX_MAG_DIFF = 0.3

_MAG_RE = re.compile(
    r"(?:magnitude\s*|(?<![a-zA-Z])m\s*)(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*m(?![a-zA-Z])",
    re.IGNORECASE,
)


def extract_event_magnitude(ev: dict[str, Any]) -> float | None:
    """Extract earthquake magnitude from severity_text, title, or summary."""
    for field in ("severity_text", "title", "summary"):
        text = str(ev.get(field) or "")
        if not text:
            continue
        m = _MAG_RE.search(text)
        if m:
            raw = m.group(1) or m.group(2)
            try:
                val = float(raw)
                if 0.0 < val <= 10.5:
                    return val
            except ValueError:
                pass
    return None


def _parse_iso_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _is_gdacs_eq(ev: dict[str, Any]) -> bool:
    if ev.get("kind") != "disaster":
        return False
    ev_id = str(ev.get("id") or "")
    return ev_id.startswith("gdacs:EQ_")


def _event_sources(ev: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for s in ev.get("sources") or []:
        sv = str(s or "").strip().lower()
        if sv and sv not in out:
            out.append(sv)
    main = str(ev.get("source") or "").strip().lower()
    if main and main not in out:
        out.insert(0, main)
    return out


def deduplicate_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge GDACS EQ events with matching USGS/EMSC quakes (<=50km, <=10min, |dMag|<=0.3).

    Keeps the GDACS disaster event (preserving GDACS alert level and disaster kind/marker)
    and aggregates all matched sources into event['sources'].
    """
    gdacs_eq_indices: list[int] = []
    quake_indices: list[int] = []
    for i, ev in enumerate(events):
        if _is_gdacs_eq(ev):
            gdacs_eq_indices.append(i)
        elif ev.get("kind") == "quake":
            quake_indices.append(i)

    if not gdacs_eq_indices or not quake_indices:
        return [dict(ev, sources=_event_sources(ev)) for ev in events]

    # Precompute coords/time/mag for quakes
    quake_meta: dict[int, tuple[float, float, float, float]] = {}
    for qi in quake_indices:
        q = events[qi]
        lat, lon = q.get("lat"), q.get("lon")
        ts = _parse_iso_ts(q.get("time"))
        mag = extract_event_magnitude(q)
        if (
            isinstance(lat, (int, float))
            and isinstance(lon, (int, float))
            and ts is not None
            and mag is not None
        ):
            quake_meta[qi] = (float(lat), float(lon), ts, mag)

    absorbed_quakes: set[int] = set()
    merged_disasters: dict[int, dict[str, Any]] = {}

    for di in gdacs_eq_indices:
        d = events[di]
        d_lat, d_lon = d.get("lat"), d.get("lon")
        d_ts = _parse_iso_ts(d.get("time"))
        d_mag = extract_event_magnitude(d)
        if (
            not isinstance(d_lat, (int, float))
            or not isinstance(d_lon, (int, float))
            or d_ts is None
            or d_mag is None
        ):
            continue

        combined_sources = _event_sources(d)
        country_iso2 = d.get("country_iso2")
        matched_any = False

        for qi, (q_lat, q_lon, q_ts, q_mag) in quake_meta.items():
            if qi in absorbed_quakes:
                continue
            if abs(d_ts - q_ts) > DEDUP_MAX_TIME_DIFF_SECS:
                continue
            if abs(d_mag - q_mag) > DEDUP_MAX_MAG_DIFF:
                continue
            if haversine_km(float(d_lat), float(d_lon), q_lat, q_lon) > DEDUP_MAX_DIST_KM:
                continue
            absorbed_quakes.add(qi)
            matched_any = True
            for s in _event_sources(events[qi]):
                if s not in combined_sources:
                    combined_sources.append(s)
            if not country_iso2 and events[qi].get("country_iso2"):
                country_iso2 = events[qi].get("country_iso2")

        if matched_any:
            merged = dict(d)
            merged["sources"] = combined_sources
            if country_iso2:
                merged["country_iso2"] = country_iso2
            merged_disasters[di] = merged

    result: list[dict[str, Any]] = []
    for i, ev in enumerate(events):
        if i in absorbed_quakes:
            continue
        if i in merged_disasters:
            result.append(merged_disasters[i])
        else:
            item = dict(ev)
            item["sources"] = _event_sources(item)
            result.append(item)
    return result


def _enrich_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for ev in events:
        enrich_event_country(ev)
    return events


class WorldIntelService:
    """Async orchestrator for all World Intelligence sources."""

    def __init__(
        self,
        *,
        cache_dir: Path | str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 8.0,
        max_concurrent_total: int = 4,
        max_concurrent_per_source: int = 1,
        max_retries: int = 2,
        backoff_base: float = 0.5,
        extra_sources: dict[str, Source] | None = None,
    ) -> None:
        self.cache = WorldCache(cache_dir=cache_dir)
        self._external_client = client
        self._client: httpx.AsyncClient | None = client
        self._timeout = float(timeout_seconds)
        self._max_retries = int(max_retries)
        self._backoff_base = float(backoff_base)

        self._max_concurrent_total = max(1, int(max_concurrent_total))
        self._global_sem: asyncio.Semaphore | None = None
        self._per_source_limit = max(1, int(max_concurrent_per_source))
        self._source_sems: dict[str, asyncio.Semaphore] = {}

        # Dedicated single-owner event loop ("world-intel" thread), started lazily
        self._owner_lock = threading.Lock()
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._owner_thread: threading.Thread | None = None

        # Registered sources
        self.usgs = USGSSource()
        self.emsc = EMSCSource()
        self.gdacs = GDACSSource()
        self.gnews = GoogleNewsSource()
        self.worldbank = WorldBankSource()
        self.fx = FXSource()
        self.extra_sources: dict[str, Source] = dict(extra_sources or {})

        self._usgs_consecutive_failures: int = 0
        self._alert_task: asyncio.Task[None] | None = None
        self._seen_alert_ids: set[str] = set()

    @property
    def is_owner_running(self) -> bool:
        t = self._owner_thread
        lp = self._owner_loop
        return t is not None and t.is_alive() and lp is not None and lp.is_running()

    def _ensure_owner_loop(self) -> asyncio.AbstractEventLoop:
        """Lazily start the dedicated 'world-intel' thread and persistent event loop."""
        with self._owner_lock:
            if (
                self._owner_loop is not None
                and self._owner_loop.is_running()
                and self._owner_thread is not None
                and self._owner_thread.is_alive()
            ):
                return self._owner_loop

            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def _runner() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    try:
                        loop.close()
                    except Exception:
                        pass

            thread = threading.Thread(target=_runner, name="world-intel", daemon=True)
            thread.start()
            ready.wait(timeout=3.0)
            self._owner_loop = loop
            self._owner_thread = thread
            return loop

    def call(
        self,
        coro_factory: Callable[[], Awaitable[T]],
        timeout: float | None = 30.0,
    ) -> T:
        """Synchronously execute an async factory on the dedicated 'world-intel' loop."""
        loop = self._ensure_owner_loop()

        async def _run() -> T:
            return await coro_factory()

        cfut = asyncio.run_coroutine_threadsafe(_run(), loop)
        return cfut.result(timeout=timeout)

    async def acall(
        self,
        coro_factory: Callable[[], Awaitable[T]],
        timeout: float | None = 30.0,
    ) -> T:
        """Asynchronously execute an async factory on the dedicated 'world-intel' loop."""
        loop = self._ensure_owner_loop()

        async def _run() -> T:
            return await coro_factory()

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        if running is loop:
            if timeout is not None:
                return await asyncio.wait_for(_run(), timeout=timeout)
            return await _run()

        cfut = asyncio.run_coroutine_threadsafe(_run(), loop)
        afut = asyncio.wrap_future(cfut)
        if timeout is not None:
            return await asyncio.wait_for(afut, timeout=timeout)
        return await afut

    def _get_global_sem(self) -> asyncio.Semaphore:
        if self._global_sem is None:
            self._global_sem = asyncio.Semaphore(self._max_concurrent_total)
        return self._global_sem

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                follow_redirects=True,
                headers=DEFAULT_HEADERS,
            )
        return self._client

    def _source_sem(self, source_name: str) -> asyncio.Semaphore:
        sem = self._source_sems.get(source_name)
        if sem is None:
            sem = asyncio.Semaphore(self._per_source_limit)
            self._source_sems[source_name] = sem
        return sem

    async def _http_get(self, source_name: str, url: str) -> httpx.Response:
        """Execute a throttled HTTP GET with exponential backoff on 429 / 5xx."""
        client = self._get_client()
        s_sem = self._source_sem(source_name)
        g_sem = self._get_global_sem()
        last_exc: Exception | None = None

        for attempt in range(self._max_retries + 1):
            try:
                async with s_sem:
                    async with g_sem:
                        resp = await client.get(url, headers=DEFAULT_HEADERS)
                if resp.status_code == 429 or 500 <= resp.status_code < 600:
                    last_exc = httpx.HTTPStatusError(
                        f"HTTP {resp.status_code} for {url}",
                        request=resp.request,
                        response=resp,
                    )
                    if attempt < self._max_retries:
                        await asyncio.sleep(self._backoff_base * (2**attempt))
                        continue
                    raise last_exc
                resp.raise_for_status()
                return resp
            except httpx.HTTPStatusError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(self._backoff_base * (2**attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _make_request_fn(self, source_name: str):
        async def _req(url: str) -> httpx.Response:
            return await self._http_get(source_name, url)

        return _req

    async def _fetch_cached(
        self,
        *,
        cache_key: str,
        ttl_seconds: float,
        source_name: str,
        fetcher: Callable[[], Awaitable[tuple[Any, str]]],
        default_value: Any,
    ) -> tuple[Any, dict[str, Any]]:
        """Return (data, status_meta) using RAM/disk TTL cache and stale fallback."""
        fresh = self.cache.get(cache_key, ttl_seconds, allow_stale=False)
        if fresh is not None:
            return fresh.data, {
                "source": fresh.source or source_name,
                "stale": False,
                "age_seconds": fresh.age_seconds,
                "ok": True,
            }

        try:
            data, actual_source = await fetcher()
            self.cache.set(cache_key, data, source=actual_source)
            return data, {
                "source": actual_source,
                "stale": False,
                "age_seconds": 0.0,
                "ok": True,
            }
        except Exception as exc:
            stale_entry = self.cache.get(cache_key, ttl_seconds, allow_stale=True)
            if stale_entry is not None:
                return stale_entry.data, {
                    "source": stale_entry.source or source_name,
                    "stale": True,
                    "age_seconds": stale_entry.age_seconds,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            return default_value, {
                "source": source_name,
                "stale": True,
                "age_seconds": None,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }

    # ── Individual domain fetchers ────────────────────────────────────────

    async def get_quakes(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Fetch earthquakes via USGS, auto-failing over to EMSC after 2 consecutive USGS failures."""

        async def _do_fetch() -> tuple[list[dict[str, Any]], str]:
            client = self._get_client()
            try:
                events = await self.usgs.fetch(client, request_fn=self._make_request_fn("usgs"))
                self._usgs_consecutive_failures = 0
                return _enrich_events([ev.to_dict() for ev in events]), "usgs"
            except Exception:
                self._usgs_consecutive_failures += 1
                if self._usgs_consecutive_failures >= 2:
                    events = await self.emsc.fetch(client, request_fn=self._make_request_fn("emsc"))
                    return _enrich_events([ev.to_dict() for ev in events]), "emsc"
                raise

        return await self._fetch_cached(
            cache_key="layer_quakes",
            ttl_seconds=self.usgs.ttl_seconds,
            source_name="usgs",
            fetcher=_do_fetch,
            default_value=[],
        )

    async def get_disasters(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Fetch global disasters via GDACS (GeoJSON primary, RSS fallback)."""

        async def _do_fetch() -> tuple[list[dict[str, Any]], str]:
            events = await self.gdacs.fetch(
                self._get_client(), request_fn=self._make_request_fn("gdacs")
            )
            return _enrich_events([ev.to_dict() for ev in events]), "gdacs"

        return await self._fetch_cached(
            cache_key="layer_disasters",
            ttl_seconds=self.gdacs.ttl_seconds,
            source_name="gdacs",
            fetcher=_do_fetch,
            default_value=[],
        )

    async def get_conflicts(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Fetch conflicts if an optional conflict source (e.g. ACLED) is registered."""
        src = self.extra_sources.get("conflict")
        if src is None:
            return [], {"source": "none", "stale": False, "age_seconds": 0.0, "ok": True}

        async def _do_fetch() -> tuple[list[dict[str, Any]], str]:
            events = await src.fetch(self._get_client(), request_fn=self._make_request_fn(src.name))
            return _enrich_events([ev.to_dict() if isinstance(ev, Event) else ev for ev in events]), src.name

        return await self._fetch_cached(
            cache_key="layer_conflicts",
            ttl_seconds=src.ttl_seconds,
            source_name=src.name,
            fetcher=_do_fetch,
            default_value=[],
        )

    async def get_economy(self, iso2: str) -> tuple[dict[str, Any], dict[str, Any]]:
        code = normalize_iso2(iso2) or iso2.strip().upper()

        async def _do_fetch() -> tuple[dict[str, Any], str]:
            data = await self.worldbank.fetch(
                self._get_client(),
                request_fn=self._make_request_fn("worldbank"),
                country_iso2=code,
            )
            return data, "worldbank"

        return await self._fetch_cached(
            cache_key=f"worldbank_{code}",
            ttl_seconds=self.worldbank.ttl_seconds,
            source_name="worldbank",
            fetcher=_do_fetch,
            default_value={"gdp": None, "inflation": None, "year": None},
        )

    async def get_fx_table(self) -> tuple[dict[str, Any], dict[str, Any]]:
        async def _do_fetch() -> tuple[dict[str, Any], str]:
            data = await self.fx.fetch(self._get_client(), request_fn=self._make_request_fn("fx"))
            return data, str(data.get("source") or "fx")

        return await self._fetch_cached(
            cache_key="fx_usd",
            ttl_seconds=self.fx.ttl_seconds,
            source_name="fx",
            fetcher=_do_fetch,
            default_value={"base": "USD", "rates": {}, "updated": None, "source": None, "attribution": None},
        )

    async def get_country_news(
        self, iso2: str, *, lang: str | None = None, native: bool = False
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        code = normalize_iso2(iso2) or iso2.strip().upper()
        use_lang = (lang or config_manager.get_world_news_lang() or "es-419").strip()
        suffix = "native" if native else use_lang

        async def _do_fetch() -> tuple[list[dict[str, Any]], str]:
            events = await self.gnews.fetch(
                self._get_client(),
                request_fn=self._make_request_fn("gnews"),
                country_iso2=code,
                lang=use_lang,
                native=native,
            )
            return [ev.to_dict() for ev in events[:8]], "gnews"

        return await self._fetch_cached(
            cache_key=f"gnews_country_{code}_{suffix}",
            ttl_seconds=self.gnews.ttl_seconds,
            source_name="gnews",
            fetcher=_do_fetch,
            default_value=[],
        )

    # ── Public high-level API ─────────────────────────────────────────────

    async def get_layers(self, kinds: tuple[str, ...] | list[str] = ("quake", "disaster")) -> dict[str, Any]:
        """Return normalized layer events (quakes/disasters/conflicts — never news)."""
        req_kinds = [k.strip().lower() for k in kinds if k.strip().lower() in VALID_LAYER_KINDS]
        if not req_kinds:
            req_kinds = ["quake", "disaster"]

        tasks: list[tuple[str, Awaitable[tuple[list[dict[str, Any]], dict[str, Any]]]]] = []
        if "quake" in req_kinds:
            tasks.append(("quake", self.get_quakes()))
        if "disaster" in req_kinds:
            tasks.append(("disaster", self.get_disasters()))
        if "conflict" in req_kinds:
            tasks.append(("conflict", self.get_conflicts()))

        results = await asyncio.gather(*(coro for _, coro in tasks))
        all_events: list[dict[str, Any]] = []
        sources_meta: dict[str, dict[str, Any]] = {}
        any_stale = False

        for (kind_name, _), (evs, meta) in zip(tasks, results):
            all_events.extend(evs)
            sources_meta[kind_name] = meta
            if meta.get("stale"):
                any_stale = True

        all_events = deduplicate_events(all_events)
        all_events.sort(key=lambda e: e.get("time", ""), reverse=True)
        return {
            "events": all_events,
            "count": len(all_events),
            "kinds": req_kinds,
            "stale": any_stale,
            "sources": sources_meta,
        }

    async def get_country_brief(
        self, iso2: str, *, lang: str | None = None, native: bool = False
    ) -> CountryBrief:
        """Assemble CountryBrief in parallel (news, economy, fx).

        Does NOT wait for get_layers() over the network: uses only already-cached
        quake/disaster layers so cold latency stays < 1.5 s. Sets
        `events_pending=True` when either layer is not yet cached.
        """
        code = normalize_iso2(iso2)
        if not code:
            raise ValueError(f"Invalid ISO2 country code: {iso2!r}")

        meta = get_country(code) or {}
        geo_meta = get_country_meta(code) or {}
        name_es = str(meta.get("name_es") or geo_meta.get("name_es") or code)
        currency = meta.get("currency")
        tz_override = meta.get("tz") or geo_meta.get("tz") or None

        raw_results = await asyncio.gather(
            self.get_country_news(code, lang=lang, native=native),
            self.get_economy(code),
            self.get_fx_table(),
            return_exceptions=True,
        )

        def _unpack(idx: int, default_val: Any, src_name: str) -> tuple[Any, dict[str, Any]]:
            res = raw_results[idx]
            if isinstance(res, BaseException):
                return default_val, {
                    "source": src_name,
                    "stale": True,
                    "age_seconds": None,
                    "ok": False,
                    "error": f"{type(res).__name__}: {res}",
                }
            return res

        news_list, news_meta = _unpack(0, [], "gnews")
        econ_data, econ_meta = _unpack(1, {"gdp": None, "inflation": None, "year": None}, "worldbank")
        fx_table, fx_meta = _unpack(
            2,
            {"base": "USD", "rates": {}, "updated": None, "source": None, "attribution": None},
            "fx",
        )

        # Read ONLY already-cached layers (never block on USGS/GDACS network calls)
        cached_quakes = self.cache.get("layer_quakes", self.usgs.ttl_seconds, allow_stale=True)
        cached_disasters = self.cache.get("layer_disasters", self.gdacs.ttl_seconds, allow_stale=True)
        events_pending = cached_quakes is None or cached_disasters is None

        layer_events: list[dict[str, Any]] = []
        if cached_quakes is not None:
            layer_events.extend(cached_quakes.data or [])
        if cached_disasters is not None:
            layer_events.extend(cached_disasters.data or [])
        layer_events = deduplicate_events(layer_events)

        rates = fx_table.get("rates") or {}
        fx_info = {
            "currency": currency,
            "rate_vs_usd": rates.get(currency) if currency else None,
            "updated": fx_table.get("updated"),
            "source": fx_table.get("source"),
            "attribution": fx_table.get("attribution"),
        }

        nearby: list[dict[str, Any]] = []
        for ev in layer_events:
            if ev.get("country_iso2") == code:
                nearby.append(ev)
                continue
            ev_lat, ev_lon = ev.get("lat"), ev.get("lon")
            if (
                isinstance(ev_lat, (int, float))
                and isinstance(ev_lon, (int, float))
                and is_near_country(code, float(ev_lat), float(ev_lon), NEARBY_BORDER_KM)
            ):
                nearby.append(ev)
        nearby.sort(key=lambda e: e.get("time", ""), reverse=True)

        sources_status = {
            "news": news_meta,
            "economy": econ_meta,
            "fx": fx_meta,
        }
        any_stale = any(bool(m.get("stale")) for m in sources_status.values())

        return CountryBrief(
            iso2=code,
            name_es=name_es,
            local_time=get_local_time(code, tz_override=tz_override),
            news=news_list[:8],
            economy=econ_data,
            fx=fx_info,
            events=nearby[:12],
            events_pending=events_pending,
            stale=any_stale,
            sources=sources_status,
        )

    async def get_topic_news(self, query: str, *, lang: str | None = None) -> dict[str, Any]:
        """Fetch up to 8 news items for a free-text topic (TTL 15 min)."""
        q = str(query or "").strip()
        if not q:
            raise ValueError("Topic query cannot be empty")
        use_lang = (lang or config_manager.get_world_news_lang() or "es-419").strip()
        q_hash = hashlib.sha1(f"{q.lower()}|{use_lang}".encode("utf-8")).hexdigest()[:16]

        async def _do_fetch() -> tuple[list[dict[str, Any]], str]:
            events = await self.gnews.fetch(
                self._get_client(),
                request_fn=self._make_request_fn("gnews"),
                topic=q,
                lang=use_lang,
            )
            return [ev.to_dict() for ev in events[:8]], "gnews"

        articles, meta = await self._fetch_cached(
            cache_key=f"gnews_topic_{q_hash}",
            ttl_seconds=self.gnews.ttl_seconds,
            source_name="gnews",
            fetcher=_do_fetch,
            default_value=[],
        )
        return {
            "query": q,
            "lang": use_lang,
            "articles": articles[:8],
            "count": len(articles[:8]),
            "stale": bool(meta.get("stale")),
            "age_seconds": meta.get("age_seconds"),
            "source": meta.get("source", "gnews"),
        }

    # ── Optional background M4.5+ quake alert loop ────────────────────────

    def start_background_alerts(
        self,
        on_alert: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
        *,
        interval_seconds: float = QUAKE_ALERT_INTERVAL_SECS,
    ) -> bool:
        """Start 5-min M4.5+ quake polling ONLY if world_quake_alerts is enabled."""
        if not config_manager.get_world_quake_alerts():
            return False
        if self._alert_task is not None and not self._alert_task.done():
            return True

        async def _loop() -> None:
            while config_manager.get_world_quake_alerts():
                try:
                    quakes, _ = await self.get_quakes()
                    for ev in quakes:
                        sev_text = str(ev.get("severity_text") or "")
                        mag_ok = False
                        if sev_text.startswith("M"):
                            try:
                                mag_ok = float(sev_text.split()[0][1:]) >= QUAKE_ALERT_MIN_MAG
                            except ValueError:
                                mag_ok = False
                        if mag_ok and ev["id"] not in self._seen_alert_ids:
                            self._seen_alert_ids.add(ev["id"])
                            if on_alert is not None:
                                res = on_alert(ev)
                                if asyncio.iscoroutine(res):
                                    await res
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                await asyncio.sleep(interval_seconds)

        self._alert_task = asyncio.create_task(_loop())
        return True

    async def stop_background_alerts(self) -> None:
        if self._alert_task is not None:
            self._alert_task.cancel()
            try:
                await self._alert_task
            except asyncio.CancelledError:
                pass
            self._alert_task = None

    async def _shutdown_resources(self) -> None:
        await self.stop_background_alerts()
        if self._client is not None and self._client is not self._external_client:
            try:
                await self._client.aclose()
            except RuntimeError:
                pass
            self._client = None
        self.cache.flush()
        self._global_sem = None
        self._source_sems.clear()

    def close(self, timeout: float = 3.0) -> None:
        """Synchronously shut down the dedicated 'world-intel' loop and resources."""
        with self._owner_lock:
            loop = self._owner_loop
            thread = self._owner_thread
            self._owner_loop = None
            self._owner_thread = None

        if loop is not None and loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._shutdown_resources(), loop)
                fut.result(timeout=timeout)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass

        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    async def aclose(self) -> None:
        """Cleanly shut down httpx, flush snapshots, and stop the dedicated 'world-intel' loop."""
        with self._owner_lock:
            loop = self._owner_loop
            thread = self._owner_thread
            self._owner_loop = None
            self._owner_thread = None

        if loop is None:
            await self._shutdown_resources()
            return

        if loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                await self._shutdown_resources()
                loop.call_soon(loop.stop)
            else:
                try:
                    cfut = asyncio.run_coroutine_threadsafe(self._shutdown_resources(), loop)
                    await asyncio.wait_for(asyncio.wrap_future(cfut), timeout=3.0)
                except Exception:
                    pass
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except Exception:
                    pass

        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            await asyncio.to_thread(thread.join, 3.0)


_DEFAULT_SERVICE: WorldIntelService | None = None


def get_world_intel_service() -> WorldIntelService:
    """Return the process-wide lazy WorldIntelService singleton."""
    global _DEFAULT_SERVICE
    if _DEFAULT_SERVICE is None:
        _DEFAULT_SERVICE = WorldIntelService()
    return _DEFAULT_SERVICE
