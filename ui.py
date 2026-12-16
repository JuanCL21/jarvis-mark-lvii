"""ui.py — the entry point to the HUD (Desktop PyQt6 + Headless server mode).

Mark LVII moved the Qt implementation into the gui/ package. This file keeps
JarvisUI — the object main.py builds in desktop mode — plus HeadlessUI for
`--headless` / no-DISPLAY Linux servers (which never imports PyQt6.QtWidgets),
and re-exports every name ui.py has ever defined when running in desktop mode.
"""
from __future__ import annotations

import json
import math
import os
import platform
import random
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

import psutil

# Before any Qt import: Qt's video backend prints signed stream URLs otherwise.
os.environ.setdefault("QT_LOGGING_RULES", "qt.multimedia.*=false")


def is_headless_requested(
    argv: list[str] | None = None,
    env: dict[str, str] | None = None,
    platform_str: str | None = None,
) -> bool:
    """Return True when `--headless` / `JARVIS_HEADLESS=1` is set, or on Linux with no DISPLAY/WAYLAND_DISPLAY."""
    args = sys.argv[1:] if argv is None else list(argv)
    environ = os.environ if env is None else env
    plat = sys.platform if platform_str is None else platform_str

    if "--headless" in args:
        return True
    if str(environ.get("JARVIS_HEADLESS", "")).strip().lower() in ("1", "true", "yes", "on"):
        return True
    if plat not in ("win32", "darwin"):
        has_x11 = bool(str(environ.get("DISPLAY") or "").strip())
        has_wayland = bool(str(environ.get("WAYLAND_DISPLAY") or "").strip())
        if not has_x11 and not has_wayland:
            return True
    return False


class _HeadlessRootShim:
    def __init__(self) -> None:
        self._stop_ev = threading.Event()
        self._relaunch_on_exit = False

    def mainloop(self) -> None:
        try:
            while not self._stop_ev.wait(0.5):
                pass
        except KeyboardInterrupt:
            pass

    def stop(self) -> None:
        self._stop_ev.set()

    def protocol(self, *_: Any) -> None:
        pass


class _HeadlessWinShim:
    def __init__(self, assistant_name: str = "JARVIS") -> None:
        self._ready = True
        self._assistant_name = assistant_name


