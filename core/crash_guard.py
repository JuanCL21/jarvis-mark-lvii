"""core/crash_guard.py — Global sys.excepthook & threading.excepthook guard (E2).

In PyQt6, an unhandled Python exception inside a Qt slot calls sys.excepthook and
aborts the process unless a custom hook catches it. This module installs both
sys.excepthook and threading.excepthook so a button/overlay error NEVER closes JARVIS:
  - Logs the full traceback to jarvis.log.
  - Records a failed entry in acciones_YYYY-MM-DD.jsonl.
  - Shows a non-blocking HUD notice: "Algo falló al abrir <opción>. JARVIS sigue funcionando."
  - Deduplicates repeated identical errors within 60 seconds so a burst (>3/min)
    produces only a single HUD notice.
"""
from __future__ import annotations

import logging
import sys
import threading
import time
import traceback
from collections import defaultdict
from typing import Callable

_LOCK = threading.Lock()
_UI_NOTIFY: Callable[[str], None] | None = None
_RECENT_ERRORS: dict[tuple[str, str, str], list[float]] = defaultdict(list)
_NOTIFIED_AT: dict[tuple[str, str, str], float] = {}
_WINDOW_SECS = 60.0

_FRIENDLY_OPTIONS = {
    "_open_phone_alerts": "Avisos al celular",
    "_open_identity_editor": "Identidad (SOUL / USER)",
    "_open_add_person": "Agregar persona",
    "_open_globe": "Globo",
    "_open_providers": "Proveedores",
    "_open_plugins": "Plugins",
    "_open_routines": "Rutinas",
    "_open_voice_settings": "Voz",
    "_open_remote": "Control remoto",
    "_open_audio_settings": "Audio",
    "_open_settings": "Configuración",
    "_preview_home_mode": "Vista Hogar",
    "_open_visible_panels": "Paneles visibles",
}


def set_ui_notifier(callback: Callable[[str], None] | None) -> None:
    """Bind or unbind the non-blocking HUD notice callback."""
    global _UI_NOTIFY
    with _LOCK:
        _UI_NOTIFY = callback


def reset_rate_limit_state() -> None:
    """Clear deduplication history (used by tests)."""
    with _LOCK:
        _RECENT_ERRORS.clear()
        _NOTIFIED_AT.clear()


def _extract_option_label(tb) -> tuple[str, str]:
    """Return (raw_func_name, friendly_label) from the deepest relevant frame."""
    func_name = "esta opción"
    try:
        frames = traceback.extract_tb(tb)
        for frame in reversed(frames):
            if frame.name in _FRIENDLY_OPTIONS:
                return frame.name, _FRIENDLY_OPTIONS[frame.name]
        if frames:
            func_name = frames[-1].name or "esta opción"
    except Exception:
        pass
    friendly = _FRIENDLY_OPTIONS.get(func_name, func_name if func_name != "<module>" else "esta opción")
    return func_name, friendly


def _should_notify(sig: tuple[str, str, str], now: float) -> bool:
    """Return True if a HUD notice should be shown for this error signature.

    Rate limit: if the same error repeats within 60 s (e.g. >3 times in 1 min),
    only a single notice is shown per 60-second window.
    """
    with _LOCK:
        cutoff = now - _WINDOW_SECS
        hist = [ts for ts in _RECENT_ERRORS[sig] if ts >= cutoff]
        hist.append(now)
        _RECENT_ERRORS[sig] = hist

        last_shown = _NOTIFIED_AT.get(sig, 0.0)
        if last_shown >= cutoff:
            return False
        _NOTIFIED_AT[sig] = now
        return True


def handle_exception(
    exc_type,
    exc_value,
    exc_tb,
    *,
    thread_name: str = "MainThread",
    now: float | None = None,
) -> None:
    """Central handler for unhandled exceptions in Qt slots and worker threads."""
    if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
        sys.__excepthook__(exc_type, exc_value, exc_tb)
        return

    ts = time.monotonic() if now is None else float(now)
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    raw_fn, friendly = _extract_option_label(exc_tb)
    sig = (exc_type.__name__, str(exc_value)[:120], raw_fn)

    # 1) Full traceback into jarvis.log
    try:
        logging.getLogger("jarvis.crash").error(
            "Unhandled exception in %s (%s):\n%s",
            thread_name,
            raw_fn,
            tb_text,
        )
    except Exception:
        pass

    # 2) Audit record in acciones_YYYY-MM-DD.jsonl
    try:
        from core.log import log_action

        log_action(
            tool="ui_exception",
            args={"action": raw_fn, "thread": thread_name, "error": f"{exc_type.__name__}: {str(exc_value)[:100]}"},
            result=f"failed: {exc_type.__name__}",
            duration_ms=0,
        )
    except Exception:
        pass

    # 3) Non-blocking HUD notice (deduplicated per 60 s window)
    if _should_notify(sig, ts):
        notice = f"SYS: Algo falló al abrir {friendly}. JARVIS sigue funcionando."
        with _LOCK:
            cb = _UI_NOTIFY
        if cb is not None:
            try:
                cb(notice)
            except Exception:
                pass


def _sys_hook(exc_type, exc_value, exc_tb) -> None:
    handle_exception(exc_type, exc_value, exc_tb, thread_name="MainThread")


def _thread_hook(args: threading.ExceptHookArgs) -> None:
    tname = getattr(getattr(args, "thread", None), "name", "WorkerThread") or "WorkerThread"
    handle_exception(
        args.exc_type,
        args.exc_value,
        args.exc_traceback,
        thread_name=tname,
    )


def install_exception_hooks(ui_notify: Callable[[str], None] | None = None) -> None:
    """Install sys.excepthook and threading.excepthook globally."""
    if ui_notify is not None:
        set_ui_notifier(ui_notify)
    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook
