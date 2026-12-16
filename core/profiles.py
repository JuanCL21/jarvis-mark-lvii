"""core/profiles.py — Per-person profiles, PIN auth (PBKDF2), and safe legacy migration (B1.1/B1.2)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import paths

_PROFILE_IO_LOCK = threading.RLock()
_PBKDF2_ITERS = 200_000

# B1.2: Tool permission templates
HOGAR_ACTION_TOOLS: tuple[str, ...] = (
    "web_search",
    "world_intel",
    "reminder",
    "routines",
    "open_app",
    "video_player",
    "youtube_video",
    "weather_report",
    "computer_settings",
    "send_message",
    "background_tasks",
)

HOGAR_INLINE_TOOLS: tuple[str, ...] = (
    "save_memory",
    "recall_memory",
    "undo",
    "screen_process",
    "close_camera",
    "shutdown_jarvis",
)

HOGAR_TOOLS_ENABLED: list[str] = list(HOGAR_ACTION_TOOLS) + list(HOGAR_INLINE_TOOLS)

# Sub-action restrictions for "hogar" profile
HOGAR_BLOCKED_COMPUTER_SETTINGS_ACTIONS = frozenset({"restart", "shutdown", "toggle_wifi"})
HOGAR_ALLOWED_BACKGROUND_AGENTS = frozenset({"researcher"})

_PERSONAL_CONFIG_KEYS = (
    "assistant_language",
    "voice",
    "hud_style",
    "close_to_tray",
    "autostart",
    "quiet_hours",
    "world_alerts",
    "world_news_lang",
)


def default_profile_dict(pid: str, *, display_name: str = "", ui_mode: str = "tecnico") -> dict[str, Any]:
    clean_id = paths.sanitize_profile_id(pid)
    mode = "hogar" if str(ui_mode or "").strip().lower() == "hogar" else "tecnico"
    return {
        "id": clean_id,
        "display_name": display_name.strip() or clean_id.capitalize(),
        "user_name": display_name.strip() or clean_id.capitalize(),
        "assistant_language": "es",
        "voice": "ef_dora",
        "ui_mode": mode,
        "hud_style": "default",
        "close_to_tray": True,
        "autostart": False,
        "quiet_hours": "",
        "tools_enabled": list(HOGAR_TOOLS_ENABLED) if mode == "hogar" else None,
        "world_alerts": [],
        "ntfy": {
            "server": "https://ntfy.sh",
            "topic": "",
            "token": "",
        },
        "world_news_lang": "es-419",
        "pin_hash": "",
    }


def hash_pin(pin: str) -> str:
    """Hash a numeric/text PIN with PBKDF2-HMAC-SHA256 and a random 16-byte salt."""
    raw = str(pin or "").strip()
    if not raw:
        return ""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", raw.encode("utf-8"), salt, _PBKDF2_ITERS)
    return f"pbkdf2_sha256${_PBKDF2_ITERS}${salt.hex()}${dk.hex()}"


def verify_pin(pin: str, pin_hash: str | None) -> bool:
    """Constant-time verification of a PIN against a PBKDF2 hash."""
    stored = str(pin_hash or "").strip()
    if not stored:
        return True
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iters = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", str(pin or "").strip().encode("utf-8"), salt, iters)
    return hmac.compare_digest(dk, expected)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    tmp.write_text(payload, encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05)


def list_profiles() -> list[dict[str, Any]]:
    """Return all configured profiles sorted by display_name."""
    root = paths.profiles_root()
    if not root.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for sub in sorted(root.iterdir()):
        if not sub.is_dir():
            continue
        cfg = sub / "profile.json"
        if not cfg.is_file():
            continue
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                merged = default_profile_dict(
                    sub.name,
                    display_name=str(data.get("display_name") or sub.name.capitalize()),
                    ui_mode=str(data.get("ui_mode") or "tecnico"),
                )
                merged.update(data)
                merged["id"] = paths.sanitize_profile_id(str(merged.get("id") or sub.name))
                found.append(merged)
        except Exception:
            continue
    found.sort(key=lambda p: str(p.get("display_name") or p.get("id") or "").lower())
    return found


def load_profile(pid: str | None = None) -> dict[str, Any]:
    """Load profile.json for `pid` (or active profile), merging defaults."""
    use_pid = paths.sanitize_profile_id(pid) if pid else paths.active_profile_id()
    cfg_path = paths.profile_config_path(use_pid)
    with _PROFILE_IO_LOCK:
        if cfg_path.is_file():
            try:
                raw = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    base = default_profile_dict(
                        use_pid,
                        display_name=str(raw.get("display_name") or use_pid.capitalize()),
                        ui_mode=str(raw.get("ui_mode") or "tecnico"),
                    )
                    base.update(raw)
                    if not isinstance(base.get("ntfy"), dict):
                        base["ntfy"] = {"server": "https://ntfy.sh", "topic": "", "token": ""}
                    base["id"] = use_pid
                    return base
            except Exception:
                pass
    return default_profile_dict(use_pid)


def save_profile(profile: dict[str, Any], pid: str | None = None) -> dict[str, Any]:
    """Atomically save profile.json for `pid` (or active profile)."""
    use_pid = paths.sanitize_profile_id(pid or profile.get("id") or paths.active_profile_id())
    merged = default_profile_dict(
        use_pid,
        display_name=str(profile.get("display_name") or use_pid.capitalize()),
        ui_mode=str(profile.get("ui_mode") or "tecnico"),
    )
    merged.update(profile)
    merged["id"] = use_pid
    with _PROFILE_IO_LOCK:
        _atomic_write_json(paths.profile_config_path(use_pid), merged)
    return merged


def patch_profile(pid: str | None = None, **updates: Any) -> dict[str, Any]:
    """Atomically update fields in the target profile's profile.json."""
    with _PROFILE_IO_LOCK:
        prof = load_profile(pid)
        for k, v in updates.items():
            if k == "ntfy" and isinstance(v, dict):
                cur = dict(prof.get("ntfy") or {})
                cur.update(v)
                prof["ntfy"] = cur
            else:
                prof[k] = v
        return save_profile(prof, pid=prof["id"])


