"""Official Discord Bot voice & music adapter (py-cord + davey DAVE E2EE + yt-dlp/FFmpeg).

Strictly uses an Official Discord Bot token (never user tokens / self-bots).
Streams audio directly over Discord's UDP/DAVE voice gateway (zero Windows audio echo).
"""

from __future__ import annotations

import asyncio
import collections
import io
import json
import os
import shutil
from typing import Any


def _get_discord_bot_token() -> str | None:
    """Read DISCORD_BOT_TOKEN from env or config/api_keys.json without logging it."""
    env_tok = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if env_tok:
        return env_tok
    try:
        from memory.config_manager import CONFIG_FILE
        if CONFIG_FILE.is_file():
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw = str(data.get("discord_bot_token") or "").strip()
                if raw:
                    return raw
    except Exception:
        pass
    return None


def _try_import_discord() -> Any | None:
    try:
        import discord  # type: ignore[import-not-found]
        return discord
    except ImportError:
        return None


def _try_import_davey() -> Any | None:
    try:
        import davey  # type: ignore[import-not-found]
        return davey
    except ImportError:
        return None


def _try_import_yt_dlp() -> Any | None:
    try:
        import yt_dlp  # type: ignore[import-not-found]
        return yt_dlp
    except ImportError:
        return None


def _resolve_yt_dlp_stream(query_or_url: str) -> tuple[str, str]:
    """Resolve a URL or search query into (title, direct_audio_url) via yt-dlp."""
    yt_dlp = _try_import_yt_dlp()
    if yt_dlp is None:
        raise RuntimeError("yt-dlp is not installed.")

    target = query_or_url.strip()
    if not target:
        raise ValueError("Empty music query or URL.")
    if not (target.startswith("http://") or target.startswith("https://")):
        target = f"ytsearch1:{target}"

    opts = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "ytsearch1",
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target, download=False)
        if not isinstance(info, dict):
            raise RuntimeError("yt-dlp returned no playable info.")
        if "entries" in info and info["entries"]:
            info = info["entries"][0]
        stream_url = str(info.get("url") or "").strip()
        title = str(info.get("title") or query_or_url).strip()
        if not stream_url:
            raise RuntimeError("No direct audio stream URL found.")
        return title, stream_url


