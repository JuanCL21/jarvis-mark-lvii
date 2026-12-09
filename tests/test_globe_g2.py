"""Tests for G2: /globe static bundle, zero CDN, auto-login next open-redirect guard,
loopback-only 60s key, and GLOBO button in JARVIS CONTROLS drawer."""
from __future__ import annotations

import json
import urllib.parse
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from dashboard import server as ds

GLOBE_DIR = ds.BASE_DIR / "dashboard" / "static" / "globe"


def test_g2_globe_assets_local_no_cdn_and_complete_names():
    for rel in (
        "index.html",
        "globe.css",
        "globe.js",
        "LICENSES.md",
        "vendor/three.module.min.js",
        "vendor/OrbitControls.js",
        "vendor/THREE_LICENSE.txt",
        "data/countries-110m.json",
        "data/names_es.json",
        "textures/earth_day_2048.jpg",
        "textures/earth_night_2048.jpg",
    ):
        assert (GLOBE_DIR / rel).is_file(), f"Missing G2 asset: {rel}"

    # Day texture <= 600 KB
    assert (GLOBE_DIR / "textures" / "earth_day_2048.jpg").stat().st_size <= 600 * 1024

    # No external CDN URLs in frontend code
    for fn in ("index.html", "globe.css", "globe.js"):
        txt = (GLOBE_DIR / fn).read_text(encoding="utf-8")
        assert "https://" not in txt and "http://" not in txt, f"Found external URL in {fn}"

    # Every geometry in countries-110m.json maps to names_es.json
    topo = json.loads((GLOBE_DIR / "data" / "countries-110m.json").read_text(encoding="utf-8"))
    names = json.loads((GLOBE_DIR / "data" / "names_es.json").read_text(encoding="utf-8"))
    for g in topo["objects"]["countries"]["geometries"]:
        k = str(g.get("id") or g.get("properties", {}).get("name", ""))
        assert k in names, f"Missing Spanish name entry for {k}"

    # Verify auth gate and window.__globeStats in globe.js
    js = (GLOBE_DIR / "globe.js").read_text(encoding="utf-8")
    assert "sessionStorage.getItem('jarvis_token')" in js
    assert "window.__globeStats" in js
    assert "innerHTML" not in js


def test_g2_globe_routes_and_path_traversal_protection():
    srv = ds.DashboardServer()
    client = TestClient(srv.app)

    r_page = client.get("/globe")
    assert r_page.status_code == 200
    assert "JARVIS — Globo de Inteligencia Mundial" in r_page.text

    r_js = client.get("/globe/globe.js")
    assert r_js.status_code == 200
    assert "javascript" in r_js.headers.get("content-type", "")

    r_tex = client.get("/globe/textures/earth_day_2048.jpg")
    assert r_tex.status_code == 200
    assert "image/jpeg" in r_tex.headers.get("content-type", "")

    for bad in ("../login.html", "..%5C..%5Cconfig%5Capi_keys.json", "C:secret.txt", "vendor/../../app.html"):
        r_bad = client.get(f"/globe/{bad}")
        assert r_bad.status_code in (400, 404), f"Expected rejection for {bad}, got {r_bad.status_code}"


def test_g2_auto_login_next_validation_and_loopback_only_key():
    srv = ds.DashboardServer()
    with patch.object(ds.DashboardServer, "_read_config", return_value={}):
        url = srv.make_globe_auto_login_url(expiry_secs=60)

    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    assert parsed.scheme == "http"
    assert parsed.hostname == "127.0.0.1"
    assert parsed.port == ds.PORT
    assert parsed.path == "/auto-login"
    assert qs["next"] == ["/globe"]
    key = qs["key"][0]
    assert len(key) == 8
    assert key in srv._loopback_keys

    # 1. Open redirect attempts must be rejected with 400 (even from loopback)
    loopback_client = TestClient(srv.app, client=("127.0.0.1", 51234))
    for evil in (
        "//evil.com",
        "https://evil.com/globe",
        "http://127.0.0.1:9999/x",
        "/\\evil.com",
        "javascript:alert(1)",
        "/globe@evil.com",
        "globe",
    ):
        r_evil = loopback_client.get("/auto-login", params={"key": key, "next": evil})
        assert r_evil.status_code == 400, f"Expected 400 for next={evil!r}, got {r_evil.status_code}"

    # 2. Non-loopback client cannot redeem a loopback_only key -> 403
    lan_client = TestClient(srv.app, client=("192.168.1.50", 51234))
    r_lan = lan_client.get("/auto-login", params={"key": key, "next": "/globe"})
    assert r_lan.status_code == 403
    assert key in srv._pending_keys  # still unused

    # 3. Loopback client redeems the key and gets redirected to "/globe"
    r_ok = loopback_client.get("/auto-login", params={"key": key, "next": "/globe"})
    assert r_ok.status_code == 200
    assert 'location.replace("/globe")' in r_ok.text

    # 4. One-time key cannot be reused
    r_reuse = loopback_client.get("/auto-login", params={"key": key, "next": "/globe"})
    assert r_reuse.status_code == 401

    # 5. Empty next defaults safely to "/"
    k2 = srv.new_key(expiry_secs=60)
    r_default = loopback_client.get("/auto-login", params={"key": k2})
    assert r_default.status_code == 200
    assert 'location.replace("/")' in r_default.text


def test_g2_controls_drawer_has_globe_button_and_opens_browser():
    win_src = (ds.BASE_DIR / "gui" / "window.py").read_text(encoding="utf-8")
    assert 'QPushButton("🌐  GLOBO")' in win_src
    assert "def _open_globe(self):" in win_src
    assert "self.on_globe_clicked" in win_src

    ui_src = (ds.BASE_DIR / "ui.py").read_text(encoding="utf-8")
    assert "def on_globe_clicked(self):" in ui_src

    main_src = (ds.BASE_DIR / "main.py").read_text(encoding="utf-8")
    assert "self.ui.on_globe_clicked  = self._make_globe_url" in main_src
    assert "make_globe_auto_login_url(expiry_secs=60)" in main_src