def create_profile(
    pid: str,
    display_name: str,
    *,
    ui_mode: str = "hogar",
    user_name: str = "",
    pin: str = "",
    assistant_language: str = "es",
    **extra: Any,
) -> dict[str, Any]:
    """Create a brand-new isolated profile directory with profile.json and USER.md."""
    clean_id = paths.sanitize_profile_id(pid)
    prof = default_profile_dict(clean_id, display_name=display_name, ui_mode=ui_mode)
    prof["user_name"] = user_name.strip() or display_name.strip() or clean_id.capitalize()
    prof["assistant_language"] = str(assistant_language or "es").strip() or "es"
    if pin:
        prof["pin_hash"] = hash_pin(pin)
    prof.update(extra)
    saved = save_profile(prof, pid=clean_id)

    pdir = paths.profile_dir(clean_id)
    for sub in ("tasks", "backups", "logs"):
        (pdir / sub).mkdir(parents=True, exist_ok=True)

    u_md = paths.user_md_path(clean_id)
    if not u_md.exists():
        u_md.write_text(
            f"# {saved['display_name']}\n\n"
            f"- **Nombre:** {saved['user_name']}\n"
            f"- **Cómo hablarle:** Tono respetuoso, claro y breve en español.\n"
            f"- **Intereses:**\n"
            f"- **Proyectos:**\n"
            f"- **Preferencias:**\n",
            encoding="utf-8",
        )
    return saved


