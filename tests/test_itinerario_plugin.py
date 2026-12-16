"""Unit and integration tests for the native Itinerario plugin."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import httpx

from core import confirm, outcome
from core.plugin_loader import discover_plugins
from plugins import _itinerario_client as client
from plugins import itinerario as plugin


def _sample_state_payload() -> dict:
    return {
        "today_date": "2026-12-15",
        "selected_date": "2026-12-15",
        "server_time": "07:30",
        "pending_alarms_today": 2,
        "tasks_for_date": [
            {
                "id": "rutina-1",
                "time": "08:00",
                "title": "Ir a trabajar",
                "category": "TRABAJO",
                "completed": False,
                "effective_alarm": True,
                "advance_minutes": 10,
                "note": "Inicio de jornada",
                "recurrence": "weekdays",
            },
            {
                "id": "rutina-2",
                "time": "18:30",
                "title": "Ir al gimnasio",
                "category": "SALUD",
                "completed": False,
                "effective_alarm": True,
                "advance_minutes": 0,
                "note": "",
                "recurrence": "custom",
            },
        ],
        "events_for_date": [
            {
                "id": "ev-1",
                "time": "09:00",
                "title": "Cumpleaños Ana",
                "type": "CUMPLEANOS",
                "date": "2026-12-15",
                "annual": True,
                "alarm_enabled": True,
                "note": "",
            }
        ],
        "holiday_for_date": None,
        "active_alarms": [],
        "settings": {
            "telegram_bot_token": "SUPER_SECRET_BOT_TOKEN",
            "telegram_chat_id": "999999",
            "cloud_sync_secret": "TOP_SECRET_CLOUD_KEY",
        },
    }


def test_plugin_discovery_and_settings_schema():
    plugins_dir = Path(__file__).resolve().parent.parent / "plugins"
    reg = discover_plugins(plugins_dir, set(), logger=lambda _m: None)
    assert reg.has("itinerario")

    decls = [d for d in reg.get_tool_declarations() if d["name"] == "itinerario"]
    assert len(decls) == 1
    # Compact token budget check (~4 chars/token -> < 250 tokens)
    assert len(json.dumps(decls[0])) < 900

    schemas = [s for s in reg.settings_schemas() if s["namespace"] == "itinerario"]
    assert len(schemas) == 1
    keys = {f["key"] for f in schemas[0]["fields"]}
    assert {"base_url", "include_in_briefing", "cloud_url", "cloud_secret"} <= keys
    assert callable(schemas[0]["action"]["run"])


def test_fetch_state_strips_settings_and_secrets():
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, json=_sample_state_payload())
    )
    state, err = client.fetch_state(
        config={"base_url": "http://127.0.0.1:3456", "cloud_url": "", "cloud_secret": ""},
        transport=transport,
    )
    assert err is None
    assert state is not None
    assert "settings" not in state
    serialized = json.dumps(state)
    assert "SUPER_SECRET_BOT_TOKEN" not in serialized
    assert "TOP_SECRET_CLOUD_KEY" not in serialized
    assert len(state["tasks_for_date"]) == 2


def test_run_today_wraps_untrusted_and_shows_unwrapped_panel():
    shown = []

    class DummyPlayer:
        def show_content(self, title, text):
            shown.append((title, text))

    projected = client.project_state(_sample_state_payload())
    with patch.object(client, "fetch_state", return_value=(projected, None)):
        res = plugin.run({"action": "today"}, player=DummyPlayer())

    assert "<<<UNTRUSTED source=itinerario>>>" in res
    assert "Ir a trabajar" in res
    assert len(shown) == 1
    assert "<<<UNTRUSTED" not in shown[0][1]
    assert "Ir a trabajar" in shown[0][1]


def test_run_next_block():
    projected = client.project_state(_sample_state_payload())
    with patch.object(client, "fetch_state", return_value=(projected, None)):
        res = plugin.run({"action": "next"})

    assert "<<<UNTRUSTED source=itinerario>>>" in res
    assert "08:00 Ir a trabajar" in res
    assert "30 min" in res


def test_run_complete_resolves_title_fragment():
    projected = client.project_state(_sample_state_payload())
    with (
        patch.object(client, "fetch_state", return_value=(projected, None)),
        patch.object(client, "post_toggle_complete", return_value=(True, {"completed": True})) as m_post,
    ):
        res = plugin.run({"action": "complete", "task_id": "gimnasio"})

    m_post.assert_called_once_with("rutina-2", date_str=None)
    assert res.startswith("status=done action=itinerario_complete ")
    assert "completed=true" in res


def test_destructive_command_uses_confirm_gate_and_fails_closed():
    old_show = confirm._show_cb
    confirm._show_cb = None
    try:
        with patch.object(client, "post_command") as m_cmd:
            res = plugin.run({"action": "command", "text": "cancela el gimnasio hoy"})
        m_cmd.assert_not_called()
        assert res.startswith("status=ask action=itinerario_command ")
    finally:
        confirm._show_cb = old_show


def test_non_destructive_command_executes_directly():
    with patch.object(
        client,
        "post_command",
        return_value=(True, {"type": "create_task", "message": "Actividad programada: 10:00 — Llamar"}),
    ) as m_cmd:
        res = plugin.run({"action": "command", "text": "agrega llamar a las 10"})

    m_cmd.assert_called_once_with("agrega llamar a las 10")
    assert "<<<UNTRUSTED source=itinerario>>>" in res
    assert "Actividad programada" in res


def test_graceful_degradation_on_timeout_or_unreachable(tmp_path):
    def _raise_timeout(_req):
        raise httpx.ConnectTimeout("timed out")

    transport = httpx.MockTransport(_raise_timeout)
    with (
        patch.object(
            client,
            "load_config",
            return_value={
                "base_url": "http://127.0.0.1:3456",
                "include_in_briefing": True,
                "cloud_url": "",
                "cloud_secret": "",
            },
        ),
        patch.object(client, "_cache_path", return_value=tmp_path / "empty_cache.json"),
    ):
        assert plugin.get_briefing_summary(timeout=0.5, transport=transport) == ""

    with patch.object(client, "fetch_state", return_value=(None, "connection refused")):
        res = plugin.run({"action": "today"})
    assert res.startswith("status=failed action=itinerario ")


def test_briefing_respects_include_in_briefing_toggle():
    with (
        patch.object(
            client,
            "load_config",
            return_value={
                "base_url": "http://127.0.0.1:3456",
                "include_in_briefing": False,
                "cloud_url": "",
                "cloud_secret": "",
            },
        ),
        patch.object(client, "fetch_state") as m_fetch,
    ):
        assert plugin.get_briefing_summary() == ""
    m_fetch.assert_not_called()


def test_cloud_fallback_when_local_unreachable():
    def _handler(req: httpx.Request) -> httpx.Response:
        if "127.0.0.1" in str(req.url):
            raise httpx.ConnectError("refused")
        return httpx.Response(
            200,
            json={
                "ok": True,
                "state": {
                    "tasks": [
                        {
                            "id": "r1",
                            "time": "08:00",
                            "title": "Standup",
                            "recurrence": "daily",
                            "alarm_enabled": True,
                        }
                    ],
                    "events": [],
                    "holidays": [],
                    "completions": {},
                    "muted_dates": {},
                    "cancelled_dates": {},
                },
            },
        )

    transport = httpx.MockTransport(_handler)
    state, err = client.fetch_state(
        date_str="2026-12-15",
        config={
            "base_url": "http://127.0.0.1:3456",
            "cloud_url": "https://script.google.com/macros/s/fake/exec",
            "cloud_secret": "abc",
        },
        transport=transport,
    )
    assert err is None
    assert state is not None
    assert state["tasks_for_date"][0]["title"] == "Standup"


def test_briefing_nocturno_no_lista_bloques_pasados():
    state = client.project_state(_sample_state_payload())
    state["server_time"] = "23:15"
    texto = client.format_briefing(state)
    assert "08:00 Ir a trabajar" not in texto
    assert "0/" in texto.splitlines()[0]
    assert "ya pasaron sin marcarse" in texto
    state["server_time"] = "07:30"
    assert "08:00 Ir a trabajar" in client.format_briefing(state)
