"""Tests for Itinerario bidirectional sync, offline mirror, CRUD, and wakeup alarm."""
from __future__ import annotations

from datetime import datetime, timedelta

import httpx

from core.routines.engine import RoutineEngine
from plugins import _itinerario_client as client


def _cfg() -> dict:
    return {
        "base_url": "http://127.0.0.1:3456",
        "include_in_briefing": True,
        "cloud_url": "",
        "cloud_secret": "",
    }


def _live_payload(date_str: str = "2026-12-16", tasks=None) -> dict:
    return {
        "today_date": date_str,
        "selected_date": date_str,
        "server_time": "07:00",
        "pending_alarms_today": len(tasks or []),
        "tasks_for_date": tasks if tasks is not None else [
            {
                "id": "r1",
                "time": "08:00",
                "title": "Standup",
                "category": "TRABAJO",
                "completed": False,
                "effective_alarm": True,
                "advance_minutes": 0,
                "note": "",
                "recurrence": "weekdays",
            }
        ],
        "events_for_date": [],
        "holiday_for_date": None,
        "active_alarms": [],
        "settings": {"telegram_bot_token": "SECRET_DO_NOT_CACHE"},
    }


def test_cache_mirror_and_offline_fallback(tmp_path):
    cache_file = tmp_path / "itinerario_cache.json"
    online_t = httpx.MockTransport(
        lambda _req: httpx.Response(200, json=_live_payload("2026-12-16"))
    )
    st, err = client.fetch_state(
        date_str="2026-12-16",
        config=_cfg(),
        transport=online_t,
        allow_cache=True,
        cache_path=cache_file,
    )
    assert err is None and st is not None and st["offline"] is False
    assert cache_file.is_file()
    assert "SECRET_DO_NOT_CACHE" not in cache_file.read_text(encoding="utf-8")

    # Now simulate offline server -> transparent fallback to mirror cache
    def _fail(_req):
        raise httpx.ConnectError("refused")

    st_off, err_off = client.fetch_state(
        date_str="2026-12-16",
        config=_cfg(),
        transport=httpx.MockTransport(_fail),
        allow_cache=True,
        cache_path=cache_file,
    )
    assert err_off is None and st_off is not None
    assert st_off["offline"] is True and st_off["source"] == "cache"
    assert st_off["tasks_for_date"][0]["title"] == "Standup"