class HeadlessUI:
    """Minimal non-Qt UI adapter implementing the public JarvisUI contract.

    Never imports PyQt6. Confirmations fail closed (raises RuntimeError so
    core.confirm returns outcome.ask without executing irreversible actions).
    """

    headless = True

    def __init__(self, face_path: str = "", size: Any = None) -> None:
        try:
            from memory.config_manager import get_assistant_name
            name = get_assistant_name()
        except Exception:
            name = "JARVIS"

        self._muted = False
        self.state = "IDLE"
        self._logs: list[str] = []
        self._log_lock = threading.Lock()
        self._win = _HeadlessWinShim(name)
        self.root = _HeadlessRootShim()

        # Public callbacks wired by JarvisLive
        self.on_text_command = None
        self.on_remote_clicked = None
        self.on_globe_clicked = None
        self.on_interrupt = None
        self.on_voice_change = None
        self.on_audio_device_change = None
        self.get_plugins = None
        self.get_plugin_settings = None
        self.on_wake_toggle = None
        self.on_wake_manual = None
        self.on_wake_install = None
        self.wake_get_state = None
        self.wake_is_ready = None
        self.ptt_hold = None
        self.on_push_to_talk = None
        self.request_say = None
        self.run_tool = None
        self.tool_catalog = None

    @property
    def muted(self) -> bool:
        return self._muted

    @muted.setter
    def muted(self, v: bool) -> None:
        self._muted = bool(v)

    @property
    def current_file(self) -> str | None:
        return None

    @property
    def assistant_name(self) -> str:
        return self._win._assistant_name

    def bring_to_front(self) -> None:
        pass

    def show_confirm(self, title: str, detail: str) -> None:
        """Fail-closed in headless mode: no human HUD banner exists to approve."""
        self.write_log(f"SYS: [HEADLESS CONFIRM BLOCKED] {title} — {detail}")
        raise RuntimeError("Headless mode: interactive confirmation unavailable (fail-closed)")

    def hide_confirm(self) -> None:
        pass

    def set_audio_level(self, level: float) -> None:
        pass

    def glance(self, dx: float, dy: float, hold: float = 1.1) -> None:
        pass

    def push_visemes(self, frames: Any, hop: float, at: float) -> None:
        pass

    def notify_phone_connected(self) -> None:
        self.write_log("SYS: Phone dashboard client connected.")

    def set_state(self, state: str) -> None:
        self.state = str(state or "")

    def write_log(self, text: str) -> None:
        msg = str(text or "")
        with self._log_lock:
            self._logs.append(msg)
            if len(self._logs) > 200:
                self._logs = self._logs[-200:]
        try:
            from core.log import get_logger
            get_logger("headless_ui").info("%s", msg)
        except Exception:
            print(msg)

    def recent_logs(self) -> list[str]:
        with self._log_lock:
            return list(self._logs)

    def wait_for_api_key(self, timeout_s: Optional[float] = None) -> bool:
        """Return True once an API key or local provider is configured."""
        start = time.monotonic()
        announced = False
        while True:
            try:
                from memory.config_manager import get_provider_mode, is_configured
                if is_configured() or get_provider_mode() != "gemini":
                    self._win._ready = True
                    return True
            except Exception:
                pass
            if not announced:
                self.write_log(
                    "SYS: Waiting for GEMINI_API_KEY in .env / config/api_keys.json (or non-gemini provider)."
                )
                announced = True
            if timeout_s is not None and (time.monotonic() - start) >= timeout_s:
                return False
            time.sleep(0.5)

    def show_content(self, title: str, text: str) -> None:
        self.write_log(f"[{str(title)[:48]}] {str(text)[:240]}")

    def show_code_job(self, job: dict) -> None:
        pass

    def show_quiz(self, topic: str, questions: Any, grade: Any = None) -> None:
        pass

    def hide_quiz(self) -> None:
        pass

    def show_review(self, title: str, summary: str, findings: Any, unclear: Any = None) -> None:
        self.write_log(f"[REVIEW {title}] {summary[:200]}")

    def prompt_reconfig(self) -> None:
        self.write_log("ERR: Invalid API key in headless mode — update GEMINI_API_KEY in .env or api_keys.json.")

    def show_camera_frame(self, img_bytes: bytes) -> None:
        pass

    def show_video(self, source: str, title: str = "", muted: bool = True, audio_source: str = "") -> None:
        pass

    def show_image(self, path: str, title: str = "") -> None:
        pass

    def stop_video(self) -> None:
        pass

    def set_video_muted(self, muted: bool) -> None:
        pass

    def video_is_playing(self) -> bool:
        return False

    def seek_video(self, seconds: float, relative: bool = True) -> None:
        pass

    def pause_video(self, paused: bool = True) -> None:
        pass

    def video_state(self) -> dict:
        return {}

    def start_camera_stream(self) -> None:
        pass

    def stop_camera_stream(self) -> None:
        pass

    def start_speaking(self) -> None:
        self.set_state("SPEAKING")

    def stop_speaking(self) -> None:
        if not self.muted:
            self.set_state("LISTENING")


_GUI_LOADED = False


def _load_gui_exports() -> None:
    """Import PyQt6 and gui.* compatibility symbols on demand (skipped in headless mode)."""
    global _GUI_LOADED
    if _GUI_LOADED:
        return
    from PyQt6.QtWidgets import QApplication as _QApp
    from gui import hud as _gui_hud
    from gui import metrics as _gui_metrics
    from gui import overlays as _gui_overlays
    from gui import providers_panel as _gui_providers_panel
    from gui import theme as _gui_theme
    from gui import widgets as _gui_widgets
    from gui import window as _gui_window
    from gui.window import MainWindow as _MainWindow

    globals()["QApplication"] = _QApp
    globals()["MainWindow"] = _MainWindow
    for _mod in (
        _gui_theme,
        _gui_metrics,
        _gui_hud,
        _gui_widgets,
        _gui_overlays,
        _gui_providers_panel,
        _gui_window,
    ):
        for _name, _value in vars(_mod).items():
            if not _name.startswith("__") and _name not in globals():
                globals()[_name] = _value
    _GUI_LOADED = True


