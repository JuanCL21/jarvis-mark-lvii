"""Tests for core/single_instance.py (QLocalServer + Windows mutex)."""
from __future__ import annotations

import secrets

from PyQt6.QtWidgets import QApplication

from core.single_instance import SingleInstanceGuard


def _ensure_qapp():
    return QApplication.instance() or QApplication([])


def test_single_instance_blocks_second_and_triggers_activate():
    app = _ensure_qapp()
    name = f"jarvis-test-inst-{secrets.token_hex(6)}"

    activated = []
    first = SingleInstanceGuard(server_name=name)
    second = SingleInstanceGuard(server_name=name)
    try:
        assert first.acquire() is True
        first.set_activate_callback(lambda: activated.append(True))

        # Second instance must detect the first, signal it, and return False
        assert second.acquire() is False
        app.processEvents()
        assert activated == [True]
    finally:
        second.release()
        first.release()

    # After release, a new instance can acquire the lock again
    third = SingleInstanceGuard(server_name=name)
    try:
        assert third.acquire() is True
    finally:
        third.release()