def create_person_profile(
    *,
    display_name: str,
    how_to_address: str = "",
    language: str = "es",
    ui_mode: str = "hogar",
    pin: str = "",
) -> dict[str, Any]:
    """Create a new person profile from the 'Agregar persona' form (B1.10).

    Writes a minimal USER.md containing ONLY what was explicitly entered (never inventing facts).
    """
    name = str(display_name or "").strip()
    if not name:
        raise ValueError("El nombre para mostrar es obligatorio.")
    pid = paths.sanitize_profile_id(name)
    if paths.profile_config_path(pid).is_file():
        raise ValueError(f"Ya existe un perfil con el identificador '{pid}'.")

    mode = "tecnico" if str(ui_mode or "").strip().lower() == "tecnico" else "hogar"
    lang = "en" if str(language or "es").strip().lower().startswith("en") else "es"
    saved = create_profile(
        pid,
        name,
        ui_mode=mode,
        user_name=name,
        pin=pin,
        assistant_language=lang,
    )

    # Write minimal USER.md strictly with what the user entered (no invented facts)
    how = str(how_to_address or "").strip()
    lines = [
        f"# {name}",
        "",
        "## Nombre",
        f"- {name}",
    ]
    if how:
        lines.extend(["", "## Cómo quiere que le hablen", f"- {how}"])
    save_identity_file("user", "\n".join(lines), pid=pid)
    return saved


def needs_profile_selector() -> bool:
    """Return True when more than 1 profile exists under this Windows user."""
    return len(list_profiles()) > 1


def select_profile(pid: str, *, pin: str = "") -> tuple[bool, str]:
    """Validate optional PIN and switch the active profile."""
    clean_id = paths.sanitize_profile_id(pid)
    cfg = paths.profile_config_path(clean_id)
    if not cfg.is_file():
        return False, f"Perfil '{clean_id}' no encontrado."
    prof = load_profile(clean_id)
    if prof.get("pin_hash") and not verify_pin(pin, prof.get("pin_hash")):
        return False, "PIN incorrecto."
    paths.set_active_profile(clean_id)
    return True, ""


def write_next_profile(pid: str) -> Path:
    """Write a one-shot target profile ID to %APPDATA%\\Jarvis\\next_profile (B1.8)."""
    clean_id = paths.sanitize_profile_id(pid)
    target = paths.next_profile_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(clean_id + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def consume_next_profile() -> str | None:
    """Read and immediately delete %APPDATA%\\Jarvis\\next_profile (one-time use)."""
    target = paths.next_profile_path()
    if not target.is_file():
        return None
    try:
        raw = target.read_text(encoding="utf-8").strip()
    except Exception:
        raw = ""
    try:
        target.unlink(missing_ok=True)
    except Exception:
        pass
    return paths.sanitize_profile_id(raw) if raw else None


def resolve_startup_profile(
    *,
    pin_provider: Any = None,
) -> tuple[bool, str, str]:
    """Resolve the startup profile, consuming `next_profile` if present and checking PIN.

    Returns `(ok, profile_id, error_message)`.
    """
    next_pid = consume_next_profile()
    if next_pid:
        cfg = paths.profile_config_path(next_pid)
        if not cfg.is_file():
            return False, next_pid, f"Perfil '{next_pid}' no encontrado."
        prof = load_profile(next_pid)
        if prof.get("pin_hash"):
            pin = str(pin_provider(prof) or "") if callable(pin_provider) else ""
            if not verify_pin(pin, prof.get("pin_hash")):
                return False, next_pid, "PIN incorrecto."
        paths.set_active_profile(next_pid)
        return True, next_pid, ""
    return True, paths.active_profile_id(), ""


def relaunch_jarvis(
    *,
    repo_root: Path | None = None,
    spawn_fn: Any = None,
) -> bool:
    """Spawn a fresh JARVIS process via run.ps1 (Windows) or python main.py for clean profile switch."""
    import subprocess
    import sys

    root = Path(repo_root) if repo_root is not None else paths.repo_root()
    if sys.platform == "win32" and (root / "run.ps1").is_file():
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(root / "run.ps1"),
        ]
        kwargs: dict[str, Any] = {
            "cwd": str(root),
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
        }
    else:
        cmd = [sys.executable, str(root / "main.py")]
        if "--headless" in sys.argv:
            cmd.append("--headless")
        kwargs = {"cwd": str(root), "start_new_session": True}

    runner = spawn_fn or subprocess.Popen
    runner(cmd, **kwargs)
    return True


def is_tool_allowed(tool_name: str, profile: dict[str, Any] | None = None) -> bool:
    """Return True if `tool_name` is allowed by the active/given profile (B1.2)."""
    prof = profile if profile is not None else load_profile()
    allowed = prof.get("tools_enabled")
    if allowed is None:
        return True  # tecnico / unrestricted
    return str(tool_name or "").strip() in set(allowed)


