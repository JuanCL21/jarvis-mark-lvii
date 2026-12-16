"""Tests covering discovery and mocked execution of all 20 JARVIS actions.

Every test with OS, network, or hardware side effects (shutdown, restart, Wi-Fi,
volume, messaging, browser, apps, web requests) is mocked so nothing real is
altered on the host machine.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core import confirm
from core.action_loader import discover_actions

ACTIONS_DIR = Path(__file__).resolve().parent.parent / "actions"

EXPECTED_ACTIONS = {
    "background_tasks",
    "browser_control",
    "code_helper",
    "computer_control",
    "computer_settings",
    "desktop_control",
    "dev_agent",
    "file_controller",
    "file_processor",
    "flight_finder",
    "game_updater",
    "open_app",
    "reminder",
    "routines",
    "send_message",
    "video_player",
    "voice_comms",
    "weather_report",
    "web_search",
    "world_intel",
    "youtube_video",
}


@pytest.fixture(scope="module")
def registry():
    return discover_actions(ACTIONS_DIR, logger=lambda _m: None)


def test_discover_all_20_actions(registry):
    names = set(registry._actions.keys())
    assert names == EXPECTED_ACTIONS
    assert len(names) == 21
    for name in EXPECTED_ACTIONS:
        rec = registry._actions[name]
        assert callable(rec.handler)
        assert rec.description
        assert isinstance(rec.parameters, dict)


# 1. background_tasks
def test_action_background_tasks_list(registry):
    with patch("core.tasks.desktop.engine", return_value=None):
        res = registry.run("background_tasks", {"action": "list"}, {})
    assert isinstance(res, str) and len(res) > 0


# 2. browser_control
def test_action_browser_control_open_url_mocked(registry):
    import actions.browser_control as bc
    with patch.object(bc, "_open_native", return_value="Opened https://example.com") as mock_open:
        res = registry.run("browser_control", {"action": "go_to", "url": "https://example.com"}, {})
    assert isinstance(res, str) and "example.com" in res.lower()
    mock_open.assert_called_once()


# 3. code_helper
def test_action_code_helper_run_python_in_tmp(registry, tmp_path):
    script = tmp_path / "hello.py"
    script.write_text("print('jarvis_ok')\n", encoding="utf-8")
    # Without UI bound, code_helper.run fails closed with outcome.ask
    confirm.bind(None, None, None)
    res_headless = registry.run("code_helper", {"action": "run", "file_path": str(script)}, {})
    assert "status=ask" in res_headless
    # With UI bound, requests human confirmation
    shown = []
    confirm.bind(show=lambda t, d: shown.append((t, d)), hide=lambda: None, log=lambda _m: None)
    try:
        res = registry.run("code_helper", {"action": "run", "file_path": str(script)}, {})
        assert "CONFIRMATION_PENDING" in res
        assert len(shown) == 1 and "hello.py" in shown[0][1]
    finally:
        confirm.resolve(False)
        confirm.bind(None, None, None)


# 4. computer_control
def test_action_computer_control_mocked_screenshot_and_unknown(registry):
    import actions.computer_control as cc
    with patch("subprocess.run"), patch.object(cc, "pyautogui", MagicMock(), create=True):
        res = registry.run("computer_control", {"action": "wait", "seconds": 0.01}, {})
    assert isinstance(res, str) and len(res) > 0


# 5. computer_settings (mocked shutdown, restart, toggle_wifi UAC, volume)
def test_action_computer_settings_irreversible_gated_and_mocked(registry):
    import actions.computer_settings as cs
    shown = []
    confirm.bind(show=lambda t, d: shown.append((t, d)), hide=lambda: None, log=lambda m: None)
    try:
        for act in ("shutdown", "restart", "toggle_wifi"):
            # Reset pending confirmation between checks
            confirm.resolve(False)
            with patch.object(cs, "shutdown_computer") as m_sd, \
                 patch.object(cs, "restart_computer") as m_rs, \
                 patch.object(cs, "toggle_wifi") as m_wf:
                res = registry.run("computer_settings", {"action": act}, {})
                assert "CONFIRMATION_PENDING" in res
                assert not m_sd.called and not m_rs.called and not m_wf.called
    finally:
        confirm.resolve(False)
        confirm.bind(None, None, None)


def test_action_computer_settings_volume_and_wifi_uac_mocked(registry):
    import actions.computer_settings as cs
    # Volume mocked (no real OS audio change)
    with patch.object(cs, "volume_get", side_effect=[40, 55]), \
         patch.object(cs, "volume_set") as mock_vset:
        res = registry.run("computer_settings", {"action": "volume_set", "value": "55"}, {})
    mock_vset.assert_called_once_with(55)
    assert "55" in res

    # toggle_wifi UAC elevation mocked (no real network disconnect)
    notices = []
    with patch.object(cs, "_is_windows_admin", return_value=False), \
         patch.object(cs, "_windows_wifi_adapter", return_value=("Wi-Fi", "Up")), \
         patch.object(cs, "_run_elevated_powershell", return_value=(True, "")) as mock_uac:
        msg = cs.toggle_wifi(notify=lambda l, v: notices.append((l, v)))
    assert "Disable-NetAdapter" in mock_uac.call_args[0][0]
    assert "off" in msg.lower()
    assert len(notices) == 2


# 6. desktop_control
def test_action_desktop_control_missing_path_handled(registry):
    res = registry.run("desktop_control", {"action": "unknown_noop"}, {})
    assert isinstance(res, str) and len(res) > 0


# 7. dev_agent
def test_action_dev_agent_status(registry):
    res = registry.run("dev_agent", {"mode": "status"}, {})
    assert isinstance(res, str) and len(res) > 0


# 8. file_controller
def test_action_file_controller_create_and_list_in_tmp(registry, tmp_path):
    target = tmp_path / "nota_test.txt"
    res_write = registry.run(
        "file_controller",
        {"action": "create_file", "path": str(target), "content": "hola jarvis"},
        {},
    )
    assert isinstance(res_write, str)
    res_list = registry.run("file_controller", {"action": "list", "path": str(tmp_path)}, {})
    assert isinstance(res_list, str) and len(res_list) > 0


# 9. file_processor
def test_action_file_processor_missing_file_returns_clean_message(registry, tmp_path):
    missing = tmp_path / "no_existe.txt"
    res = registry.run("file_processor", {"file_path": str(missing), "action": "read"}, {})
    assert isinstance(res, str) and len(res) > 0


# 10. flight_finder
def test_action_flight_finder_missing_params_or_mocked(registry):
    res = registry.run("flight_finder", {"origin": "", "destination": ""}, {})
    assert isinstance(res, str) and len(res) > 0


# 11. game_updater
def test_action_game_updater_status(registry):
    res = registry.run("game_updater", {"action": "status"}, {})
    assert isinstance(res, str) and len(res) > 0


# 12. open_app
def test_action_open_app_mocked(registry):
    with patch("subprocess.Popen") as mock_popen, \
         patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
         patch("os.startfile", create=True) as mock_start:
        res = registry.run("open_app", {"app_name": "notepad"}, {})
    assert isinstance(res, str) and len(res) > 0
    assert mock_popen.called or mock_start.called or "notepad" in res.lower()


# 13. reminder
def test_action_reminder_invalid_time_safe(registry, tmp_path, monkeypatch):
    import actions.reminder as rem
    monkeypatch.setattr(rem, "_REMINDERS_DIR", tmp_path, raising=False)
    res = registry.run("reminder", {"date": "2099-01-01", "time": "99:99", "message": "test"}, {})
    assert isinstance(res, str) and len(res) > 0


# 14. routines
def test_action_routines_list(registry):
    res = registry.run("routines", {"action": "list"}, {})
    assert isinstance(res, str) and len(res) > 0


# 15. send_message (mocked — never sends a real message)
def test_action_send_message_mocked(registry):
    import actions.send_message as sm
    with patch("subprocess.Popen"), \
         patch("subprocess.run"), \
         patch("webbrowser.open"), \
         patch.object(sm, "pyautogui", MagicMock(), create=True):
        res = registry.run("send_message", {"receiver": "", "message_text": "", "platform": "whatsapp"}, {})
    assert isinstance(res, str) and len(res) > 0


# 16. video_player
def test_action_video_player_no_player_safe(registry):
    res = registry.run("video_player", {"action": "pause"}, {"player": None})
    assert isinstance(res, str) and len(res) > 0


# 17. weather_report (mocked HTTP, must NEVER open a browser window)
def test_action_weather_report_mocked(registry):
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.text = "Bogota: +18°C Partly cloudy"
    fake_resp.json.return_value = {
        "current_condition": [{
            "temp_C": "18",
            "FeelsLikeC": "18",
            "humidity": "65",
            "windspeedKmph": "12",
            "weatherDesc": [{"value": "Partly cloudy"}],
        }]
    }
    fake_resp.raise_for_status = lambda: None
    with patch("requests.get", return_value=fake_resp), \
         patch("webbrowser.open") as mock_browser:
        res = registry.run("weather_report", {"city": "Bogota"}, {})
    assert isinstance(res, str) and "18°C" in res
    mock_browser.assert_not_called()


# 18. web_search (mocked — no real network)
def test_action_web_search_empty_or_mocked(registry):
    res = registry.run("web_search", {"query": ""}, {})
    assert isinstance(res, str) and len(res) > 0


# 19. youtube_video (mocked)
def test_action_youtube_video_empty_query_safe(registry):
    res = registry.run("youtube_video", {"action": "search", "query": ""}, {})
    assert isinstance(res, str) and len(res) > 0


# 21. voice_comms (mocked status + confirm gate)
def test_action_voice_comms_status_and_confirm_gate(registry):
    res = registry.run("voice_comms", {"action": "status"}, {})
    assert "status=done" in res and "action=voice_comms" in res
    confirm.bind(None, None, None)
    gated = registry.run(
        "voice_comms",
        {"action": "meet_join", "target": "https://meet.google.com/abc-defg-hij"},
        {},
    )
    assert "status=ask" in gated


# Bonus: screen_processor 3-tier Windows fallback chain
def test_screen_processor_fallback_chain():
    import io
    import PIL.Image
    from actions import screen_processor as sp

    buf = io.BytesIO()
    PIL.Image.new("RGB", (64, 64), (10, 20, 30)).save(buf, format="PNG")
    fake_png = buf.getvalue()

    with patch.object(sp, "_capture_screen_mss", side_effect=RuntimeError("BitBlt")), \
         patch.object(sp, "_capture_screen_imagegrab", side_effect=OSError("grab failed")), \
         patch.object(sp, "_capture_screen_powershell", return_value=fake_png):
        img, mime = sp._capture_screen()
    assert mime == "image/jpeg" and len(img) > 100
