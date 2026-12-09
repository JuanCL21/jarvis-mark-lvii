"""Regression tests for Fase A2 (bug fixes) and A3 (atomic memory + daily backups)."""
from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# ─────────────────────────────────────────────────────────────────────────────
#  A2.1 — computer_settings: ctypes import & UAC voice/HUD notification
# ─────────────────────────────────────────────────────────────────────────────

def test_a2_1_is_windows_admin_imports_ctypes(monkeypatch):
    import ctypes
    import actions.computer_settings as cs

    monkeypatch.setattr(cs, "_OS", "Windows")
    fake_shell32 = types.SimpleNamespace(IsUserAnAdmin=lambda: 1)
    fake_windll = types.SimpleNamespace(shell32=fake_shell32)
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
    assert cs._is_windows_admin() is True

    fake_shell32.IsUserAnAdmin = lambda: 0
    assert cs._is_windows_admin() is False


def test_a2_1_toggle_wifi_uac_announces_via_player_request_say_and_write_log(monkeypatch):
    import actions.computer_settings as cs
    from core import confirm

    logs: list[str] = []
    spoken: list[str] = []
    player = types.SimpleNamespace(
        write_log=lambda msg: logs.append(msg),
        request_say=lambda prompt: spoken.append(prompt),
    )

    captured_cb = {}

    def _fake_confirm_request(key, title, detail, run):
        captured_cb["run"] = run
        return f"status=ask key={key}"

    monkeypatch.setattr(cs, "_OS", "Windows")
    monkeypatch.setattr(cs, "_PYAUTOGUI", True)
    monkeypatch.setattr(confirm, "pending_title", lambda: None)
    monkeypatch.setattr(confirm, "request", _fake_confirm_request)
    monkeypatch.setattr(cs, "_windows_wifi_adapter", lambda: ("Wi-Fi", "Up"))
    monkeypatch.setattr(cs, "_is_windows_admin", lambda: False)
    monkeypatch.setattr(cs, "_run_elevated_powershell", lambda _cmd: (True, ""))

    res = cs.computer_settings({"action": "toggle_wifi"}, player=player)
    assert "status=ask" in res
    assert "run" in captured_cb

    # Execute the confirmed callback and verify UAC notice is BOTH logged and spoken
    outcome_str = captured_cb["run"]()
    assert "turned off" in outcome_str.lower()
    assert any("UAC" in m for m in logs)
    assert any("UAC" in s for s in spoken)


# ─────────────────────────────────────────────────────────────────────────────
#  A2.2 — flight_finder: dynamic Google Flights URL without hardcoded protobuf
# ─────────────────────────────────────────────────────────────────────────────

def test_a2_2_flight_finder_url_bog_to_mde_has_no_hardcoded_tfs():
    import urllib.parse
    import actions.flight_finder as ff

    url = ff._build_google_flights_url("BOG", "MDE", "2026-12-20", passengers=2, cabin="business")
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)

    assert parsed.scheme == "https"
    assert parsed.netloc == "www.google.com"
    assert parsed.path == "/travel/flights"
    assert "tfs" not in qs
    assert "CBwQAhoe" not in url
    assert "BOG" in qs["q"][0] and "MDE" in qs["q"][0] and "2026-12-20" in qs["q"][0]
    assert qs["adults"] == ["2"]
    assert qs["cabin"] == ["3"]

    url_rt = ff._build_google_flights_url(
        "BOG", "MDE", "2026-12-20", return_date="2026-12-28"
    )
    qs_rt = urllib.parse.parse_qs(urllib.parse.urlparse(url_rt).query)
    assert "tfs" not in qs_rt
    assert "returning 2026-12-28" in qs_rt["q"][0]


# ─────────────────────────────────────────────────────────────────────────────
#  A2.3 — code_helper: args accepts str or list (Windows shlex posix=False)
# ─────────────────────────────────────────────────────────────────────────────

