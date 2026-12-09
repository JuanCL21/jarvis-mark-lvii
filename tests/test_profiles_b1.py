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
