"""core/autostart.py — Cross-platform user-level auto-start (no admin privileges).

- Windows: creates/removes `JARVIS.lnk` inside the user's Startup folder
  (`%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup`), pointing to
  `run.ps1` with `-WindowStyle Hidden` and `config\\jarvis.ico`. Never creates
  privileged scheduled tasks.
- macOS: ~/Library/LaunchAgents/com.jarvis.assistant.plist
- Linux: ~/.config/autostart/jarvis.desktop
"""
from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path

SHORTCUT_NAME = "JARVIS.lnk"


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def windows_startup_dir() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _startup_shortcut_path(startup_dir: Path | None = None) -> Path:
    return (Path(startup_dir) if startup_dir is not None else windows_startup_dir()) / SHORTCUT_NAME


def _cleanup_legacy_windows_registry() -> None:
    """Remove any older HKCU Run\\JARVIS_AI registry entry left by earlier versions."""
    if platform.system() != "Windows":
        return
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_ALL_ACCESS,
        ) as reg:
            try:
                winreg.DeleteValue(reg, "JARVIS_AI")
            except FileNotFoundError:
                pass
    except Exception:
        pass


def _create_windows_lnk(lnk_path: Path, target: str, arguments: str, workdir: str, icon: str) -> None:
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    # Prefer COM via pywin32 (instant, no subprocess); fall back to PowerShell WScript.Shell.
    try:
        import win32com.client  # type: ignore
        shell = win32com.client.Dispatch("WScript.Shell")
        sc = shell.CreateShortcut(str(lnk_path))
        sc.TargetPath = target
        sc.Arguments = arguments
        sc.WorkingDirectory = workdir
        sc.WindowStyle = 7  # Minimized / hidden
        if icon:
            sc.IconLocation = icon
        sc.Description = "JARVIS Mark-LVII"
        sc.Save()
        if lnk_path.exists():
            return
    except Exception:
        pass

    def _ps_esc(s: str) -> str:
        return s.replace("'", "''")

    ps_cmd = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{_ps_esc(str(lnk_path))}'); "
        f"$sc.TargetPath = '{_ps_esc(target)}'; "
        f"$sc.Arguments = '{_ps_esc(arguments)}'; "
        f"$sc.WorkingDirectory = '{_ps_esc(workdir)}'; "
        "$sc.WindowStyle = 7; "
        f"$sc.IconLocation = '{_ps_esc(icon)}'; "
        "$sc.Description = 'JARVIS Mark-LVII'; "
        "$sc.Save()"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=10, creationflags=creationflags,
    )
    if res.returncode != 0 or not lnk_path.exists():
        raise RuntimeError(res.stderr.strip() or f"Failed to create Startup shortcut at {lnk_path}")


def is_enabled(startup_dir: Path | None = None) -> bool:
    """Return True if user-level auto-start is currently enabled."""
    try:
        os_name = platform.system()
        if os_name == "Windows":
            return _startup_shortcut_path(startup_dir).exists()
        if os_name == "Darwin":
            return (Path.home() / "Library" / "LaunchAgents" / "com.jarvis.assistant.plist").exists()
        return (Path.home() / ".config" / "autostart" / "jarvis.desktop").exists()
    except Exception:
        return False


def set_enabled(
    enabled: bool,
    *,
    root: Path | None = None,
    startup_dir: Path | None = None,
    assistant_name: str = "JARVIS",
) -> bool:
    """Enable or disable user-level auto-start and return the resulting state."""
    base = Path(root) if root is not None else project_root()
    os_name = platform.system()

    if os_name == "Windows":
        lnk = _startup_shortcut_path(startup_dir)
        # Always clear legacy registry key so Startup folder is the single source of truth
        if startup_dir is None:
            _cleanup_legacy_windows_registry()
        if not enabled:
            lnk.unlink(missing_ok=True)
            return False
        run_ps1 = base / "run.ps1"
        ico = base / "config" / "jarvis.ico"
        ps_exe = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
        if not Path(ps_exe).exists():
            ps_exe = "powershell.exe"
        args = f'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{run_ps1}"'
        _create_windows_lnk(
            lnk_path=lnk,
            target=ps_exe,
            arguments=args,
            workdir=str(base),
            icon=str(ico) if ico.exists() else f"{ps_exe},0",
        )
        return True

    script = str(base / "main.py")
    if os_name == "Darwin":
        plist_dir = Path.home() / "Library" / "LaunchAgents"
        plist_dir.mkdir(parents=True, exist_ok=True)
        plist = plist_dir / "com.jarvis.assistant.plist"
        if not enabled:
            plist.unlink(missing_ok=True)
            return False
        plist.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            '  <key>Label</key><string>com.jarvis.assistant</string>\n'
            '  <key>ProgramArguments</key><array>\n'
            f'    <string>{sys.executable}</string>\n'
            f'    <string>{script}</string>\n'
            '  </array>\n'
            '  <key>RunAtLoad</key><true/>\n'
            '</dict></plist>\n',
            encoding="utf-8",
        )
        return True

    desk_dir = Path.home() / ".config" / "autostart"
    desk_dir.mkdir(parents=True, exist_ok=True)
    desk = desk_dir / "jarvis.desktop"
    if not enabled:
        desk.unlink(missing_ok=True)
        return False
    desk.write_text(
        "[Desktop Entry]\n"
        f"Name={assistant_name}\n"
        f"Exec={sys.executable} {script}\n"
        "Type=Application\nTerminal=false\n"
        "X-GNOME-Autostart-enabled=true\n",
        encoding="utf-8",
    )
    return True
