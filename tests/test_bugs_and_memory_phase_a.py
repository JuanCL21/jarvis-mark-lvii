"""Regression tests for Fase A2 (bug fixes) and A3 (atomic memory + daily backups)."""
from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# ─────────────────────────────────────────────────────────────────────────────
#  A2.1 — computer_settings: ctypes import & UAC voice/HUD notification
# ─────────────────────────────────────────────────────────────────────────────

def test_a2_1_is_windows_admin_imports_ctypes(monkeypatch):
    import ctypes
    import actions.computer_settings as cs

    monkeypatch.setattr(cs, "_OS", "Windows")
    fake_shell32 = types.SimpleNamespace(IsUserAnAdmin=lambda: 1)
    fake_windll = types.SimpleNamespace(shell32=fake_shell32)
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
    assert cs._is_windows_admin() is True

    fake_shell32.IsUserAnAdmin = lambda: 0
    assert cs._is_windows_admin() is False


def test_a2_1_toggle_wifi_uac_announces_via_player_request_say_and_write_log(monkeypatch):
    import actions.computer_settings as cs
    from core import confirm

    logs: list[str] = []
    spoken: list[str] = []
    player = types.SimpleNamespace(
        write_log=lambda msg: logs.append(msg),
        request_say=lambda prompt: spoken.append(prompt),
    )

    captured_cb = {}

    def _fake_confirm_request(key, title, detail, run):
        captured_cb["run"] = run
        return f"status=ask key={key}"

    monkeypatch.setattr(cs, "_OS", "Windows")
    monkeypatch.setattr(cs, "_PYAUTOGUI", True)
    monkeypatch.setattr(confirm, "pending_title", lambda: None)
    monkeypatch.setattr(confirm, "request", _fake_confirm_request)
    monkeypatch.setattr(cs, "_windows_wifi_adapter", lambda: ("Wi-Fi", "Up"))
    monkeypatch.setattr(cs, "_is_windows_admin", lambda: False)
    monkeypatch.setattr(cs, "_run_elevated_powershell", lambda _cmd: (True, ""))

    res = cs.computer_settings({"action": "toggle_wifi"}, player=player)
    assert "status=ask" in res
    assert "run" in captured_cb

    # Execute the confirmed callback and verify UAC notice is BOTH logged and spoken
    outcome_str = captured_cb["run"]()
    assert "turned off" in outcome_str.lower()
    assert any("UAC" in m for m in logs)
    assert any("UAC" in s for s in spoken)
