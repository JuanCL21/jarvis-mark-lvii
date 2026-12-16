"""core/single_instance.py — Single-instance guard for JARVIS Mark-LVII.

Prevents launching a second JARVIS process (which would collide on the dashboard
port and fight over the microphone).
- Windows: named session mutex (`CreateMutexW`)
- Linux / POSIX: `fcntl.flock` lock file in `$XDG_RUNTIME_DIR/jarvis-<uid>.lock`
  (fallback `/tmp/jarvis-<uid>.lock`)
- Desktop IPC (optional): Qt `QLocalServer` when a `QCoreApplication` is active
  so a second desktop launch brings the existing window to the foreground.
  Works cleanly in `--headless` mode without importing `PyQt6`.
"""
from __future__ import annotations

import errno
import getpass
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional


def default_server_name() -> str:
    try:
        user = getpass.getuser() or "default"
    except Exception:
        user = "default"
    safe_user = re.sub(r"[^A-Za-z0-9_-]+", "_", user)
    return f"jarvis-mark-lvii-{safe_user}"


def posix_lock_path(server_name: str | None = None) -> Path:
    """Return `$XDG_RUNTIME_DIR/jarvis-<uid>.lock` or `/tmp/jarvis-<uid>.lock`."""
    uid_part = ""
    getuid = getattr(os, "getuid", None)
    if callable(getuid):
        try:
            uid_part = str(getuid())
        except Exception:
            uid_part = ""
    if not uid_part:
        try:
            uid_part = re.sub(r"[^A-Za-z0-9_-]+", "_", getpass.getuser() or "default")
        except Exception:
            uid_part = "default"

    suffix = ""
    base_default = default_server_name()
    if server_name and server_name != base_default:
        safe_srv = re.sub(r"[^A-Za-z0-9_-]+", "_", server_name)
        suffix = f"-{safe_srv}"

    xdg_rt = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_rt:
        rt_dir = Path(xdg_rt)
        if rt_dir.is_dir() and os.access(rt_dir, os.W_OK):
            return rt_dir / f"jarvis-{uid_part}{suffix}.lock"
    return Path("/tmp") / f"jarvis-{uid_part}{suffix}.lock"


def _acquire_win32_mutex(name: str) -> tuple[int | None, bool]:
    """Create a per-session Windows named mutex. Returns `(handle, already_exists)`."""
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


def _acquire_posix_flock(lock_path: Path) -> tuple[Any, bool]:
    """Acquire non-blocking POSIX `fcntl.flock`. Returns `(file_obj, already_exists)`."""
    if sys.platform == "win32":
        return None, False
    try:
        import fcntl
    except ImportError:
        return None, False

    fh = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        fh = os.fdopen(fd, "r+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                fh.close()
                return None, True
            raise
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
        except Exception:
            pass
        return fh, False
    except Exception:
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        return None, False


def _release_posix_flock(fh: Any, lock_path: Optional[Path]) -> None:
    if fh is None:
        return
    try:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass
    if lock_path is not None:
        try:
            lock_path.unlink(missing_ok=True)
        except Exception:
            pass


def _qt_network_if_active():
    """Return `(QLocalServer, QLocalSocket)` only when a Qt application is active."""
    if "PyQt6" not in sys.modules:
        return None, None
    try:
        from PyQt6.QtCore import QCoreApplication
        if QCoreApplication.instance() is None:
            return None, None
        from PyQt6.QtNetwork import QLocalServer, QLocalSocket
        return QLocalServer, QLocalSocket
    except Exception:
        return None, None


def signal_existing_instance(server_name: str, payload: bytes = b"SHOW\n", timeout_ms: int = 400) -> bool:
    """Try to connect to an already-running QLocalServer and send a wake command."""
    _QLocalServer, QLocalSocket = _qt_network_if_active()
    if QLocalSocket is None:
        return False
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


class SingleInstanceGuard:
    """Owns the single-instance lock and optional Qt IPC listener."""

    def __init__(self, server_name: str | None = None, parent: Any = None, lock_path: Path | None = None):
        self.server_name = server_name or default_server_name()
        self._parent = parent
        self._mutex_handle: int | None = None
        self._lock_path: Optional[Path] = lock_path
        self._flock_fh: Any = None
        self._server: Any = None
        self._on_activate: Optional[Callable[[], None]] = None

    def acquire(self) -> bool:
        """Attempt to become the primary instance."""
        if sys.platform == "win32":
            handle, already_exists = _acquire_win32_mutex(self.server_name)
            if already_exists:
                _release_win32_mutex(handle)
                self._signal_with_retry()
                return False
            self._mutex_handle = handle
        else:
            lpath = self._lock_path or posix_lock_path(self.server_name)
            self._lock_path = lpath
            fh, already_exists = _acquire_posix_flock(lpath)
            if already_exists:
                self._signal_with_retry()
                return False
            self._flock_fh = fh

        if signal_existing_instance(self.server_name, timeout_ms=250):
            self._release_os_locks()
            return False

        QLocalServer, _QLocalSocket = _qt_network_if_active()
        if QLocalServer is None:
            return True

        QLocalServer.removeServer(self.server_name)
        server = QLocalServer(self._parent)
        if not server.listen(self.server_name):
            if signal_existing_instance(self.server_name, timeout_ms=300):
                self._release_os_locks()
                return False
            return True

        server.newConnection.connect(self._handle_connection)
        self._server = server
        return True

    def _signal_with_retry(self) -> None:
        if _qt_network_if_active()[1] is None:
            return
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if signal_existing_instance(self.server_name):
                return
            time.sleep(0.1)

    def _release_os_locks(self) -> None:
        _release_win32_mutex(self._mutex_handle)
        self._mutex_handle = None
        _release_posix_flock(self._flock_fh, self._lock_path)
        self._flock_fh = None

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
        QLocalServer, _ = _qt_network_if_active()
        if QLocalServer is not None:
            try:
                QLocalServer.removeServer(self.server_name)
            except Exception:
                pass
        self._release_os_locks()
