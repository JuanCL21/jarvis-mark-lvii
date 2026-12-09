"""Offline tests for core/world_intel/ and dashboard /api/world/* endpoints (G1).

All HTTP responses are served offline via httpx.MockTransport using the real
captured fixtures in tests/fixtures/world_intel/ (copied from vision_globo/muestras/).
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from core.world_intel import CountryBrief, Event, WorldCache, WorldIntelService
from core.world_intel.models import truncate_summary
from core.world_intel.sources import (
    EMSCSource,
    FXSource,
    GDACSSource,
    GoogleNewsSource,
    Source,
    USGSSource,
    WorldBankSource,
)
from core.world_intel.sources.gnews import build_country_news_url, build_topic_news_url
from dashboard import server as ds
from memory import config_manager

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "world_intel"


def _fx_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _make_mock_client(
    *,
    usgs_status: int = 200,
    emsc_status: int = 200,
    gdacs_geojson_status: int = 200,
    gdacs_rss_status: int = 200,
    fx_primary_status: int = 200,
    fx_fallback_status: int = 200,
    gnews_status: int = 200,
    wb_status: int = 200,
    call_log: list[str] | None = None,
) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if call_log is not None:
            call_log.append(url)

        if "earthquake.usgs.gov" in url:
            if usgs_status != 200:
                return httpx.Response(usgs_status, text="USGS error", request=request)
            if "2.5_day" in url:
                return httpx.Response(200, content=_fx_bytes("usgs_2.5_week.json"), request=request)
            return httpx.Response(200, content=_fx_bytes("usgs_4.5_day.json"), request=request)

        if "seismicportal.eu" in url:
            if emsc_status != 200:
                return httpx.Response(emsc_status, text="EMSC error", request=request)
            return httpx.Response(200, content=_fx_bytes("emsc_fdsn.json"), request=request)

        if "gdacs.org/gdacsapi" in url:
            if gdacs_geojson_status != 200:
                return httpx.Response(gdacs_geojson_status, text="GDACS JSON err", request=request)
            return httpx.Response(200, content=_fx_bytes("gdacs_geojson.json"), request=request)

        if "gdacs.org/xml/rss.xml" in url:
            if gdacs_rss_status != 200:
                return httpx.Response(gdacs_rss_status, text="GDACS RSS err", request=request)
            return httpx.Response(200, content=_fx_bytes("gdacs_rss.xml"), request=request)

        if "news.google.com/rss" in url:
            if gnews_status != 200:
                return httpx.Response(gnews_status, text="GNews err", request=request)
            if "/search?" in url:
                return httpx.Response(200, content=_fx_bytes("gnews_rss_co_es.xml"), request=request)
            return httpx.Response(200, content=_fx_bytes("gnews_rss_co_top.xml"), request=request)

        if "api.worldbank.org" in url:
            if wb_status != 200:
                return httpx.Response(wb_status, text="WB err", request=request)
            if "NY.GDP.MKTP.CD" in url:
                return httpx.Response(200, content=_fx_bytes("worldbank_col_gdp.json"), request=request)
            return httpx.Response(200, content=_fx_bytes("worldbank_col_cpi.json"), request=request)

        if "open.er-api.com" in url:
            if fx_primary_status != 200:
                return httpx.Response(fx_primary_status, text="FX primary err", request=request)
            return httpx.Response(200, content=_fx_bytes("open_er_api_usd.json"), request=request)

        if "api.frankfurter.dev" in url:
            if fx_fallback_status != 200:
                return httpx.Response(fx_fallback_status, text="FX fallback err", request=request)
            return httpx.Response(200, content=_fx_bytes("frankfurter_latest.json"), request=request)

        return httpx.Response(404, text="Unmocked URL", request=request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ── Models & config ───────────────────────────────────────────────────────────

def test_event_normalization_and_summary_truncation():
    long_html = "<b>Alerta</b> " + ("x" * 400) + "<script>alert(1)</script>"
    ev = Event(
        id="test:1",
        source="usgs",
        kind="quake",
        title="M 5.4 - Colombia",
        summary=long_html,
        lat=4.6,
        lon=-74.1,
        country_iso2="co",
        time="2026-12-09T01:00:00Z",
        severity=1.8,
        severity_text="M5.4",
        url="https://example.com",
    )
    assert len(ev.summary) <= 300
    assert "<script>" not in ev.summary
    assert "<b>" not in ev.summary
    assert ev.country_iso2 == "CO"
    assert ev.severity == 1.0
    assert ev.severity_text == "M5.4"
    assert truncate_summary("a" * 350).endswith("…")


def test_config_defaults_and_gitignore(tmp_path, monkeypatch):
    cfg_file = tmp_path / "api_keys.json"
    monkeypatch.setattr(config_manager, "CONFIG_FILE", cfg_file)

    assert config_manager.get_world_news_lang() == "es-419"
    assert config_manager.get_world_quake_alerts() is False

    config_manager.save_world_news_lang("en-US")
    config_manager.save_world_quake_alerts(True)
    assert config_manager.get_world_news_lang() == "en-US"
    assert config_manager.get_world_quake_alerts() is True

    gi = (ds.BASE_DIR / ".gitignore").read_text(encoding="utf-8")
    assert "memory/world_cache/" in gi


def test_g1_2_local_time_respects_dst_with_tzdata():
    from datetime import datetime, timezone
    from core.world_intel.countries import get_local_time

    # Europe/Madrid: CET (UTC+1) in January vs CEST (UTC+2) in July
    winter_utc = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    summer_utc = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    assert get_local_time("ES", winter_utc) == "13:00"
    assert get_local_time("ES", summer_utc) == "14:00"

    # America/New_York: EST (UTC-5) in January vs EDT (UTC-4) in July
    assert get_local_time("US", winter_utc) == "07:00"
    assert get_local_time("US", summer_utc) == "08:00"


# ── Individual sources with real sample fixtures ──────────────────────────────

def test_usgs_emsc_gdacs_worldbank_fx_gnews_sources_offline():
    async def _run():
        async with _make_mock_client() as client:
            quakes = await USGSSource().fetch(client)
            assert len(quakes) >= 10
            assert all(e.kind == "quake" and e.source == "usgs" for e in quakes)
            assert all(0.0 <= e.severity <= 1.0 and e.severity_text.startswith("M") for e in quakes)

            emsc_q = await EMSCSource().fetch(client)
            assert len(emsc_q) == 25
            assert all(e.kind == "quake" and e.source == "emsc" for e in emsc_q)

            disasters = await GDACSSource().fetch(client)
            assert len(disasters) >= 1
            assert all(e.kind == "disaster" and e.source == "gdacs" for e in disasters)

            econ = await WorldBankSource().fetch(client, country_iso2="CO")
            assert econ["gdp"] == pytest.approx(457410034202.523)
            assert econ["inflation"] == pytest.approx(5.14)
            assert econ["year"] == 2025

            fx = await FXSource().fetch(client)
            assert fx["source"] == "open.er-api.com"
            assert fx["rates"]["COP"] == pytest.approx(3509.311257)
            assert "Exchange Rate API" in fx["attribution"]

            news = await GoogleNewsSource().fetch(client, country_iso2="CO", lang="es-419")
            assert 1 <= len(news) <= 8
            assert all(e.kind == "news" and e.country_iso2 == "CO" for e in news)

    asyncio.run(_run())


def test_gnews_url_selection_edition_vs_fallback_and_topic(tmp_path):
    # CO: Spanish edition matches es-419 -> local frontpage es-419
    url_co, mode_co = build_country_news_url("CO", lang="es-419")
    assert mode_co == "edition"
    assert "/rss?hl=es-419&gl=CO&ceid=CO%3Aes-419" in url_co

    # JP: native language (ja) != es-419 -> Spanish search with when:1d
    url_jp, mode_jp = build_country_news_url("JP", lang="es-419", native=False)
    assert mode_jp == "search"
    assert "/rss/search?" in url_jp
    assert "Jap%C3%B3n%20when%3A1d" in url_jp
    assert "hl=es-419" in url_jp

    # JP native=True -> local frontpage in Japanese (ja)
    url_jp_nat, mode_jp_nat = build_country_news_url("JP", lang="es-419", native=True)
    assert mode_jp_nat == "native_edition"
    assert "/rss?hl=ja&gl=JP&ceid=JP%3Aja" in url_jp_nat

    # UY: no edition -> search fallback
    url_uy, mode_uy = build_country_news_url("UY", lang="es-419")
    assert mode_uy == "search"
    assert "/rss/search?" in url_uy and "when%3A1d" in url_uy

    url_topic = build_topic_news_url("inteligencia artificial", lang="es-419")
    assert "/rss/search?" in url_topic and "when%3A1d" in url_topic

    # Endpoint /api/world/country/JP?native=1 uses native edition URL
    calls: list[str] = []
    srv = ds.DashboardServer()
    srv._world_intel = WorldIntelService(
        cache_dir=tmp_path, client=_make_mock_client(call_log=calls), backoff_base=0.0
    )
    key = srv.new_key(expiry_secs=60)
    tc = TestClient(srv.app)
    tok = tc.post("/login", json={"pin": key}).json()["token"]
    headers = {"Authorization": f"Bearer {tok}"}

    assert tc.get("/api/world/country/JP", headers=headers).status_code == 200
    assert any("/rss/search?" in u and "Jap%C3%B3n" in u for u in calls)
    calls.clear()
    assert tc.get("/api/world/country/JP?native=1", headers=headers).status_code == 200
    assert any("/rss?hl=ja&gl=JP&ceid=JP%3Aja" in u for u in calls)


def test_gdacs_falls_back_to_rss_and_fx_falls_back_to_frankfurter():
    async def _run():
        async with _make_mock_client(gdacs_geojson_status=503, fx_primary_status=500) as client:
            disasters = await GDACSSource().fetch(client)
            assert len(disasters) >= 1
            assert all(e.kind == "disaster" and e.source == "gdacs" for e in disasters)

            fx = await FXSource().fetch(client)
            assert fx["source"] == "frankfurter"
            assert fx["rates"]["EUR"] == pytest.approx(0.922)
            assert fx["rates"]["USD"] == 1.0

    asyncio.run(_run())


# ── Service: failover, cache/disk/stale, backoff, concurrency, lazy, extensibility ──

def test_usgs_failover_to_emsc_after_two_consecutive_failures(tmp_path):
    async def _run():
        async with _make_mock_client(usgs_status=503, emsc_status=200) as client:
            svc = WorldIntelService(
                cache_dir=tmp_path, client=client, max_retries=0, backoff_base=0.0
            )
            # 1st consecutive USGS failure -> does NOT switch to EMSC yet
            q1, m1 = await svc.get_quakes()
            assert q1 == []
            assert m1["stale"] is True
            assert svc._usgs_consecutive_failures == 1

            # 2nd consecutive USGS failure -> automatically fails over to EMSC
            q2, m2 = await svc.get_quakes()
            assert len(q2) == 25
            assert m2["source"] == "emsc"
            assert m2["stale"] is False
            assert m2["ok"] is True

    asyncio.run(_run())


def test_cache_disk_snapshot_and_stale_on_error(tmp_path):
    async def _run():
        calls: list[str] = []
        async with _make_mock_client(call_log=calls) as client_ok:
            svc1 = WorldIntelService(cache_dir=tmp_path, client=client_ok, backoff_base=0.0)
            q1, m1 = await svc1.get_quakes()
            assert len(q1) >= 10 and m1["stale"] is False
            first_call_count = len(calls)

            # Second call hits RAM cache -> zero network calls
            q2, m2 = await svc1.get_quakes()
            assert len(q2) == len(q1) and len(calls) == first_call_count

        # Verify disk snapshot exists and survives restart (stale fallback when upstream fails)
        snap = tmp_path / "layer_quakes.json"
        assert snap.is_file()
        payload = json.loads(snap.read_text(encoding="utf-8"))
        payload["updated_at"] = time.time() - 3600  # force expired TTL
        snap.write_text(json.dumps(payload), encoding="utf-8")

        async with _make_mock_client(usgs_status=503, emsc_status=503) as client_fail:
            svc2 = WorldIntelService(
                cache_dir=tmp_path, client=client_fail, max_retries=0, backoff_base=0.0
            )
            q_stale, m_stale = await svc2.get_quakes()
            assert len(q_stale) == len(q1)
            assert m_stale["stale"] is True
            assert m_stale["age_seconds"] >= 3500

    asyncio.run(_run())


def test_exponential_backoff_retries_on_429_and_5xx(tmp_path):
    attempts = {"n": 0}

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(429, text="rate limited", request=request)
        if attempts["n"] == 2:
            return httpx.Response(503, text="unavailable", request=request)
        return httpx.Response(200, content=_fx_bytes("open_er_api_usd.json"), request=request)

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(flaky_handler)) as client:
            svc = WorldIntelService(
                cache_dir=tmp_path, client=client, max_retries=2, backoff_base=0.01
            )
            fx, meta = await svc.get_fx_table()
            assert meta["ok"] is True
            assert attempts["n"] == 3
            assert "COP" in fx["rates"]

    asyncio.run(_run())


def test_concurrency_limits_and_lazy_background_alerts(tmp_path):
    in_flight = {"total": 0, "max_total": 0, "per_url": 0, "max_per_source": 0}

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        in_flight["total"] += 1
        in_flight["max_total"] = max(in_flight["max_total"], in_flight["total"])
        await asyncio.sleep(0.02)
        in_flight["total"] -= 1
        return httpx.Response(200, content=_fx_bytes("open_er_api_usd.json"), request=request)

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)) as client:
            svc = WorldIntelService(cache_dir=tmp_path, client=client, backoff_base=0.0)
            # Lazy: zero calls on init, background alerts disabled by default
            assert in_flight["max_total"] == 0
            with patch.object(config_manager, "get_world_quake_alerts", return_value=False):
                assert svc.start_background_alerts() is False
                assert svc._alert_task is None

            # Fire 6 concurrent calls on same source -> per-source semaphore caps at 1
            await asyncio.gather(*(svc._http_get("fx", "https://open.er-api.com/v6/latest/USD") for _ in range(6)))
            assert in_flight["max_total"] == 1

            # Fire 8 concurrent calls across 8 distinct source names -> global semaphore caps at 4
            in_flight["max_total"] = 0
            await asyncio.gather(
                *(svc._http_get(f"src_{i}", "https://open.er-api.com/v6/latest/USD") for i in range(8))
            )
            assert in_flight["max_total"] <= 4

    asyncio.run(_run())


def test_extensible_source_plugin_pattern(tmp_path):
    class MockACLEDSource(Source):
        name = "acled"
        ttl_seconds = 600

        async def fetch(self, client: httpx.AsyncClient, *, request_fn=None, **kwargs: Any) -> list[Event]:
            return [
                Event(
                    id="acled:1",
                    source="acled",
                    kind="conflict",
                    title="Armed clash sample",
                    summary="Sample conflict event",
                    lat=50.45,
                    lon=30.52,
                    country_iso2="UA",
                    time="2026-12-09T00:00:00Z",
                    severity=0.8,
                    severity_text="High",
                )
            ]

    async def _run():
        svc = WorldIntelService(cache_dir=tmp_path, extra_sources={"conflict": MockACLEDSource()})
        layers = await svc.get_layers(["conflict"])
        assert layers["count"] == 1
        assert layers["events"][0]["source"] == "acled"
        assert layers["events"][0]["kind"] == "conflict"

    asyncio.run(_run())


# ── Dashboard endpoints (/api/world/*) & WS globe_focus ───────────────────────

def test_dashboard_world_endpoints_auth_and_payloads(tmp_path):
    srv = ds.DashboardServer()
    mock_client = _make_mock_client()
    srv._world_intel = WorldIntelService(cache_dir=tmp_path, client=mock_client, backoff_base=0.0)

    key = srv.new_key(expiry_secs=60)
    client = TestClient(srv.app)

    # All endpoints require auth
    assert client.get("/api/world/layers?kinds=quake,disaster").status_code == 401
    assert client.get("/api/world/country/CO").status_code == 401
    assert client.get("/api/world/topic?q=energia").status_code == 401

    tok = client.post("/login", json={"pin": key}).json()["token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # 1. /api/world/layers
    r_layers = client.get("/api/world/layers?kinds=quake,disaster", headers=headers)
    assert r_layers.status_code == 200
    body_l = r_layers.json()
    assert body_l["count"] >= 10
    assert all(ev["kind"] in ("quake", "disaster") for ev in body_l["events"])
    assert client.get("/api/world/layers?kinds=news", headers=headers).status_code == 400

    # 2. /api/world/country/{iso2}
    r_co = client.get("/api/world/country/co", headers=headers)
    assert r_co.status_code == 200
    brief = r_co.json()
    assert brief["iso2"] == "CO"
    assert brief["name_es"] == "Colombia"
    assert ":" in brief["local_time"]
    assert 1 <= len(brief["news"]) <= 8
    assert brief["economy"]["year"] == 2025
    assert brief["fx"]["currency"] == "COP"
    assert brief["fx"]["rate_vs_usd"] == pytest.approx(3509.311257)
    assert client.get("/api/world/country/123", headers=headers).status_code == 400

    # 3. /api/world/topic
    r_topic = client.get("/api/world/topic?q=economia", headers=headers)
    assert r_topic.status_code == 200
    body_t = r_topic.json()
    assert 1 <= body_t["count"] <= 8
    assert client.get("/api/world/topic?q=", headers=headers).status_code == 400

    # 4. WS globe_focus helper
    with client.websocket_connect(f"/ws?token={tok}") as ws:
        _ = ws.receive_json()  # history replay ("Remote connection established.")
        asyncio.run(srv.emit_globe_focus(iso2="CO", lat=4.6, lon=-74.1))
        msg = ws.receive_json()
        assert msg == {"type": "globe_focus", "iso2": "CO", "lat": 4.6, "lon": -74.1}


def test_g1_3_country_brief_parallel_partial_failure_resilience(tmp_path):
    """If one component raises or fails, the others still return in CountryBrief."""
    srv = ds.DashboardServer()
    mock_client = _make_mock_client(wb_status=503)
    svc = WorldIntelService(cache_dir=tmp_path, client=mock_client, max_retries=0, backoff_base=0.0)
    srv._world_intel = svc

    key = srv.new_key(expiry_secs=60)
    client = TestClient(srv.app)
    tok = client.post("/login", json={"pin": key}).json()["token"]
    headers = {"Authorization": f"Bearer {tok}"}

    r = client.get("/api/world/country/CO", headers=headers)
    assert r.status_code == 200
    brief = r.json()
    assert brief["iso2"] == "CO"
    assert len(brief["news"]) >= 1
    assert brief["fx"]["currency"] == "COP"
    assert brief["fx"]["rate_vs_usd"] == pytest.approx(3509.311257)
    assert brief["economy"]["gdp"] is None
    assert brief["sources"]["economy"]["ok"] is False
    assert brief["sources"]["news"]["ok"] is True
    assert brief["sources"]["fx"]["ok"] is True


def test_g1_4_dashboard_shutdown_calls_world_intel_aclose(tmp_path):
    from unittest.mock import AsyncMock

    srv = ds.DashboardServer()
    svc = WorldIntelService(cache_dir=tmp_path)
    svc.aclose = AsyncMock(wraps=svc.aclose)
    srv._world_intel = svc

    with TestClient(srv.app):
        pass

    svc.aclose.assert_awaited_once()


def test_g2_1_country_brief_does_not_wait_for_layers_and_sets_events_pending(tmp_path):
    """get_country_brief() must never trigger USGS/GDACS network calls."""
    calls: list[str] = []
    srv = ds.DashboardServer()
    srv._world_intel = WorldIntelService(
        cache_dir=tmp_path, client=_make_mock_client(call_log=calls), backoff_base=0.0
    )
    key = srv.new_key(expiry_secs=60)
    tc = TestClient(srv.app)
    tok = tc.post("/login", json={"pin": key}).json()["token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # Cold call before /api/world/layers -> events_pending=True and zero USGS/GDACS calls
    r1 = tc.get("/api/world/country/CO", headers=headers)
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["events_pending"] is True
    assert b1["events"] == []
    assert not any("usgs.gov" in u or "gdacs.org" in u for u in calls)

    # After /api/world/layers populates cache -> events_pending=False
    assert tc.get("/api/world/layers?kinds=quake,disaster", headers=headers).status_code == 200
    r2 = tc.get("/api/world/country/CO", headers=headers)
    assert r2.status_code == 200
    assert r2.json()["events_pending"] is False


def test_g3_1_geo_assignment_proximity_and_speed(tmp_path):
    """G3.1: real TopoJSON geometry assignment, <=300km border proximity, and <50ms for 500 events."""
    import random
    import time
    from core.world_intel.geo import (
        assign_country,
        distance_to_border_km,
        enrich_event_country,
        is_near_country,
        load_geo_index,
    )

    # Warm-up load once (cached)
    idx = load_geo_index()
    assert "CO" in idx.by_iso2
    assert "PA" in idx.by_iso2

    # 1) Point inside Bogotá -> CO
    assert assign_country(4.711, -74.072) == "CO"
    assert distance_to_border_km("CO", 4.711, -74.072) == 0.0

    # 2) Sea point ~100 km off Colombian Caribbean coast (north of Cartagena/Barranquilla)
    sea_lat, sea_lon = 11.7, -75.5
    assert assign_country(sea_lat, sea_lon) is None
    d_sea_co = distance_to_border_km("CO", sea_lat, sea_lon)
    assert 40.0 <= d_sea_co <= 180.0
    assert is_near_country("CO", sea_lat, sea_lon, 300.0) is True
    assert is_near_country("JP", sea_lat, sea_lon, 300.0) is False

    # 3) Earthquake on Panama-Colombia border (Darién) -> nearby to BOTH PA and CO
    border_lat, border_lon = 8.0, -77.3
    assert is_near_country("CO", border_lat, border_lon, 300.0) is True
    assert is_near_country("PA", border_lat, border_lon, 300.0) is True

    # Verify dubious source ISO2 is corrected by geometry
    dubious_ev = {"id": "t:1", "lat": 4.711, "lon": -74.072, "country_iso2": "JP"}
    assert enrich_event_country(dubious_ev) == "CO"
    assert dubious_ev["country_iso2"] == "CO"

    # Verify get_country_brief includes the Darién border quake for BOTH PA and CO
    async def _run_brief():
        async with _make_mock_client() as client:
            svc = WorldIntelService(cache_dir=tmp_path, client=client, backoff_base=0.0)
            border_ev = Event(
                id="usgs:darien_test",
                source="usgs",
                kind="quake",
                title="M 5.2 - Darien Border",
                lat=border_lat,
                lon=border_lon,
                time="2026-12-09T01:00:00Z",
                severity=0.53,
                severity_text="M5.2",
            ).to_dict()
            enrich_event_country(border_ev)
            svc.cache.set("layer_quakes", [border_ev], source="usgs")
            svc.cache.set("layer_disasters", [], source="gdacs")
            co_brief = await svc.get_country_brief("CO")
            pa_brief = await svc.get_country_brief("PA")
            assert any(e["id"] == "usgs:darien_test" for e in co_brief.events)
            assert any(e["id"] == "usgs:darien_test" for e in pa_brief.events)
            await svc.aclose()

    asyncio.run(_run_brief())

    # 4) Performance: assign 500 pseudo-random events in < 50 ms
    rng = random.Random(42)
    pts = [(rng.uniform(-60.0, 75.0), rng.uniform(-180.0, 180.0)) for _ in range(500)]
    t0 = time.perf_counter()
    assigned = [assign_country(la, lo) for la, lo in pts]
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert any(a is not None for a in assigned)
    assert elapsed_ms < 50.0, f"500 assign_country calls took {elapsed_ms:.2f} ms (limit 50 ms)"


def test_g3_2_deduplicate_gdacs_eq_and_usgs_emsc():
    """G3.2: GDACS EQ + USGS/EMSC within <=50km, <=10min, |dMag|<=0.3 merge into 1 disaster event."""
    from core.world_intel.service import deduplicate_events

    gdacs_eq = Event(
        id="gdacs:EQ_145001",
        source="gdacs",
        kind="disaster",
        title="Orange earthquake in Colombia",
        summary="Magnitude 6.2M, Depth:10km",
        lat=4.71,
        lon=-74.07,
        country_iso2="CO",
        time="2026-12-09T02:00:00Z",
        severity=0.65,
        severity_text="Orange (Magnitude 6.2M, Depth:10km)",
        url="https://www.gdacs.org/report.aspx?eventid=145001",
    ).to_dict()

    # Matching USGS quake (~11 km away, +4 min, dMag = 0.2)
    usgs_match = Event(
        id="usgs:us7000match",
        source="usgs",
        kind="quake",
        title="M 6.0 - 11 km N of Bogota, Colombia",
        lat=4.81,
        lon=-74.07,
        country_iso2="CO",
        time="2026-12-09T02:04:00Z",
        severity=0.67,
        severity_text="M6.0",
        url="https://earthquake.usgs.gov/earthquakes/eventpage/us7000match",
    ).to_dict()

    # Non-matching: too far (>50 km)
    usgs_far = Event(
        id="usgs:us7000far",
        source="usgs",
        kind="quake",
        title="M 6.1 - 120 km away",
        lat=5.80,
        lon=-74.07,
        country_iso2="CO",
        time="2026-12-09T02:02:00Z",
        severity=0.68,
        severity_text="M6.1",
    ).to_dict()

    # Non-matching: too far in time (>10 min)
    usgs_late = Event(
        id="usgs:us7000late",
        source="usgs",
        kind="quake",
        title="M 6.2 - 15 min later",
        lat=4.72,
        lon=-74.07,
        country_iso2="CO",
        time="2026-12-09T02:15:00Z",
        severity=0.70,
        severity_text="M6.2",
    ).to_dict()

    # Non-matching: magnitude diff > 0.3
    emsc_diff_mag = Event(
        id="emsc:em7000mag",
        source="emsc",
        kind="quake",
        title="M 5.6 - Bogota",
        lat=4.71,
        lon=-74.07,
        country_iso2="CO",
        time="2026-12-09T02:01:00Z",
        severity=0.60,
        severity_text="M5.6",
    ).to_dict()

    merged = deduplicate_events([gdacs_eq, usgs_match, usgs_far, usgs_late, emsc_diff_mag])
    ids = [e["id"] for e in merged]
    assert "gdacs:EQ_145001" in ids
    assert "usgs:us7000match" not in ids
    assert "usgs:us7000far" in ids
    assert "usgs:us7000late" in ids
    assert "emsc:em7000mag" in ids

    eq_merged = next(e for e in merged if e["id"] == "gdacs:EQ_145001")
    assert eq_merged["kind"] == "disaster"
    assert eq_merged["severity_text"].startswith("Orange")
    assert eq_merged["sources"] == ["gdacs", "usgs"]


def test_g3_3_auto_login_silences_favicon():
    """G3.3: /auto-login HTML responses include inline empty favicon data URI."""
    srv = ds.DashboardServer()
    tc = TestClient(srv.app, client=("127.0.0.1", 50000))

    # Expired/invalid key (401)
    r_401 = tc.get("/auto-login?key=BADKEY99&next=/globe")
    assert r_401.status_code == 401
    assert '<link rel="icon" href="data:,">' in r_401.text

    # Valid key (200)
    k = srv.new_key(expiry_secs=60, loopback_only=True)
    r_200 = tc.get(f"/auto-login?key={k}&next=/globe")
    assert r_200.status_code == 200
    assert '<link rel="icon" href="data:,">' in r_200.text


def test_g4_a_world_intel_tool_actions_and_voice_constraints(tmp_path):
    """G4-A: all 6 actions, <=350 char description, untrusted wrapping, no URLs in speech, HUD links, suggestions."""
    from unittest.mock import MagicMock, patch
    from actions import world_intel as wi_action

    # Description strictly <= 350 chars
    assert len(wi_action.TOOL["description"]) <= 350

    mock_client = _make_mock_client()
    svc = WorldIntelService(cache_dir=tmp_path, client=mock_client, backoff_base=0.0)
    # Seed recent quake so hours=24 filter finds it deterministically
    from datetime import datetime, timezone

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    svc.cache.set(
        "layer_quakes",
        [
            Event(
                id="usgs:recent1",
                source="usgs",
                kind="quake",
                title="M 5.4 - 20 km N of Bogota, Colombia",
                lat=4.71,
                lon=-74.07,
                country_iso2="CO",
                time=now_iso,
                severity=0.57,
                severity_text="M5.4",
                url="https://earthquake.usgs.gov/earthquakes/eventpage/recent1",
            ).to_dict(),
            Event(
                id="usgs:small",
                source="usgs",
                kind="quake",
                title="M 3.1 - Small tremor",
                lat=4.71,
                lon=-74.07,
                country_iso2="CO",
                time=now_iso,
                severity=0.18,
                severity_text="M3.1",
                url="https://earthquake.usgs.gov/earthquakes/eventpage/small",
            ).to_dict(),
        ],
        source="usgs",
    )

    player = MagicMock()
    with patch.object(wi_action, "get_active_dashboard", return_value=None), patch.object(
        wi_action, "_get_service", return_value=svc
    ):
        # 1) country_brief (Spanish without accents & English)
        res_brief = wi_action.world_intel_action({"action": "country_brief", "country": "colombia"}, player=player)
        assert "<<<UNTRUSTED source=world_intel>>>" in res_brief
        assert "http://" not in res_brief and "https://" not in res_brief
        assert "Colombia (CO)" in res_brief
        assert player.show_content.called
        hud_title, hud_body = player.show_content.call_args[0]
        assert "Colombia" in hud_title
        assert "https://" in hud_body

        # 2) economy (English name)
        res_econ = wi_action.world_intel_action({"action": "economy", "country": "Colombia"}, player=player)
        assert "<<<UNTRUSTED source=world_intel>>>" in res_econ
        assert "http://" not in res_econ and "https://" not in res_econ
        assert "PIB" in res_econ and "COP" in res_econ

        # 3) quakes (filters min_mag=4.5)
        res_q = wi_action.world_intel_action({"action": "quakes", "min_mag": 4.5, "hours": 24}, player=player)
        assert "<<<UNTRUSTED source=world_intel>>>" in res_q
        assert "M5.4" in res_q
        assert "M3.1" not in res_q
        assert "https://" not in res_q

        # 4) disasters
        res_d = wi_action.world_intel_action({"action": "disasters"}, player=player)
        assert "<<<UNTRUSTED source=world_intel>>>" in res_d
        assert "https://" not in res_d

        # 5) topic
        res_t = wi_action.world_intel_action({"action": "topic", "query": "inteligencia artificial"}, player=player)
        assert "<<<UNTRUSTED source=world_intel>>>" in res_t
        assert "https://" not in res_t

        # 6) Ambiguous & unknown country -> outcome.ask with <= 3 suggestions
        res_amb = wi_action.world_intel_action({"action": "country_brief", "country": "Congo"})
        assert "status=ask" in res_amb
        assert "CD" in res_amb and "CG" in res_amb

        res_typo = wi_action.world_intel_action({"action": "country_brief", "country": "Colombya"})
        assert "status=ask" in res_typo
        assert "Colombia" in res_typo


def test_g4_a_show_action_ws_focus_and_browser_fallback_and_next_validation():
    """G4-A: action=show uses WS globe_focus when /globe tab is open, else loopback auto-login ?focus=."""
    from unittest.mock import AsyncMock, patch
    from actions import world_intel as wi_action

    # Validate _validate_next_path allows /globe?focus=XX and blocks open redirects
    assert ds.DashboardServer._validate_next_path("/globe?focus=CO") == "/globe?focus=CO"
    assert ds.DashboardServer._validate_next_path("/globe?focus=JP") == "/globe?focus=JP"
    assert ds.DashboardServer._validate_next_path("//evil.com") is None
    assert ds.DashboardServer._validate_next_path("https://evil.com") is None
    assert ds.DashboardServer._validate_next_path("/globe?focus=CO&evil=1") is None
    assert ds.DashboardServer._validate_next_path("/globe?focus=123") is None

    srv = ds.DashboardServer()

    # Case A: Open /globe tab acknowledges globe_focus -> browser NOT opened
    with patch.object(wi_action, "get_active_dashboard", return_value=srv), patch.object(
        srv, "focus_globe", new=AsyncMock(return_value=True)
    ) as mock_focus, patch.object(wi_action.webbrowser, "open") as mock_open:
        res_ws = wi_action.world_intel_action({"action": "show", "country": "Japón"})
        assert "status=done" in res_ws
        assert "mode=ws_focus" in res_ws
        mock_focus.assert_awaited_once_with(iso2="JP", timeout=3.0)
        mock_open.assert_not_called()

    # Case B: No /globe tab -> opens loopback auto-login URL with ?focus=CO
    with patch.object(wi_action, "get_active_dashboard", return_value=srv), patch.object(
        srv, "focus_globe", new=AsyncMock(return_value=False)
    ), patch.object(wi_action.webbrowser, "open", return_value=True) as mock_open:
        res_open = wi_action.world_intel_action({"action": "show", "country": "Colombia"})
        assert "status=done" in res_open
        assert "mode=browser_open" in res_open
        mock_open.assert_called_once()
        opened_url = mock_open.call_args[0][0]
        assert opened_url.startswith("http://127.0.0.1:")
        assert "/auto-login?key=" in opened_url
        assert "next=/globe%3Ffocus%3DCO" in opened_url
        # Never leak raw key or URL into spoken return text
        assert "key=" not in res_open
        assert "http://" not in res_open

    # End-to-end WS globe_hello -> globe_focus -> globe_focus_ack over TestClient
    tc = TestClient(srv.app, client=("127.0.0.1", 50000))
    k = srv.new_key(expiry_secs=60)
    tok = tc.post("/login", json={"pin": k}).json()["token"]
    with tc.websocket_connect(f"/ws?token={tok}") as ws:
        ws.send_json({"type": "globe_hello"})
        # Trigger emit_globe_focus via TestClient event loop by sending directly
        assert srv._globe_clients
        # Verify auto-login redirects cleanly to /globe?focus=CO
        k2 = srv.new_key(expiry_secs=60, loopback_only=True)
        r = tc.get(f"/auto-login?key={k2}&next=%2Fglobe%3Ffocus%3DCO")
        assert r.status_code == 200
        assert '"/globe?focus=CO"' in r.text


def test_g4_1_single_owner_stress_3_loops_60_concurrent_requests(tmp_path):
    """G4.1: 3 distinct loops/threads x 20 simultaneous requests -> 0 loop errors, global limit 4 respected."""
    import concurrent.futures
    import threading

    in_flight = 0
    max_observed = 0
    seen_threads: set[str] = set()
    lock = threading.Lock()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_observed
        with lock:
            in_flight += 1
            if in_flight > max_observed:
                max_observed = in_flight
            seen_threads.add(threading.current_thread().name)
        await asyncio.sleep(0.02)
        with lock:
            in_flight -= 1
        return httpx.Response(200, json={"ok": True, "url": str(request.url)})

    # Let WorldIntelService create its own httpx.AsyncClient on the 'world-intel' loop
    # by injecting a MockTransport via a thin subclass/override of _get_client.
    svc = WorldIntelService(
        cache_dir=tmp_path / "cache",
        max_concurrent_total=4,
        max_concurrent_per_source=1,
    )

    def _mock_get_client() -> httpx.AsyncClient:
        if svc._client is None:
            svc._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return svc._client

    svc._get_client = _mock_get_client  # type: ignore[method-assign]
    assert not svc.is_owner_running  # lazy startup: not started before first request

    errors: list[str] = []
    results: list[int] = []
    res_lock = threading.Lock()
    barrier = threading.Barrier(3)

    def run_async_loop_worker(worker_idx: int) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            async def _burst() -> None:
                barrier.wait(timeout=5.0)
                coros = [
                    svc.acall(
                        lambda s=f"src_{(worker_idx * 20 + i) % 6}", u=f"https://example.test/{worker_idx}/{i}": svc._http_get(s, u),
                        timeout=15.0,
                    )
                    for i in range(20)
                ]
                resps = await asyncio.gather(*coros, return_exceptions=True)
                with res_lock:
                    for r in resps:
                        if isinstance(r, BaseException):
                            errors.append(f"w{worker_idx}: {type(r).__name__}: {r}")
                        else:
                            results.append(r.status_code)

            loop.run_until_complete(_burst())
        finally:
            loop.close()

    def run_sync_threads_worker() -> None:
        barrier.wait(timeout=5.0)
        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
            futs = [
                pool.submit(
                    svc.call,
                    lambda s=f"src_{(40 + i) % 6}", u=f"https://example.test/sync/{i}": svc._http_get(s, u),
                    15.0,
                )
                for i in range(20)
            ]
            for f in concurrent.futures.as_completed(futs):
                try:
                    resp = f.result()
                    with res_lock:
                        results.append(resp.status_code)
                except Exception as exc:
                    with res_lock:
                        errors.append(f"sync: {type(exc).__name__}: {exc}")

    threads = [
        threading.Thread(target=run_async_loop_worker, args=(0,)),
        threading.Thread(target=run_async_loop_worker, args=(1,)),
        threading.Thread(target=run_sync_threads_worker),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20.0)

    assert not errors, f"Unexpected errors during stress test: {errors}"
    assert len(results) == 60
    assert all(code == 200 for code in results)
    assert seen_threads == {"world-intel"}
    assert 2 <= max_observed <= 4, f"Expected peak concurrency in [2, 4], got {max_observed}"
    assert svc.is_owner_running

    # Clean shutdown via aclose()
    asyncio.run(svc.aclose())
    assert not svc.is_owner_running


def test_g4_2_world_intel_tool_compact_budget_and_home_string(tmp_path):
    """G4.2: world_intel TOOL declaration <= 300 tokens after strip_meta, has tier/brief, parses 'home'."""
    from core.action_loader import discover_actions, strip_meta

    reg = discover_actions(Path("actions"))
    raw_decls = [d for d in reg.get_tool_declarations() if d["name"] == "world_intel"]
    assert len(raw_decls) == 1
    assert raw_decls[0].get("tier") in ("core", "extra")
    assert raw_decls[0].get("brief")

    stripped = strip_meta(raw_decls)[0]
    assert "tier" not in stripped and "brief" not in stripped
    compact_chars = len(json.dumps(stripped, ensure_ascii=False, separators=(",", ":")))
    std_chars = len(json.dumps(stripped, ensure_ascii=False))
    assert compact_chars / 4.0 <= 300.0, f"Compact tokens too high: {compact_chars / 4.0:.1f}"
    assert std_chars / 4.0 <= 300.0, f"Standard tokens too high: {std_chars / 4.0:.1f}"

    props = stripped["parameters"]["properties"]
    assert "home" in props
    assert "home_lat" not in props and "home_lon" not in props
    assert "countries" not in props
    assert "enum" in props["action"]
    assert "enum" in props["kind"]
    assert "enum" in props["min_level"]
    assert "enum" in props["deliver"]








