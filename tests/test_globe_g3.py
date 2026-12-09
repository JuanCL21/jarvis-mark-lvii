"""Tests for G3: InstancedMesh layers, local 4x3 SVG flags, full country panel,
NFD search + collapsible country list, TTS, security (no innerHTML / no CDN)."""
from __future__ import annotations

import json
from fastapi.testclient import TestClient

from dashboard import server as ds

GLOBE_DIR = ds.BASE_DIR / "dashboard" / "static" / "globe"


def test_g3_static_assets_security_and_flags_svg_route():
    for rel in ("index.html", "globe.css", "globe.js", "layers.js", "flags/FLAG_ICONS_LICENSE.txt"):
        assert (GLOBE_DIR / rel).is_file(), f"Missing G3 asset: {rel}"

    # Zero CDN URLs and zero innerHTML across all G3 frontend files
    for fn in ("index.html", "globe.css", "globe.js", "layers.js"):
        txt = (GLOBE_DIR / fn).read_text(encoding="utf-8")
        assert "https://" not in txt and "http://" not in txt, f"External URL found in {fn}"
        assert "innerHTML" not in txt, f"innerHTML found in {fn}"

    # Every unique ISO2 in names_es.json has a local minified 4x3 SVG flag
    names = json.loads((GLOBE_DIR / "data" / "names_es.json").read_text(encoding="utf-8"))
    iso2s = sorted({v["iso2"].lower() for v in names.values() if v.get("iso2")})
    for code in iso2s:
        svg_path = GLOBE_DIR / "flags" / f"{code}.svg"
        assert svg_path.is_file(), f"Missing SVG flag for {code}"

    # Route serves SVG flags with image/svg+xml
    srv = ds.DashboardServer()
    client = TestClient(srv.app)
    r_co = client.get("/globe/flags/co.svg")
    assert r_co.status_code == 200
    assert "image/svg+xml" in r_co.headers.get("content-type", "")
    assert "<svg" in r_co.text

    r_layers_js = client.get("/globe/layers.js")
    assert r_layers_js.status_code == 200
    assert "javascript" in r_layers_js.headers.get("content-type", "")


def test_g3_ui_controls_instanced_layers_abort_and_tts():
    html = (GLOBE_DIR / "index.html").read_text(encoding="utf-8")
    js = (GLOBE_DIR / "globe.js").read_text(encoding="utf-8")
    layers_js = (GLOBE_DIR / "layers.js").read_text(encoding="utf-8")

    # Required G3 UI controls & attribution
    for elem_id in (
        'id="country-search"',
        'id="search-dropdown"',
        'id="toggle-quakes"',
        'id="toggle-disasters"',
        'id="quakes-stale"',
        'id="disasters-stale"',
        'id="countries-panel"',
        'id="countries-list"',
        'id="btn-native-news"',
        'id="btn-speak-news"',
        'id="marker-tooltip"',
        'id="marker-card"',
    ):
        assert elem_id in html, f"Missing UI element {elem_id}"

    for attr_src in ("USGS", "EMSC", "GDACS", "Google News", "World Bank", "Open ER-API", "NASA", "Natural Earth"):
        assert attr_src in html, f"Missing attribution for {attr_src}"

    # InstancedMesh layers + capacity growth 1.5x + 6 disaster icon types
    assert "new THREE.InstancedMesh" in layers_js
    assert "Math.ceil(valid.length * 1.5)" in layers_js
    for code in ("EQ", "TC", "FL", "VO", "WF", "DR"):
        assert f"{code}:" in layers_js

    # AbortController, native=1, rel="noopener noreferrer", SpeechSynthesis es-*, NFD
    assert "new AbortController()" in js
    assert "?native=1" in js
    assert "noopener noreferrer" in js
    assert "SpeechSynthesisUtterance" in js
    assert "normalize('NFD')" in js
