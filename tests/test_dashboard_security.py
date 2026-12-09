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


# ─────────────────────────────────────────────────────────────────────────────
#  A1.8 — Dashboard hardening (LAN encryption, uploads sandbox, WS revoke, device TTL/throttle)
# ─────────────────────────────────────────────────────────────────────────────

def _make_encrypted(session_key: str, plaintext: str) -> str:
    import base64
    import os
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = ds._derive_key(session_key)
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, plaintext.encode("utf-8"), None)
    return base64.b64encode(iv + ct).decode("ascii")


def test_a1_8_lan_rejects_plaintext_commands_in_http_and_ws():
    srv = ds.DashboardServer()
    pair_key = srv.new_key(expiry_secs=60)
    client = TestClient(srv.app)
    tok = client.post("/login", json={"pin": pair_key}).json()["token"]
    headers = {"Authorization": f"Bearer {tok}"}

    with patch.object(ds.DashboardServer, "_read_config", return_value={"dashboard_lan": True}):
        # Plaintext rejected over HTTP
        r_plain = client.post("/api/command", json={"text": "hello"}, headers=headers)
        assert r_plain.status_code == 400
        assert srv._command_queue.empty()

        # Encrypted accepted over HTTP
        enc = _make_encrypted(pair_key, "hola cifrado")
        r_enc = client.post("/api/command", json={"enc": enc}, headers=headers)
        assert r_enc.status_code == 200
        assert srv._command_queue.get_nowait() == "hola cifrado"

        # Plaintext rejected over /ws, encrypted accepted over /ws
        with client.websocket_connect(f"/ws?token={tok}") as ws:
            # Consume initial history replay ("Remote connection established.")
            _ = ws.receive_json()
            ws.send_json({"type": "command", "text": "plain ws"})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert srv._command_queue.empty()

            ws.send_json({"type": "command", "enc": _make_encrypted(pair_key, "ws cifrado")})
        assert srv._command_queue.get_nowait() == "ws cifrado"


def test_a1_8_uploads_endpoint_blocks_traversal_colons_and_escape(tmp_path):
    srv = ds.DashboardServer()
    srv._uploads_dir = tmp_path / "uploads"
    srv._uploads_dir.mkdir(parents=True)
    ok_file = srv._uploads_dir / "report.txt"
    ok_file.write_text("hello uploads", encoding="utf-8")

    pair_key = srv.new_key(expiry_secs=60)
    client = TestClient(srv.app)
    tok = client.post("/login", json={"pin": pair_key}).json()["token"]

    # Valid file works
    r_ok = client.get(f"/uploads/report.txt?token={tok}")
    assert r_ok.status_code == 200
    assert r_ok.text == "hello uploads"

    # Blocked patterns: colon (drive/ADS), traversal
    for bad in ("C:secret.txt", "report.txt:stream", "..report.txt", "..%5Csecret.txt"):
        r = client.get(f"/uploads/{bad}?token={tok}")
        assert r.status_code in (400, 404), f"Expected rejection for {bad}, got {r.status_code}"


def test_a1_8_revoke_devices_closes_revoked_websockets():
    import asyncio
    from unittest.mock import AsyncMock

    srv = ds.DashboardServer()
    k1 = srv.new_key(expiry_secs=60)
    k2 = srv.new_key(expiry_secs=60)
    client = TestClient(srv.app)
    tok_admin = client.post("/login", json={"pin": k1}).json()["token"]
    tok_other = client.post("/login", json={"pin": k2}).json()["token"]

    ws_admin = AsyncMock()
    ws_other_cmd = AsyncMock()
    ws_other_audio = AsyncMock()

    srv._clients.update({ws_admin, ws_other_cmd})
    srv._ws_tokens[ws_admin] = tok_admin
    srv._ws_tokens[ws_other_cmd] = tok_other
    srv._audio_clients[ws_other_audio] = tok_other

    r = client.post("/api/revoke-devices", headers={"Authorization": f"Bearer {tok_admin}"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["ws_closed"] == 2

    ws_other_cmd.close.assert_awaited_once_with(code=4001)
    ws_other_audio.close.assert_awaited_once_with(code=4001)
    ws_admin.close.assert_not_awaited()
    assert ws_admin in srv._ws_tokens
    assert ws_other_cmd not in srv._ws_tokens
    assert ws_other_audio not in srv._audio_clients


def test_a1_8_device_login_throttles_and_expires_after_30_days():
    import time

    srv = ds.DashboardServer()
    client = TestClient(srv.app)

    # Valid fresh device token works
    srv._device_sessions["fresh_tok"] = {
        "session_key": "ABCD1234",
        "issued_at": time.time(),
    }
    r_ok = client.post("/api/device-login", json={"device_token": "fresh_tok"})
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True

    # Expired (>30 days) device token is rejected and removed
    srv._device_sessions["old_tok"] = {
        "session_key": "ABCD1234",
        "issued_at": time.time() - (31 * 86400),
    }
    r_exp = client.post("/api/device-login", json={"device_token": "old_tok"})
    assert r_exp.status_code == 401
    assert "old_tok" not in srv._device_sessions

    # Brute-force attempts trigger _Throttle (429 on 7th failure; 1 already recorded from old_tok)
    statuses = [
        client.post("/api/device-login", json={"device_token": f"bad_{i}"}).status_code
        for i in range(6)
    ]
    assert statuses[:5] == [401] * 5
    assert statuses[5] == 429


# ─────────────────────────────────────────────────────────────────────────────
#  AJ7 — dashboard/static/app.html strictly sends "enc" & shows HTTPS error
# ─────────────────────────────────────────────────────────────────────────────

def test_aj7_app_html_requires_encryption_and_shows_visible_error():
    html = (ds.BASE_DIR / "dashboard" / "static" / "app.html").read_text(encoding="utf-8")

    # Visible error element and exact Spanish message when crypto.subtle / encryption fails
    assert 'id="enc-error"' in html
    assert "No se puede cifrar: abre el panel por HTTPS" in html

    # No plaintext command fallback anywhere in app.html
    assert "{ text: txt }" not in html
    assert "body: JSON.stringify({ enc })" in html
    assert "ws.send(JSON.stringify({ type: 'command', enc }))" in html
    assert "await _encryptOrError(txt)" in html


# ─────────────────────────────────────────────────────────────────────────────
#  AJ9 — dashboard/static/login.html key length matches DashboardServer.new_key()
# ─────────────────────────────────────────────────────────────────────────────

def test_aj9_login_html_key_length_matches_new_key():
    import re

    srv = ds.DashboardServer()
    expected_len = len(srv.new_key(expiry_secs=60))
    assert expected_len == 8

    html = (ds.BASE_DIR / "dashboard" / "static" / "login.html").read_text(encoding="utf-8")

    m_max = re.search(r'id="key"[^>]*maxlength="(\d+)"', html)
    assert m_max is not None
    assert int(m_max.group(1)) == expected_len

    m_auto = re.search(r"inp\.value\.length\s*===\s*(\d+)", html)
    assert m_auto is not None
    assert int(m_auto.group(1)) == expected_len

    m_min = re.search(r"key\.length\s*<\s*(\d+)", html)
    assert m_min is not None
    assert int(m_min.group(1)) == expected_len

