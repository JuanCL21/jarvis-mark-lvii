import functools
import json
import os
import sys
import threading
import time
from pathlib import Path

def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent

BASE_DIR    = get_base_dir()
CONFIG_DIR  = BASE_DIR / "config"
CONFIG_FILE = CONFIG_DIR / "api_keys.json"
_DEFAULT_CONFIG_FILE = CONFIG_FILE
ENV_FILE    = BASE_DIR / ".env"


def _use_profile_store() -> bool:
    """True when running against the real install config and an active profile.json exists."""
    if CONFIG_FILE != _DEFAULT_CONFIG_FILE:
        return False
    try:
        from config import paths as _paths

        return _paths.profile_config_path().is_file()
    except Exception:
        return False


def _load_dotenv_once() -> None:
    """Load key=value pairs from .env into os.environ without overriding existing vars."""
    if not ENV_FILE.exists():
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(ENV_FILE, override=False)
        return
    except Exception:
        pass
    try:
        for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass


_load_dotenv_once()

def ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

def config_exists() -> bool:
    return CONFIG_FILE.exists()


# ── Reading and writing the file ─────────────────────────────────────────────
# Many threads use this file at once: the interface, the conversation loop,
# plugins polling a server, background tasks. Every setter read the file,
# changed one key and rewrote it IN PLACE, which failed two ways:
#
#   * a reader that arrived mid-write saw half a file, parsed nothing, and
#     treated every setting as unset — wake word off, no key, Gemini mode;
#   * a SETTER that arrived mid-write did the same, then wrote its one key into
#     an otherwise empty dict — erasing every other setting for good.
#
# Writes now go to a temporary file that replaces the real one in a single step,
# so a reader sees the old file or the new one and never half of either, and
# setters in this process take turns.
_lock = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return wrapper


def _write_config(data: dict) -> None:
    ensure_config_dir()
    tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=4), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(tmp, CONFIG_FILE)
            return
        except PermissionError:
            # Windows: an antivirus scan or a reader can hold the file for a
            # moment. Worth a short wait, never a lost setting.
            if attempt == 19:
                raise
            time.sleep(0.05)


def _read_for_write() -> dict:
    """The current settings, for a setter to change one of them.

    A file that exists but cannot be parsed is set aside as
    api_keys.json.broken-<time> rather than silently replaced by one key — it
    may be a hand edit with a missing comma, and it still holds the user's key."""
    if not CONFIG_FILE.exists():
        return {}
    last = None
    for _ in range(3):
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError) as e:
            last = e
            time.sleep(0.05)
    backup = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.broken-{int(time.time())}")
    try:
        os.replace(CONFIG_FILE, backup)
        print(f"[Config] api_keys.json could not be read ({last}) - kept as {backup.name}")
    except Exception:
        pass
    return {}

@_locked
def save_api_keys(gemini_api_key: str) -> None:
    ensure_config_dir()

    data = _read_for_write()

    data["gemini_api_key"] = gemini_api_key.strip()
    if data["gemini_api_key"]:
        data.pop("local_only", None)     # a key given is a choice to use Gemini again
    _write_config(data)

def load_api_keys() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    for attempt in range(3):
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as e:
            if attempt == 2:
                # Plain text: an emoji here raised UnicodeEncodeError on a
                # Windows console, turning a failed read into a crash.
                print(f"[Config] Failed to load api_keys.json: {e}")
                return {}
            time.sleep(0.05)
    return {}

def get_gemini_key() -> str | None:
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key
    return load_api_keys().get("gemini_api_key")

def is_configured() -> bool:
    key = get_gemini_key()
    return bool(key and len(key) > 15)


def get_assistant_name() -> str:
    """Return the configured assistant name, or 'JARVIS' if not set."""
    return load_api_keys().get("assistant_name", "JARVIS") or "JARVIS"


def get_user_name() -> str:
    """Return the configured user name for addressing."""
    return load_api_keys().get("user_name", "")


@_locked
def save_assistant_config(assistant_name: str, user_name: str) -> None:
    """Persist assistant name and user name to config."""
    ensure_config_dir()
    data = _read_for_write()
    data["assistant_name"] = assistant_name.strip() or "JARVIS"
    data["user_name"] = user_name.strip()
    _write_config(data)


# ── Assistant spoken language ────────────────────────────────────────────────
# Single language setting ("en" | "es") controlling prompts, briefings, and
# local fallback STT/TTS so switching back to Spanish needs zero refactoring.
ASSISTANT_LANGUAGES = ("en", "es")
DEFAULT_ASSISTANT_LANGUAGE = "es"
LANGUAGE_NAMES = {
    "en": "English",
    "es": "Spanish",
}


def _normalize_language(code: str | None) -> str:
    c = (code or "").strip().lower()
    if c in ASSISTANT_LANGUAGES:
        return c
    if c.startswith("es") or c in ("spanish", "español", "espanol"):
        return "es"
    if c.startswith("en") or c in ("english", "inglés", "ingles"):
        return "en"
    return DEFAULT_ASSISTANT_LANGUAGE


