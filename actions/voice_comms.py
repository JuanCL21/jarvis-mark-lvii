"""JARVIS action for echo-isolated Discord official bot voice/music and Google Meet calls."""

from __future__ import annotations

import json
from typing import Any

from core import confirm, outcome


def voice_comms(parameters: dict[str, Any], player=None, response=None) -> str:
    """Dispatch Discord official bot and Google Meet actions through the isolated voice bridge."""
    from core.voice_bridge import audio_router, service

    params = parameters or {}
    act = str(params.get("action") or "status").strip().lower()
    target = str(params.get("target") or "").strip()
    text = str(params.get("text") or "").strip()
    svc = service()

    try:
        if act == "status":
            st = svc.status()
            return outcome.done(
                "voice_comms",
                sub="status",
                call_active=st["call_active"],
                discord_connected=st["discord"]["connected"],
                meet_active=st["meet"]["active"],
                mic_muted_by_bridge=st["mic_muted_by_bridge"],
            )

        if act == "audio_devices":
            devs = audio_router.list_virtual_devices()
            names = ", ".join(f"#{d['index']}:{d['name']}" for d in devs) or "none"
            return outcome.done(
                "voice_comms",
                sub="audio_devices",
                count=len(devs),
                devices=names,
            )

        if act == "discord_join":
            if not target.isdigit():
                return outcome.failed("voice_comms", "Numeric Discord voice channel ID required in target.")
            channel_id = int(target)
            return confirm.request(
                key="voice_comms.discord_join",
                title="Unirse a canal de voz en Discord",
                detail=f"Conectar el bot oficial de JARVIS al canal de voz {channel_id}.",
                run=lambda: _run_discord_join(svc, channel_id),
            )

        if act == "discord_leave":
            svc.call(svc.discord.leave())
            return outcome.done("voice_comms", sub="discord_leave", connected=False)

        if act == "discord_play":
            if not target:
                return outcome.failed("voice_comms", "Provide a song query or URL in target.")
            res = svc.call(svc.discord.play(target))
            safe_title = outcome.untrusted("discord_track", res.get("title", target))
            return (
                outcome.done(
                    "voice_comms",
                    sub="discord_play",
                    started_now=res.get("started_now", False),
                    queue_len=res.get("queue_len", 0),
                )
                + "\n"
                + safe_title
            )

        if act == "discord_stop":
            svc.call(svc.discord.stop())
            return outcome.done("voice_comms", sub="discord_stop", playing=False)

        if act == "discord_speak":
            if not text:
                return outcome.failed("voice_comms", "Provide speech text in text.")
            return confirm.request(
                key="voice_comms.discord_speak",
                title="Hablar en canal de voz de Discord",
                detail=f"Emitir voz en Discord: {text[:120]}",
                run=lambda: _run_discord_speak(svc, text),
            )

        if act == "meet_join":
            if not target:
                return outcome.failed("voice_comms", "Provide a https://meet.google.com/... URL in target.")
            from core.voice_bridge.meet_client import validate_meet_url

            meet_url = validate_meet_url(target)
            return confirm.request(
                key="voice_comms.meet_join",
                title="Unirse a reunión de Google Meet",
                detail=f"Abrir Chrome persistente y unirse a {meet_url} (mic local pausado para evitar eco).",
                run=lambda: _run_meet_join(svc, meet_url, player),
            )

        if act == "meet_leave":
            res = svc.call(svc._meet_leave(player=player))
            return outcome.done(
                "voice_comms",
                sub="meet_leave",
                active=False,
                local_mic_restored=res.get("local_mic_restored", False),
            )

        if act == "meet_mute":
            muted = bool(params.get("muted", True))
            res = svc.call(svc.meet.set_muted(muted))
            return outcome.done("voice_comms", sub="meet_mute", muted=res.get("muted", muted))

        if act == "meet_speak":
            if not text:
                return outcome.failed("voice_comms", "Provide speech text in text.")
            return confirm.request(
                key="voice_comms.meet_speak",
                title="Hablar en Google Meet (VB-Cable)",
                detail=f"Emitir voz por micrófono virtual en Meet: {text[:120]}",
                run=lambda: _run_meet_speak(svc, text, player),
            )

        if act == "meet_captions":
            limit = int(params.get("limit") or 15)
            lines = svc.meet.read_captions(limit=limit)
            if not lines:
                return outcome.done("voice_comms", sub="meet_captions", count=0)
            wrapped = outcome.untrusted("google_meet_captions", "\n".join(lines))
            return outcome.done("voice_comms", sub="meet_captions", count=len(lines)) + "\n" + wrapped

        return outcome.failed("voice_comms", f"Unknown action: {act}")
    except Exception as exc:
        return outcome.failed("voice_comms", str(exc))


def _run_discord_join(svc: Any, channel_id: int) -> str:
    try:
        res = svc.call(svc.discord.join(channel_id))
        return outcome.done(
            "voice_comms",
            sub="discord_join",
            channel_id=res.get("channel_id", channel_id),
            dave_e2ee=res.get("dave_e2ee"),
        )
    except Exception as exc:
        return outcome.failed("voice_comms", str(exc))


def _run_discord_speak(svc: Any, text: str) -> str:
    try:
        res = svc.call(svc._discord_speak(text))
        return outcome.done("voice_comms", sub="discord_speak", spoken=res.get("spoken", False))
    except Exception as exc:
        return outcome.failed("voice_comms", str(exc))


def _run_meet_join(svc: Any, meet_url: str, player: Any) -> str:
    try:
        res = svc.call(svc._meet_join(meet_url, headless=False, start_muted=True, player=player))
        return outcome.done(
            "voice_comms",
            sub="meet_join",
            active=res.get("active", False),
            local_mic_paused=res.get("local_mic_paused", False),
        )
    except Exception as exc:
        return outcome.failed("voice_comms", str(exc))


def _run_meet_speak(svc: Any, text: str, player: Any) -> str:
    try:
        res = svc.call(svc._meet_speak(text, player=player))
        if not res.get("spoken"):
            return outcome.failed("voice_comms", str(res.get("detail") or "Virtual mic unavailable."))
        return outcome.done("voice_comms", sub="meet_speak", spoken=True)
    except Exception as exc:
        return outcome.failed("voice_comms", str(exc))


TOOL = {
    "name": "voice_comms",
    "description": (
        "Discord official bot voice/music & Google Meet calls (echo-isolated). "
        "Join/speak require confirmation."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": [
                    "status",
                    "audio_devices",
                    "discord_join",
                    "discord_leave",
                    "discord_play",
                    "discord_stop",
                    "discord_speak",
                    "meet_join",
                    "meet_leave",
                    "meet_mute",
                    "meet_speak",
                    "meet_captions",
                ],
                "description": "Operation.",
            },
            "target": {"type": "STRING", "description": "Channel ID, track/URL, or Meet URL."},
            "text": {"type": "STRING", "description": "Speech text."},
            "muted": {"type": "BOOLEAN", "description": "Mute state."},
            "limit": {"type": "INTEGER", "description": "Caption lines."},
        },
        "required": ["action"],
    },
    "handler": voice_comms,
}
