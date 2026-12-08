"""Tests for localized Windows pseudo-device filtering in core/audio_devices.py."""
from __future__ import annotations

import platform
from unittest.mock import MagicMock, patch

import pytest

from core import audio_devices as ad


@pytest.mark.parametrize("name", [
    "Asignador de sonido Microsoft - Input",
    "Asignador de sonido Microsoft - Output",
    "Controlador primario de captura de sonido",
    "Controlador primario de sonido",
    "Microsoft Sound Mapper - Input",
    "Microsoft Sound Mapper - Output",
    "Primary Sound Capture Driver",
    "Primary Sound Driver",
    "Primärer Soundaufnahmetreiber",
    "Mappage de sons Microsoft - Output",
    "Driver de captura de som primário",
    "sysdefault",
    "dmix",
])
def test_pseudo_devices_filtered_multilingual(name):
    assert ad._is_pseudo(name) is True
    assert ad.resolve(name, "input") is None
    assert ad.resolve(name, "output") is None


def test_real_hardware_not_filtered():
    for real in (
        "Micrófono (2- Logitech USB Headset)",
        "Altavoces (2- Logitech USB Headset)",
        "Realtek Digital Output (2- Realtek(R) Audio)",
    ):
        assert ad._is_pseudo(real) is False


def test_windows_structural_pseudo_detection_any_language():
    hostapis = [
        {"name": "MME", "devices": [0, 1, 2, 3], "default_input_device": 1, "default_output_device": 3},
        {"name": "Windows DirectSound", "devices": [4, 5, 6, 7], "default_input_device": 4, "default_output_device": 6},
    ]
    # Arbitrary unknown language names — still detected structurally!
    mme_mapper_in = {"name": "Klingon Mapper - Input", "hostapi": 0, "max_input_channels": 2, "max_output_channels": 0}
    mme_real_in = {"name": "Logitech Mic", "hostapi": 0, "max_input_channels": 1, "max_output_channels": 0}
    ds_primary_in = {"name": "Klingon Primary Capture", "hostapi": 1, "max_input_channels": 2, "max_output_channels": 0}
    ds_real_in = {"name": "Logitech Mic", "hostapi": 1, "max_input_channels": 1, "max_output_channels": 0}

    assert ad._is_windows_pseudo(0, mme_mapper_in, hostapis, "input") is True
    assert ad._is_windows_pseudo(1, mme_real_in, hostapis, "input") is False
    assert ad._is_windows_pseudo(4, ds_primary_in, hostapis, "input") is True
    assert ad._is_windows_pseudo(5, ds_real_in, hostapis, "input") is False


def test_query_filters_pseudos_and_prioritizes_real_default(monkeypatch):
    fake_hostapis = [
        {"name": "MME", "devices": [0, 1, 2, 3, 4, 5], "default_input_device": 2, "default_output_device": 5},
        {"name": "Windows DirectSound", "devices": [6, 7, 8], "default_input_device": 6, "default_output_device": -1},
        {"name": "Windows WASAPI", "devices": [9, 10], "default_input_device": 9, "default_output_device": 10},
    ]
    fake_devices = [
        {"name": "Asignador de sonido Microsoft - Input", "hostapi": 0, "max_input_channels": 2, "max_output_channels": 0},
        {"name": "Steam Virtual Mic", "hostapi": 0, "max_input_channels": 1, "max_output_channels": 0},
        {"name": "Micrófono (Logitech USB)", "hostapi": 0, "max_input_channels": 1, "max_output_channels": 0},
        {"name": "Asignador de sonido Microsoft - Output", "hostapi": 0, "max_input_channels": 0, "max_output_channels": 2},
        {"name": "Steam Speakers", "hostapi": 0, "max_input_channels": 0, "max_output_channels": 2},
        {"name": "Altavoces (Logitech USB)", "hostapi": 0, "max_input_channels": 0, "max_output_channels": 2},
        {"name": "Controlador primario de captura de sonido", "hostapi": 1, "max_input_channels": 2, "max_output_channels": 0},
        {"name": "Steam Virtual Mic", "hostapi": 1, "max_input_channels": 1, "max_output_channels": 0},
        {"name": "Micrófono (Logitech USB)", "hostapi": 1, "max_input_channels": 1, "max_output_channels": 0},
        {"name": "Micrófono (Logitech USB)", "hostapi": 2, "max_input_channels": 1, "max_output_channels": 0},
        {"name": "Altavoces (Logitech USB)", "hostapi": 2, "max_input_channels": 0, "max_output_channels": 2},
    ]

    fake_sd = MagicMock()
    fake_sd.query_devices.return_value = fake_devices
    fake_sd.query_hostapis.return_value = fake_hostapis

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(ad, "_usable", lambda idx, kind: True)
    monkeypatch.setattr(ad, "_transport_works", lambda idx, kind, key: True)
    monkeypatch.setattr(ad, "_cache", None)

    with patch.dict("sys.modules", {"sounddevice": fake_sd}):
        res = ad._query()

    assert res["input"] == ["Micrófono (Logitech USB)", "Steam Virtual Mic"]
    assert res["output"] == ["Altavoces (Logitech USB)", "Steam Speakers"]
    assert ad.resolve("", "input") is None
    assert ad.resolve(ad.DEFAULT_LABEL, "output") is None