if not is_headless_requested():
    _load_gui_exports()


def __getattr__(name: str) -> Any:
    if not _GUI_LOADED and not name.startswith("__"):
        _load_gui_exports()
        if name in globals():
            return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _RootShim:
    def __init__(self, app: Any):
        self._app = app

    def mainloop(self):
        self._app.exec()

    def protocol(self, *_):
        pass


def _auto_ui_scale() -> float:
    """A scale for the interface from the primary screen's usable height (Windows only)."""
    if sys.platform != "win32":
        return 1.0
    try:
        import ctypes
        user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
        hdc = user32.GetDC(0)
        try:
            physical_h = gdi32.GetDeviceCaps(hdc, 117)      # DESKTOPVERTRES
        finally:
            user32.ReleaseDC(0, hdc)
        percent = ctypes.windll.shcore.GetScaleFactorForDevice(0) or 100
        logical_h = physical_h * 100.0 / percent
    except Exception:
        return 1.0
    return max(1.0, min(2.0, round(logical_h / 900.0 * 20) / 20))


def _apply_ui_scale() -> None:
    """Set Qt's global scale factor. Must run before QApplication exists."""
    _load_gui_exports()
    from PyQt6.QtWidgets import QApplication
    if QApplication.instance() is not None or os.environ.get("QT_SCALE_FACTOR"):
        return
    try:
        from memory.config_manager import get_ui_scale
        scale = get_ui_scale() or _auto_ui_scale()
    except Exception:
        scale = _auto_ui_scale()
    if abs(scale - 1.0) > 0.01:
        os.environ["QT_SCALE_FACTOR"] = f"{scale:.2f}"


