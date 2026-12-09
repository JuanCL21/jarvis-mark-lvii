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


# ─────────────────────────────────────────────────────────────────────────────
#  A2.2 — flight_finder: dynamic Google Flights URL without hardcoded protobuf
# ─────────────────────────────────────────────────────────────────────────────

def test_a2_2_flight_finder_url_bog_to_mde_has_no_hardcoded_tfs():
    import urllib.parse
    import actions.flight_finder as ff

    url = ff._build_google_flights_url("BOG", "MDE", "2026-12-20", passengers=2, cabin="business")
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)

    assert parsed.scheme == "https"
    assert parsed.netloc == "www.google.com"
    assert parsed.path == "/travel/flights"
    assert "tfs" not in qs
    assert "CBwQAhoe" not in url
    assert "BOG" in qs["q"][0] and "MDE" in qs["q"][0] and "2026-12-20" in qs["q"][0]
    assert qs["adults"] == ["2"]
    assert qs["cabin"] == ["3"]

    url_rt = ff._build_google_flights_url(
        "BOG", "MDE", "2026-12-20", return_date="2026-12-28"
    )
    qs_rt = urllib.parse.parse_qs(urllib.parse.urlparse(url_rt).query)
    assert "tfs" not in qs_rt
    assert "returning 2026-12-28" in qs_rt["q"][0]


# ─────────────────────────────────────────────────────────────────────────────
#  A2.3 — code_helper: args accepts str or list (Windows shlex posix=False)
# ─────────────────────────────────────────────────────────────────────────────

def test_a2_3_code_helper_args_accepts_str_and_list(tmp_path):
    import actions.code_helper as ch
    from core import confirm

    script = tmp_path / "echo_args.py"
    script.write_text("import sys, json; print(json.dumps(sys.argv[1:]))\n", encoding="utf-8")

    # 1. String args with quotes and Windows backslash path
    parsed = ch._parse_cli_args(r'--name "Juan Perez" --path C:\Users\Juan\doc.txt')
    assert parsed == ["--name", "Juan Perez", "--path", r"C:\Users\Juan\doc.txt"]

    # 2. List args pass through cleanly
    assert ch._parse_cli_args(["--flag", "42"]) == ["--flag", "42"]

    # 3. End-to-end execution via code_helper(action="run", args=str and args=list)
    with patch.object(confirm, "is_required", return_value=False):
        out_str = ch.code_helper({
            "action": "run",
            "file_path": str(script),
            "args": r'--name "Juan Perez" --path C:\Users\Juan\doc.txt',
        })
        out_list = ch.code_helper({
            "action": "run",
            "file_path": str(script),
            "args": ["--count", "3"],
        })
    assert "Juan Perez" in out_str
    assert r"C:\\Users\\Juan\\doc.txt" in out_str or r"C:\Users\Juan\doc.txt" in out_str
    assert '"--count", "3"' in out_list