def test_a2_3_code_helper_args_accepts_str_and_list(tmp_path):
    import actions.code_helper as ch
    from core import confirm

    script = tmp_path / "echo_args.py"
    script.write_text("import sys, json; print(json.dumps(sys.argv[1:]))\n", encoding="utf-8")

    # 1. String args with quotes and Windows backslash path
    parsed = ch._parse_cli_args(r'--name "Juan Perez" --path C:\Users\Juan\doc.txt')
    assert parsed == ["--name", "Juan Perez", "--path", r"C:\Users\Juan\doc.txt"]

    # 2. List args pass through cleanly
    assert ch._parse_cli_args(["--flag", "42"]) == ["--flag", "42"]

    # 3. End-to-end execution via code_helper(action="run", args=str and args=list)
    with patch.object(confirm, "is_required", return_value=False):
        out_str = ch.code_helper({
            "action": "run",
            "file_path": str(script),
            "args": r'--name "Juan Perez" --path C:\Users\Juan\doc.txt',
        })
        out_list = ch.code_helper({
            "action": "run",
            "file_path": str(script),
            "args": ["--count", "3"],
        })
    assert "Juan Perez" in out_str
    assert r"C:\\Users\\Juan\\doc.txt" in out_str or r"C:\Users\Juan\doc.txt" in out_str
    assert '"--count", "3"' in out_list


# ─────────────────────────────────────────────────────────────────────────────
#  A2.4 — youtube_video: no Tkinter, HUD Qt signal, respects url, default CO
# ─────────────────────────────────────────────────────────────────────────────

def test_a2_4_youtube_video_no_tkinter_respects_url_hud_signal_and_co_default(monkeypatch):
    import actions.youtube_video as yt

    src = Path(yt.__file__).read_text(encoding="utf-8")
    assert "tkinter" not in src.lower()
    assert not hasattr(yt, "_ask_for_url")

    shown: list[tuple[str, str]] = []
    player = types.SimpleNamespace(
        write_log=lambda _m: None,
        show_content=lambda title, text: shown.append((title, text)),
    )

    monkeypatch.setattr(yt, "_TRANSCRIPT_OK", True)

    # Missing URL asks cleanly instead of opening Tkinter
    res_missing = yt.youtube_video({"action": "summarize"}, player=player)
    assert "status=ask" in res_missing

    # Provided URL is respected and summary is shown in HUD content panel
    with patch.object(yt, "_get_transcript", return_value="Hello transcript text") as m_tr, \
         patch.object(yt, "_summarize_with_gemini", return_value="Resumen conciso del video"):
        res_ok = yt.youtube_video(
            {"action": "summarize", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            player=player,
        )
    m_tr.assert_called_once_with("dQw4w9WgXcQ")
    assert "Resumen conciso del video" in res_ok
    assert shown == [("YOUTUBE — resumen", "Resumen conciso del video")]

    # Trending defaults to region="CO"
    with patch.object(yt, "_scrape_trending", return_value=[{"rank": 1, "title": "V1", "channel": "C1"}]) as m_trend:
        res_tr = yt.youtube_video({"action": "trending"}, player=player)
    m_trend.assert_called_once_with(region="CO", max_results=8)
    assert "CO" in res_tr


# ─────────────────────────────────────────────────────────────────────────────
#  A2.5 — file_processor: real XML parser with defusedxml
# ─────────────────────────────────────────────────────────────────────────────

def test_a2_5_file_processor_xml_with_defusedxml(tmp_path):
    import json
    import actions.file_processor as fp

    valid_xml = tmp_path / "catalog.xml"
    valid_xml.write_text(
        '<?xml version="1.0"?><catalog><book id="1"><title>Dune</title></book></catalog>',
        encoding="utf-8",
    )

    res_val = fp.file_processor({"file_path": str(valid_xml), "action": "validate"})
    assert "Valid XML" in res_val and "<catalog>" in res_val

    res_info = fp.file_processor({"file_path": str(valid_xml), "action": "info"})
    assert "<catalog>" in res_info and "book" in res_info

    res_fmt = fp.file_processor({"file_path": str(valid_xml), "action": "format"})
    assert "Formatted XML saved:" in res_fmt
    formatted_path = tmp_path / "catalog_formatted.xml"
    assert formatted_path.exists()
    assert "\n  <book" in formatted_path.read_text(encoding="utf-8")

    res_json = fp.file_processor({"file_path": str(valid_xml), "action": "to_json"})
    assert "Converted XML to JSON" in res_json
    converted = json.loads((tmp_path / "catalog_converted.json").read_text(encoding="utf-8"))
    assert converted["catalog"]["book"]["title"] == "Dune"

    # XXE / DTD entity bomb must be rejected by defusedxml
    xxe_xml = tmp_path / "xxe.xml"
    xxe_xml.write_text(
        '<?xml version="1.0"?>'
        '<!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>'
        '<root>&xxe;</root>',
        encoding="utf-8",
    )
    res_xxe = fp.file_processor({"file_path": str(xxe_xml), "action": "validate"})
    assert "Unsafe XML rejected" in res_xxe

    # Malformed XML returns Invalid XML (not Invalid JSON)
    bad_xml = tmp_path / "broken.xml"
    bad_xml.write_text("<root><unclosed></root>", encoding="utf-8")
    res_bad = fp.file_processor({"file_path": str(bad_xml), "action": "validate"})
    assert "Invalid XML" in res_bad


# ─────────────────────────────────────────────────────────────────────────────
#  A2.6 — Qt thread safety via pyqtSignal (providers_panel & RemoteKeyOverlay)
# ─────────────────────────────────────────────────────────────────────────────

def test_a2_6_qt_signals_thread_safe_dispatch():
    import inspect
    import os
    import threading
    import time

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from gui.overlays import RemoteKeyOverlay
    from gui.providers_panel import ProvidersOverlay

    # Static check: _prepare and _install must use _status_ready.emit, not QTimer.singleShot
    prep_src = inspect.getsource(ProvidersOverlay._prepare)
    inst_src = inspect.getsource(ProvidersOverlay._install)
    assert "QTimer.singleShot" not in prep_src and "_status_ready.emit" in prep_src
    assert "QTimer.singleShot" not in inst_src and "_status_ready.emit" in inst_src

    app = QApplication.instance() or QApplication([])

    # RemoteKeyOverlay.mark_connected called from a background thread updates UI on Qt main thread
    overlay = RemoteKeyOverlay(url="http://127.0.0.1:8000", key="TEST1234", expiry_secs=60)
    main_tid = threading.get_ident()
    slot_tids: list[int] = []
    orig_apply = overlay._apply_connected

    def _wrapped_apply():
        slot_tids.append(threading.get_ident())
        orig_apply()

    overlay._connected_sig.disconnect(overlay._apply_connected)
    overlay._connected_sig.connect(_wrapped_apply)

    t = threading.Thread(target=overlay.mark_connected)
    t.start()
    t.join(timeout=3)

    deadline = time.time() + 2.0
    while not slot_tids and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)

    assert slot_tids == [main_tid]
    assert overlay._key_lbl.text() == "CONNECTED"
    assert not overlay._ctimer.isActive()
    overlay.close()
    overlay.deleteLater()
    app.processEvents()


