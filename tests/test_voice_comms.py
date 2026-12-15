"""Unit tests for JARVIS isolated voice bridge (Discord Bot + Google Meet + audio router).

All tests are 100% mocked (no network, no real audio hardware, no real Chrome/Discord).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np

from config import paths
from core.voice_bridge import audio_router


def test_meet_browser_profile_dir_is_per_profile(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    p = paths.meet_browser_profile_dir("juan")
    assert p == tmp_path / "profiles" / "juan" / "meet_browser_profile"


def test_resample_pcm_numpy_fallback_and_discord_pcm() -> None:
    # 0.1s of 24 kHz mono sine -> 48 kHz (4800 samples) and 16 kHz (1600 samples)
    t = np.linspace(0.0, 0.1, 2400, endpoint=False, dtype=np.float32)
    wave_24k = (0.5 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)

    with patch.object(audio_router, "_try_import_soxr", return_value=None):
        up_48k = audio_router.resample_pcm(wave_24k, 24000, 48000)
        assert up_48k.shape == (4800,)
        assert up_48k.dtype == np.float32

        down_16k = audio_router.resample_pcm(up_48k, 48000, 16000)
        assert down_16k.shape == (1600,)

        pcm_bytes = audio_router.to_discord_pcm_48k_stereo(wave_24k, src_sr=24000)
        # 4800 frames * 2 channels * 2 bytes (int16) = 19200 bytes
        assert len(pcm_bytes) == 19200


def test_resample_pcm_uses_soxr_when_available() -> None:
    fake_soxr = MagicMock()
    fake_soxr.resample.return_value = np.zeros(4800, dtype=np.float32)
    wave_24k = np.zeros(2400, dtype=np.float32)

    with patch.object(audio_router, "_try_import_soxr", return_value=fake_soxr):
        out = audio_router.resample_pcm(wave_24k, 24000, 48000)
        assert out.shape == (4800,)
        fake_soxr.resample.assert_called_once()


def test_virtual_audio_device_detection_and_echo_guard() -> None:
    fake_sd = MagicMock()
    fake_sd.query_devices.return_value = [
        {"name": "Speakers (Realtek Audio)", "max_input_channels": 0, "max_output_channels": 2, "default_samplerate": 48000.0},
        {"name": "CABLE Input (VB-Audio Virtual Cable)", "max_input_channels": 0, "max_output_channels": 2, "default_samplerate": 48000.0},
        {"name": "CABLE Output (VB-Audio Virtual Cable)", "max_input_channels": 2, "max_output_channels": 0, "default_samplerate": 48000.0},
    ]

    with patch.object(audio_router, "_try_import_sounddevice", return_value=fake_sd):
        vdevs = audio_router.list_virtual_devices()
        assert len(vdevs) == 2
        assert audio_router.find_virtual_mic_device() == 1
        assert audio_router.find_virtual_loopback_device() == 2

        ok, msg = audio_router.play_to_virtual_mic(np.zeros(2400, dtype=np.float32), src_sr=24000)
        assert ok is True
        assert "#1" in msg

    # Without any VB-Cable present, play_to_virtual_mic refuses rather than playing to physical speakers
    fake_sd_no_cable = MagicMock()
    fake_sd_no_cable.query_devices.return_value = [
        {"name": "Speakers (Realtek Audio)", "max_input_channels": 0, "max_output_channels": 2, "default_samplerate": 48000.0},
    ]
    with patch.object(audio_router, "_try_import_sounddevice", return_value=fake_sd_no_cable):
        ok, msg = audio_router.play_to_virtual_mic(np.zeros(2400, dtype=np.float32), src_sr=24000)
        assert ok is False
        assert "VB-Cable" in msg
