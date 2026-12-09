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
