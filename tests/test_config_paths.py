"""Tests for config OS detection, %APPDATA% user data directory, and .env loading."""
from __future__ import annotations

import json
import platform
from pathlib import Path

import config
from memory import config_manager as cm


def test_get_os_matches_platform(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    assert config.get_os() == "windows"
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    assert config.get_os() == "linux"
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    assert config.get_os() == "mac"


def test_get_user_data_dir_windows_uses_appdata(monkeypatch, tmp_path):
    import sys
    fake_appdata = tmp_path / "Roaming"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("JARVIS_DATA_DIR", raising=False)
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    data_dir = config.get_user_data_dir()
    assert data_dir == fake_appdata / "Jarvis"
    assert data_dir.is_dir()


def test_get_user_data_dir_linux(monkeypatch, tmp_path):
    import sys
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("JARVIS_DATA_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    data_dir = config.get_user_data_dir()
    assert data_dir == tmp_path / ".jarvis"
    assert data_dir.is_dir()


def test_config_manager_reads_env_api_key_over_json(monkeypatch, tmp_path):
    cfg_file = tmp_path / "api_keys.json"
    cfg_file.write_text(json.dumps({"gemini_api_key": "json-key-123456789012345"}), encoding="utf-8")
    monkeypatch.setattr(cm, "CONFIG_FILE", cfg_file)
    monkeypatch.setenv("GEMINI_API_KEY", "env-key-987654321098765")
    assert cm.get_gemini_key() == "env-key-987654321098765"

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert cm.get_gemini_key() == "json-key-123456789012345"