# ─────────────────────────────────────────────────────────────────────────────
#  A2.7 — dashboard/server.py firewall bugs (tuple unpack, _BLOCK_CACHE, Linux ports)
# ─────────────────────────────────────────────────────────────────────────────

def test_a2_7_windows_firewall_unpacks_rule_tuples_and_clears_block_cache(monkeypatch, tmp_path):
    import ctypes
    import subprocess
    from dashboard import server as ds

    captured_bat = {"content": ""}
    cache_was_none_on_recheck = {"value": False}
    call_count = {"n": 0}

    def _fake_blocking_rules():
        call_count["n"] += 1
        if call_count["n"] == 1:
            ds._BLOCK_CACHE = [("Block Python Rule", r"c:\python\python.exe")]
            return ds._BLOCK_CACHE
        # Second call after UAC: _BLOCK_CACHE must have been cleared!
        cache_was_none_on_recheck["value"] = (ds._BLOCK_CACHE is None)
        ds._BLOCK_CACHE = []
        return []

    def _fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["cmd", "/c"]:
            captured_bat["content"] = Path(cmd[2]).read_text(encoding="mbcs")
            return types.SimpleNamespace(returncode=1, stdout="", stderr="access denied")
        # netsh show rule / powershell profile checks -> pretend ports/prog exist so only blocked triggers
        return types.SimpleNamespace(returncode=0, stdout="Private", stderr="")

    fake_shell32 = types.SimpleNamespace(ShellExecuteW=lambda *a, **kw: 42)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ds, "blocking_firewall_rules", _fake_blocking_rules)
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(shell32=fake_shell32), raising=False)
    monkeypatch.setattr(ds.time, "sleep", lambda _s: None)

    ds._ensure_network_access(8000, 8001)

    bat = captured_bat["content"]
    assert 'delete rule name="Block Python Rule" dir=in' in bat
    assert "('Block Python Rule'" not in bat
    assert cache_was_none_on_recheck["value"] is True


