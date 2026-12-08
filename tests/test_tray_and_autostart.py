"""Tests for gui/tray.py, close_to_tray config, and core/autostart.py."""
from __future__ import annotations

import json
import platform
from unittest.mock import patch

from PyQt6.QtGui import QCloseEvent

from core import autostart
from gui.tray import JarvisTray, build_muted_icon
from gui.window import MainWindow
from memory import config_manager as cm


def test_autostart_windows_startup_folder_shortcut(tmp_path, monkeypatch):
    if platform.system() != "Windows":
        return
    startup_dir = tmp_path / "Startup"
    assert autostart.is_enabled(startup_dir=startup_dir) is False

    enabled = autostart.set_enabled(True, startup_dir=startup_dir)
    assert enabled is True
    lnk = startup_dir / autostart.SHORTCUT_NAME
    assert lnk.exists() and lnk.stat().st_size > 0
    assert autostart.is_enabled(startup_dir=startup_dir) is True

    # Verify the .lnk targets powershell.exe and invokes run.ps1
    import win32com.client
    sc = win32com.client.Dispatch("WScript.Shell").CreateShortcut(str(lnk))
    assert "powershell" in sc.TargetPath.lower()
    assert "run.ps1" in sc.Arguments.lower()
    assert "-windowstyle hidden" in sc.Arguments.lower()

    disabled = autostart.set_enabled(False, startup_dir=startup_dir)
    assert disabled is False
    assert not lnk.exists()
    assert autostart.is_enabled(startup_dir=startup_dir) is False


def test_close_to_tray_defaults_true_and_persists(tmp_path, monkeypatch):
    cfg = tmp_path / "api_keys.json"
    cfg.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setattr(cm, "CONFIG_FILE", cfg)
    monkeypatch.setattr(cm, "CONFIG_DIR", tmp_path)

    assert cm.get_close_to_tray() is True
    cm.save_close_to_tray(False)
    assert cm.get_close_to_tray() is False
    cm.save_close_to_tray(True)
    assert cm.get_close_to_tray() is True


def test_jarvis_tray_menu_and_mute_icon_toggle(qapp):
    events = []
    tray = JarvisTray(
        on_toggle_visibility=lambda: events.append("toggle_vis"),
        on_toggle_mute=lambda: events.append("toggle_mute"),
        on_open_dashboard=lambda: events.append("dashboard"),
        on_quit=lambda: events.append("quit"),
    )
    try:
        # Muted icon renders cleanly regardless of tray availability
        muted_ico = build_muted_icon(tray._active_icon)
        assert not muted_ico.isNull()

        if tray.available:
            assert tray._act_show is not None
            assert tray._act_mute is not None
            assert tray._act_dash is not None
            assert tray._act_quit is not None

            tray.set_muted(True)
            assert "Activar" in tray._act_mute.text()
            tray.set_muted(False)
            assert "Silenciar" in tray._act_mute.text()

            tray.set_window_visible(False)
            assert "Mostrar" in tray._act_show.text()
            tray.set_window_visible(True)
            assert "Ocultar" in tray._act_show.text()
    finally:
        tray.hide()


def test_mainwindow_close_event_minimizes_to_tray_by_default_and_real_quit_exits(qapp, tmp_path, monkeypatch):
    cfg = tmp_path / "api_keys.json"
    cfg.write_text(json.dumps({"close_to_tray": True}), encoding="utf-8")
    monkeypatch.setattr(cm, "CONFIG_FILE", cfg)
    monkeypatch.setattr(cm, "CONFIG_DIR", tmp_path)

    win = MainWindow("face.png")
    try:
        win.show()
        qapp.processEvents()
        if win._tray is not None and win._tray.available:
            with patch.object(win._tray, "notify_minimized_once"):
                ev = QCloseEvent()
                win.closeEvent(ev)
                assert ev.isAccepted() is False
                assert win.isVisible() is False
                assert win._low_power is True

            # Real quit (from tray 'Salir') must accept close and call app.quit
            with patch.object(qapp, "quit") as mock_quit:
                win._real_quit = True
                ev2 = QCloseEvent()
                win.closeEvent(ev2)
                assert ev2.isAccepted() is True
                mock_quit.assert_called_once()
    finally:
        if win._tray is not None:
            win._tray.hide()
        win.hud._tmr.stop()
        win._metric_tmr.stop()
        win._clock_tmr.stop()
        win._tasks_tmr.stop()
        win._drop_zone._anim_tmr.stop()
        win.deleteLater()
        qapp.processEvents()
