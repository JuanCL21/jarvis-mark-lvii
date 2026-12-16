"""Isolated voice communications service (dedicated daemon event-loop thread).

Runs Discord official bot, Discord Web Identity, and Google Meet Playwright sessions
completely off the PyQt6 main thread and off JarvisLive's Gemini Live audio loop.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from collections.abc import Coroutine
from typing import Any, TypeVar

import numpy as np

from core.voice_bridge import audio_router
from core.voice_bridge.discord_bot import DiscordVoiceAdapter
from core.voice_bridge.discord_web import DiscordWebAdapter
from core.voice_bridge.human_driver import IdentityBrowserManager
from core.voice_bridge.meet_client import GoogleMeetAdapter

T = TypeVar("T")


def _set_player_muted_threadsafe(player: Any, muted: bool) -> None:
    """Set JarvisUI.muted safely on the Qt main thread when running under PyQt6."""
    if player is None or not hasattr(player, "muted"):
        return

    def _apply() -> None:
        try:
            player.muted = bool(muted)
        except Exception:
            pass

    win = getattr(player, "_win", None)
    if win is not None:
        try:
            from PyQt6.QtCore import QThread, QTimer
            from PyQt6.QtWidgets import QApplication

            app = QApplication.instance()
            if app is not None and QThread.currentThread() != app.thread():
                QTimer.singleShot(0, win, _apply)
                return
        except Exception:
            pass

    _apply()


def _synthesize_tts_24k(text: str) -> tuple[np.ndarray, int]:
    """Synthesize speech locally at 24 kHz mono float32 using Kokoro if installed."""
    clean = (text or "").strip()
    if not clean:
        return np.zeros(0, dtype=np.float32), 24000
    try:
        from providers.tts_kokoro import KokoroTTS  # type: ignore[import-not-found]

        tts = KokoroTTS()
        audio, sr = tts.synthesize(clean)
        return np.asarray(audio, dtype=np.float32), int(sr)
    except Exception as exc:
        raise RuntimeError(
            f"Local TTS synthesis unavailable ({exc}). Configure Kokoro TTS to use speak."
        ) from exc


class VoiceBridgeService:
    """Thread-safe facade owning a persistent daemon asyncio event loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._started = threading.Event()

        # Single shared persistent Chrome profile across Google Meet and Discord Web
        self.browser = IdentityBrowserManager()
        self.discord = DiscordVoiceAdapter()
        self.discord_web = DiscordWebAdapter(browser_manager=self.browser)
        self.meet = GoogleMeetAdapter(browser_manager=self.browser)

        # Idempotent local mic mute state (only restores if this bridge muted it)
        self._mic_muted_by_bridge: bool = False
        self._muted_player: Any | None = None

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return self._loop
            self._started.clear()
            loop = asyncio.new_event_loop()
            self._loop = loop

            def _runner() -> None:
                asyncio.set_event_loop(loop)
                self._started.set()
                loop.run_forever()
                try:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True)
                        )
                finally:
                    loop.close()

            t = threading.Thread(target=_runner, name="voice-bridge-loop", daemon=True)
            self._thread = t
            t.start()

        self._started.wait(timeout=5.0)
        assert self._loop is not None
        return self._loop

    def call(self, coro: Coroutine[Any, Any, T], timeout: float = 30.0) -> T:
        """Run *coro* on the dedicated voice-bridge event loop and wait synchronously."""
        loop = self._ensure_loop()
        fut: concurrent.futures.Future[T] = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    async def acall(self, coro: Coroutine[Any, Any, T], timeout: float = 30.0) -> T:
        """Await *coro* on the dedicated voice-bridge event loop without blocking caller loop."""
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return await asyncio.wait_for(asyncio.wrap_future(fut), timeout=timeout)

    def pause_local_mic(self, player: Any) -> bool:
        """Idempotently mute local JARVIS mic only if it was active; return True if muted now."""
        if player is None or not hasattr(player, "muted"):
            return False
        with self._lock:
            if self._mic_muted_by_bridge:
                return False
            was_muted = bool(getattr(player, "muted", False))
            if was_muted:
                return False
            self._mic_muted_by_bridge = True
            self._muted_player = player
        _set_player_muted_threadsafe(player, True)
        return True

    def restore_local_mic(self, player: Any | None = None) -> bool:
        """Restore local JARVIS mic ONLY if this bridge was the one that muted it."""
        with self._lock:
            if not self._mic_muted_by_bridge:
                return False
            target = player if player is not None else self._muted_player
            self._mic_muted_by_bridge = False
            self._muted_player = None
        if target is not None:
            _set_player_muted_threadsafe(target, False)
            return True
        return False

    def is_call_active(self) -> bool:
        return bool(
            self.meet.active
            or self.discord_web.active
            or self.discord.status().get("connected", False)
        )

    # ── High-level operations executed on the bridge loop ─────────────────────

    async def _meet_join(
        self,
        url: str,
        *,
        headless: bool = False,
        start_muted: bool = True,
        player: Any = None,
    ) -> dict[str, Any]:
        res = await self.meet.join(url, headless=headless, start_muted=start_muted)
        if res.get("active"):
            res["local_mic_paused"] = self.pause_local_mic(player)
        else:
            res["local_mic_paused"] = False
        return res

    async def _meet_leave(self, *, player: Any = None) -> dict[str, Any]:
        res = await self.meet.leave()
        restored = False if self.discord_web.active else self.restore_local_mic(player)
        res["local_mic_restored"] = restored
        return res

    async def _meet_speak(
        self, text: str, *, device_name: str | None = None, player: Any = None
    ) -> dict[str, Any]:
        if not self.meet.active:
            raise RuntimeError("No active Google Meet session. Call meet_join first.")
        self.pause_local_mic(player)
        audio, sr = await asyncio.to_thread(_synthesize_tts_24k, text)
        ok, msg = await asyncio.to_thread(
            audio_router.play_to_virtual_mic,
            audio,
            sr,
            device_name=device_name,
        )
        return {"spoken": ok, "detail": msg}

    async def _discord_speak(self, text: str) -> dict[str, Any]:
        audio, sr = await asyncio.to_thread(_synthesize_tts_24k, text)
        pcm = audio_router.to_discord_pcm_48k_stereo(audio, src_sr=sr)
        return await self.discord.speak_pcm(pcm)

    async def _discord_web_join(
        self,
        channel_url_or_invite: str,
        *,
        headless: bool = False,
        player: Any = None,
    ) -> dict[str, Any]:
        res = await self.discord_web.join_channel(channel_url_or_invite, headless=headless)
        if res.get("active"):
            res["local_mic_paused"] = self.pause_local_mic(player)
        else:
            res["local_mic_paused"] = False
        return res

    async def _discord_web_leave(self, *, player: Any = None) -> dict[str, Any]:
        res = await self.discord_web.leave_channel()
        restored = False if self.meet.active else self.restore_local_mic(player)
        res["local_mic_restored"] = restored
        return res

    async def _discord_web_speak(
        self, text: str, *, device_name: str | None = None, player: Any = None
    ) -> dict[str, Any]:
        if not self.discord_web.active:
            raise RuntimeError("No active Discord Web voice session. Call discord_join first.")
        self.pause_local_mic(player)
        return await self.discord_web.speak(
            text,
            device_name=device_name,
            synthesizer=_synthesize_tts_24k,
        )

    def status(self) -> dict[str, Any]:
        return {
            "call_active": self.is_call_active(),
            "mic_muted_by_bridge": self._mic_muted_by_bridge,
            "discord": self.discord.status(),
            "discord_web": self.discord_web.status(),
            "meet": self.meet.status(),
            "browser": self.browser.status(),
        }

    def shutdown(self, timeout: float = 5.0) -> None:
        """Disconnect active sessions, restore local mic if owned, and stop daemon loop."""
        with self._lock:
            loop = self._loop
            thread = self._thread
        if loop is not None and thread is not None and thread.is_alive():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._close_all(), loop)
                fut.result(timeout=timeout)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
            thread.join(timeout=timeout)
        self.restore_local_mic()
        with self._lock:
            self._loop = None
            self._thread = None

    async def _close_all(self) -> None:
        await self.meet.leave()
        await self.discord_web.leave_channel()
        await self.discord.close()
        await self.browser.shutdown()


_SERVICE_LOCK = threading.Lock()
_SERVICE: VoiceBridgeService | None = None


def service() -> VoiceBridgeService:
    """Return process-wide singleton VoiceBridgeService."""
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = VoiceBridgeService()
        return _SERVICE


def reset_service_for_tests() -> None:
    """Shut down and clear the singleton (tests only)."""
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is not None:
            _SERVICE.shutdown()
            _SERVICE = None
