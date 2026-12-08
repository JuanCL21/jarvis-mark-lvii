"""core/single_instance.py — Single-instance guard for JARVIS Mark-LVII.

Prevents launching a second JARVIS process (which would collide on the dashboard
port and fight over the microphone). Uses a Windows named mutex (when on win32)
plus a Qt QLocalServer IPC channel so a second launch signals the running
instance to restore and come to the foreground, then exits cleanly with code 0.
"""
from __future__ import annotations

import getpass
import re
import sys
import time
from typing import Callable, Optional

from PyQt6.QtCore import QObject
from PyQt6.QtNetwork import QLocalServer, QLocalSocket


def default_server_name() -> str:
    try:
        user = getpass.getuser() or "default"
    except Exception:
        user = "default"
    safe_user = re.sub(r"[^A-Za-z0-9_-]+", "_", user)
    return f"jarvis-mark-lvii-{safe_user}"


def _acquire_win32_mutex(name: str) -> tuple[int | None, bool]:
    """Create a per-session Windows named mutex.

    Returns `(handle, already_exists)`. On non-Windows returns `(None, False)`.
    """
    if sys.platform != "win32":
        return None, False
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateMutexW(None, False, f"Local\\{name}")
        err = ctypes.get_last_error()
        if not handle:
            return None, False
        already_exists = (err == 183)  # ERROR_ALREADY_EXISTS
        return int(handle), already_exists
    except Exception:
        return None, False


def _release_win32_mutex(handle: int | None) -> None:
    if not handle or sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        pass


def signal_existing_instance(server_name: str, payload: bytes = b"SHOW\n", timeout_ms: int = 400) -> bool:
    """Try to connect to an already-running QLocalServer and send a wake command."""
    sock = QLocalSocket()
    try:
        sock.connectToServer(server_name)
        if not sock.waitForConnected(timeout_ms):
            return False
        sock.write(payload)
        sock.flush()
        sock.waitForBytesWritten(timeout_ms)
        sock.disconnectFromServer()
        return True
    except Exception:
        return False
    finally:
        try:
            sock.abort()
        except Exception:
            pass


class SingleInstanceGuard(QObject):
    """Owns the single-instance lock and local IPC listener for the primary process."""

    def __init__(self, server_name: str | None = None, parent: QObject | None = None):
        super().__init__(parent)
        self.server_name = server_name or default_server_name()
        self._mutex_handle: int | None = None
        self._server: Optional[QLocalServer] = None
        self._on_activate: Optional[Callable[[], None]] = None

    def acquire(self) -> bool:
        """Attempt to become the primary instance.

        Returns True if this process now owns the instance lock, or False if
        another instance is already running (after signaling it to show itself).
        """
        handle, already_exists = _acquire_win32_mutex(self.server_name)
        if already_exists:
            # Another process holds the mutex — wait briefly for its server and signal it.
            _release_win32_mutex(handle)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if signal_existing_instance(self.server_name):
                    return False
                time.sleep(0.1)
            return False

        # Non-Windows (or mutex acquired): verify no live server is already listening.
        if signal_existing_instance(self.server_name, timeout_ms=250):
            _release_win32_mutex(handle)
            return False

        # Clear any stale socket left by a prior hard crash.
        QLocalServer.removeServer(self.server_name)

        server = QLocalServer(self)
        if not server.listen(self.server_name):
            # Another instance may have beaten us in a race; try signaling it.
            if signal_existing_instance(self.server_name, timeout_ms=300):
                _release_win32_mutex(handle)
                return False
            # If listen failed for an unrelated permission reason, fail open so
            # JARVIS can still start rather than refusing to launch forever.
            self._mutex_handle = handle
            return True

        server.newConnection.connect(self._handle_connection)
        self._server = server
        self._mutex_handle = handle
        return True

    def set_activate_callback(self, callback: Callable[[], None]) -> None:
        self._on_activate = callback

    def _handle_connection(self) -> None:
        if self._server is None:
            return
        while self._server.hasPendingConnections():
            conn = self._server.nextPendingConnection()
            if conn is None:
                continue
            try:
                conn.waitForReadyRead(200)
                _ = bytes(conn.readAll())
            except Exception:
                pass
            finally:
                try:
                    conn.disconnectFromServer()
                    conn.deleteLater()
                except Exception:
                    pass
            if self._on_activate is not None:
                try:
                    self._on_activate()
                except Exception as e:
                    print(f"[SingleInstance] activate callback error: {e}")

    def release(self) -> None:
        if self._server is not None:
            try:
                self._server.close()
            except Exception:
                pass
            self._server = None
        try:
            QLocalServer.removeServer(self.server_name)
        except Exception:
            pass
        _release_win32_mutex(self._mutex_handle)
        self._mutex_handle = None