def test_a2_7_linux_firewall_iterates_ports_without_name_error(monkeypatch):
    import subprocess
    from dashboard import server as ds

    calls: list[list[str]] = []

    def _fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        if cmd == ["ufw", "status"]:
            return types.SimpleNamespace(returncode=0, stdout="Status: active", stderr="")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(subprocess, "run", _fake_run)

    # Previously raised NameError: name 'port' is not defined
    ds._ensure_network_access(8000, 8001)
    assert any("8000/tcp" in c for c in calls)
    assert any("8001/tcp" in c for c in calls)


# ─────────────────────────────────────────────────────────────────────────────
#  A3 — Atomic memory writes & daily rotating backups (7 days)
# ─────────────────────────────────────────────────────────────────────────────

def test_a3_interrupted_write_preserves_original_memory_intact(monkeypatch, tmp_path):
    import json
    import os
    from memory import memory_manager as mm

    mem_file = tmp_path / "long_term.json"
    original = {
        "identity": {"name": {"value": "Juan", "updated": "2026-12-08"}},
        "preferences": {},
        "projects": {},
        "relationships": {},
        "wishes": {},
        "notes": {},
    }
    mem_file.write_text(json.dumps(original, indent=2), encoding="utf-8")
    monkeypatch.setattr(mm, "MEMORY_PATH", mem_file)

    # 1. Crash during os.replace leaves original file untouched and removes .tmp
    real_replace = os.replace

    def _boom_replace(_src, _dst):
        raise OSError("simulated power loss during replace")

    monkeypatch.setattr(os, "replace", _boom_replace)
    mutated = dict(original, notes={"new": {"value": "corrupt?", "updated": "2026-12-08"}})
    with pytest.raises(OSError, match="simulated power loss"):
        mm.save_memory(mutated)

    assert json.loads(mem_file.read_text(encoding="utf-8")) == original
    assert not (tmp_path / "long_term.json.tmp").exists()

    # 2. Transient PermissionError on Windows retries and succeeds
    attempts = {"n": 0}

    def _flaky_replace(src, dst):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError("antivirus lock")
        return real_replace(src, dst)

    monkeypatch.setattr(mm.os, "replace", _flaky_replace)
    monkeypatch.setattr(mm.time, "sleep", lambda _s: None)
    mm.save_memory(mutated)
    assert attempts["n"] == 3
    assert json.loads(mem_file.read_text(encoding="utf-8"))["notes"]["new"]["value"] == "corrupt?"


def test_a3_daily_rotating_backups_keep_latest_7_and_gitignored(monkeypatch, tmp_path):
    from memory import memory_manager as mm

    mem_file = tmp_path / "long_term.json"
    routines_file = tmp_path / "routines.json"
    mem_file.write_text('{"identity": {"user": {"value": "ok"}}}', encoding="utf-8")
    routines_file.write_text('{"routines": []}', encoding="utf-8")
    monkeypatch.setattr(mm, "MEMORY_PATH", mem_file)

    bdir = tmp_path / "backups"
    # Simulate 10 consecutive days of startup backups
    for day in range(1, 11):
        day_str = f"2026-12-{day:02d}"
        created = mm.backup_memory_files(backup_dir=bdir, keep_days=7, today=day_str)
        assert len(created) == 2

    # Idempotent on same day
    again = mm.backup_memory_files(backup_dir=bdir, keep_days=7, today="2026-12-10")
    assert again == []

    lt_backups = sorted(p.name for p in bdir.glob("long_term_*.json"))
    rt_backups = sorted(p.name for p in bdir.glob("routines_*.json"))
    assert len(lt_backups) == 7
    assert len(rt_backups) == 7
    assert lt_backups[0] == "long_term_2026-12-04.json"
    assert lt_backups[-1] == "long_term_2026-12-10.json"
    assert rt_backups[0] == "routines_2026-12-04.json"
    assert rt_backups[-1] == "routines_2026-12-10.json"

    # Verify memory/backups/ is in .gitignore
    gitignore = (Path(mm.BASE_DIR) / ".gitignore").read_text(encoding="utf-8")
    assert "memory/backups/" in gitignore
