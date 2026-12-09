"""core/log.py — Standard rotating logging + auditable per-profile action log (B1.7).

- RotatingFileHandler: 5 backups x 2 MB at `profiles/<id>/logs/jarvis.log`, level INFO.
- Action audit JSONL:  `profiles/<id>/logs/acciones_YYYY-MM-DD.jsonl` (30-day retention).
  Never logs secrets (keys, tokens, passwords, PINs, ntfy topics) or message body text
  (for `send_message`, records ONLY platform and recipient).
"""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from config import paths

_LOG_LOCK = threading.Lock()
_AUDIT_LOCK = threading.Lock()
_CONFIGURED_LOG_FILE: Path | None = None

LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
LOG_BACKUP_COUNT = 5
AUDIT_RETENTION_DAYS = 30
MAX_ARGS_SUMMARY_CHARS = 200

_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|token|secret|password|passwd|pin|auth|bearer|ntfy_topic|credential|cookie)",
    re.IGNORECASE,
)
_SECRET_VAL_RE = re.compile(
    r"(AIza[0-9A-Za-z_\-]{20,}|sk-[0-9A-Za-z_\-]{16,}|jarvis-[0-9A-Za-z_\-]{16,}|Bearer\s+\S+)",
    re.IGNORECASE,
)
_DATE_FILE_RE = re.compile(r"^acciones_(\d{4}-\d{2}-\d{2})\.jsonl$")


def setup_logging(
    profile_id: str | None = None,
    *,
    logs_dir: Path | None = None,
    level: int = logging.INFO,
) -> logging.Logger:
    """Configure rotating file + console logging for the active profile."""
    global _CONFIGURED_LOG_FILE
    ldir = Path(logs_dir) if logs_dir is not None else paths.logs_dir(profile_id)
    ldir.mkdir(parents=True, exist_ok=True)
    log_file = ldir / "jarvis.log"

    root_logger = logging.getLogger("jarvis")
    root_logger.setLevel(level)
    root_logger.propagate = False

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    with _LOG_LOCK:
        if _CONFIGURED_LOG_FILE == log_file and any(
            isinstance(h, RotatingFileHandler) for h in root_logger.handlers
        ):
            return root_logger

        # Close and replace existing file handlers (e.g. after switching profile)
        for h in list(root_logger.handlers):
            if isinstance(h, RotatingFileHandler):
                root_logger.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass

        fh = RotatingFileHandler(
            str(log_file),
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        fh.setLevel(level)
        fh.setFormatter(fmt)
        root_logger.addHandler(fh)

        if not any(
            isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
            for h in root_logger.handlers
        ):
            sh = logging.StreamHandler()
            sh.setLevel(level)
            sh.setFormatter(fmt)
            root_logger.addHandler(sh)

        _CONFIGURED_LOG_FILE = log_file

    prune_old_action_logs(ldir, keep_days=AUDIT_RETENTION_DAYS)
    return root_logger


def get_logger(name: str = "jarvis") -> logging.Logger:
    """Return a child logger under the 'jarvis' namespace."""
    clean = str(name or "jarvis").strip()
    if clean != "jarvis" and not clean.startswith("jarvis."):
        clean = f"jarvis.{clean}"
    return logging.getLogger(clean)


def _redact_value(val: Any) -> str:
    s = " ".join(str(val).split())
    s = _SECRET_VAL_RE.sub("[REDACTED]", s)
    return s


def summarize_arguments(tool_name: str, args: dict[str, Any] | None) -> str:
    """Build a safe <=200-char argument summary without secrets or message text."""
    tname = str(tool_name or "").strip().lower()
    params = args if isinstance(args, dict) else {}

    # Special privacy rule: for send_message, record ONLY platform and recipient
    if tname == "send_message":
        parts = []
        for k in ("platform", "app", "recipient", "to", "contact"):
            v = params.get(k)
            if v is not None and str(v).strip():
                parts.append(f"{k}={_redact_value(v)}")
        summary = ", ".join(parts)
        return summary[:MAX_ARGS_SUMMARY_CHARS]

    parts = []
    for k, v in params.items():
        ks = str(k)
        if _SECRET_KEY_RE.search(ks):
            parts.append(f"{ks}=[REDACTED]")
            continue
        if ks.lower() in ("message", "text", "body", "content") and tname in ("send_message", "email"):
            continue
        val_s = _redact_value(v)
        if len(val_s) > 60:
            val_s = val_s[:57] + "..."
        parts.append(f"{ks}={val_s}")
    summary = ", ".join(parts)
    if len(summary) > MAX_ARGS_SUMMARY_CHARS:
        summary = summary[: MAX_ARGS_SUMMARY_CHARS - 1].rstrip() + "…"
    return summary


def normalize_result_status(result_text: Any) -> str:
    """Extract normalized outcome status: done | failed | ask | started."""
    s = str(result_text or "")
    low = s.lower()
    if "status=failed" in low or low.startswith("error"):
        return "failed"
    if "status=ask" in low or "[confirmation_pending]" in low:
        return "ask"
    if "status=started" in low or "status=opening" in low:
        return "started"
    return "done"


def prune_old_action_logs(
    logs_dir: Path | None = None,
    *,
    keep_days: int = AUDIT_RETENTION_DAYS,
    now: datetime | None = None,
) -> list[Path]:
    """Delete `acciones_YYYY-MM-DD.jsonl` files older than `keep_days`."""
    ldir = Path(logs_dir) if logs_dir is not None else paths.logs_dir()
    if not ldir.is_dir():
        return []
    ref = (now or datetime.now()).date()
    cutoff = ref - timedelta(days=max(1, int(keep_days)))
    removed: list[Path] = []
    for f in ldir.iterdir():
        if not f.is_file():
            continue
        m = _DATE_FILE_RE.match(f.name)
        if not m:
            continue
        try:
            fdate = datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        if fdate < cutoff:
            try:
                f.unlink()
                removed.append(f)
            except OSError:
                pass
    return removed


def log_action(
    *,
    tool: str,
    args: dict[str, Any] | None = None,
    result: Any = "",
    duration_ms: float = 0.0,
    confirmed_by_human: bool = False,
    profile_id: str | None = None,
    logs_dir: Path | None = None,
    now: datetime | None = None,
) -> Path:
    """Append one auditable JSONL record to `profiles/<id>/logs/acciones_YYYY-MM-DD.jsonl`."""
    ts = now or datetime.now().astimezone()
    pid = profile_id or paths.active_profile_id()
    ldir = Path(logs_dir) if logs_dir is not None else paths.logs_dir(pid)
    ldir.mkdir(parents=True, exist_ok=True)
    target = ldir / f"acciones_{ts.strftime('%Y-%m-%d')}.jsonl"

    action_name = ""
    if isinstance(args, dict):
        action_name = str(args.get("action") or "").strip()

    record = {
        "hora": ts.isoformat(timespec="seconds"),
        "perfil": pid,
        "herramienta": str(tool or ""),
        "accion": action_name,
        "resumen_argumentos": summarize_arguments(tool, args),
        "resultado": normalize_result_status(result),
        "duracion_ms": int(round(max(0.0, float(duration_ms)))),
        "confirmado_por_humano": "sí" if confirmed_by_human else "no",
    }
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _AUDIT_LOCK:
        with target.open("a", encoding="utf-8") as f:
            f.write(line)
    return target
