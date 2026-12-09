"""tests/test_log_b1.py — Tests for B1.7 rotating logging and JSONL action audit."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from config import paths
from core import log as jlog


def test_b1_7_rotating_logger_and_action_audit_redacts_secrets_and_messages(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "appdata"))
    paths.set_active_profile("juan")
    try:
        logger = jlog.setup_logging("juan")
        logger.info("Test log line for B1.7")
        for h in logger.handlers:
            h.flush()

        log_file = paths.logs_dir("juan") / "jarvis.log"
        assert log_file.is_file()
        assert "Test log line for B1.7" in log_file.read_text(encoding="utf-8")

        # 1) Normal action with secret argument -> secret must NOT appear
        now = datetime(2026, 12, 9, 3, 10, 0, tzinfo=timezone.utc)
        audit_path = jlog.log_action(
            tool="world_intel",
            args={
                "action": "country_brief",
                "country": "Colombia",
                "api_key": "AIzaSySuperSecretKey1234567890",
                "ntfy_topic": "jarvis-SecretTopic12345678901234",
            },
            result="<<<UNTRUSTED source=world_intel>>>\nColombia (CO)",
            duration_ms=42.7,
            confirmed_by_human=False,
            now=now,
        )
        assert audit_path.name == "acciones_2026-12-09.jsonl"

        # 2) send_message -> ONLY platform and recipient, NEVER message text
        jlog.log_action(
            tool="send_message",
            args={
                "platform": "whatsapp",
                "recipient": "Maria",
                "message": "CONFIDENTIAL_SECRET_BODY_TEXT_123",
                "text": "ANOTHER_SECRET_TEXT_456",
            },
            result="status=done tool=send_message",
            duration_ms=115.0,
            confirmed_by_human=True,
            now=now,
        )

        lines = [json.loads(ln) for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(lines) == 2

        r1, r2 = lines
        assert r1["perfil"] == "juan"
        assert r1["herramienta"] == "world_intel"
        assert r1["accion"] == "country_brief"
        assert r1["resultado"] == "done"
        assert r1["duracion_ms"] == 43
        assert r1["confirmado_por_humano"] == "no"
        assert "AIzaSySuperSecret" not in r1["resumen_argumentos"]
        assert "jarvis-SecretTopic" not in r1["resumen_argumentos"]
        assert len(r1["resumen_argumentos"]) <= 200

        assert r2["herramienta"] == "send_message"
        assert r2["confirmado_por_humano"] == "sí"
        assert "platform=whatsapp" in r2["resumen_argumentos"]
        assert "recipient=Maria" in r2["resumen_argumentos"]
        assert "CONFIDENTIAL_SECRET_BODY_TEXT_123" not in r2["resumen_argumentos"]
        assert "ANOTHER_SECRET_TEXT_456" not in r2["resumen_argumentos"]

        # 3) 30-day retention prunes 40-day-old file, keeps recent file
        old_file = paths.logs_dir("juan") / "acciones_2026-10-01.jsonl"
        old_file.write_text("{}\n", encoding="utf-8")
        pruned = jlog.prune_old_action_logs(paths.logs_dir("juan"), keep_days=30, now=now)
        assert old_file in pruned and not old_file.exists()
        assert audit_path.exists()
    finally:
        # Cleanly close rotating handlers on tmp_path before Windows deletes tmp_path
        root = logging.getLogger("jarvis")
        for h in list(root.handlers):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        paths.set_active_profile(None)