class DiscordVoiceAdapter:
    """Async lifecycle manager for the Official Discord Voice Bot."""

    def __init__(self) -> None:
        self._client: Any | None = None
        self._bot_task: asyncio.Task[Any] | None = None
        self._ready_event: asyncio.Event | None = None
        self._voice_client: Any | None = None
        self._queue: collections.deque[tuple[str, str]] = collections.deque()
        self._current_title: str | None = None

    def _is_dave_active(self) -> bool | None:
        vc = self._voice_client
        if vc is None:
            return None
        fn = getattr(vc, "is_dave_connection", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return None
        return None

    async def ensure_started(self, timeout: float = 15.0) -> None:
        """Start the official Discord bot client if not already running."""
        if self._client is not None and self._ready_event is not None and self._ready_event.is_set():
            return

        discord = _try_import_discord()
        if discord is None:
            raise RuntimeError(
                "py-cord[voice] is not installed. "
                "Install with: pip install \"py-cord[voice]\" davey>=0.1.6"
            )
        token = _get_discord_bot_token()
        if not token:
            raise RuntimeError(
                "DISCORD_BOT_TOKEN is not configured. "
                "Set DISCORD_BOT_TOKEN in .env or discord_bot_token in config/api_keys.json."
            )

        intents = discord.Intents.default()
        intents.guilds = True
        intents.voice_states = True

        client = discord.Client(intents=intents)
        ready_ev = asyncio.Event()

        @client.event
        async def on_ready() -> None:
            ready_ev.set()

        self._client = client
        self._ready_event = ready_ev
        self._bot_task = asyncio.create_task(client.start(token), name="discord-bot")

        try:
            await asyncio.wait_for(ready_ev.wait(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            await self.close()
            raise RuntimeError("Timed out waiting for Discord Bot gateway login.") from exc

    async def join(self, channel_id: int) -> dict[str, Any]:
        """Connect the official bot to a Discord voice channel by numeric channel ID."""
        await self.ensure_started()
        assert self._client is not None

        channel = self._client.get_channel(int(channel_id))
        if channel is None:
            fetch = getattr(self._client, "fetch_channel", None)
            if callable(fetch):
                channel = await fetch(int(channel_id))
        if channel is None or not hasattr(channel, "connect"):
            raise RuntimeError(f"Discord voice channel {channel_id} not found or not connectable.")

        if self._voice_client is not None and getattr(self._voice_client, "is_connected", lambda: False)():
            move_to = getattr(self._voice_client, "move_to", None)
            if callable(move_to):
                await move_to(channel)
            else:
                await self._voice_client.disconnect(force=True)
                self._voice_client = await channel.connect()
        else:
            self._voice_client = await channel.connect()

        return {
            "connected": True,
            "channel_id": int(channel_id),
            "channel_name": str(getattr(channel, "name", channel_id)),
            "dave_e2ee": self._is_dave_active(),
        }

    async def leave(self) -> dict[str, Any]:
        """Stop playback, clear queue, and disconnect from Discord voice."""
        self._queue.clear()
        self._current_title = None
        if self._voice_client is not None:
            try:
                if getattr(self._voice_client, "is_playing", lambda: False)():
                    self._voice_client.stop()
                await self._voice_client.disconnect(force=True)
            finally:
                self._voice_client = None
        return {"connected": False, "queue_len": 0}

    def _play_next_from_queue(self, loop: asyncio.AbstractEventLoop) -> None:
        vc = self._voice_client
        if vc is None or not self._queue:
            self._current_title = None
            return
        discord = _try_import_discord()
        if discord is None:
            self._current_title = None
            return
        title, stream_url = self._queue.popleft()
        self._current_title = title
        ffmpeg_opts = {
            "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
            "options": "-vn",
        }
        source = discord.FFmpegPCMAudio(stream_url, **ffmpeg_opts)
        vc.play(
            source,
            after=lambda _err: loop.call_soon_threadsafe(self._play_next_from_queue, loop),
        )

    async def play(self, query_or_url: str) -> dict[str, Any]:
        """Resolve audio via yt-dlp and play or enqueue it in the active Discord VC."""
        if self._voice_client is None or not getattr(self._voice_client, "is_connected", lambda: False)():
            raise RuntimeError("Not connected to a Discord voice channel. Call discord_join first.")
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("ffmpeg binary not found on PATH (required for Discord music playback).")

        title, stream_url = await asyncio.to_thread(_resolve_yt_dlp_stream, query_or_url)
        self._queue.append((title, stream_url))

        loop = asyncio.get_running_loop()
        started_now = False
        if not getattr(self._voice_client, "is_playing", lambda: False)():
            self._play_next_from_queue(loop)
            started_now = True

        return {
            "title": title,
            "started_now": started_now,
            "queue_len": len(self._queue),
        }

    async def stop(self) -> dict[str, Any]:
        """Stop current audio playback and clear the queue without leaving the channel."""
        self._queue.clear()
        self._current_title = None
        if self._voice_client is not None and getattr(self._voice_client, "is_playing", lambda: False)():
            self._voice_client.stop()
        return {"playing": False, "queue_len": 0}

    async def speak_pcm(self, pcm_48k_stereo: bytes) -> dict[str, Any]:
        """Stream 48 kHz 16-bit stereo PCM bytes directly into Discord VC (no Windows speakers)."""
        if self._voice_client is None or not getattr(self._voice_client, "is_connected", lambda: False)():
            raise RuntimeError("Not connected to a Discord voice channel. Call discord_join first.")
        if not pcm_48k_stereo:
            return {"spoken": False, "bytes": 0}

        discord = _try_import_discord()
        if discord is None:
            raise RuntimeError("py-cord[voice] is not installed.")

        if getattr(self._voice_client, "is_playing", lambda: False)():
            self._voice_client.stop()

        source = discord.PCMAudio(io.BytesIO(pcm_48k_stereo))
        self._voice_client.play(source)
        return {"spoken": True, "bytes": len(pcm_48k_stereo)}

    def status(self) -> dict[str, Any]:
        connected = bool(
            self._voice_client is not None
            and getattr(self._voice_client, "is_connected", lambda: False)()
        )
        ch = getattr(self._voice_client, "channel", None) if connected else None
        return {
            "ready": bool(self._ready_event is not None and self._ready_event.is_set()),
            "connected": connected,
            "channel_id": getattr(ch, "id", None),
            "channel_name": getattr(ch, "name", None),
            "playing": bool(
                connected and getattr(self._voice_client, "is_playing", lambda: False)()
            ),
            "current_title": self._current_title,
            "queue_len": len(self._queue),
            "dave_e2ee": self._is_dave_active(),
            "has_pycord": _try_import_discord() is not None,
            "has_davey": _try_import_davey() is not None,
            "has_token": _get_discord_bot_token() is not None,
        }

    async def close(self) -> None:
        await self.leave()
        if self._client is not None:
            try:
                await self._client.close()
            except Exception:
                pass
            self._client = None
        if self._bot_task is not None and not self._bot_task.done():
            self._bot_task.cancel()
            try:
                await self._bot_task
            except BaseException:
                pass
        self._bot_task = None
        self._ready_event = None
