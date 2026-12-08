"""
Kokoro-ONNX — expressive local neural TTS on CPU (24 kHz, batch streaming).

Selected in Phase 3 via bench_tts.py with default voice `af_sky+bf_lily`:
native 24 kHz mono output matching the speaker stream, sentence-by-sentence
async streaming via `create_stream()`, bounded ONNX CPU threads so the UI and
avatar stay smooth, and automatic multi-language switching via `follow_language`.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import threading
import time
from importlib.util import find_spec
from pathlib import Path
from typing import AsyncIterator, Optional

from . import audio
from .base import DEFAULT_CAPS, Field

MODEL_FILENAME = "kokoro-v1.0.int8.onnx"
VOICES_FILENAME = "voices-v1.0.bin"

_RELEASE_BASE = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/"
    "model-files-v1.0"
)
_FILES = {
    MODEL_FILENAME: f"{_RELEASE_BASE}/{MODEL_FILENAME}",
    VOICES_FILENAME: f"{_RELEASE_BASE}/{VOICES_FILENAME}",
}

DEFAULT_VOICE = "af_sky+bf_lily"
DEFAULT_THREADS = 2
_MAX_THREADS = 8

CURATED_VOICES = (
    "af_sky+bf_lily",
    "af_heart",
    "af_bella",
    "af_sky",
    "af_nova",
    "bf_lily",
    "af_heart+bf_emma",
    "ef_dora",
)

_MODELS: dict[tuple[str, int], object] = {}
_MODEL_LOCK = threading.Lock()


def _repo_models_dir() -> Path:
    """Default gitignored models/kokoro folder relative to the project root."""
    custom_root = os.environ.get("JARVIS_MODELS_DIR", "").strip()
    if custom_root:
        return Path(custom_root).expanduser() / "kokoro"
    return Path(__file__).resolve().parent.parent / "models" / "kokoro"


def _writable_model_dir() -> Path:
    """Preferred writable folder for Kokoro ONNX files, with user-data fallback."""
    for cand in (
        _repo_models_dir(),
        Path(__file__).resolve().parent / "voices" / "kokoro",
    ):
        try:
            cand.mkdir(parents=True, exist_ok=True)
            probe = cand / ".writable"
            probe.write_text("", encoding="utf-8")
            probe.unlink()
            return cand
        except Exception:
            pass

    import platform

    system = platform.system()
    if system == "Windows":
        root = Path(os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Roaming")
        fallback = root / "Jarvis" / "models" / "kokoro"
    elif system == "Darwin":
        fallback = Path.home() / "Library" / "Application Support" / "MarkAssistant" / "kokoro-voices"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        fallback = root / "MarkAssistant" / "kokoro-voices"
    try:
        fallback.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return fallback


def _sibling_model_dir() -> Optional[Path]:
    """Reuse pre-downloaded Kokoro models in ../pruebas_voces/modelos/kokoro if present."""
    cand = Path(__file__).resolve().parent.parent.parent / "pruebas_voces" / "modelos" / "kokoro"
    if (cand / MODEL_FILENAME).exists() and (cand / VOICES_FILENAME).exists():
        return cand
    return None


def resolve_model_dir(custom_dir: str = "") -> Path:
    """Resolve model storage folder without touching the network."""
    custom = (custom_dir or "").strip()
    if custom:
        return Path(custom).expanduser()
    for cand in (
        _repo_models_dir(),
        Path(__file__).resolve().parent / "voices" / "kokoro",
    ):
        if _files_present(cand):
            return cand
    sibling = _sibling_model_dir()
    if sibling is not None:
        return sibling
    return _writable_model_dir()


def _files_present(folder: Path) -> bool:
    return (folder / MODEL_FILENAME).exists() and (folder / VOICES_FILENAME).exists()


def _download_file(url: str, target: Path, log=None) -> None:
    import httpx

    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True) if partial.is_dir() else partial.unlink(missing_ok=True)
    t0 = time.monotonic()
    if log:
        log(f"SYS: downloading Kokoro {target.name}...")
    try:
        with httpx.Client(timeout=180.0, follow_redirects=True) as cl:
            with cl.stream("GET", url) as resp:
                resp.raise_for_status()
                with open(partial, "wb") as fh:
                    for chunk in resp.iter_bytes(65536):
                        if chunk:
                            fh.write(chunk)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    if log:
        log(f"SYS: downloaded {target.name} in {time.monotonic() - t0:.1f}s")


def ensure_models(custom_dir: str = "", log=None) -> tuple[Path, Path]:
    """Ensure model and voices binary exist locally, downloading if missing."""
    folder = resolve_model_dir(custom_dir)
    for fname, url in _FILES.items():
        path = folder / fname
        if not path.exists():
            _download_file(url, path, log=log)
    return folder / MODEL_FILENAME, folder / VOICES_FILENAME


def default_voice(language: str | None = None) -> str:
    """Return default Kokoro voice mapped from assistant_language config."""
    try:
        from memory.config_manager import get_default_kokoro_voice
        return get_default_kokoro_voice(language)
    except Exception:
        if (language or "").strip().lower().startswith("es"):
            return "ef_dora"
        return DEFAULT_VOICE


def _threads(configured=None) -> int:
    try:
        cores = os.cpu_count() or 4
    except Exception:
        cores = 4
    if configured is not None and str(configured).strip() != "":
        try:
            req = int(str(configured).strip())
            if req >= 1:
                return max(1, min(req, min(_MAX_THREADS, max(1, cores))))
        except (TypeError, ValueError):
            pass
    return max(1, min(DEFAULT_THREADS, max(1, cores // 2)))


def default_for(field_key: str) -> str:
    if field_key == "voice":
        return default_voice()
    if field_key == "cpu_threads":
        return str(_threads())
    return ""


def _parse_voice_terms(spec: str) -> list[tuple[float, str]]:
    """Parse 'af_sky+bf_lily' or '0.6*af_sky+0.4*bf_lily' into weighted names."""
    terms: list[tuple[float, str]] = []
    for raw in (spec or "").split("+"):
        part = raw.strip()
        if not part:
            continue
        if "*" in part:
            w_str, _, name = part.partition("*")
            try:
                weight = float(w_str.strip())
            except ValueError:
                weight = 1.0
            name = name.strip()
        else:
            weight, name = 1.0, part
        if name and weight > 0:
            terms.append((weight, name))
    total = sum(w for w, _ in terms)
    if total <= 0:
        return []
    return [(w / total, n) for w, n in terms]


def _infer_lang(voice_spec: str, spoken_lang: str) -> str:
    code = (spoken_lang or "").split("-")[0].split("_")[0].strip().lower()
    if code == "es":
        return "es"
    terms = _parse_voice_terms(voice_spec)
    primary = terms[0][1].lower() if terms else (voice_spec or "").lower()
    if primary.startswith(("ef_", "em_")):
        return "es"
    if primary.startswith(("bf_", "bm_")):
        return "en-gb"
    return "en-us"


def _num(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _installed_voice_names(custom_dir: str = "") -> list[str]:
    """Read voice keys from cached voices-v1.0.bin without loading ONNX."""
    folder = resolve_model_dir(custom_dir)
    vpath = folder / VOICES_FILENAME
    if not vpath.exists():
        return []
    try:
        import numpy as np

        with np.load(str(vpath), allow_pickle=False) as archive:
            return sorted(archive.files)
    except Exception:
        return []


class KokoroTTS:
    """Local CPU Kokoro-ONNX speech synthesis provider."""

    def __init__(self, cfg: dict):
        self.voice = (cfg.get("voice") or default_voice()).strip()
        self.follow = str(cfg.get("follow_language", "1")) not in ("", "0", "False", "false")
        self.speed = max(0.5, min(2.0, _num(cfg.get("speed"), 1.0)))
        self.cpu_threads = _threads(cfg.get("cpu_threads"))
        self.model_dir = (cfg.get("model_dir") or "").strip()
        self.caps = dict(DEFAULT_CAPS)
        self.caps["audio_out"] = True
        self.last_voice = ""
        self._log = cfg.get("log") or (lambda _m: None)

    def _load(self):
        model_path, voices_path = ensure_models(self.model_dir, log=self._log)
        key = (str(model_path.parent), self.cpu_threads)
        with _MODEL_LOCK:
            if key in _MODELS:
                return _MODELS[key]

        import espeakng_loader
        import onnxruntime as ort
        from kokoro_onnx import Kokoro
        from kokoro_onnx.config import EspeakConfig

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = self.cpu_threads
        opts.inter_op_num_threads = 1
        session = ort.InferenceSession(
            str(model_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        instance = Kokoro.from_session(
            session,
            str(voices_path),
            espeak_config=EspeakConfig(
                lib_path=espeakng_loader.get_library_path(),
                data_path=espeakng_loader.get_data_path(),
            ),
        )
        with _MODEL_LOCK:
            _MODELS[key] = instance
        return instance

    def _pick(self, language: str = "") -> str:
        """Follow spoken language cleanly when `follow_language` is enabled."""
        if not (self.follow and language):
            return self.voice
        code = language.split("-")[0].split("_")[0].strip().lower()
        if code == "es" and _infer_lang(self.voice, "") != "es":
            return default_voice("es")
        if code == "en" and _infer_lang(self.voice, "") == "es":
            return default_voice("en")
        return self.voice

    def _voice_style(self, kokoro, spec: str):
        terms = _parse_voice_terms(spec)
        if not terms:
            raise RuntimeError("no Kokoro voice is configured")
        if len(terms) == 1:
            return terms[0][1]
        blended = None
        for weight, name in terms:
            vec = kokoro.get_voice_style(name)
            blended = vec * weight if blended is None else blended + (vec * weight)
        return blended

    def ready_error(self) -> str:
        """Non-blocking readiness check before opening a pipeline session."""
        if find_spec("kokoro_onnx") is None:
            return ("Kokoro requires kokoro-onnx — install it in ENGINE & "
                    "PROVIDERS or pip install kokoro-onnx.")
        for mod in ("espeakng_loader", "onnxruntime"):
            if find_spec(mod) is None:
                return f"Kokoro requires {mod} (reinstall kokoro-onnx)."
        if not _parse_voice_terms(self.voice):
            return "no Kokoro voice is configured."
        return ""

    async def warmup(self, log=None) -> None:
        """Ensure ONNX files exist and warm up CPU session before first speech."""
        if log:
            self._log = log
        try:
            t0 = time.monotonic()
            kokoro = await asyncio.to_thread(self._load)
            chosen = self._pick("")
            style = await asyncio.to_thread(self._voice_style, kokoro, chosen)
            lang = _infer_lang(chosen, "")
            await asyncio.to_thread(kokoro.create, "ok", voice=style, speed=self.speed, lang=lang)
            self._log(
                f"SYS: Kokoro voice ready in {time.monotonic() - t0:.1f}s "
                f"({chosen}, {self.cpu_threads} threads)"
            )
        except Exception as e:
            self._log(f"SYS: Kokoro not ready - {type(e).__name__}: {str(e)[:100]}")

    async def speak(self, text: str, voice: str = "",
                    language: str = "") -> AsyncIterator[bytes]:
        """24 kHz mono PCM, streamed sentence-by-sentence via create_stream()."""
        from .tts_system import _split

        chosen = (voice or self._pick(language)).strip()
        if not chosen:
            raise RuntimeError("no Kokoro voice is configured")
        kokoro = await asyncio.to_thread(self._load)
        voice_obj = await asyncio.to_thread(self._voice_style, kokoro, chosen)
        lang = _infer_lang(chosen, language)
        self.last_voice = chosen

        for sentence in _split(text, max_chars=320):
            async for samples, rate in kokoro.create_stream(
                sentence,
                voice=voice_obj,
                speed=self.speed,
                lang=lang,
            ):
                pcm = audio.to_pcm16(samples)
                pcm = audio.resample(pcm, int(rate), audio.SPEAKER_RATE)
                for piece in audio.chunk(pcm):
                    yield piece

    def voices(self) -> list[tuple[str, str]]:
        """Voice choices for REFRESH button in the providers panel."""
        names = _installed_voice_names(self.model_dir)
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for preset in CURATED_VOICES:
            if preset in names or "+" in preset:
                seen.add(preset)
                out.append((preset, preset))
        for name in names:
            if name not in seen:
                out.append((name, name))
        return out

    def probe(self) -> tuple[bool, str]:
        if find_spec("kokoro_onnx") is None:
            return False, "kokoro-onnx is not installed."
        try:
            t0 = time.monotonic()
            kokoro = self._load()
            style = self._voice_style(kokoro, self.voice)
            lang = _infer_lang(self.voice, "")
            samples, rate = kokoro.create("Test.", voice=style, speed=self.speed, lang=lang)
            took = time.monotonic() - t0
        except Exception as e:
            return False, f"{type(e).__name__}: {str(e)[:120]}"
        secs = len(samples) / float(rate or 24000)
        return True, (
            f"Ready in {took:.1f}s, {secs:.1f}s of test audio, {rate} Hz "
            f"({self.voice}, {self.cpu_threads} threads)"
        )


def prepare(values: dict, report=None) -> None:
    """Download Kokoro ONNX files on a background thread when selected in UI."""
    if find_spec("kokoro_onnx") is None:
        return
    custom_dir = str((values or {}).get("model_dir") or "").strip()
    folder = resolve_model_dir(custom_dir)
    if _files_present(folder):
        if report:
            report(True, f"Kokoro models ready in {folder.name}.")
        return
    try:
        if report:
            report(None, "downloading Kokoro int8 models (~116 MB, once)...")
        t0 = time.monotonic()
        ensure_models(custom_dir)
        if report:
            report(True, f"Kokoro models ready in {time.monotonic() - t0:.1f}s.")
    except Exception as e:
        if report:
            report(False, f"{type(e).__name__}: {str(e)[:120]}")


def _make(cfg: dict) -> KokoroTTS:
    return KokoroTTS(cfg)


PROVIDER = {
    "id": "kokoro",
    "kind": "tts",
    "label": "Kokoro",
    "hint": "Expressive neural TTS on CPU (82M int8, 24 kHz streaming)",
    "requires": ("kokoro_onnx",),
    "install": "kokoro-onnx",
    "catalog": (
        {"id": "kokoro", "label": "Kokoro (on this computer)",
         "note": "free · private · expressive English/Spanish · 24 kHz",
         "local": True, "values": {}},
    ),
    "needs": (
        Field("voice", "Voice", kind="choice", choices=CURATED_VOICES,
              default="", required=False,
              hint="Default follows assistant language (af_sky+bf_lily); "
                   "supports blends like af_sky+bf_lily"),
        Field("follow_language", "Follow the language you speak", kind="bool",
              default="1", required=False,
              hint="Uses ef_dora when Spanish speech is detected"),
        Field("cpu_threads", "CPU threads", kind="choice",
              choices=("1", "2", "3", "4", "6", "8"), default="",
              required=False,
              hint="2 keeps the OpenGL avatar smooth on low-power CPUs"),
        Field("speed", "Speed", kind="number", default=1.0, required=False,
              advanced=True, hint="1.0 is normal"),
        Field("model_dir", "Model folder", kind="path", default="",
              required=False, advanced=True,
              hint="Leave empty to auto-detect or store under providers/voices/kokoro"),
    ),
    "caps": {"audio_out": True},
    "factory": _make,
}


def available() -> bool:
    return find_spec("kokoro_onnx") is not None


def choices_for(field_key: str) -> tuple:
    if field_key != "voice":
        return ()
    names = _installed_voice_names()
    seen: list[str] = []
    for preset in (default_voice(), *CURATED_VOICES):
        if preset and preset not in seen:
            seen.append(preset)
    for name in names:
        if name not in seen:
            seen.append(name)
    return tuple(seen)
