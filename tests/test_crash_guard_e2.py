"""Tests for E2 — global sys.excepthook & threading.excepthook crash guard."""
from __future__ import annotations

import sys
import threading

from PyQt6.QtWidgets import QApplication, QPushButton

from config import paths
from core import crash_guard, log as jlog

_QAPP_REF = None


def _app():
    global _QAPP_REF
    if _QAPP_REF is None:
        _QAPP_REF = QApplication.instance() or QApplication([])
    return _QAPP_REF


def test_e2_slot_exception_does_not_exit_logs_traceback_and_rate_limits(tmp_path, monkeypatch):
    app = _app()
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "appdata"))
    paths.set_active_profile("e2_test")
    jlog.setup_logging(profile_id="e2_test")
    crash_guard.reset_rate_limit_state()

    notices: list[str] = []
    old_sys = sys.excepthook
    old_thr = threading.excepthook
    try:
        crash_guard.install_exception_hooks(ui_notify=notices.append)

        btn = QPushButton("Boom")

        def _broken_slot():
            raise RuntimeError("boom_slot_e2_unique")

        btn.clicked.connect(_broken_slot)

        # Fire the broken slot 5 times inside 1 minute -> process survives and only 1 HUD notice is shown
        for _ in range(5):
            btn.click()
            app.processEvents()

        # Also verify threading.excepthook catches worker-thread crashes without dying
        def _broken_worker():
            raise ValueError("boom_worker_e2_unique")

        t = threading.Thread(target=_broken_worker, name="E2TestWorker")
        t.start()
        t.join(timeout=3.0)

        # Flush log handlers
        for h in list(jlog.logging.getLogger("jarvis").handlers):
            try:
                h.flush()
            except Exception:
                pass

        assert len(notices) == 2  # 1 deduplicated notice for the 5 slot errors + 1 for the worker error
        assert "JARVIS sigue funcionando." in notices[0]

        log_file = paths.logs_dir("e2_test") / "jarvis.log"
        assert log_file.is_file()
        log_text = log_file.read_text(encoding="utf-8")
        assert "boom_slot_e2_unique" in log_text
        assert "Traceback (most recent call last):" in log_text
        assert "boom_worker_e2_unique" in log_text

        # Audit jsonl also recorded the ui_exception
        audit_files = list(paths.logs_dir("e2_test").glob("acciones_*.jsonl"))
        assert len(audit_files) >= 1
        assert "ui_exception" in audit_files[0].read_text(encoding="utf-8")
    finally:
        sys.excepthook = old_sys
        threading.excepthook = old_thr
        crash_guard.set_ui_notifier(None)
        crash_guard.reset_rate_limit_state()
        paths.set_active_profile("juan")
