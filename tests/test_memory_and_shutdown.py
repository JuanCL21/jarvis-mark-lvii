"""Tests for memory_manager (strictly on a temp copy, never real long_term.json)
and fast-shutdown pending_session.json fallback."""
from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import patch

import main as app_main
from memory import memory_manager as mm


def _isolated_memory(monkeypatch, tmp_path):
    """Redirect MEMORY_PATH and PENDING_SESSION_PATH to tmp_path."""
    mem_copy = tmp_path / "long_term.json"
    pending_copy = tmp_path / "pending_session.json"
    if mm.MEMORY_PATH.exists():
        mem_copy.write_bytes(mm.MEMORY_PATH.read_bytes())
    else:
        mem_copy.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(mm, "MEMORY_PATH", mem_copy)
    monkeypatch.setattr(mm, "PENDING_SESSION_PATH", pending_copy)
    return mem_copy, pending_copy


def test_memory_update_search_and_session_summary_on_temp_copy(monkeypatch, tmp_path):
    mem_copy, _ = _isolated_memory(monkeypatch, tmp_path)

    mm.update_memory({"notes": {"pytest_marker": {"value": "valor temporal de prueba"}}})
    loaded = mm.load_memory()
    assert loaded["notes"]["pytest_marker"]["value"] == "valor temporal de prueba"

    found = mm.search_memory("temporal prueba")
    assert "valor temporal de prueba" in found

    mm.save_session_summary("Probamos el port de Windows.", "Spanish")
    popped = mm.pop_last_session()
    assert popped is not None and "Windows" in str(popped)
    assert mem_copy.exists()


def test_pending_session_save_and_pop(monkeypatch, tmp_path):
    _, pending_copy = _isolated_memory(monkeypatch, tmp_path)

    mm.save_pending_session(["User: Hola", "JARVIS: Hola", "User: ¿Hora?"], "Spanish")
    assert pending_copy.exists()
    data = json.loads(pending_copy.read_text(encoding="utf-8"))
    assert len(data["turns"]) == 3
    assert data["language"] == "Spanish"

    popped = mm.pop_pending_session()
    assert popped["turns"] == ["User: Hola", "JARVIS: Hola", "User: ¿Hora?"]
    assert not pending_copy.exists()
    assert mm.pop_pending_session() is None


def test_shutdown_summary_timeout_falls_back_to_pending_and_recovers(monkeypatch, tmp_path):
    _isolated_memory(monkeypatch, tmp_path)

    class FakeLive:
        _session_log = [
            "User: Hola",
            "JARVIS: Buenas Juan",
            "User: Abre notas",
            "JARVIS: Abierto",
        ]

    live = FakeLive()
    live._save_session_summary = app_main.JarvisLive._save_session_summary.__get__(live, FakeLive)
    live._process_pending_session = app_main.JarvisLive._process_pending_session.__get__(live, FakeLive)

    def slow_gemini(*_a, **_kw):
        time.sleep(0.9)
        return "too late"

    async def _run():
        t0 = time.monotonic()
        with patch("core.gemini.text", side_effect=slow_gemini):
            await live._save_session_summary(timeout_s=0.25)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.7
        assert mm.PENDING_SESSION_PATH.exists()

        saved = []
        with patch("core.gemini.text", return_value="Resumen diferido exitoso"), \
             patch.object(app_main, "save_session_summary", side_effect=lambda s, l: saved.append((s, l))):
            await live._process_pending_session()
        assert len(saved) == 1
        assert saved[0][0] == "Resumen diferido exitoso"
        assert not mm.PENDING_SESSION_PATH.exists()

    asyncio.run(_run())
