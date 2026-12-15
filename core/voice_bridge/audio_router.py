"""Echo-isolated virtual audio routing and PCM resampling (soxr + numpy fallback).

Never call device discovery or blocking OutputStream playback on the PyQt6 main thread.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

_VIRTUAL_KEYWORDS = ("cable input", "cable output", "vb-audio", "virtual audio", "voicemeeter")


def _try_import_soxr() -> Any | None:
    try:
        import soxr  # type: ignore[import-not-found]
        return soxr
    except ImportError:
        return None


def _try_import_sounddevice() -> Any | None:
    try:
        import sounddevice as sd
        return sd
    except ImportError:
        return None


def resample_pcm(audio: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    """Resample 1D/2D PCM array from src_sr to dst_sr using soxr (numpy linear fallback)."""
    if src_sr <= 0 or dst_sr <= 0:
        raise ValueError(f"Sample rates must be positive: src_sr={src_sr}, dst_sr={dst_sr}")
    arr = np.asarray(audio)
    if arr.size == 0 or src_sr == dst_sr:
        return arr.copy()

    orig_dtype = arr.dtype
    is_int16 = orig_dtype == np.int16
    work = (arr.astype(np.float32) / 32768.0) if is_int16 else arr.astype(np.float32, copy=False)

    soxr_mod = _try_import_soxr()
    if soxr_mod is not None:
        resampled = np.asarray(soxr_mod.resample(work, src_sr, dst_sr), dtype=np.float32)
    else:
        n_in = work.shape[0]
        n_out = max(1, int(round(n_in * (dst_sr / float(src_sr)))))
        x_old = np.linspace(0.0, 1.0, num=n_in, endpoint=False, dtype=np.float64)
        x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False, dtype=np.float64)
        if work.ndim == 1:
            resampled = np.interp(x_new, x_old, work).astype(np.float32)
        else:
            channels = [
                np.interp(x_new, x_old, work[:, ch]) for ch in range(work.shape[1])
            ]
            resampled = np.stack(channels, axis=1).astype(np.float32)

    if is_int16:
        clipped = np.clip(resampled, -1.0, 1.0)
        return np.round(clipped * 32767.0).astype(np.int16)
    return resampled.astype(orig_dtype, copy=False) if np.issubdtype(orig_dtype, np.floating) else resampled


def to_discord_pcm_48k_stereo(audio: np.ndarray, src_sr: int = 24000) -> bytes:
    """Convert mono/stereo float32 or int16 audio into 48 kHz 16-bit stereo PCM bytes."""
    arr = np.asarray(audio)
    if arr.size == 0:
        return b""
    resampled = resample_pcm(arr, src_sr, 48000)
    if resampled.dtype != np.int16:
        clipped = np.clip(resampled.astype(np.float32, copy=False), -1.0, 1.0)
        pcm16 = np.round(clipped * 32767.0).astype(np.int16)
    else:
        pcm16 = resampled

    if pcm16.ndim == 1:
        stereo = np.column_stack((pcm16, pcm16))
    elif pcm16.shape[1] == 1:
        stereo = np.repeat(pcm16, 2, axis=1)
    else:
        stereo = pcm16[:, :2]
    return np.ascontiguousarray(stereo, dtype="<i2").tobytes()


def list_virtual_devices() -> list[dict[str, Any]]:
    """Return Windows virtual audio devices (VB-Cable, etc.) without touching Qt."""
    sd = _try_import_sounddevice()
    if sd is None:
        return []
    devices = sd.query_devices()
    out: list[dict[str, Any]] = []
    for idx, dev in enumerate(devices):
        name = str(dev.get("name", ""))
        low = name.lower()
        if any(kw in low for kw in _VIRTUAL_KEYWORDS):
            out.append(
                {
                    "index": idx,
                    "name": name,
                    "max_input_channels": int(dev.get("max_input_channels", 0)),
                    "max_output_channels": int(dev.get("max_output_channels", 0)),
                    "default_samplerate": float(dev.get("default_samplerate", 48000.0)),
                }
            )
    return out


def find_virtual_mic_device(preferred_name: str | None = None) -> int | None:
    """Find the virtual playback endpoint (e.g. 'CABLE Input') that feeds Meet's virtual mic.

    Returns None rather than falling back to physical speakers to prevent echo loops.
    """
    sd = _try_import_sounddevice()
    if sd is None:
        return None
    devices = sd.query_devices()
    needle = preferred_name.strip().lower() if preferred_name and preferred_name.strip() else None

    for idx, dev in enumerate(devices):
        if int(dev.get("max_output_channels", 0)) <= 0:
            continue
        low = str(dev.get("name", "")).lower()
        if needle and needle in low:
            return idx

    for idx, dev in enumerate(devices):
        if int(dev.get("max_output_channels", 0)) <= 0:
            continue
        low = str(dev.get("name", "")).lower()
        if "cable input" in low or ("vb-audio" in low and "input" in low):
            return idx
    return None


def find_virtual_loopback_device(preferred_name: str | None = None) -> int | None:
    """Find the virtual capture endpoint (e.g. 'CABLE Output') for optional raw audio capture."""
    sd = _try_import_sounddevice()
    if sd is None:
        return None
    devices = sd.query_devices()
    needle = preferred_name.strip().lower() if preferred_name and preferred_name.strip() else None

    for idx, dev in enumerate(devices):
        if int(dev.get("max_input_channels", 0)) <= 0:
            continue
        low = str(dev.get("name", "")).lower()
        if needle and needle in low:
            return idx

    for idx, dev in enumerate(devices):
        if int(dev.get("max_input_channels", 0)) <= 0:
            continue
        low = str(dev.get("name", "")).lower()
        if "cable output" in low or ("vb-audio" in low and "output" in low):
            return idx
    return None


def play_to_virtual_mic(
    audio: np.ndarray,
    src_sr: int = 24000,
    *,
    device_name: str | None = None,
    target_sr: int = 48000,
) -> tuple[bool, str]:
    """Play PCM audio strictly to a virtual cable device (never physical speakers)."""
    sd = _try_import_sounddevice()
    if sd is None:
        return False, "sounddevice is not installed."

    dev_idx = find_virtual_mic_device(device_name)
    if dev_idx is None:
        return (
            False,
            "No virtual audio device (VB-Cable 'CABLE Input') found. "
            "Install VB-Cable to route Meet audio without speaker echo.",
        )

    resampled = resample_pcm(np.asarray(audio, dtype=np.float32), src_sr, target_sr)
    if resampled.ndim == 1:
        resampled = resampled.reshape(-1, 1)

    channels = resampled.shape[1]
    with sd.OutputStream(
        device=dev_idx,
        samplerate=target_sr,
        channels=channels,
        dtype="float32",
    ) as stream:
        stream.write(np.ascontiguousarray(resampled, dtype=np.float32))

    duration_s = round(resampled.shape[0] / float(target_sr), 2)
    return True, f"Routed {duration_s}s audio to virtual mic device #{dev_idx} ({target_sr} Hz)."
