"""Tests for core/tasks/store.py (TaskStore atomic persistence, checkpoints, pruning)."""
from __future__ import annotations

from core.tasks.store import TaskStore, _MAX_EVENTS, new_id


def test_task_store_crud_and_reload(tmp_path):
    store = TaskStore(tmp_path / "tasks")
    tid = new_id()
    created = store.create({
        "id": tid,
        "title": "Prueba Windows",
        "status": "queued",
        "created": 100.0,
        "events": [],
    })
    assert created["id"] == tid
    assert store.get(tid)["status"] == "queued"

    updated = store.update(tid, status="running", progress=0.5)
    assert updated["status"] == "running"
    assert updated["progress"] == 0.5

    # Reload from disk verifies atomic JSON persistence
    reloaded = TaskStore(tmp_path / "tasks")
    assert len(reloaded.all()) == 1
    assert reloaded.get(tid)["title"] == "Prueba Windows"
    assert reloaded.get(tid)["progress"] == 0.5


def test_task_store_turns_and_event_cap(tmp_path):
    store = TaskStore(tmp_path / "tasks")
    tid = new_id()
    store.create({"id": tid, "status": "running", "created": 1.0, "events": []})

    store.save_turns(tid, [{"role": "user", "text": "hi"}])
    store.save_turns(tid, [{"role": "user", "text": "sub"}], key="q1")
    assert store.load_turns(tid) == [{"role": "user", "text": "hi"}]
    assert store.load_turns(tid, key="q1") == [{"role": "user", "text": "sub"}]

    def _add_many(task):
        task["events"] = [f"ev-{i}" for i in range(_MAX_EVENTS + 40)]

    mutated = store.mutate(tid, _add_many)
    assert len(mutated["events"]) == _MAX_EVENTS
    assert mutated["events"][-1] == f"ev-{_MAX_EVENTS + 39}"


def test_task_store_prunes_old_finished_tasks(tmp_path, monkeypatch):
    import core.tasks.store as st_mod
    monkeypatch.setattr(st_mod, "_KEEP_FINISHED", 3)

    store = TaskStore(tmp_path / "tasks")
    ids = []
    for i in range(5):
        tid = f"t{i:04d}"
        ids.append(tid)
        store.create({"id": tid, "status": "done", "created": float(i)})

    remaining = [t["id"] for t in store.all()]
    assert remaining == ["t0002", "t0003", "t0004"]
    assert not (tmp_path / "tasks" / "t0000.json").exists()
