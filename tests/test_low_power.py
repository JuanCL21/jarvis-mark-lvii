"""Tests for low-power mode when MainWindow is minimized or hidden."""
from __future__ import annotations

from PyQt6.QtCore import Qt

from gui.hud import HudCanvas
from gui.window import MainWindow


def test_hud_canvas_pause_and_resume(qapp):
    hud = HudCanvas("face.png")
    try:
        assert hud.is_paused is False
        assert hud._tmr.isActive() is True

        hud.set_paused(True)
        assert hud.is_paused is True
        assert hud._tmr.isActive() is False

        hud.set_paused(False)
        assert hud.is_paused is False
        assert hud._tmr.isActive() is True
    finally:
        hud.close()


def test_main_window_low_power_on_hide_and_minimize(qapp):
    win = MainWindow("face.png")
    try:
        win.show()
        qapp.processEvents()
        assert win._low_power is False
        assert win.hud.is_paused is False
        assert win._metric_tmr.interval() == 2000
        assert win._clock_tmr.isActive() is True

        # Hide (like minimizing to tray) -> low power activates
        win.hide()
        qapp.processEvents()
        assert win._low_power is True
        assert win.hud.is_paused is True
        assert win._drop_zone._anim_tmr.isActive() is False
        assert win._metric_tmr.interval() == 5000
        assert win._tasks_tmr.interval() == 5000
        assert win._clock_tmr.isActive() is False

        # Show -> full power resumes immediately
        win.show()
        qapp.processEvents()
        assert win._low_power is False
        assert win.hud.is_paused is False
        assert win._metric_tmr.interval() == 2000
        assert win._clock_tmr.isActive() is True

        # Minimize -> low power activates
        win.setWindowState(win.windowState() | Qt.WindowState.WindowMinimized)
        qapp.processEvents()
        assert win._low_power is True
        assert win.hud.is_paused is True
        assert win._metric_tmr.interval() == 5000
    finally:
        if getattr(win, "_tray", None) is not None:
            win._tray.hide()
        win.hud._tmr.stop()
        win._metric_tmr.stop()
        win._clock_tmr.stop()
        win._tasks_tmr.stop()
        win._drop_zone._anim_tmr.stop()
        win.deleteLater()
        qapp.processEvents()
