"""config/paths.py — Single source of truth for JARVIS data, profile, and cache paths (B1.1).

Separates:
- Per-person data:   %APPDATA%\\Jarvis\\profiles\\<id>\\
                     {profile.json, USER.md, SOUL.md (optional), long_term.json,
                      routines.json, tasks/, backups/, logs/, alerted.json, pending_session.json}
- Shared public cache (non-personal):
                     %LOCALAPPDATA%\\Jarvis\\cache\\ (e.g. world_cache/)
- Shared install config (API keys, providers, dashboard, projects_dir, allowed_roots):
                     <repo>/config/api_keys.json, <repo>/config/SOUL.md
"""
from __future__ import annotations

import getpass
import os
import re
import sys
import threading
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SAFE_PID_RE = re.compile(r"[^a-z0-9_-]+")

_PROFILE_LOCK = threading.Lock()
_ACTIVE_PROFILE_ID: str | None = None


def repo_root() -> Path:
    return _REPO_ROOT


def install_config_dir() -> Path:
    return _REPO_ROOT / "config"


def sanitize_profile_id(raw: str | None) -> str:
    cleaned = _SAFE_PID_RE.sub("_", str(raw or "").strip().lower()).strip("_-")
    return cleaned or "default"


def default_windows_profile_id() -> str:
    """Derive default profile ID from the current OS username (e.g. 'Juan' -> 'juan')."""
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get("USERNAME") or os.environ.get("USER") or "default"
    return sanitize_profile_id(user)


def data_root() -> Path:
    """Return user data root (%APPDATA%\\Jarvis on Windows, XDG jarvis on Linux), honoring JARVIS_DATA_DIR."""
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / "Jarvis"
        return Path.home() / "AppData" / "Roaming" / "Jarvis"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if sys.platform == "darwin" and not xdg:
        return Path.home() / "Library" / "Application Support" / "Jarvis"
    return (Path(xdg) if xdg else (Path.home() / ".local" / "share")) / "jarvis"


def cache_dir() -> Path:
    """Return shared NON-personal cache dir (%LOCALAPPDATA%\\Jarvis\\cache on Windows, XDG jarvis on Linux)."""
    override = os.environ.get("JARVIS_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "").strip()
        if local:
            return Path(local) / "Jarvis" / "cache"
        return Path.home() / "AppData" / "Local" / "Jarvis" / "cache"
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if sys.platform == "darwin" and not xdg:
        return Path.home() / "Library" / "Caches" / "Jarvis"
    return (Path(xdg) if xdg else (Path.home() / ".cache")) / "jarvis"


def world_cache_dir() -> Path:
    """Shared public cache for World Intel feeds (non-personal)."""
    return cache_dir() / "world_cache"


def profiles_root() -> Path:
    return data_root() / "profiles"


def next_profile_path() -> Path:
    """One-shot handoff file (%APPDATA%\\Jarvis\\next_profile) for clean-restart profile switch (B1.8)."""
    return data_root() / "next_profile"


def active_profile_id() -> str:
    with _PROFILE_LOCK:
        if _ACTIVE_PROFILE_ID:
            return _ACTIVE_PROFILE_ID
    env_pid = os.environ.get("JARVIS_PROFILE", "").strip()
    if env_pid:
        return sanitize_profile_id(env_pid)
    return default_windows_profile_id()


def set_active_profile(pid: str | None) -> str:
    global _ACTIVE_PROFILE_ID
    with _PROFILE_LOCK:
        if pid is None or not str(pid).strip():
            _ACTIVE_PROFILE_ID = None
            return default_windows_profile_id()
        clean = sanitize_profile_id(pid)
        _ACTIVE_PROFILE_ID = clean
        return clean


def profile_dir(pid: str | None = None) -> Path:
    use_pid = sanitize_profile_id(pid) if pid else active_profile_id()
    return profiles_root() / use_pid


def profile_config_path(pid: str | None = None) -> Path:
    return profile_dir(pid) / "profile.json"


def user_md_path(pid: str | None = None) -> Path:
    return profile_dir(pid) / "USER.md"


def soul_override_path(pid: str | None = None) -> Path:
    return profile_dir(pid) / "SOUL.md"


def default_soul_path() -> Path:
    return install_config_dir() / "SOUL.md"


def memory_path(pid: str | None = None) -> Path:
    return profile_dir(pid) / "long_term.json"


def pending_session_path(pid: str | None = None) -> Path:
    return profile_dir(pid) / "pending_session.json"


def routines_path(pid: str | None = None) -> Path:
    return profile_dir(pid) / "routines.json"


def itinerario_cache_path(pid: str | None = None) -> Path:
    return profile_dir(pid) / "itinerario_cache.json"


def tasks_dir(pid: str | None = None) -> Path:
    return profile_dir(pid) / "tasks"


def backups_dir(pid: str | None = None) -> Path:
    return profile_dir(pid) / "backups"


def logs_dir(pid: str | None = None) -> Path:
    return profile_dir(pid) / "logs"


def alerted_path(pid: str | None = None) -> Path:
    return profile_dir(pid) / "alerted.json"


def identity_browser_profile_dir(pid: str | None = None) -> Path:
    """Per-profile persistent Chrome user-data dir shared by Discord Web and Google Meet."""
    return profile_dir(pid) / "identity_browser_profile"


def meet_browser_profile_dir(pid: str | None = None) -> Path:
    """Thin alias to identity_browser_profile_dir() so Meet and Discord Web share one profile."""
    return identity_browser_profile_dir(pid)