def get_assistant_language() -> str:
    """Return the configured assistant language code ('en' or 'es')."""
    if _use_profile_store():
        from core.profiles import load_profile

        return _normalize_language(load_profile().get("assistant_language") or "es")
    return _normalize_language(load_api_keys().get("assistant_language"))


@_locked
def save_assistant_language(lang_code: str) -> str:
    """Persist assistant_language ('en' or 'es') and return the normalised code."""
    norm = _normalize_language(lang_code)
    ensure_config_dir()
    data = _read_for_write()
    data["assistant_language"] = norm
    _write_config(data)
    return norm


def get_assistant_language_name(code: str | None = None) -> str:
    """Return the English language name ('English' or 'Spanish') for prompts."""
    norm = _normalize_language(code) if code is not None else get_assistant_language()
    return LANGUAGE_NAMES.get(norm, "English")


def resolve_language_name(remembered: str = "") -> str:
    """Return the pinned spoken language name, respecting assistant_language.

    Remembered history is kept intact on disk for silence/memory continuity,
    while the single assistant_language setting stays authoritative.
    """
    _ = remembered
    return get_assistant_language_name()


DEFAULT_WHISPER_MODELS = {
    "en": "base.en",
    "es": "base",
}
DEFAULT_WHISPER_THREADS = 2
DEFAULT_PIPER_VOICES = {
    "en": "en_US-amy-medium",
    "es": "es_MX-ald-medium",
}
DEFAULT_KOKORO_VOICES = {
    "en": "af_sky+bf_lily",
    "es": "ef_dora",
}


def get_default_whisper_model(lang_code: str | None = None) -> str:
    """Return the default Whisper model variant for the active language."""
    code = _normalize_language(lang_code) if lang_code is not None else get_assistant_language()
    return DEFAULT_WHISPER_MODELS.get(code, "base.en")


def get_default_piper_voice(lang_code: str | None = None) -> str:
    """Return the default Piper voice name mapped from assistant_language."""
    code = _normalize_language(lang_code) if lang_code is not None else get_assistant_language()
    return DEFAULT_PIPER_VOICES.get(code, "en_US-amy-medium")


def get_default_kokoro_voice(lang_code: str | None = None) -> str:
    """Return the default Kokoro voice name mapped from assistant_language."""
    code = _normalize_language(lang_code) if lang_code is not None else get_assistant_language()
    return DEFAULT_KOKORO_VOICES.get(code, "af_sky+bf_lily")


# ── Assistant voice ──────────────────────────────────────────────────────────
# Gemini Live prebuilt voices. Names are proper nouns — identical in every
# language, so this list is safe to show verbatim in any locale.
AVAILABLE_VOICES = ["Charon", "Puck", "Kore", "Fenrir", "Aoede", "Leda", "Zephyr"]
DEFAULT_VOICE    = "Leda"


def get_default_voice() -> str:
    """Return the configurable default Live voice fallback."""
    v = (load_api_keys().get("default_voice", DEFAULT_VOICE) or DEFAULT_VOICE).strip()
    return v if v in AVAILABLE_VOICES else DEFAULT_VOICE


@_locked
def save_default_voice(voice_name: str) -> None:
    """Persist the configurable default Live voice fallback."""
    ensure_config_dir()
    data = _read_for_write()
    v = (voice_name or "").strip()
    data["default_voice"] = v if v in AVAILABLE_VOICES else DEFAULT_VOICE
    _write_config(data)


def get_voice() -> str:
    """Return the configured Live voice, falling back to default_voice if unset
    or if the stored value is not a voice we recognise."""
    fallback = get_default_voice()
    v = (load_api_keys().get("voice_name") or fallback).strip()
    return v if v in AVAILABLE_VOICES else fallback


@_locked
def save_voice(voice_name: str) -> None:
    """Persist the chosen Live voice. Unknown names collapse to default_voice so a
    bad value can never reach the API and break the session."""
    ensure_config_dir()
    data = _read_for_write()
    v = (voice_name or "").strip()
    fallback = (data.get("default_voice") or DEFAULT_VOICE).strip()
    if fallback not in AVAILABLE_VOICES:
        fallback = DEFAULT_VOICE
    data["voice_name"] = v if v in AVAILABLE_VOICES else fallback
    _write_config(data)


def get_wake_word_enabled() -> bool:
    """Whether local wake-word gating is on (assistant sleeps until 'Hey Jarvis')."""
    return load_api_keys().get("wake_word_enabled", False)


@_locked
def save_wake_word_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    data["wake_word_enabled"] = bool(enabled)
    _write_config(data)


def get_push_to_talk_enabled() -> bool:
    """Hold-a-key-to-speak. When on, the mic is closed unless the chord is held."""
    return load_api_keys().get("push_to_talk_enabled", False)


def save_push_to_talk_enabled(enabled: bool) -> None:
    _save_flag("push_to_talk_enabled", enabled)


