# config/__init__.py
import json
import os
import platform
import shutil
import sys
from pathlib import Path

_CONFIG_PATH = Path(__file__).parent / "api_keys.json"


def _platform_os() -> str:
    """Detect the real host OS at runtime."""
    return {"Windows": "windows", "Darwin": "mac", "Linux": "linux"}.get(
        platform.system(), "linux"
    )


def get_config() -> dict:
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def get_os() -> str:
    """Returns the real runtime OS: 'windows' | 'mac' | 'linux'.

    Always trusts platform.system() so a config/api_keys.json migrated from
    another OS (e.g. Linux -> Windows) never routes actions to the wrong OS.
    """
    return _platform_os()


def is_windows() -> bool: return get_os() == "windows"
def is_mac()     -> bool: return get_os() == "mac"
def is_linux()   -> bool: return get_os() == "linux"


def get_user_data_dir(*parts: str, legacy_home_dir: str = ".jarvis") -> Path:
    """Return the cross-platform user data directory.

    - Windows: %APPDATA%\\Jarvis (or JARVIS_DATA_DIR if set)
    - Linux/macOS: ~/.jarvis (or custom legacy_home_dir)
    If running on Windows and legacy data exists under ~/<legacy_home_dir>,
    migrates missing files non-destructively without deleting originals.
    """
    custom = os.environ.get("JARVIS_DATA_DIR", "").strip()
    if custom:
        base = Path(custom).expanduser()
    elif sys.platform == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        base = Path(appdata) / "Jarvis"
    else:
        base = Path.home() / legacy_home_dir

    target = base.joinpath(*parts) if parts else base
    target.mkdir(parents=True, exist_ok=True)

    if sys.platform == "win32" and legacy_home_dir:
        legacy = Path.home() / legacy_home_dir
        legacy_sub = legacy.joinpath(*parts) if parts else legacy
        if legacy_sub.exists() and legacy_sub.is_dir():
            try:
                for src in legacy_sub.rglob("*"):
                    rel = src.relative_to(legacy_sub)
                    dst = target / rel
                    if src.is_dir():
                        dst.mkdir(parents=True, exist_ok=True)
                    elif not dst.exists():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst)
            except Exception:
                pass
    return target