class JarvisUI:
    headless = False

    def __init__(self, face_path: str, size=None):
        _load_gui_exports()
        from PyQt6.QtWidgets import QApplication
        from gui.window import MainWindow

        _apply_ui_scale()
        self._app = QApplication.instance() or QApplication(sys.argv)
        self._app.setStyle("Fusion")
        self._win = MainWindow(face_path)
        self.root = _RootShim(self._app)
        self._win.show()

    @property
    def muted(self) -> bool:
        return self._win._muted

    @muted.setter
    def muted(self, v: bool):
        if v != self._win._muted:
            self._win._toggle_mute()

    @property
    def current_file(self) -> str | None:
        return self._win._drop_zone.current_file()

    def bring_to_front(self) -> None:
        self._win.bring_to_front()

    @property
    def on_text_command(self):
        return self._win.on_text_command

    @on_text_command.setter
    def on_text_command(self, cb):
        self._win.on_text_command = cb

    @property
    def on_remote_clicked(self):
        return self._win.on_remote_clicked

    @on_remote_clicked.setter
    def on_remote_clicked(self, cb):
        self._win.on_remote_clicked = cb

    @property
    def on_globe_clicked(self):
        return self._win.on_globe_clicked

    @on_globe_clicked.setter
    def on_globe_clicked(self, cb):
        self._win.on_globe_clicked = cb

    @property
    def on_interrupt(self):
        return self._win.on_interrupt

    @on_interrupt.setter
    def on_interrupt(self, cb):
        self._win.on_interrupt = cb

    @property
    def on_voice_change(self):
        return self._win.on_voice_change

    @on_voice_change.setter
    def on_voice_change(self, cb):
        self._win.on_voice_change = cb

    @property
    def on_audio_device_change(self):
        return self._win.on_audio_device_change

    @on_audio_device_change.setter
    def on_audio_device_change(self, cb):
        self._win.on_audio_device_change = cb

    def show_confirm(self, title: str, detail: str) -> None:
        self._win._confirm_sig.emit(str(title)[:120], str(detail)[:300])

    def hide_confirm(self) -> None:
        self._win._confirm_hide_sig.emit()

    @property
    def get_plugins(self):
        return self._win.get_plugins

    @get_plugins.setter
    def get_plugins(self, cb):
        self._win.get_plugins = cb

    @property
    def get_plugin_settings(self):
        return self._win.get_plugin_settings

    @get_plugin_settings.setter
    def get_plugin_settings(self, cb):
        self._win.get_plugin_settings = cb

    @property
    def on_wake_toggle(self):
        return self._win.on_wake_toggle

    @on_wake_toggle.setter
    def on_wake_toggle(self, cb):
        self._win.on_wake_toggle = cb

    @property
    def on_wake_manual(self):
        return self._win.on_wake_manual

    @on_wake_manual.setter
    def on_wake_manual(self, cb):
        self._win.on_wake_manual = cb

    @property
    def wake_get_state(self):
        return self._win.wake_get_state

    @wake_get_state.setter
    def wake_get_state(self, cb):
        self._win.wake_get_state = cb

    def set_audio_level(self, level: float) -> None:
        try:
            self._win.hud.set_audio_level(level)
        except Exception:
            pass

    def glance(self, dx: float, dy: float, hold: float = 1.1) -> None:
        try:
            self._win.hud.glance(dx, dy, hold)
        except Exception:
            pass

    @property
    def ptt_hold(self):
        return self._win.ptt_hold

    @ptt_hold.setter
    def ptt_hold(self, cb):
        self._win.ptt_hold = cb

    @property
    def on_push_to_talk(self):
        return self._win.on_push_to_talk

    @on_push_to_talk.setter
    def on_push_to_talk(self, cb):
        self._win.on_push_to_talk = cb

    def push_visemes(self, frames, hop: float, at: float) -> None:
        try:
            self._win.hud.push_visemes(frames, hop, at)
        except Exception:
            pass

    def notify_phone_connected(self) -> None:
        self._win.notify_phone_connected()

    def set_state(self, state: str):
        self._win._state_sig.emit(state)

    def write_log(self, text: str):
        self._win._log_sig.emit(text)

    def wait_for_api_key(self):
        while not self._win._ready:
            time.sleep(0.1)

    def show_content(self, title: str, text: str):
        self._win._content_sig.emit(title[:48], text[:4000])

    def show_code_job(self, job: dict) -> None:
        self._win._codejob_sig.emit(dict(job))

    def show_quiz(self, topic: str, questions, grade=None) -> None:
        self._win._quiz_sig.emit(str(topic or ""), list(questions or []), grade)

    def hide_quiz(self) -> None:
        self._win._quiz_hide_sig.emit()

    def show_review(self, title: str, summary: str, findings, unclear=None) -> None:
        self._win._review_sig.emit(str(title or ""), str(summary or ""),
                                   list(findings or []), list(unclear or []))

    def prompt_reconfig(self):
        self._win._ready = False
        self._win._reconfig_sig.emit()

    def show_camera_frame(self, img_bytes: bytes):
        self._win._camera_sig.emit(img_bytes)

    def show_video(self, source: str, title: str = "", muted: bool = True,
                   audio_source: str = "") -> None:
        self._win._video_open_sig.emit(str(source or ""), str(title or ""),
                                       bool(muted), str(audio_source or ""))

    def show_image(self, path: str, title: str = "") -> None:
        self._win._image_open_sig.emit(str(path or ""), str(title or ""))

    def stop_video(self) -> None:
        self._win._video_close_sig.emit()

    def set_video_muted(self, muted: bool) -> None:
        self._win._video_mute_sig.emit(bool(muted))

    def video_is_playing(self) -> bool:
        return bool(self._win.video_is_playing())

    def seek_video(self, seconds: float, relative: bool = True) -> None:
        self._win._video_seek_sig.emit(float(seconds), bool(relative))

    def pause_video(self, paused: bool = True) -> None:
        self._win._video_pause_sig.emit(bool(paused))

    def video_state(self) -> dict:
        try:
            return dict(self._win.video_state())
        except Exception:
            return {}

    def start_camera_stream(self) -> None:
        self._win.start_camera_stream()

    def stop_camera_stream(self) -> None:
        self._win.stop_camera_stream()

    @property
    def assistant_name(self) -> str:
        return self._win._assistant_name

    def start_speaking(self):
        self.set_state("SPEAKING")

    def stop_speaking(self):
        if not self.muted:
            self.set_state("LISTENING")