HUD_STYLES = ("face", "orb")
_HUD_STYLE_ALIASES = {"core": "orb", "cara": "face", "orbe": "orb"}


def get_hud_style() -> str:
    """Which centrepiece the HUD draws: the 3D face (`face`) or the low-power
    orb (`orb`). Legacy `"core"` values map cleanly to `"orb"` so existing
    configs upgrade without breaking."""
    v = str(load_api_keys().get("hud_style", "face")).strip().lower()
    v = _HUD_STYLE_ALIASES.get(v, v)
    return v if v in HUD_STYLES else "face"


def save_hud_style(style: str) -> None:
    s = str(style or "").strip().lower()
    s = _HUD_STYLE_ALIASES.get(s, s)
    _save_flag("hud_style", s if s in HUD_STYLES else "face")


def get_ui_scale() -> float:
    """How much larger than designed the whole interface is drawn, or 0 for
    'work it out from the screen'.

    Read once, before the window exists — Qt only takes a scale factor at
    start-up, so a change here applies on the next launch."""
    try:
        v = float(load_api_keys().get("ui_scale", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    return min(v, 3.0) if v >= 0.5 else 0.0


def save_ui_scale(scale: float) -> None:
    _save_flag("ui_scale", float(scale or 0))


# ── Live-session tuning ──────────────────────────────────────────────────────
# Everything here is optional and has a working default, so an untouched
# config behaves exactly like a configured one. Each value is also a way out:
# if a future model dislikes one of these, set it back and nothing else changes.

def get_thinking_enabled() -> bool:
    """Whether the Live model may spend tokens thinking before it answers.

    Off by default. A voice assistant is judged on how fast it starts talking,
    and the reasoning that actually needs deliberation in this app is delegated
    to the planning tools, which run on a separate non-Live model.
    """
    return bool(load_api_keys().get("thinking_enabled", False))


def save_thinking_enabled(enabled: bool) -> None:
    _save_flag("thinking_enabled", enabled)


def get_turn_tuning() -> dict:
    """How eagerly the server decides you have stopped speaking.

    OFF by default, and that default was earned. Cutting turns shorter looks
    like a free speed win and is not: proactive audio has to judge whether an
    utterance was even addressed to the assistant, and a turn clipped early
    gives it less to judge, so it stays quiet — and the reply to your first
    sentence only arrives once your second one has given it enough context.
    That reads as the assistant being a turn behind, which is far worse than
    the fraction of a second the tuning saves.

    Turn it on with "turn_tuning": {"enabled": true} if your own microphone and
    speaking pace suit it. `silence_ms` is the one that is felt: the pause the
    server sits through before accepting your turn is over.
    """
    cfg = load_api_keys().get("turn_tuning")
    cfg = cfg if isinstance(cfg, dict) else {}

    def _int(key, default, lo, hi):
        try:
            return max(lo, min(hi, int(cfg.get(key, default))))
        except (TypeError, ValueError):
            return default

    return {
        "enabled":    bool(cfg.get("enabled", False)),
        "silence_ms": _int("silence_ms", 550, 200, 3000),
        "prefix_ms":  _int("prefix_ms", 150, 0, 1000),
        # "high" = quicker to decide speech has ended.
        "end_sensitivity":   str(cfg.get("end_sensitivity", "high")).lower(),
        "start_sensitivity": str(cfg.get("start_sensitivity", "default")).lower(),
    }


@_locked
def save_turn_tuning(values: dict) -> None:
    ensure_config_dir()
    data = _read_for_write()
    cur = data.get("turn_tuning")
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    data["turn_tuning"] = cur
    _write_config(data)


def get_proactive_audio_enabled() -> bool:
    """Whether the model gets to decide an utterance was not aimed at it and
    stay quiet.

    On by default — it is what stops the assistant answering the room. But it
    is also the first thing to switch off if replies ever seem to arrive a turn
    late: what looks like lag is usually the model having judged your previous
    sentence as not addressed to it, and only changing its mind once the next
    one arrives.
    """
    return bool(load_api_keys().get("proactive_audio", True))


def save_proactive_audio_enabled(enabled: bool) -> None:
    _save_flag("proactive_audio", enabled)


MEDIA_RESOLUTIONS = ("default", "low", "medium", "high")


def get_media_resolution() -> str:
    """How finely the model tokenises the screenshots and camera frames it is
    sent. 'medium' keeps on-screen text readable at a fraction of the tokens a
    full-resolution frame costs; 'low' is cheaper still but starts losing small
    text, which is most of what screen captures are for."""
    v = str(load_api_keys().get("media_resolution", "medium")).strip().lower()
    return v if v in MEDIA_RESOLUTIONS else "medium"


def save_media_resolution(value: str) -> None:
    v = str(value or "").strip().lower()
    _save_flag("media_resolution", v if v in MEDIA_RESOLUTIONS else "medium")


@_locked
def _save_flag(key: str, value) -> None:
    """Read-modify-write one key without disturbing the rest of the config."""
    ensure_config_dir()
    data = _read_for_write()
    data[key] = bool(value) if isinstance(value, bool) else value
    _write_config(data)


def get_brief_enabled() -> bool:
    return load_api_keys().get("morning_brief_enabled", True)


@_locked
def save_brief_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    data["morning_brief_enabled"] = enabled
    _write_config(data)


def get_close_to_tray() -> bool:
    """Whether clicking the window X hides JARVIS to the system tray (default True)
    instead of exiting immediately."""
    return bool(load_api_keys().get("close_to_tray", True))


@_locked
def save_close_to_tray(enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    data["close_to_tray"] = bool(enabled)
    _write_config(data)


# ── Audio devices ────────────────────────────────────────────────────────────
# Stored as device NAMES, not sounddevice indices. Indices shift every time a
# USB device is plugged in or removed, so a saved index silently starts pointing
# at a different microphone. The empty string means "system default", which is
# both the factory setting and what an unresolvable saved device falls back to —
# so unplugging a headset degrades to the built-in speakers instead of crashing.

@_locked
def _patch_config(**fields) -> None:
    """Read-modify-write one or more keys in api_keys.json.

    Every setter in this file open-coded this. Collapsing it here means a new
    setting is one line, and there is one place where a corrupt config file is
    handled instead of nine."""
    ensure_config_dir()
    data = _read_for_write()
    data.update(fields)
    _write_config(data)


def update_config(**fields) -> None:
    """Set one or more top-level settings, leaving every other one as it is.
    For code outside this file that used to rewrite api_keys.json itself."""
    _patch_config(**fields)


def get_input_device() -> str:
    """Microphone device name, or '' for the system default."""
    return (load_api_keys().get("input_device", "") or "").strip()


def save_input_device(name: str) -> None:
    _patch_config(input_device=(name or "").strip())


def get_output_device() -> str:
    """Speaker device name, or '' for the system default."""
    return (load_api_keys().get("output_device", "") or "").strip()


def save_output_device(name: str) -> None:
    _patch_config(output_device=(name or "").strip())


def get_plugin_enabled(plugin_name: str) -> bool:
    """Plugins are enabled by default the moment they're discovered (opt-out model)."""
    return load_api_keys().get("plugins_enabled", {}).get(plugin_name, True)


# ── Per-plugin settings ("tokens" / connection details) ───────────────────────
# Generic store so a plugin can declare its own config fields (PLUGIN_SETTINGS)
# and the settings UI renders + persists them WITHOUT any core edit — keeping the
# drop-in model intact. Values live under plugin_config[<namespace>][<key>].
# A namespace defaults to the plugin name, but a suite of plugins (e.g. the
# several printer plugins) can share ONE namespace.
def get_plugin_config(namespace: str) -> dict:
    """All stored values for a namespace (empty dict if none set yet)."""
    cfg = load_api_keys().get("plugin_config")
    val = cfg.get(namespace) if isinstance(cfg, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_plugin_setting(namespace: str, key: str, default=None):
    """A single value from a namespace, or `default` if unset."""
    return get_plugin_config(namespace).get(key, default)


@_locked
def save_plugin_config(namespace: str, values: dict) -> None:
    """Merge `values` into a namespace's stored config (read-modify-write, like
    every other helper here). Only the provided keys are touched."""
    ensure_config_dir()
    data = _read_for_write()
    pc = data.get("plugin_config")
    if not isinstance(pc, dict):
        pc = {}
    cur = pc.get(namespace)
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    pc[namespace] = cur
    data["plugin_config"] = pc
    _write_config(data)


@_locked
def save_plugin_enabled(plugin_name: str, enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    plugins_cfg = data.get("plugins_enabled")
    if not isinstance(plugins_cfg, dict):
        plugins_cfg = {}
    plugins_cfg[plugin_name] = enabled
    data["plugins_enabled"] = plugins_cfg
    _write_config(data)

# ── Providers: local STT/LLM/TTS and non-Gemini APIs ─────────────────────────
# Stored here rather than in a file of their own, for the same reason plugin
# settings are: one config to back up, one already in .gitignore, one place a
# user knows to look.
#
# The important property is what happens when nobody has configured anything.
# `get_provider_mode()` returns "gemini" on a config that has never heard of
# providers, and every caller checks that BEFORE importing the providers
# package — so an ordinary install never executes a line of it. This is the
# whole basis of the claim that the folder costs nothing when unused.
PROVIDER_MODE_GEMINI = "gemini"      # the conversation runs on the Live API
PROVIDER_MODE_PIPELINE = "pipeline"  # STT -> LLM -> TTS, assembled from providers


def _upgrade_ids(block: dict) -> dict:
    """Give every catalog service its own id and its own stored settings.

    One provider serves Ollama, OpenAI, MiniMax and a dozen more, and they used
    to share ONE block of settings under "openai_compat" — so the fallback and
    ② THINKING could not be two different services, picking one overwrote the
    other's address, and an API key typed for MiniMax was sent to OpenAI after
    a switch. Each service is now "<provider>@<entry>", e.g.
    "openai_compat@minimax", with settings of its own.

    An older config is converted as it is read, not by a migration step: the
    shared block moves to the service its "catalog" key names (its key belonged
    to that service and nothing else), and every reference to it follows.
    Writing the providers block back persists it; until then nothing on disk
    changes."""
    creds = block.get("creds")
    if not isinstance(creds, dict):
        return block
    creds = dict(creds)
    moved: dict = {}
    for pid, cfg in list(creds.items()):
        if "@" in pid or not isinstance(cfg, dict):
            continue
        eid = str(cfg.get("catalog") or "").strip()
        if not eid:
            continue
        new = f"{pid}@{eid}"
        creds.setdefault(new, dict(cfg))
        del creds[pid]
        moved[pid] = new
    if not moved:
        return block
    block = dict(block)
    block["creds"] = creds
    pipe = block.get("pipeline")
    if isinstance(pipe, dict):
        block["pipeline"] = {k: moved.get(v, v) for k, v in pipe.items()}
    for key in ("sidecar", "coding"):
        if block.get(key) in moved:
            block[key] = moved[block[key]]
    return block


def get_providers() -> dict:
    """The whole providers block, or an empty dict."""
    val = load_api_keys().get("providers")
    return _upgrade_ids(dict(val)) if isinstance(val, dict) else {}


def get_provider_mode() -> str:
    """Which engine holds the conversation. Defaults to Gemini Live."""
    mode = str(get_providers().get("mode", "") or "").strip().lower()
    return mode if mode in (PROVIDER_MODE_GEMINI, PROVIDER_MODE_PIPELINE) \
        else PROVIDER_MODE_GEMINI


def get_provider_config(provider_id: str) -> dict:
    """Stored settings for one provider — address, model, key, limits."""
    creds = get_providers().get("creds")
    val = creds.get(provider_id) if isinstance(creds, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_pipeline() -> dict:
    """Which provider fills each slot of the pipeline engine."""
    val = get_providers().get("pipeline")
    return dict(val) if isinstance(val, dict) else {}


def get_sidecar_provider() -> str:
    """The provider id used for one-shot calls when Gemini cannot answer them,
    or '' for none.

    Separate from the conversation on purpose: these are different jobs with
    different failure modes. Gemini's Live quota and its text quota are separate
    pools, and on the free tier it is the text pool that runs out first — which
    kills document reading, screen reasoning and code generation while the
    conversation carries on. Being able to point only those at another model,
    without changing the voice at all, is the cheapest useful thing this whole
    folder does.
    """
    return str(get_providers().get("sidecar", "") or "").strip()


@_locked
def _patch_providers(**fields) -> None:
    p = get_providers()
    p.update(fields)
    _patch_config(providers=p)


def save_provider_mode(mode: str) -> None:
    mode = (mode or "").strip().lower()
    _patch_providers(mode=mode if mode in (PROVIDER_MODE_GEMINI,
                                           PROVIDER_MODE_PIPELINE)
                     else PROVIDER_MODE_GEMINI)


@_locked
def save_provider_config(provider_id: str, values: dict) -> None:
    """Merge settings for one provider. Only the given keys are touched, so the
    panel can save one field without reading and rewriting the rest."""
    p = get_providers()
    creds = p.get("creds")
    if not isinstance(creds, dict):
        creds = {}
    cur = creds.get(provider_id)
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    creds[provider_id] = cur
    p["creds"] = creds
    _patch_config(providers=p)


@_locked
def save_pipeline(stt: str = None, llm: str = None, tts: str = None) -> None:
    """Set one or more pipeline slots. `None` leaves a slot alone; '' clears it."""
    p = get_providers()
    pipe = p.get("pipeline")
    pipe = dict(pipe) if isinstance(pipe, dict) else {}
    for slot, value in (("stt", stt), ("llm", llm), ("tts", tts)):
        if value is not None:
            pipe[slot] = str(value).strip()
    p["pipeline"] = pipe
    _patch_config(providers=p)


def save_sidecar_provider(provider_id: str) -> None:
    _patch_providers(sidecar=(provider_id or "").strip())


def get_coding_provider() -> str:
    """The service dev_agent writes code with, or '' to use whatever answers
    background requests.

    Its own setting because coding is the one background job where the model
    matters most and the request is longest — somebody may well want a strong
    coding model there and something cheap and fast for reading the screen."""
    return str(get_providers().get("coding", "") or "").strip()


def save_coding_provider(provider_id: str) -> None:
    _patch_providers(coding=(provider_id or "").strip())


def get_sidecar_first() -> bool:
    """Whether the side-call provider is tried BEFORE Gemini rather than after.

    Off by default: measured in core/gemini.py, the Gemini rungs answer a short
    request in well under a second, and a local model on ordinary hardware does
    not. On means something specific — 'I would rather this stayed on my
    machine, and I accept it being slower' — so it is a choice someone makes,
    never a default they inherit.
    """
    return bool(get_providers().get("sidecar_first", False))


def save_sidecar_first(enabled: bool) -> None:
    _patch_providers(sidecar_first=bool(enabled))


@_locked
def save_providers(mode: str = None, pipeline: dict = None, creds: dict = None,
                   sidecar: str = None, sidecar_first: bool = None,
                   coding: str = None) -> None:
    """Write the whole providers block in ONE file write.

    The settings panel used to call five setters in a row — one per provider's
    credentials, then the mode, then the pipeline, then the two side-call
    keys — and every one of them was a separate read-modify-write of
    api_keys.json. Five reads and five writes of the same file, in sequence,
    while the panel's own APPLY was already triggering a reconnect that makes
    main.py write to it too. Any interleaving loses whichever key was written
    first, and the one people noticed was the mode: set MY OWN SETUP, save,
    reopen, and it says Gemini again.

    `None` leaves a section alone; `creds` is merged per provider so a panel
    that only edited one does not have to send the others.
    """
    ensure_config_dir()
    data = _read_for_write()

    block = data.get("providers")
    block = _upgrade_ids(dict(block)) if isinstance(block, dict) else {}

    if mode is not None:
        m = str(mode).strip().lower()
        block["mode"] = m if m in (PROVIDER_MODE_GEMINI,
                                   PROVIDER_MODE_PIPELINE) else PROVIDER_MODE_GEMINI
    if pipeline is not None:
        current = block.get("pipeline")
        current = dict(current) if isinstance(current, dict) else {}
        current.update({k: str(v or "").strip() for k, v in pipeline.items()})
        block["pipeline"] = current
    if creds is not None:
        store = block.get("creds")
        store = dict(store) if isinstance(store, dict) else {}
        for pid, values in (creds or {}).items():
            one = store.get(pid)
            one = dict(one) if isinstance(one, dict) else {}
            one.update(values or {})
            store[pid] = one
        block["creds"] = store
    if sidecar is not None:
        block["sidecar"] = str(sidecar or "").strip()
    if sidecar_first is not None:
        block["sidecar_first"] = bool(sidecar_first)
    if coding is not None:
        block["coding"] = str(coding or "").strip()

    data["providers"] = block
    _write_config(data)


# ── Confirmation gate configuration (A1.2) ───────────────────────────────────

DEFAULT_CONFIRM_ACTIONS: tuple[str, ...] = (
    "computer_settings.shutdown",
    "computer_settings.restart",
    "computer_settings.toggle_wifi",
    "code_helper.run",
    "code_helper.build",
    "file_processor.run",
    "file_processor.extract",
    "dev_agent.build.install",
    "dev_agent.build.run",
    "game_updater.shutdown_when_done",
    "game_updater.schedule",
    "send_message",
)


def get_confirm_actions() -> list[str]:
    """Return the configured list of action keys that require human confirmation."""
    raw = load_api_keys().get("confirm_actions")
    if isinstance(raw, list):
        return [str(item).strip().lower() for item in raw if str(item).strip()]
    return list(DEFAULT_CONFIRM_ACTIONS)


def save_confirm_actions(actions: list[str]) -> None:
    """Persist the list of action keys that require human confirmation."""
    cleaned = [str(item).strip().lower() for item in (actions or []) if str(item).strip()]
    _patch_config(confirm_actions=cleaned)


def requires_confirmation(action_key: str) -> bool:
    """True if *action_key* (or its top-level tool prefix) requires UI confirmation."""
    key = (action_key or "").strip().lower()
    if not key:
        return False
    configured = set(get_confirm_actions())
    if key in configured:
        return True
    parts = key.split(".")
    while len(parts) > 1:
        parts.pop()
        if ".".join(parts) in configured:
            return True
    return False


# ── Unified projects directory (AJ4) ─────────────────────────────────────────

DEFAULT_PROJECTS_DIR: Path = (
    Path(r"C:\dev\jarvis-proyectos")
    if sys.platform == "win32"
    else (Path.home() / "jarvis-proyectos")
)


def get_projects_dir(*, ensure: bool = True) -> Path:
    """Return the unified projects folder used by code_helper and dev_agent."""
    raw = str(load_api_keys().get("projects_dir") or "").strip()
    path = Path(raw).expanduser() if raw else DEFAULT_PROJECTS_DIR
    if ensure:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"[Config] Could not create projects_dir {path}: {exc}")
    return path


def save_projects_dir(path: str | Path) -> None:
    """Persist the unified projects folder path in config/api_keys.json."""
    cleaned = str(Path(path).expanduser()) if path else str(DEFAULT_PROJECTS_DIR)
    _patch_config(projects_dir=cleaned)


# ── Allowed filesystem roots (AJ6) ───────────────────────────────────────────

DEFAULT_ALLOWED_ROOTS: tuple[Path, ...] = (
    (Path.home(), Path(r"C:\dev"))
    if sys.platform == "win32"
    else (Path.home(),)
)


def get_allowed_roots() -> list[Path]:
    """Return configured filesystem roots accessible to file_controller & file_processor."""
    raw = load_api_keys().get("allowed_roots")
    if isinstance(raw, list):
        parsed = [Path(str(item).strip()).expanduser() for item in raw if str(item).strip()]
        if parsed:
            return parsed
    return list(DEFAULT_ALLOWED_ROOTS)


def save_allowed_roots(roots: list[str | Path]) -> None:
    """Persist allowed filesystem roots in config/api_keys.json."""
    cleaned = [str(Path(r).expanduser()) for r in (roots or []) if str(r).strip()]
    _patch_config(allowed_roots=cleaned)


# ── World Intelligence Globe (G1 + G4-B) ─────────────────────────────────────

DEFAULT_WORLD_NEWS_LANG: str = "es-419"
DEFAULT_WORLD_QUAKE_ALERTS: bool = False


def get_world_news_lang() -> str:
    """Return preferred language code for World Intel Google News feeds."""
    if _use_profile_store():
        from core.profiles import load_profile

        raw = str(load_profile().get("world_news_lang") or "").strip()
        return raw if raw else DEFAULT_WORLD_NEWS_LANG
    raw = str(load_api_keys().get("world_news_lang") or "").strip()
    return raw if raw else DEFAULT_WORLD_NEWS_LANG


def save_world_news_lang(lang: str) -> None:
    """Persist preferred World Intel news language in profile or config/api_keys.json."""
    cleaned = str(lang or "").strip() or DEFAULT_WORLD_NEWS_LANG
    if _use_profile_store():
        from core.profiles import patch_profile

        patch_profile(world_news_lang=cleaned)
        return
    _patch_config(world_news_lang=cleaned)


def _legacy_quake_alerts_enabled(data: dict) -> bool:
    raw = data.get("world_quake_alerts")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return False


@_locked
def _migrate_legacy_world_quake_alerts() -> list[dict]:
    """Migrate legacy world_quake_alerts=True to an equivalent world_alerts rule."""
    data = _read_for_write()
    if isinstance(data.get("world_alerts"), list):
        return [dict(r) for r in data["world_alerts"] if isinstance(r, dict)]
    if _legacy_quake_alerts_enabled(data):
        migrated = [
            {
                "id": "migrated-quake-4.5",
                "kind": "quake",
                "min_mag": 4.5,
                "countries": None,
                "deliver": "both",
                "override_quiet_hours": False,
            }
        ]
        data["world_alerts"] = migrated
        data.pop("world_quake_alerts", None)
        ensure_config_dir()
        _write_config(data)
        return [dict(r) for r in migrated]
    return []


def get_world_alerts() -> list[dict]:
    """Return configured standing world alert rules (default empty list).

    Automatically migrates legacy ``world_quake_alerts: true`` into an equivalent
    rule in ``world_alerts``.
    """
    if _use_profile_store():
        from core.profiles import load_profile

        raw = load_profile().get("world_alerts")
        if isinstance(raw, list):
            return [dict(r) for r in raw if isinstance(r, dict)]
        return []
    data = load_api_keys()
    raw = data.get("world_alerts")
    if isinstance(raw, list):
        return [dict(r) for r in raw if isinstance(r, dict)]
    if _legacy_quake_alerts_enabled(data):
        return _migrate_legacy_world_quake_alerts()
    return []


@_locked
def save_world_alerts(rules: list[dict]) -> None:
    """Persist standing world alert rules in profile or config/api_keys.json."""
    cleaned = [dict(r) for r in (rules or []) if isinstance(r, dict)]
    if _use_profile_store():
        from core.profiles import patch_profile

        patch_profile(world_alerts=cleaned)
        return
    ensure_config_dir()
    data = _read_for_write()
    data["world_alerts"] = cleaned
    data.pop("world_quake_alerts", None)
    _write_config(data)


def add_world_alert(rule: dict) -> dict:
    """Append a normalized alert rule to world_alerts and persist it."""
    import secrets

    entry = dict(rule)
    if not str(entry.get("id") or "").strip():
        entry["id"] = f"alert-{secrets.token_hex(3)}"
    rules = get_world_alerts()
    rules.append(entry)
    save_world_alerts(rules)
    return entry


def remove_world_alert(rule_id: str) -> bool:
    """Remove an alert rule by id. Returns True if removed."""
    target = str(rule_id or "").strip().lower()
    if not target:
        return False
    rules = get_world_alerts()
    kept = [r for r in rules if str(r.get("id") or "").strip().lower() != target]
    if len(kept) == len(rules):
        return False
    save_world_alerts(kept)
    return True


def get_world_quake_alerts() -> bool:
    """Compatibility helper: True if any quake alert rule exists in world_alerts."""
    return any(str(r.get("kind") or "").lower() == "quake" for r in get_world_alerts())


def save_world_quake_alerts(enabled: bool) -> None:
    """Compatibility helper: maps legacy flag to world_alerts."""
    if enabled:
        rules = get_world_alerts()
        if not any(str(r.get("kind") or "").lower() == "quake" for r in rules):
            rules.append(
                {
                    "id": "migrated-quake-4.5",
                    "kind": "quake",
                    "min_mag": 4.5,
                    "countries": None,
                    "deliver": "both",
                    "override_quiet_hours": False,
                }
            )
            save_world_alerts(rules)
    else:
        rules = [r for r in get_world_alerts() if r.get("id") != "migrated-quake-4.5"]
        save_world_alerts(rules)


# ── ntfy phone notifications (G5-A) ─────────────────────────────────────────

DEFAULT_NTFY_SERVER: str = "https://ntfy.sh"


def generate_ntfy_topic() -> str:
    """Generate a high-entropy unguessable ntfy topic: 'jarvis-' + 24 urlsafe chars."""
    import secrets

    return "jarvis-" + secrets.token_urlsafe(18)[:24]


def mask_ntfy_topic(topic: str | None) -> str:
    """Mask an ntfy topic for logs/reports (treated as a secret): 'jarvis-XXXX…'."""
    s = str(topic or "").strip()
    if not s:
        return "(sin tema)"
    if len(s) <= 11:
        return s[:4] + "…"
    return s[:11] + "…"


@_locked
def rotate_ntfy_topic() -> str:
    """Atomically generate and persist a brand-new ntfy topic, invalidating the old one."""
    if _use_profile_store():
        from core.profiles import load_profile, patch_profile

        ntfy = dict(load_profile().get("ntfy") or {})
        old = str(ntfy.get("topic") or "").strip()
        topic = generate_ntfy_topic()
        while topic == old:
            topic = generate_ntfy_topic()
        patch_profile(ntfy={"topic": topic})
        return topic
    data = _read_for_write()
    old = str(data.get("ntfy_topic") or "").strip()
    topic = generate_ntfy_topic()
    while topic == old:
        topic = generate_ntfy_topic()
    data["ntfy_topic"] = topic
    ensure_config_dir()
    _write_config(data)
    return topic


def get_ntfy_server() -> str:
    """Return configured ntfy server base URL without trailing slash (default https://ntfy.sh)."""
    if _use_profile_store():
        from core.profiles import load_profile

        raw = str((load_profile().get("ntfy") or {}).get("server") or "").strip().rstrip("/")
        if raw.startswith("https://") or raw.startswith("http://"):
            return raw
        return DEFAULT_NTFY_SERVER
    raw = str(load_api_keys().get("ntfy_server") or "").strip().rstrip("/")
    if raw.startswith("https://") or raw.startswith("http://"):
        return raw
    return DEFAULT_NTFY_SERVER


@_locked
def _ensure_ntfy_topic_locked() -> str:
    if _use_profile_store():
        from core.profiles import load_profile, patch_profile

        existing = str((load_profile().get("ntfy") or {}).get("topic") or "").strip()
        if existing:
            return existing
        topic = generate_ntfy_topic()
        patch_profile(ntfy={"topic": topic})
        return topic
    data = _read_for_write()
    existing = str(data.get("ntfy_topic") or "").strip()
    if existing:
        return existing
    topic = generate_ntfy_topic()
    data["ntfy_topic"] = topic
    ensure_config_dir()
    _write_config(data)
    return topic


def get_ntfy_topic(*, create: bool = True) -> str:
    """Return configured ntfy topic; auto-generates and persists one on first use if create=True."""
    if _use_profile_store():
        from core.profiles import load_profile

        existing = str((load_profile().get("ntfy") or {}).get("topic") or "").strip()
    else:
        existing = str(load_api_keys().get("ntfy_topic") or "").strip()
    if existing:
        return existing
    if not create:
        return ""
    return _ensure_ntfy_topic_locked()


def get_ntfy_token() -> str:
    """Return optional ntfy Bearer token (empty string if unset)."""
    if _use_profile_store():
        from core.profiles import load_profile

        return str((load_profile().get("ntfy") or {}).get("token") or "").strip()
    return str(load_api_keys().get("ntfy_token") or "").strip()


def save_ntfy_config(
    *,
    server: str | None = None,
    topic: str | None = None,
    token: str | None = None,
) -> None:
    """Persist ntfy_server / ntfy_topic / ntfy_token in config/api_keys.json."""
    updates: dict = {}
    if server is not None:
        cleaned = str(server).strip().rstrip("/")
        updates["ntfy_server"] = cleaned if cleaned.startswith(("https://", "http://")) else DEFAULT_NTFY_SERVER
    if topic is not None:
        cleaned_t = str(topic).strip()
        if cleaned_t:
            updates["ntfy_topic"] = cleaned_t
    if token is not None:
        updates["ntfy_token"] = str(token).strip()
    if updates:
        _patch_config(**updates)





