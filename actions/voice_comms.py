"""JARVIS action for echo-isolated Discord (bot + web identity) and Google Meet calls."""

from __future__ import annotations

from typing import Any

from core import confirm, outcome


def _resolve_discord_mode(raw_mode: str, *, target: str = "", svc: Any = None, for_join: bool = False) -> str:
    """Resolve Discord mode ('bot' | 'web'), defaulting to 'web' unless numeric ID or bot is active."""
    clean = (raw_mode or "").strip().lower()
    if clean in ("bot", "web"):
        return clean
    if clean:
        raise ValueError(f"Invalid mode {raw_mode!r}. Use 'bot' or 'web'.")
    if for_join:
        return "bot" if target.isdigit() else "web"
    if svc is not None and not svc.discord_web.active and svc.discord.status().get("connected", False):
        return "bot"
    return "web"


def voice_comms(parameters: dict[str, Any], player=None, response=None) -> str:
    """Dispatch Discord (bot/web) and Google Meet actions through the isolated voice bridge."""
    from core.voice_bridge import audio_router, service

    params = parameters or {}
    act = str(params.get("action") or "status").strip().lower()
    target = str(params.get("target") or "").strip()
    text = str(params.get("text") or "").strip()
    raw_mode = str(params.get("mode") or "").strip().lower()
    svc = service()

    try:
        if act == "status":
            st = svc.status()
            return outcome.done(
                "voice_comms",
                sub="status",
                call_active=st["call_active"],
                discord_connected=st["discord"]["connected"],
                discord_web_active=st["discord_web"]["active"],
                meet_active=st["meet"]["active"],
                mic_muted_by_bridge=st["mic_muted_by_bridge"],
            )

        if act == "discord_status":
            mode = _resolve_discord_mode(raw_mode, svc=svc)
            if mode == "bot":
                ds = svc.discord.status()
                return outcome.done(
                    "voice_comms",
                    sub="discord_status",
                    mode="bot",
                    connected=ds["connected"],
                    channel_id=ds["channel_id"],
                    dave_e2ee=ds["dave_e2ee"],
                )
            dw = svc.discord_web.status()
            return outcome.done(
                "voice_comms",
                sub="discord_status",
                mode="web",
                active=dw["active"],
                url=dw["url"],
                muted=dw["muted"],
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
            mode = _resolve_discord_mode(raw_mode, target=target, svc=svc, for_join=True)
            if mode == "bot":
                if not target.isdigit():
                    return outcome.failed("voice_comms", "Numeric Discord voice channel ID required for mode='bot'.")
                channel_id = int(target)
                return confirm.request(
                    key="voice_comms.discord_join",
                    title="Unirse a canal de voz en Discord (Bot)",
                    detail=f"Conectar el bot oficial de JARVIS al canal de voz {channel_id}.",
                    run=lambda: _run_discord_join_bot(svc, channel_id),
                )
            if not target:
                return outcome.failed("voice_comms", "Provide a Discord channel URL or invite in target.")
            from core.voice_bridge.discord_web import validate_discord_url

            discord_url = validate_discord_url(target)
            return confirm.request(
                key="voice_comms.discord_join",
                title="Unirse a Discord Web (Identidad humana)",
                detail=f"Abrir Chrome persistente y unirse a {discord_url} (mic local pausado).",
                run=lambda: _run_discord_join_web(svc, discord_url, player),
            )

        if act == "discord_leave":
            mode = _resolve_discord_mode(raw_mode, svc=svc)
            if mode == "bot":
                svc.call(svc.discord.leave())
                return outcome.done("voice_comms", sub="discord_leave", mode="bot", connected=False)
            res = svc.call(svc._discord_web_leave(player=player))
            return outcome.done(
                "voice_comms",
                sub="discord_leave",
                mode="web",
                active=False,
                local_mic_restored=res.get("local_mic_restored", False),
            )

        if act == "discord_play":
            if raw_mode == "web":
                return outcome.failed(
                    "voice_comms",
                    "discord_play is only supported in mode='bot' (official Discord bot).",
                )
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
            if raw_mode == "web":
                return outcome.failed(
                    "voice_comms",
                    "discord_stop is only supported in mode='bot' (official Discord bot).",
                )
            svc.call(svc.discord.stop())
            return outcome.done("voice_comms", sub="discord_stop", playing=False)

        if act == "discord_speak":
            if not text:
                return outcome.failed("voice_comms", "Provide speech text in text.")
            mode = _resolve_discord_mode(raw_mode, svc=svc)
            return confirm.request(
                key="voice_comms.discord_speak",
                title=f"Hablar en Discord ({mode})",
                detail=f"Emitir voz en Discord ({mode}): {text[:120]}",
                run=lambda: (
                    _run_discord_speak_bot(svc, text)
                    if mode == "bot"
                    else _run_discord_speak_web(svc, text, player)
                ),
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


def _run_discord_join_bot(svc: Any, channel_id: int) -> str:
    try:
        res = svc.call(svc.discord.join(channel_id))
        return outcome.done(
            "voice_comms",
            sub="discord_join",
            mode="bot",
            channel_id=res.get("channel_id", channel_id),
            dave_e2ee=res.get("dave_e2ee"),
        )
    except Exception as exc:
        return outcome.failed("voice_comms", str(exc))


def _run_discord_join_web(svc: Any, discord_url: str, player: Any) -> str:
    try:
        res = svc.call(svc._discord_web_join(discord_url, headless=False, player=player))
        auth_challenge = res.get("auth_challenge")
        if auth_challenge:
            return outcome.ask(
                "voice_comms",
                f"Discord requiere verificación manual ({auth_challenge}). "
                "Complétalo en la ventana de Chrome persistente abierta y avísame para continuar.",
                sub="discord_join",
                mode="web",
                auth_challenge=auth_challenge,
            )
        return outcome.done(
            "voice_comms",
            sub="discord_join",
            mode="web",
            active=res.get("active", False),
            local_mic_paused=res.get("local_mic_paused", False),
        )
    except Exception as exc:
        return outcome.failed("voice_comms", str(exc))


def _run_discord_speak_bot(svc: Any, text: str) -> str:
    try:
        res = svc.call(svc._discord_speak(text))
        return outcome.done(
            "voice_comms", sub="discord_speak", mode="bot", spoken=res.get("spoken", False)
        )
    except Exception as exc:
        return outcome.failed("voice_comms", str(exc))


def _run_discord_speak_web(svc: Any, text: str, player: Any) -> str:
    try:
        res = svc.call(svc._discord_web_speak(text, player=player))
        if not res.get("spoken"):
            return outcome.failed("voice_comms", str(res.get("detail") or "Virtual mic unavailable."))
        return outcome.done("voice_comms", sub="discord_speak", mode="web", spoken=True)
    except Exception as exc:
        return outcome.failed("voice_comms", str(exc))


def _run_meet_join(svc: Any, meet_url: str, player: Any) -> str:
    try:
        res = svc.call(svc._meet_join(meet_url, headless=False, start_muted=True, player=player))
        auth_challenge = res.get("auth_challenge")
        if auth_challenge:
            return outcome.ask(
                "voice_comms",
                f"Google Meet requiere verificación manual ({auth_challenge}). "
                "Complétalo en la ventana de Chrome persistente abierta y avísame para continuar.",
                sub="meet_join",
                auth_challenge=auth_challenge,
            )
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
    "description": "Discord (bot/web) & Google Meet voice calls (echo-isolated). Join/speak require confirmation.",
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
                    "discord_status",
                    "meet_join",
                    "meet_leave",
                    "meet_mute",
                    "meet_speak",
                    "meet_captions",
                ],
                "description": "Op.",
            },
            "mode": {"type": "STRING", "enum": ["bot", "web"], "description": "Discord mode."},
            "target": {"type": "STRING", "description": "Channel ID/URL, track, or Meet URL."},
            "text": {"type": "STRING", "description": "Speech text."},
            "muted": {"type": "BOOLEAN", "description": "Mute."},
            "limit": {"type": "INTEGER", "description": "Captions."},
        },
        "required": ["action"],
    },
    "handler": voice_comms,
}
