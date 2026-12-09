"""tests/test_profiles_b1.py — Tests for B1.1 (paths, profiles, PIN, migration, isolation)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from config import paths
from core import profiles
from memory import memory_manager


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest().upper()


def test_b1_1_paths_per_profile_and_shared_cache(tmp_path, monkeypatch):
    data_dir = tmp_path / "appdata_jarvis"
    cache_dir = tmp_path / "localappdata_cache"
    monkeypatch.setenv("JARVIS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("JARVIS_CACHE_DIR", str(cache_dir))

    paths.set_active_profile("juan")
    try:
        assert paths.data_root() == data_dir
        assert paths.profile_dir() == data_dir / "profiles" / "juan"
        assert paths.memory_path() == data_dir / "profiles" / "juan" / "long_term.json"
        assert paths.routines_path() == data_dir / "profiles" / "juan" / "routines.json"
        assert paths.tasks_dir() == data_dir / "profiles" / "juan" / "tasks"
        assert paths.backups_dir() == data_dir / "profiles" / "juan" / "backups"
        assert paths.logs_dir() == data_dir / "profiles" / "juan" / "logs"
        assert paths.alerted_path() == data_dir / "profiles" / "juan" / "alerted.json"
        assert paths.cache_dir() == cache_dir
        assert paths.world_cache_dir() == cache_dir / "world_cache"
    finally:
        paths.set_active_profile(None)


def test_b1_1_migration_preserves_originals_verifies_sha256_and_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "appdata"))
    fake_repo = tmp_path / "repo"
    (fake_repo / "memory" / "tasks").mkdir(parents=True)
    (fake_repo / "memory" / "backups").mkdir(parents=True)
    (fake_repo / "memory" / "world_cache").mkdir(parents=True)
    (fake_repo / "config").mkdir(parents=True)

    lt = fake_repo / "memory" / "long_term.json"
    lt.write_text(json.dumps({"identity": {"name": {"value": "Juan"}}}), encoding="utf-8")
    rt = fake_repo / "memory" / "routines.json"
    rt.write_text(json.dumps({"quiet_hours": "23:00-07:00", "routines": []}), encoding="utf-8")
    al = fake_repo / "memory" / "world_cache" / "alerted.json"
    al.write_text(json.dumps({"events": {"usgs:1": 123456}}), encoding="utf-8")
    tk = fake_repo / "memory" / "tasks" / "t1.json"
    tk.write_text(json.dumps({"id": "t1"}), encoding="utf-8")
    bk = fake_repo / "memory" / "backups" / "long_term_2026-12-08.json"
    bk.write_text(json.dumps({"backup": True}), encoding="utf-8")
    cfg = fake_repo / "config" / "api_keys.json"
    cfg.write_text(
        json.dumps(
            {
                "gemini_api_key": "DO-NOT-COPY-TO-PROFILE",
                "assistant_language": "es",
                "hud_style": "orb",
                "ntfy_topic": "jarvis-testtopic12345678901234",
            }
        ),
        encoding="utf-8",
    )

    orig_hashes = {p.name: _sha256(p) for p in (lt, rt, al, tk, bk, cfg)}

    res1 = profiles.migrate_legacy_data(repo_root=fake_repo, target_pid="juan")
    assert res1["migrated"] is True
    assert res1["already_migrated"] is False
    assert (fake_repo / "memory" / "MIGRATED.txt").is_file()

    # Originals untouched and identical
    for p in (lt, rt, al, tk, bk, cfg):
        assert p.is_file()
        assert _sha256(p) == orig_hashes[p.name]

    # Copies exist and match SHA256
    assert _sha256(paths.memory_path("juan")) == orig_hashes[lt.name]
    assert _sha256(paths.routines_path("juan")) == orig_hashes[rt.name]
    assert _sha256(paths.alerted_path("juan")) == orig_hashes[al.name]
    assert _sha256(paths.tasks_dir("juan") / "t1.json") == orig_hashes[tk.name]
    assert _sha256(paths.backups_dir("juan") / "long_term_2026-12-08.json") == orig_hashes[bk.name]

    prof = profiles.load_profile("juan")
    assert prof["ui_mode"] == "tecnico"
    assert prof["hud_style"] == "orb"
    assert prof["ntfy"]["topic"] == "jarvis-testtopic12345678901234"
    assert "gemini_api_key" not in prof

    # Idempotent: second run is a no-op
    res2 = profiles.migrate_legacy_data(repo_root=fake_repo, target_pid="juan")
    assert res2["migrated"] is False
    assert res2["already_migrated"] is True


def test_b1_1_two_isolated_profiles_selector_and_pin(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "appdata"))
    monkeypatch.setattr(memory_manager, "MEMORY_PATH", memory_manager._DEFAULT_MEMORY_PATH)

    profiles.create_profile("ana", "Ana", ui_mode="hogar", pin="4321")
    assert profiles.needs_profile_selector() is False  # only 1 profile

    profiles.create_profile("carlos", "Carlos", ui_mode="tecnico")
    assert profiles.needs_profile_selector() is True  # >1 profile triggers selector

    # PIN checks
    ok_bad, msg_bad = profiles.select_profile("ana", pin="0000")
    assert ok_bad is False and "PIN" in msg_bad
    ok_good, _ = profiles.select_profile("ana", pin="4321")
    assert ok_good is True
    assert paths.active_profile_id() == "ana"

    # Memory isolation: save_memory in Ana never leaks to Carlos
    memory_manager.update_memory({"identity": {"name": {"value": "Ana"}}})
    assert memory_manager.load_memory()["identity"]["name"]["value"] == "Ana"

    ok_c, _ = profiles.select_profile("carlos")
    assert ok_c is True
    assert paths.active_profile_id() == "carlos"
    assert memory_manager.load_memory()["identity"] == {}

    paths.set_active_profile(None)


def test_b1_2_hogar_profile_blocks_technical_tools_and_subactions(tmp_path, monkeypatch):
    """B1.2: hogar profile omits technical tools from declarations AND blocks execution."""
    import asyncio
    from types import SimpleNamespace
    import main as m
    from core.action_loader import discover_actions

    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "appdata"))
    hogar = profiles.create_profile("mama", "Mamá", ui_mode="hogar")
    profiles.select_profile("mama")
    try:
        reg = discover_actions(Path("actions"))
        all_decls = list(m.TOOL_DECLARATIONS) + reg.get_tool_declarations()
        filtered = profiles.filter_declarations_for_profile(all_decls, hogar)
        names = {d["name"] for d in filtered}

        # Technical tools MUST NOT be offered to hogar
        forbidden = {
            "code_helper",
            "dev_agent",
            "file_processor",
            "file_controller",
            "game_updater",
            "computer_control",
            "desktop_control",
            "system_status",
        }
        assert forbidden.isdisjoint(names), f"Forbidden tools leaked into hogar: {forbidden & names}"

        # Allowed hogar tools MUST be present
        expected_allowed = {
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
            "save_memory",
            "recall_memory",
            "undo",
            "screen_process",
            "close_camera",
            "shutdown_jarvis",
        }
        assert expected_allowed.issubset(names)

        # Defense in depth: direct execution blocked for forbidden tools & sub-actions
        for bad_tool in forbidden:
            ok, msg = profiles.check_tool_sub_permission(bad_tool, {}, hogar)
            assert ok is False and "no está disponible" in msg

        assert profiles.check_tool_sub_permission("computer_settings", {"action": "volume_up"}, hogar)[0] is True
        assert profiles.check_tool_sub_permission("computer_settings", {"action": "shutdown"}, hogar)[0] is False
        assert profiles.check_tool_sub_permission("computer_settings", {"action": "restart"}, hogar)[0] is False
        assert profiles.check_tool_sub_permission("computer_settings", {"action": "toggle_wifi"}, hogar)[0] is False
        assert profiles.check_tool_sub_permission("background_tasks", {"agent": "researcher"}, hogar)[0] is True
        assert profiles.check_tool_sub_permission("background_tasks", {"agent": "general"}, hogar)[0] is False

        # Verify JarvisLive._execute_tool returns outcome.failed without executing
        dummy_live = m.JarvisLive.__new__(m.JarvisLive)
        dummy_live.ui = SimpleNamespace(set_state=lambda _s: None, muted=False)
        fc = SimpleNamespace(id="call-1", name="code_helper", args={"action": "run"})
        resp = asyncio.run(dummy_live._execute_tool(fc))
        assert "status=failed" in resp.response["result"]
        assert "no está disponible" in resp.response["result"]
    finally:
        paths.set_active_profile(None)


def test_b1_3_soul_user_injection_truncation_and_comment_stripping(tmp_path, monkeypatch):
    """B1.3: SOUL.md/USER.md replace [VOICE] personality, enforce char limits, and strip '# ...' comments."""
    import main as m

    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "appdata"))
    profiles.create_profile("tester", "Tester", ui_mode="tecnico")
    profiles.select_profile("tester")
    try:
        # Comments stripped from prompt.txt
        loaded = m._load_system_prompt()
        assert not any(ln.lstrip().startswith("#") for ln in loaded.splitlines())
        assert "Talk for the ear, not the eye:" in loaded
        assert "slightly shy young woman" not in loaded
        assert "{soul_and_user}" in loaded

        # Default config/SOUL.md and config/SOUL_alternativa.md exist
        assert paths.default_soul_path().is_file()
        assert (paths.install_config_dir() / "SOUL_alternativa.md").is_file()
        soul = profiles.load_soul_text("tester")
        assert "JARVIS" in soul and len(soul) <= profiles.SOUL_MAX_CHARS

        # Profile override truncation check (> 2500 chars SOUL, > 1500 chars USER)
        profiles.save_identity_file("soul", "S" * 3000, pid="tester", profile_override=True)
        profiles.save_identity_file("user", "U" * 2000, pid="tester")
        assert len(profiles.load_soul_text("tester")) == profiles.SOUL_MAX_CHARS
        assert len(profiles.load_user_text("tester")) == profiles.USER_MAX_CHARS
    finally:
        paths.set_active_profile(None)


def test_b1_4_spanish_default_briefing_checkin_summary_alerts_and_kokoro(tmp_path, monkeypatch):
    """B1.4: 'es' profile produces Spanish briefing, check-in, summary, alerts, and Kokoro ef_dora."""
    from actions.proactive import ProactiveEngine
    from core.world_intel.alerts import format_alert_sentence
    from memory import config_manager
    from providers import tts_kokoro

    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "appdata"))
    profiles.create_profile("juan_es", "Juan", ui_mode="tecnico", assistant_language="es")
    profiles.select_profile("juan_es")
    try:
        assert config_manager.get_assistant_language() == "es"
        assert config_manager.get_assistant_language_name() == "Spanish"
        assert config_manager.resolve_language_name() == "Spanish"

        # Check-in prompt requests Spanish
        eng = ProactiveEngine()
        checkin_prompt = eng.build_prompt(memory={"identity": {"name": {"value": "Juan"}}})
        assert "Spanish" in checkin_prompt

        # Alert sentence defaults to Spanish
        ev = {
            "id": "usgs:es1",
            "source": "usgs",
            "kind": "quake",
            "country_iso2": "CO",
            "severity_text": "M5.5",
            "time": "2026-12-09T06:25:00Z",
        }
        sent = format_alert_sentence(ev)
        assert "Alerta sísmica" in sent and "Colombia" in sent

        # Kokoro defaults: follow_language active & ef_dora for Spanish
        assert tts_kokoro.default_voice("es") == "ef_dora"
        tts = tts_kokoro.KokoroTTS({"follow_language": "1"})
        assert tts.follow is True
        assert tts._pick("es") == "ef_dora"
    finally:
        paths.set_active_profile(None)


def test_b1_8_clean_restart_next_profile_consumption_pin_and_relaunch(tmp_path, monkeypatch):
    """B1.8: next_profile selects startup profile, is consumed once, enforces PIN, and relaunches run.ps1."""
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "appdata"))
    profiles.create_profile("juan", "Juan", ui_mode="tecnico")
    profiles.create_profile("sofia", "Sofía", ui_mode="hogar", pin="2468")
    paths.set_active_profile("juan")
    try:
        # 1) Write next_profile -> wrong PIN fails AND consumes next_profile (does NOT enter sofia)
        np = profiles.write_next_profile("sofia")
        assert np.is_file()
        ok_bad, pid_bad, err_bad = profiles.resolve_startup_profile(pin_provider=lambda _p: "9999")
        assert ok_bad is False and pid_bad == "sofia" and "PIN" in err_bad
        assert not np.exists()  # consumed!
        assert paths.active_profile_id() == "juan"  # did NOT switch

        # 2) Write next_profile -> correct PIN succeeds, switches active profile, and consumes file
        profiles.write_next_profile("sofia")
        ok_good, pid_good, err_good = profiles.resolve_startup_profile(pin_provider=lambda _p: "2468")
        assert ok_good is True and pid_good == "sofia" and err_good == ""
        assert not np.exists()
        assert paths.active_profile_id() == "sofia"

        # 3) Relaunch invokes run.ps1 (Windows) or main.py cleanly via spawn_fn
        spawned: list = []
        profiles.relaunch_jarvis(spawn_fn=lambda cmd, **kw: spawned.append((cmd, kw)))
        assert len(spawned) == 1
        cmd_str = " ".join(spawned[0][0])
        assert "run.ps1" in cmd_str or "main.py" in cmd_str
    finally:
        paths.set_active_profile(None)


def test_b1_9_move_legacy_originals_to_profile_archive_with_sha256(tmp_path, monkeypatch):
    """B1.9: moves legacy memory/ files to profiles/<id>/legacy/ with SHA256 verification and updates MIGRATED.txt."""
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "appdata"))
    fake_repo = tmp_path / "repo"
    (fake_repo / "memory" / "tasks").mkdir(parents=True)
    (fake_repo / "memory" / "backups").mkdir(parents=True)
    (fake_repo / "memory" / "world_cache").mkdir(parents=True)

    lt = fake_repo / "memory" / "long_term.json"
    lt.write_text('{"identity":{"name":{"value":"Juan"}}}', encoding="utf-8")
    rt = fake_repo / "memory" / "routines.json"
    rt.write_text('{"routines":[]}', encoding="utf-8")
    al = fake_repo / "memory" / "world_cache" / "alerted.json"
    al.write_text('{"events":{}}', encoding="utf-8")
    bk = fake_repo / "memory" / "backups" / "long_term_2026-12-08.json"
    bk.write_text('{"b":1}', encoding="utf-8")
    tk = fake_repo / "memory" / "tasks" / "t1.json"
    tk.write_text('{"t":1}', encoding="utf-8")

    h_lt, h_rt, h_al, h_bk, h_tk = _sha256(lt), _sha256(rt), _sha256(al), _sha256(bk), _sha256(tk)
    res = profiles.move_legacy_to_profile_archive(repo_root=fake_repo, target_pid="juan")
    assert len(res["moved"]) == 5

    # Originals removed from repo memory/
    assert not lt.exists() and not rt.exists() and not al.exists()
    assert not (fake_repo / "memory" / "tasks").exists()
    assert not (fake_repo / "memory" / "backups").exists()

    # Archived in profiles/juan/legacy/ with identical SHA256
    leg = paths.profile_dir("juan") / "legacy"
    assert _sha256(leg / "long_term.json") == h_lt
    assert _sha256(leg / "routines.json") == h_rt
    assert _sha256(leg / "alerted.json") == h_al
    assert _sha256(leg / "backups" / "long_term_2026-12-08.json") == h_bk
    assert _sha256(leg / "tasks" / "t1.json") == h_tk
    assert "legacy" in (fake_repo / "memory" / "MIGRATED.txt").read_text(encoding="utf-8")


def test_b1_10_create_person_profile_defaults_hogar_es_minimal_user_md_and_pin(tmp_path, monkeypatch):
    """B1.10: create_person_profile defaults to es + hogar template, optional PIN, and minimal non-invented USER.md."""
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "appdata"))
    prof = profiles.create_person_profile(
        display_name="María",
        how_to_address="Trato cercano y sin tecnicismos",
        pin="1357",
    )
    pid = prof["id"]
    assert prof["display_name"] == "María"
    assert prof["assistant_language"] == "es"
    assert prof["ui_mode"] == "hogar"
    assert prof["tools_enabled"] == list(profiles.HOGAR_TOOLS_ENABLED)
    assert profiles.verify_pin("1357", prof["pin_hash"]) is True
    assert profiles.verify_pin("0000", prof["pin_hash"]) is False

    user_md = paths.user_md_path(pid).read_text(encoding="utf-8")
    assert "María" in user_md
    assert "Trato cercano y sin tecnicismos" in user_md
    assert "Proyectos" not in user_md  # no invented sections/facts

    # Duplicate person name rejected cleanly
    import pytest
    with pytest.raises(ValueError):
        profiles.create_person_profile(display_name="María")






