"""Security & bug-fix regression tests for Fase A (blindaje)."""
from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import pytest


# ── A1.1: _focus_window command injection ────────────────────────────────────

@pytest.mark.parametrize("payload", ['"); Remove-Item C:\\x; ("', "$(calc)"])
def test_a1_1_focus_window_windows_no_shell_injection(payload):
    import actions.computer_control as cc

    with patch.object(cc, "_get_os", return_value="windows"), \
         patch.object(subprocess, "run") as mock_run:
        res = cc._focus_window(payload)
    assert not mock_run.called, "Windows _focus_window must never invoke subprocess/PowerShell"
    assert isinstance(res, str) and "no visible window" in res.lower()


@pytest.mark.parametrize("payload", ['"); Remove-Item C:\\x; ("', "$(calc)"])
def test_a1_1_focus_window_mac_passes_title_as_argv_not_interpolated(payload):
    import actions.computer_control as cc

    with patch.object(cc, "_get_os", return_value="mac"), \
         patch.object(cc.time, "sleep"), \
         patch.object(subprocess, "run", return_value=MagicMock(returncode=0)) as mock_run:
        res = cc._focus_window(payload)
    assert mock_run.called
    cmd = mock_run.call_args.args[0]
    assert cmd[0] == "osascript"
    assert cmd[1] == "-e"
    # The AppleScript body itself must NEVER contain the untrusted payload
    assert payload not in cmd[2]
    assert cmd[3] == "--"
    assert cmd[4] == payload
    assert "Focused window" in res


# ── A1.2: Confirmation gate (config_manager + core/confirm + 5 actions) ──────

def test_a1_2_confirm_fails_closed_without_ui(tmp_path):
    from core import confirm

    confirm.bind(None, None, None)
    script = tmp_path / "demo.py"
    script.write_text("print(1)\n", encoding="utf-8")

    import actions.code_helper as ch
    import actions.file_processor as fp
    import actions.game_updater as gu
    import actions.send_message as sm

    assert "status=ask" in ch.code_helper({"action": "run", "file_path": str(script)})
    assert "status=ask" in ch.code_helper({"action": "build", "description": "calc"})
    assert "status=ask" in fp.file_processor({"action": "run", "file_path": str(script)})
    assert "status=ask" in gu.game_updater({"action": "schedule", "hour": 4, "minute": 0})
    assert "status=ask" in gu.game_updater({"action": "update", "shutdown_when_done": "true"})
    with patch.object(sm, "_PYAUTOGUI", True):
        assert "status=ask" in sm.send_message(
            {"platform": "whatsapp", "receiver": "Ana", "message_text": "Hola exacta"}
        )


def test_a1_2_confirm_banners_in_spanish_and_send_message_exact_text(tmp_path):
    import zipfile
    from core import confirm
    import actions.file_processor as fp
    import actions.send_message as sm

    shown: list[tuple[str, str]] = []
    confirm.bind(show=lambda t, d: shown.append((t, d)), hide=lambda: None, log=lambda _m: None)
    try:
        zpath = tmp_path / "pack.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("a.txt", "ok")
        res_ex = fp.file_processor({"action": "extract", "file_path": str(zpath)})
        assert "CONFIRMATION_PENDING" in res_ex
        assert "pack.zip" in shown[-1][1]
        confirm.resolve(False)

        with patch.object(sm, "_PYAUTOGUI", True):
            res_msg = sm.send_message(
                {"platform": "telegram", "receiver": "Carlos", "message_text": "Nos vemos a las 7"}
            )
        assert "CONFIRMATION_PENDING" in res_msg
        title, detail = shown[-1]
        assert "telegram" in detail.lower()
        assert "Carlos" in detail
        assert "Nos vemos a las 7" in detail
    finally:
        confirm.resolve(False)
        confirm.bind(None, None, None)


def test_a1_2_confirm_actions_configurable(monkeypatch):
    from memory import config_manager as cm

    assert "send_message" in cm.DEFAULT_CONFIRM_ACTIONS
    assert "dev_agent.build.install" in cm.DEFAULT_CONFIRM_ACTIONS
    assert "dev_agent.build.run" in cm.DEFAULT_CONFIRM_ACTIONS
    monkeypatch.setattr(cm, "load_api_keys", lambda: {"confirm_actions": ["send_message"]})
    assert cm.requires_confirmation("send_message") is True
    assert cm.requires_confirmation("code_helper.run") is False


def test_a1_2_dev_agent_build_blocks_without_ui(tmp_path):
    from core import confirm
    import actions.dev_agent as da

    confirm.bind(None, None, None)
    fake_plan = {
        "project_name": "demo_a12",
        "files": [{"path": "main.py", "description": "entry", "imports": []}],
        "entry_point": "main.py",
        "run_command": "python main.py",
        "dependencies": ["requests"],
    }
    with patch.object(da, "PROJECTS_DIR", tmp_path), \
         patch.object(da, "_plan_project", return_value=fake_plan), \
         patch.object(da, "_write_file", return_value="print('hi')\n"), \
         patch.object(da, "_open_vscode", return_value=False), \
         patch.object(da, "_install_dependencies") as mock_inst, \
         patch.object(da, "_run_project") as mock_run:
        res = da._build_project("demo", "python", "demo_a12", 10)
    assert not mock_inst.called
    assert not mock_run.called
    assert "confirmación" in res.lower() or "status=ask" in res.lower()