def filter_declarations_for_profile(
    declarations: list[Any],
    profile: dict[str, Any] | None = None,
) -> list[Any]:
    """Filter tool declarations to only those allowed by the active/given profile (B1.2)."""
    prof = profile if profile is not None else load_profile()
    allowed = prof.get("tools_enabled")
    if allowed is None:
        return list(declarations)
    allowed_set = set(allowed)
    out = []
    for d in declarations:
        dname = d.get("name") if isinstance(d, dict) else getattr(d, "name", "")
        if dname in allowed_set:
            out.append(d)
    return out


def check_tool_sub_permission(
    tool_name: str,
    parameters: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Enforce profile-level tool and sub-action permissions (B1.2 defense in depth)."""
    prof = profile if profile is not None else load_profile()
    name = str(tool_name or "").strip()
    if not is_tool_allowed(name, prof):
        return False, f"La herramienta '{name}' no está disponible en este perfil."

    if str(prof.get("ui_mode") or "").lower() == "hogar":
        params = parameters or {}
        if name == "computer_settings":
            act = str(params.get("action") or "").strip().lower()
            if act in HOGAR_BLOCKED_COMPUTER_SETTINGS_ACTIONS:
                return False, f"La acción '{act}' de computer_settings no está disponible en este perfil."
        elif name == "background_tasks":
            agent = str(params.get("agent") or "researcher").strip().lower()
            if agent and agent not in HOGAR_ALLOWED_BACKGROUND_AGENTS:
                return False, f"El agente '{agent}' no está disponible en este perfil (solo researcher)."
    return True, ""


# ── Safe idempotent migration from legacy repo memory/ -> profiles/<id>/ ────

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def _copy_verified(src: Path, dst: Path) -> dict[str, str]:
    src_hash = _sha256_file(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    dst_hash = _sha256_file(dst)
    if src_hash != dst_hash:
        raise RuntimeError(f"SHA256 mismatch migrating {src} -> {dst}")
    return {"src": str(src), "dst": str(dst), "sha256": src_hash}


def migrate_legacy_data(
    *,
    repo_root: Path | None = None,
    target_pid: str = "juan",
) -> dict[str, Any]:
    """One-time idempotent migration from legacy repo `memory/` to `%APPDATA%\\Jarvis\\profiles\\<pid>\\`.

    - Computes SHA256 before & after copying every file.
    - NEVER deletes original files; writes `memory/MIGRATED.txt` as idempotency marker.
    """
    root = Path(repo_root) if repo_root is not None else paths.repo_root()
    mem_dir = root / "memory"
    marker = mem_dir / "MIGRATED.txt"
    if marker.is_file():
        return {"migrated": False, "already_migrated": True, "marker": str(marker)}

    clean_pid = paths.sanitize_profile_id(target_pid)
    pdir = paths.profile_dir(clean_pid)
    for sub in ("tasks", "backups", "logs"):
        (pdir / sub).mkdir(parents=True, exist_ok=True)

    copied: list[dict[str, str]] = []

    # Direct single files
    single_pairs = [
        (mem_dir / "long_term.json", paths.memory_path(clean_pid)),
        (mem_dir / "routines.json", paths.routines_path(clean_pid)),
        (mem_dir / "world_cache" / "alerted.json", paths.alerted_path(clean_pid)),
    ]
    for src, dst in single_pairs:
        if src.is_file():
            copied.append(_copy_verified(src, dst))

    # Subdirectories: tasks/ and backups/
    for subname, dst_base in (("tasks", paths.tasks_dir(clean_pid)), ("backups", paths.backups_dir(clean_pid))):
        src_dir = mem_dir / subname
        if src_dir.is_dir():
            for item in sorted(src_dir.rglob("*")):
                if item.is_file():
                    rel = item.relative_to(src_dir)
                    copied.append(_copy_verified(item, dst_base / rel))

    # Personal keys from config/api_keys.json -> profile.json (read-only on api_keys.json)
    prof = load_profile(clean_pid)
    prof["id"] = clean_pid
    prof["display_name"] = prof.get("display_name") or clean_pid.capitalize()
    prof["ui_mode"] = "tecnico"
    prof["tools_enabled"] = None

    cfg_file = root / "config" / "api_keys.json"
    if cfg_file.is_file():
        try:
            raw_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(raw_cfg, dict):
                for k in _PERSONAL_CONFIG_KEYS:
                    if k in raw_cfg and raw_cfg[k] is not None:
                        prof[k] = raw_cfg[k]
                ntfy = dict(prof.get("ntfy") or {})
                if raw_cfg.get("ntfy_server"):
                    ntfy["server"] = str(raw_cfg["ntfy_server"])
                if raw_cfg.get("ntfy_topic"):
                    ntfy["topic"] = str(raw_cfg["ntfy_topic"])
                if raw_cfg.get("ntfy_token"):
                    ntfy["token"] = str(raw_cfg["ntfy_token"])
                prof["ntfy"] = ntfy
        except Exception:
            pass

    save_profile(prof, pid=clean_pid)

    # Write marker file (never deleting originals)
    if mem_dir.is_dir():
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = [
            f"Migrated at: {ts}",
            f"Target profile: {clean_pid}",
            f"Destination: {pdir}",
            f"Files verified (SHA256): {len(copied)}",
            "Original files were preserved intact; JARVIS now reads/writes profile data under %APPDATA%\\Jarvis\\profiles\\.",
        ]
        marker.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "migrated": True,
        "already_migrated": False,
        "profile_id": clean_pid,
        "destination": str(pdir),
        "files_copied": copied,
        "marker": str(marker),
    }


def move_legacy_to_profile_archive(
    *,
    repo_root: Path | None = None,
    target_pid: str = "juan",
) -> dict[str, Any]:
    """Move legacy personal files out of repo `memory/` into `%APPDATA%\\Jarvis\\profiles\\<pid>\\legacy\\` (B1.9).

    Verifies SHA256 before and after every move, removes empty legacy subdirectories,
    and updates `memory/MIGRATED.txt` with the archive path.
    """
    root = Path(repo_root) if repo_root is not None else paths.repo_root()
    mem_dir = root / "memory"
    clean_pid = paths.sanitize_profile_id(target_pid)
    legacy_dir = paths.profile_dir(clean_pid) / "legacy"
    legacy_dir.mkdir(parents=True, exist_ok=True)

    moved: list[dict[str, str]] = []

    def _move_verified(src: Path, dst: Path) -> None:
        h_before = _sha256_file(src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        h_after = _sha256_file(dst)
        if h_before != h_after:
            raise RuntimeError(f"SHA256 mismatch moving {src} -> {dst}")
        src.unlink()
        moved.append({"src": str(src), "dst": str(dst), "sha256": h_after})

    single_files = [
        (mem_dir / "long_term.json", legacy_dir / "long_term.json"),
        (mem_dir / "routines.json", legacy_dir / "routines.json"),
        (mem_dir / "world_cache" / "alerted.json", legacy_dir / "alerted.json"),
    ]
    for src, dst in single_files:
        if src.is_file():
            _move_verified(src, dst)

    for subname in ("tasks", "backups"):
        sdir = mem_dir / subname
        if sdir.is_dir():
            for item in sorted(sdir.rglob("*")):
                if item.is_file():
                    rel = item.relative_to(sdir)
                    _move_verified(item, legacy_dir / subname / rel)
            shutil.rmtree(sdir, ignore_errors=True)

    # Update MIGRATED.txt with legacy archive path
    if mem_dir.is_dir():
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        marker = mem_dir / "MIGRATED.txt"
        marker.write_text(
            "\n".join(
                [
                    f"Migrated at: {ts}",
                    f"Target profile: {clean_pid}",
                    f"Active profile dir: {paths.profile_dir(clean_pid)}",
                    f"Legacy originals archived at: {legacy_dir}",
                    f"Files moved & verified (SHA256): {len(moved)}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    return {
        "profile_id": clean_pid,
        "legacy_dir": str(legacy_dir),
        "moved": moved,
    }


# ── Editable Identity: SOUL.md / USER.md (B1.3) ─────────────────────────────

SOUL_MAX_CHARS = 2500
USER_MAX_CHARS = 1500


def _read_truncated_md(path: Path, max_chars: int, label: str) -> str:
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except Exception:
        return ""
    if len(text) > max_chars:
        print(f"[Identity] ⚠️ {label} exceeds {max_chars} chars ({len(text)}); truncating.")
        text = text[:max_chars].rstrip()
    return text


def load_soul_text(pid: str | None = None) -> str:
    """Load profile SOUL.md override if present, else install config/SOUL.md (<=2500 chars)."""
    override = paths.soul_override_path(pid)
    if override.is_file():
        txt = _read_truncated_md(override, SOUL_MAX_CHARS, f"profiles/{paths.active_profile_id()}/SOUL.md")
        if txt:
            return txt
    return _read_truncated_md(paths.default_soul_path(), SOUL_MAX_CHARS, "config/SOUL.md")


def load_user_text(pid: str | None = None) -> str:
    """Load profile USER.md (<=1500 chars)."""
    return _read_truncated_md(paths.user_md_path(pid), USER_MAX_CHARS, f"profiles/{pid or paths.active_profile_id()}/USER.md")


def build_soul_user_block(pid: str | None = None) -> str:
    """Build the combined SOUL + USER identity block injected into [VOICE] of prompt.txt."""
    soul = load_soul_text(pid)
    user = load_user_text(pid)
    parts: list[str] = []
    if soul:
        parts.append(soul)
    if user:
        parts.append("[USER PROFILE]\n" + user)
    return "\n\n".join(parts)


def save_identity_file(kind: str, content: str, *, pid: str | None = None, profile_override: bool = False) -> Path:
    """Atomically save SOUL.md (install default or profile override) or USER.md."""
    k = str(kind or "").strip().lower()
    if k == "user":
        target = paths.user_md_path(pid)
    elif k == "soul":
        target = paths.soul_override_path(pid) if profile_override else paths.default_soul_path()
    else:
        raise ValueError(f"Unknown identity file kind: {kind!r}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".md.tmp")
    tmp.write_text(str(content or "").strip() + "\n", encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, target)
            return target
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05)
    return target


def generate_user_md_from_memory(pid: str = "juan", *, overwrite: bool = False) -> Path:
    """Generate profiles/<pid>/USER.md strictly from existing long_term.json facts (never inventing)."""
    target = paths.user_md_path(pid)
    if target.is_file() and not overwrite:
        return target
    mpath = paths.memory_path(pid)
    mem: dict[str, Any] = {}
    if mpath.is_file():
        try:
            raw = json.loads(mpath.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                mem = raw
        except Exception:
            mem = {}

    def _vals(section: str) -> list[str]:
        sec = mem.get(section)
        if not isinstance(sec, dict):
            return []
        out: list[str] = []
        for k, v in sec.items():
            val = v.get("value") if isinstance(v, dict) else v
            if val is not None and str(val).strip():
                out.append(f"{k}: {str(val).strip()}")
        return out

    ident = mem.get("identity") if isinstance(mem.get("identity"), dict) else {}
    name_entry = ident.get("name")
    name_val = (name_entry.get("value") if isinstance(name_entry, dict) else name_entry) or pid.capitalize()

    lines = [
        f"# Perfil de {name_val}",
        "",
        "## Nombre",
        f"- {name_val}",
        "",
        "## Cómo quiere que le hablen",
        "- En español, con trato directo, breve y técnico cuando corresponda.",
        "",
        "## Intereses",
    ]
    interests = _vals("interests") + _vals("hobbies")
    lines.extend(f"- {x}" for x in interests) if interests else lines.append("- (Sin registros aún)")

    lines.extend(["", "## Proyectos"])
    projects = _vals("projects") + _vals("work")
    lines.extend(f"- {x}" for x in projects) if projects else lines.append("- (Sin registros aún)")

    lines.extend(["", "## Preferencias"])
    prefs = _vals("preferences") + _vals("habits")
    lines.extend(f"- {x}" for x in prefs) if prefs else lines.append("- (Sin registros aún)")

    content = "\n".join(lines)[:USER_MAX_CHARS]
    return save_identity_file("user", content, pid=pid)

