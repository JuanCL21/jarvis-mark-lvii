"""Shared pytest fixtures and safety guards for JARVIS Mark-LVII tests.

Never touches the user's real memory/long_term.json or config/api_keys.json.
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REAL_LONG_TERM = ROOT / "memory" / "long_term.json"


def _sha256(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="session")
def qapp():
    """Keep a single QApplication alive for the whole pytest session."""
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(scope="session", autouse=True)
def guard_real_long_term_memory():
    """Verify the test suite never mutates the user's real long_term.json."""
    before = _sha256(REAL_LONG_TERM)
    yield
    after = _sha256(REAL_LONG_TERM)
    assert before == after, "SAFETY VIOLATION: tests modified real memory/long_term.json!"
