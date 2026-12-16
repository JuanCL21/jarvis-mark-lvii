"""Cross-platform unit tests simulating Linux Debian 13 (Desktop & Headless) on Windows."""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import patch

from config import paths
from core import confirm, single_instance
import ui

REPO_ROOT = Path(__file__).resolve().parent.parent

KNOWN_WIN32_ONLY_PACKAGES = {
    "comtypes",
    "pycaw",
    "winotify",
    "win10toast",
    "pywin32",
    "wmi",
    "pywinauto",
    "pygetwindow",
    "winshell",
    "pywinpty",
}


def test_requirements_marks_all_windows_only_dependencies():
    req_path = REPO_ROOT / "requirements.txt"
    assert req_path.is_file()
    for raw_line in req_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        pkg_part = line.split(";", 1)[0].strip()
        pkg_name = (
            pkg_part.split(">")[0]
            .split("<")[0]
            .split("=")[0]
            .split("[")[0]
            .strip()
            .lower()
        )
        if pkg_name in KNOWN_WIN32_ONLY_PACKAGES:
            assert (
                ";" in line and "sys_platform" in line and "win32" in line
            ), f"Windows-only dependency '{pkg_name}' lacks sys_platform == 'win32' marker: {raw_line}"


def test_run_sh_lf_line_endings_and_debian13_docs():
    run_sh = REPO_ROOT / "run.sh"
    docs_md = REPO_ROOT / "docs" / "INSTALL_DEBIAN13.md"
    assert run_sh.is_file()
    assert docs_md.is_file()

    raw = run_sh.read_bytes()
    assert b"\r\n" not in raw, "run.sh must use LF line endings, not CRLF"
    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "--python 3.11" in text
    assert ".local/share}/jarvis" in text

    doc_text = docs_md.read_text(encoding="utf-8")
    for pkg in ("libportaudio2", "ffmpeg", "libxcb-cursor0", "wireplumber", "libnotify-bin"):
        assert pkg in doc_text


def test_paths_xdg_resolution_on_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("JARVIS_DATA_DIR", raising=False)
    monkeypatch.delenv("JARVIS_CACHE_DIR", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)

    fake_home = tmp_path / "home_trixie"
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    assert paths.data_root() == fake_home / ".local" / "share" / "jarvis"
    assert paths.cache_dir() == fake_home / ".cache" / "jarvis"

    # Explicit XDG vars override default ~/.local/share and ~/.cache
    xdg_data = tmp_path / "xdg_data"
    xdg_cache = tmp_path / "xdg_cache"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg_cache))
    assert paths.data_root() == xdg_data / "jarvis"
    assert paths.cache_dir() == xdg_cache / "jarvis"

    # JARVIS_DATA_DIR / JARVIS_CACHE_DIR retain highest precedence
    override_data = tmp_path / "custom_data"
    override_cache = tmp_path / "custom_cache"
    monkeypatch.setenv("JARVIS_DATA_DIR", str(override_data))
    monkeypatch.setenv("JARVIS_CACHE_DIR", str(override_cache))
    assert paths.data_root() == override_data
    assert paths.cache_dir() == override_cache


def test_single_instance_posix_flock_simulation(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    rt_dir = tmp_path / "run_user_1000"
    rt_dir.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt_dir))
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)

    lpath = single_instance.posix_lock_path()
    assert lpath == rt_dir / "jarvis-1000.lock"

    # Fallback to /tmp when XDG_RUNTIME_DIR is unset
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert single_instance.posix_lock_path() == Path("/tmp") / "jarvis-1000.lock"

    # Simulate fcntl.flock locking behavior across two SingleInstanceGuard instances
    held_paths: set[str] = set()
    fd_to_path: dict[int, str] = {}
    orig_open = os.open

    def _tracked_open(p, flags, mode=0o777):
        fd = orig_open(p, flags, mode)
        fd_to_path[fd] = str(p)
        return fd

    fake_fcntl = types.ModuleType("fcntl")
    fake_fcntl.LOCK_EX = 2
    fake_fcntl.LOCK_NB = 4
    fake_fcntl.LOCK_UN = 8

    def _fake_flock(fd: int, op: int) -> None:
        key = fd_to_path.get(fd, str(fd))
        if op & fake_fcntl.LOCK_UN:
            held_paths.discard(key)
            return
        if key in held_paths:
            raise OSError(errno.EAGAIN, "Resource temporarily unavailable")
        held_paths.add(key)

    fake_fcntl.flock = _fake_flock
    monkeypatch.setattr(os, "open", _tracked_open)
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)
    monkeypatch.setattr(single_instance, "_qt_network_if_active", lambda: (None, None))

    lock_target = rt_dir / "jarvis-1000.lock"
    g1 = single_instance.SingleInstanceGuard(lock_path=lock_target)
    g2 = single_instance.SingleInstanceGuard(lock_path=lock_target)
    assert g1.acquire() is True
    assert lock_target.is_file()
    assert g2.acquire() is False

    g1.release()
    assert not lock_target.exists()
    assert g2.acquire() is True
    g2.release()