def test_crud_offline_queue_and_flush_on_reconnect(tmp_path):
    cache_file = tmp_path / "itinerario_cache.json"

    def _fail(_req):
        raise httpx.ConnectError("refused")

    ok, res, queued = client.create_block(
        "10:30",
        "Dentista",
        date_str="2026-12-16",
        config=_cfg(),
        transport=httpx.MockTransport(_fail),
        cache_path=cache_file,
    )
    assert ok is True and queued is True
    assert len(client.read_cache(cache_file)["pending_mutations"]) == 1

    # Optimistic cache already has Dentista
    st_off, _ = client.fetch_state(
        date_str="2026-12-16",
        config=_cfg(),
        transport=httpx.MockTransport(_fail),
        allow_cache=True,
        cache_path=cache_file,
    )
    assert any(t["title"] == "Dentista" for t in st_off["tasks_for_date"])

    # Server comes back -> flush replays POST /api/tasks and clears queue
    seen = []

    def _online(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        if req.method == "POST" and req.url.path == "/api/tasks":
            return httpx.Response(201, json={"task": {"id": "t-new", "time": "10:30", "title": "Dentista"}})
        return httpx.Response(200, json=_live_payload("2026-12-16"))

    pushed = client.flush_pending_mutations(
        config=_cfg(), transport=httpx.MockTransport(_online), cache_path=cache_file
    )
    assert pushed == 1
    assert ("POST", "/api/tasks") in seen
    assert client.read_cache(cache_file)["pending_mutations"] == []


def test_crud_online_create_update_delete(tmp_path):
    cache_file = tmp_path / "itinerario_cache.json"
    calls = []

    def _handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(201, json={"task": {"id": "t1", "time": "09:00", "title": "Llamar"}})
        if req.method == "PUT":
            return httpx.Response(200, json={"task": {"id": "t1", "time": "09:30", "title": "Llamar cliente"}})
        if req.method == "DELETE":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    t = httpx.MockTransport(_handler)
    ok1, _, q1 = client.create_block("09:00", "Llamar", date_str="2026-12-16", config=_cfg(), transport=t, cache_path=cache_file)
    ok2, _, q2 = client.update_block("t1", {"time": "09:30", "title": "Llamar cliente"}, date_str="2026-12-16", config=_cfg(), transport=t, cache_path=cache_file)
    ok3, _, q3 = client.delete_block("t1", date_str="2026-12-16", config=_cfg(), transport=t, cache_path=cache_file)
    assert (ok1, q1, ok2, q2, ok3, q3) == (True, False, True, False, True, False)
    assert calls == [
        ("POST", "/api/tasks"),
        ("PUT", "/api/tasks/t1"),
        ("DELETE", "/api/tasks/t1"),
    ]


def test_sync_routines_from_state_no_duplicates_and_prunes_stale(tmp_path):
    class _DummyHost:
        def ready(self): return False
        def idle_seconds(self): return 0.0
        def say(self, _t): pass
        def prompt(self, _t): pass
        def builtin(self, _n, _o): pass
        def log(self, _t): pass

    eng = RoutineEngine(tmp_path / "routines.json", _DummyHost(), autostart=False)
    future_dt = datetime.now().astimezone() + timedelta(hours=2)
    date_str = future_dt.strftime("%Y-%m-%d")
    hhmm = future_dt.strftime("%H:%M")

    st1 = client.project_state(
        _live_payload(
            date_str,
            tasks=[
                {"id": "b1", "time": hhmm, "title": "Reunión", "effective_alarm": True, "completed": False},
                {"id": "b2", "time": hhmm, "title": "Sin alarma", "effective_alarm": False, "completed": False},
            ],
        )
    )
    assert client.sync_routines_from_state(eng, st1) == 1
    # Calling again does not duplicate
    assert client.sync_routines_from_state(eng, st1) == 1
    mirrored = [r for r in eng.list() if r.get("source", "").startswith("itinerario:")]
    assert len(mirrored) == 1 and mirrored[0]["source"] == "itinerario:b1"

    # When task is completed/removed, stale routine is pruned
    st2 = client.project_state(
        _live_payload(
            date_str,
            tasks=[{"id": "b1", "time": hhmm, "title": "Reunión", "effective_alarm": True, "completed": True}],
        )
    )
    assert client.sync_routines_from_state(eng, st2) == 0
    assert [r for r in eng.list() if r.get("source", "").startswith("itinerario:")] == []


# ── Wakeup Alarm tests (Step 2/5) ─────────────────────────────────────────────

def test_wakeup_suppresses_boot_briefing_before_wakeup_time():
    from plugins import _itinerario_wakeup as wk

    cfg = {
        "wakeup_enabled": True,
        "wakeup_time": "06:30",
        "wakeup_days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
        "wakeup_suppress_boot_briefing": True,
        "wakeup_last_fired_date": "",
    }
    # BIOS boots PC at 06:00 -> suppress boot briefing
    assert wk.should_suppress_boot_briefing(datetime(2026, 12, 16, 6, 0), cfg=cfg) is True
    # At or after 06:30 -> do not suppress
    assert wk.should_suppress_boot_briefing(datetime(2026, 12, 16, 6, 30), cfg=cfg) is False
    # If already fired today -> do not suppress
    cfg_fired = {**cfg, "wakeup_last_fired_date": "2026-12-16"}
    assert wk.should_suppress_boot_briefing(datetime(2026, 12, 16, 6, 15), cfg=cfg_fired) is False
    # If disabled -> do not suppress
    cfg_off = {**cfg, "wakeup_enabled": False}
    assert wk.should_suppress_boot_briefing(datetime(2026, 12, 16, 6, 0), cfg=cfg_off) is False


def test_wakeup_routine_sync_and_once_per_day_guard(tmp_path, monkeypatch):
    from plugins import _itinerario_wakeup as wk

    store = {}
    monkeypatch.setattr(wk, "_read_profile_dict", lambda: dict(store))
    monkeypatch.setattr(wk, "_write_profile_fields", lambda f: store.update(f))

    class _DummyHost:
        def ready(self): return False
        def idle_seconds(self): return 0.0
        def say(self, _t): pass
        def prompt(self, _t): pass
        def builtin(self, _n, _o): pass
        def log(self, _t): pass

    eng = RoutineEngine(tmp_path / "routines.json", _DummyHost(), autostart=False)
    cfg = wk.save_wakeup_config(
        {"wakeup_enabled": True, "wakeup_time": "06:45", "wakeup_music_query": "Billie Jean"},
        sync_engine=False,
    )
    assert wk.sync_wakeup_routine(eng, cfg) is True
    r = eng.find_builtin("wakeup_alarm")
    assert r is not None and r["enabled"] is True and r["trigger"]["rule"]["time"] == "06:45"

    # Once-per-day guard
    now = datetime(2026, 12, 16, 6, 45)
    assert wk.mark_wakeup_fired_today(now) is True
    assert wk.mark_wakeup_fired_today(now) is False


def test_wakeup_music_resolution_direct_url_and_ytdlp_mock(monkeypatch):
    import sys
    import types
    from plugins import _itinerario_wakeup as wk

    direct = "https://music.youtube.com/watch?v=Zi_XLOBDo_Y"
    url, err = wk.resolve_music_url(direct)
    assert url == direct and err == ""

    fake_ydl_mod = types.ModuleType("yt_dlp")

    class _FakeYDL:
        def __init__(self, _opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def extract_info(self, q, download=False):
            assert q == "ytsearch1:Billie Jean" and download is False
            return {"entries": [{"webpage_url": "https://www.youtube.com/watch?v=Zi_XLOBDo_Y", "title": "Billie Jean"}]}

    fake_ydl_mod.YoutubeDL = _FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_ydl_mod)

    resolved, title = wk.resolve_music_url("Billie Jean")
    assert resolved == "https://www.youtube.com/watch?v=Zi_XLOBDo_Y"
    assert title == "Billie Jean"


def test_wakeup_progressive_volume_ramp():
    from plugins import _itinerario_wakeup as wk

    levels = []
    ok = wk.ramp_system_volume(
        start=0.25,
        end=0.70,
        duration_s=0.0,
        steps=5,
        set_volume_fn=lambda lvl: (levels.append(round(lvl, 2)) or True),
    )
    assert ok is True
    assert levels[0] == 0.25 and levels[-1] == 0.70 and len(levels) == 6


# ── Plugin CRUD & set_wakeup_alarm tests (Step 3/5) ───────────────────────────

def test_plugin_create_update_delete_and_wakeup_actions(monkeypatch):
    from unittest.mock import patch
    from core import confirm
    from plugins import itinerario as plugin
    from plugins import _itinerario_wakeup as wk

    store = {}
    monkeypatch.setattr(wk, "_read_profile_dict", lambda: dict(store))
    monkeypatch.setattr(wk, "_write_profile_fields", lambda f: store.update(f))

    # set_wakeup_alarm
    res_w = plugin.run({"action": "set_wakeup_alarm", "time": "06:30", "title": "Billie Jean"})
    assert res_w.startswith("status=done action=itinerario_wakeup ")
    assert "time=06:30" in res_w and "Billie Jean" in res_w and "enabled=true" in res_w

    # create_block
    with patch.object(client, "create_block", return_value=(True, {"task": {"id": "t1"}}, False)) as m_cr:
        res_c = plugin.run({"action": "create_block", "time": "14:00", "title": "Revisar PR"})
    m_cr.assert_called_once()
    assert res_c.startswith("status=done action=itinerario_create_block ")

    # update_block
    proj = client.project_state(_live_payload())
    with (
        patch.object(client, "fetch_state", return_value=(proj, None)),
        patch.object(client, "update_block", return_value=(True, {"task": {"id": "r1"}}, False)) as m_up,
    ):
        res_u = plugin.run({"action": "update_block", "task_id": "Standup", "time": "08:30"})
    m_up.assert_called_once()
    assert res_u.startswith("status=done action=itinerario_update_block ")

    # delete_block & delete_alarm must gate through core.confirm (fail-closed when headless)
    old_show = confirm._show_cb
    confirm._show_cb = None
    try:
        with (
            patch.object(client, "fetch_state", return_value=(proj, None)),
            patch.object(client, "delete_block") as m_del,
        ):
            res_d = plugin.run({"action": "delete_block", "task_id": "Standup"})
        m_del.assert_not_called()
        assert res_d.startswith("status=ask action=itinerario_delete_block ")

        res_da = plugin.run({"action": "delete_alarm", "task_id": "wakeup"})
        assert res_da.startswith("status=ask action=itinerario_delete_alarm ")
    finally:
        confirm._show_cb = old_show
