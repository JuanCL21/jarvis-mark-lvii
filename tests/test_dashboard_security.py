"""Tests for dashboard/server.py security: localhost default, LAN mandatory HTTPS,
login & auto-login rate limiting, ephemeral pairing keys, and private firewall profile."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from dashboard import server as ds


def test_default_binds_localhost_only():
    with patch.object(ds.DashboardServer, "_read_config", return_value={}):
        srv = ds.DashboardServer()
        assert srv._lan_enabled() is False
        assert srv._ssl_enabled() is False
        assert srv.get_url() == f"http://127.0.0.1:{ds.PORT}"
        assert srv.get_manual_url() == f"127.0.0.1:{ds.PORT}"


def test_pairing_key_is_ephemeral_and_one_time():
    srv = ds.DashboardServer()
    key = srv.new_key(expiry_secs=60)
    client = TestClient(srv.app)

    r1 = client.post("/login", json={"pin": key})
    assert r1.status_code == 200
    body = r1.json()
    assert body["ok"] is True and body["token"]

    # Reusing the same one-time pairing key must fail
    r2 = client.post("/login", json={"pin": key})
    assert r2.status_code == 401

    # Real config must not contain plaintext dashboard passwords/pins
    cfg_path = ds.BASE_DIR / "config" / "api_keys.json"
    if cfg_path.exists():
        keys = set(json.loads(cfg_path.read_text(encoding="utf-8")).keys())
        assert not (keys & {"dashboard_password", "dashboard_pin", "dashboard_key", "pairing_key"})


def test_login_and_autologin_rate_limiting():
    srv = ds.DashboardServer()
    client = TestClient(srv.app)

    statuses = [client.post("/login", json={"pin": "BADKEY00"}).status_code for _ in range(7)]
    assert statuses[:6] == [401] * 6
    assert statuses[6] == 429

    # Lockout also blocks /auto-login from the same client
    assert client.get("/auto-login?key=BADKEY00").status_code == 429


def test_lan_mode_requires_https_port_8001(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "BASE_DIR", tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    srv = ds.DashboardServer()
    with patch.object(ds.DashboardServer, "_read_config", return_value={"dashboard_lan": True}):
        assert srv._lan_enabled() is True
        # Before certs exist, SSL is not ready yet
        assert srv._ssl_enabled() is False
        ds._ensure_certs()
        assert (tmp_path / "config" / "certs" / "jarvis.key").exists()
        assert (tmp_path / "config" / "certs" / "jarvis.crt").exists()
        assert srv._ssl_enabled() is True
        assert srv.get_url().startswith("https://")
        assert srv.get_url().endswith(f":{ds.SECURE_PORT}")


def test_windows_firewall_rules_use_private_profile():
    src = Path(ds.__file__).read_text(encoding="utf-8")
    assert src.count("profile=private") >= 2