def test_linux_adapters_notify_send_wpctl_and_firewall(monkeypatch):
    from core.world_intel import alerts
    from dashboard import server as dash_server
    from plugins import _itinerario_wakeup as wakeup

    monkeypatch.setattr(sys, "platform", "linux")
    assert dash_server.blocking_firewall_rules() == []

    calls = []

    def _fake_run(cmd, **_kw):
        calls.append(list(cmd))
        res = types.SimpleNamespace(returncode=0, stdout="Volume: 0.55\n", stderr="")
        return res

    with (
        patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}" if name in ("notify-send", "wpctl") else None),
        patch("subprocess.run", side_effect=_fake_run),
    ):
        assert alerts.send_toast("Alerta", "Sismo M6.1") is True
        assert wakeup._set_windows_volume_scalar(0.65) is True

    assert any(c[0].endswith("notify-send") for c in calls)
    assert any(c[0].endswith("wpctl") and "0.65" in c for c in calls)


def test_headless_detection_and_public_contract():
    assert ui.is_headless_requested(argv=["--headless"], env={"DISPLAY": ":0"}, platform_str="win32") is True
    assert ui.is_headless_requested(argv=[], env={"JARVIS_HEADLESS": "1"}, platform_str="win32") is True
    assert ui.is_headless_requested(argv=[], env={}, platform_str="linux") is True
    assert ui.is_headless_requested(argv=[], env={"DISPLAY": ":0"}, platform_str="linux") is False
    assert ui.is_headless_requested(argv=[], env={"WAYLAND_DISPLAY": "wayland-0"}, platform_str="linux") is False

    h = ui.HeadlessUI()
    # Every public method/property of JarvisUI exists on HeadlessUI
    for attr in dir(ui.JarvisUI):
        if attr.startswith("_"):
            continue
        assert hasattr(h, attr), f"HeadlessUI missing public JarvisUI attribute '{attr}'"

    h.set_state("LISTENING")
    assert h.state == "LISTENING"
    h.write_log("headless smoke log")
    assert "headless smoke log" in h.recent_logs()

    # Fail-closed confirmation contract
    old_show, old_hide, old_log = confirm._show_cb, confirm._hide_cb, confirm._log_cb
    try:
        confirm.bind(show=h.show_confirm, hide=h.hide_confirm, log=h.write_log)
        ran = []
        ans = confirm.request("rm_test", "Delete", "rm -rf", lambda: (ran.append(True) or "done"))
        assert ran == []
        assert ans.startswith("status=ask action=rm_test ")
    finally:
        confirm.bind(old_show, old_hide, old_log)


def test_fresh_process_imports_without_win32_or_pyqt6(tmp_path):
    """Spawn a clean Python process simulating headless Linux without win32*/pycaw/winotify/PyQt6."""
    probe = r"""
import asyncio
import ctypes
import importlib
import os
import socket
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
import httpx
import numpy
import psutil

repo = Path(sys.argv[1])
sys.path.insert(0, str(repo))

# Block Windows-only packages AND PyQt6 + clear DISPLAY/WAYLAND_DISPLAY
blocked = [
    "winreg", "winsound",
    "win32api", "win32con", "win32gui", "win32event", "win32process",
    "win32com", "win32com.client", "pywintypes",
    "pycaw", "pycaw.pycaw", "comtypes", "comtypes.client",
    "winotify", "win10toast", "pywinauto", "wmi", "pygetwindow",
    "PyQt6", "PyQt6.QtCore", "PyQt6.QtGui", "PyQt6.QtWidgets", "PyQt6.QtNetwork",
]
for mod in blocked:
    sys.modules[mod] = None

sys.platform = "linux"
if not hasattr(os, "environb"):
    os.environb = {k.encode("utf-8", "surrogateescape"): v.encode("utf-8", "surrogateescape") for k, v in os.environ.items()}
if not hasattr(os, "getuid"):
    os.getuid = lambda: 1000
os.environ.pop("DISPLAY", None)
os.environ.pop("WAYLAND_DISPLAY", None)
os.environ["JARVIS_HEADLESS"] = "1"

for core_mod in ("config.paths", "core.log", "core.single_instance", "dashboard.server", "ui"):
    importlib.import_module(core_mod)

for py in sorted((repo / "actions").glob("*.py")):
    if not py.name.startswith("_"):
        importlib.import_module(f"actions.{py.stem}")

for py in sorted((repo / "plugins").glob("*.py")):
    if py.name not in ("__init__.py", "_template.py"):
        importlib.import_module(f"plugins.{py.stem}")

assert sys.modules.get("PyQt6.QtWidgets") is None
print("FRESH_LINUX_HEADLESS_IMPORTS_OK")
"""
    env = dict(os.environ)
    env["JARVIS_DATA_DIR"] = str(tmp_path / "data")
    env["JARVIS_CACHE_DIR"] = str(tmp_path / "cache")
    res = subprocess.run(
        [sys.executable, "-c", probe, str(REPO_ROOT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=45,
    )
    assert res.returncode == 0, f"Subprocess failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "FRESH_LINUX_HEADLESS_IMPORTS_OK" in res.stdout
