"""tests/test_gui_smoke.py — Automated GUI smoke test for all SETUP & CONTROLS buttons and overlays (E3).

Discovers all QPushButton children automatically via findChildren(QPushButton) so any
newly added button in SETUP or CONTROLS is covered without updating this test.
Fails immediately if any exception hits sys.excepthook / threading.excepthook or if
MainWindow stops existing. Never touches real user config or opens real browsers.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import traceback
from pathlib import Path

from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QInputDialog, QMessageBox, QPushButton, QWidget

from config import paths
from core import profiles
from memory import config_manager

_QAPP_REF = None


def _ensure_app() -> QApplication:
    global _QAPP_REF
    if _QAPP_REF is None:
        _QAPP_REF = QApplication.instance() or QApplication([])
    return _QAPP_REF


def _pump(app: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        app.processEvents()


def test_e3_gui_smoke_all_setup_and_controls_buttons(tmp_path, monkeypatch):
    # Isolate ALL config and user data so real settings are never touched
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "api_keys.json"
    cfg_file.write_text(
        json.dumps({"gemini_api_key": "AIzaSySmokeTestKey1234567890", "hud_style": "default"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_manager, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(config_manager, "CONFIG_FILE", cfg_file)
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "appdata"))
    monkeypatch.setenv("JARVIS_CACHE_DIR", str(tmp_path / "cache"))

    # Create a clean technical profile in isolated appdata
    profiles.create_profile("smoke_tech", "Smoke Tech", ui_mode="tecnico")
    paths.set_active_profile("smoke_tech")

    # Stub external side effects & blocking modal dialogs
    opened_urls: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url, *a, **kw: opened_urls.append(str(url)) or True)
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **kw: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **kw: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **kw: QMessageBox.StandardButton.No))
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **kw: ("", False)))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a, **kw: ("", "")))
    monkeypatch.setattr(QDialog, "exec", lambda self: int(QDialog.DialogCode.Rejected))

    # Avoid real OS registry/autostart mutations, real audio hardware probing, or real network ntfy sends
    import gui.overlays as _ov_mod
    import core.audio_devices as _ad_mod

    monkeypatch.setattr(_ov_mod, "_send_ntfy_test", lambda *a, **kw: (True, "ok"), raising=False)
    monkeypatch.setattr(_ad_mod, "list_devices", lambda kind="input": [f"Sim {kind} 1"])
    monkeypatch.setattr(_ad_mod, "get_output_volume", lambda _dev="": 50)

    app = _ensure_app()
    captured_errors: list[str] = []
    old_sys = sys.excepthook
    old_thr = threading.excepthook

    def _cap_sys(et, ev, tb):
        captured_errors.append("".join(traceback.format_exception(et, ev, tb)))

    def _cap_thr(args):
        captured_errors.append("".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)))

    sys.excepthook = _cap_sys
    threading.excepthook = _cap_thr

    win = None
    try:
        from gui.window import MainWindow

        win = MainWindow("face.png")
        # Wire simulated callbacks so every drawer button exercises its real code path
        win.on_remote_clicked = lambda: (
            "http://127.0.0.1:8000",
            "TESTKEY8",
            "http://127.0.0.1:8000/auto-login?key=TESTKEY8",
            "127.0.0.1:8000",
            "",
        )
        win.on_globe_clicked = lambda: "http://127.0.0.1:8000/auto-login?key=TESTKEY8&next=/globe"
        win.on_text_command = lambda _t: None
        win.on_mic_toggled = lambda _m: None
        win.on_wake_toggled = lambda _w: None
        win.on_brief_toggled = lambda _b: None
        win.on_close_to_tray_toggled = lambda _c: None
        win.get_plugins = lambda: []
        win.get_plugin_settings = lambda: []
        win._toggle_autostart = lambda: None  # never touch Windows Registry in test

        win.show()
        _pump(app)

        cw = win.centralWidget()
        baseline_children = set(cw.findChildren(QWidget))

        clicked_buttons: list[str] = []
        opened_overlays: list[str] = []

        drawers = [
            ("SETUP", getattr(win, "_quick_drawer", None), lambda: win._toggle_drawer(True)),
            ("CONTROLS", getattr(win, "_ctrl_drawer", None), lambda: win._toggle_controls(True)),
        ]

        for drawer_name, drawer_widget, open_fn in drawers:
            assert drawer_widget is not None, f"Missing {drawer_name} drawer"
            buttons = drawer_widget.findChildren(QPushButton)
            assert len(buttons) > 0, f"No QPushButton found in {drawer_name} drawer"

            for btn in buttons:
                label = " ".join((btn.text() or btn.objectName() or "<unnamed>").split())
                # Skip destructive/exit/restart buttons if any
                low = label.lower()
                if any(skip in low for skip in ("quit", "exit", "salir", "restart", "reiniciar")):
                    continue

                open_fn()
                _pump(app, 2)
                import time as _time
                t0 = _time.monotonic()
                btn.click()
                _pump(app, 5)
                dt = _time.monotonic() - t0
                assert dt < 2.0, f"UI freeze ({dt:.2f}s) on {drawer_name}:{label}"
                clicked_buttons.append(f"{drawer_name}:{label}")

                # Check window is still alive
                assert win.isVisible(), f"MainWindow disappeared after clicking {drawer_name}:{label}"

                # Detect any newly opened overlay widgets inside centralWidget
                new_overlays = [
                    w for w in cw.findChildren(QWidget)
                    if w not in baseline_children
                    and w.parent() is cw
                    and w.isVisible()
                ]
                for ov in new_overlays:
                    ov_name = ov.__class__.__name__
                    opened_overlays.append(ov_name)
                    # Exercise safe close / cancel / save buttons inside the overlay
                    ov_btns = ov.findChildren(QPushButton)
                    close_btn = None
                    for ob in ov_btns:
                        otxt = " ".join((ob.text() or "").split()).lower()
                        if any(k in otxt for k in ("cancel", "cerrar", "close", "✕", "×")):
                            close_btn = ob
                            break
                    if close_btn is not None:
                        close_btn.click()
                        _pump(app, 3)
                    if ov.isVisible():
                        if hasattr(ov, "_do_close"):
                            ov._do_close()
                        else:
                            ov.close()
                        _pump(app, 3)

        assert len(clicked_buttons) >= 10, f"Expected >=10 drawer buttons clicked, got {clicked_buttons}"
        assert len(opened_overlays) >= 4, f"Expected >=4 overlays opened, got {opened_overlays}"
        assert captured_errors == [], "Unhandled GUI exceptions:\n" + "\n---\n".join(captured_errors)

        # If HomeView (B2) exists on this branch, smoke-test its buttons too
        if hasattr(win, "_home_view") and win._home_view is not None:
            hv = win._home_view
            for hb in hv.findChildren(QPushButton):
                hb.click()
                _pump(app, 2)
            assert captured_errors == [], "Unhandled HomeView exceptions:\n" + "\n---\n".join(captured_errors)
    finally:
        if win is not None:
            try:
                win._real_quit = True
                win.close()
                _pump(app, 3)
            except Exception:
                pass
        sys.excepthook = old_sys
        threading.excepthook = old_thr
        paths.set_active_profile("juan")
