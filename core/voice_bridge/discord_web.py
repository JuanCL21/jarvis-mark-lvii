"""Discord Web Identity adapter using shared persistent browser profile & VB-Cable.

Allows JARVIS to participate in Discord voice channels/DMs as a human-like web identity
without touching raw credentials or bypassing CAPTCHAs/2FA/login walls.
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import numpy as np

from core.voice_bridge import audio_router, human_driver

_DISCORD_APP_HOSTS = frozenset({
    "discord.com",
    "www.discord.com",
    "ptb.discord.com",
    "canary.discord.com",
    "discordapp.com",
})
_DISCORD_INVITE_HOSTS = frozenset({"discord.gg", "www.discord.gg"})

_CHANNEL_PATH_RE = re.compile(r"^/channels/(?:@me|\d+)(?:/\d+)?/?$", re.IGNORECASE)
_INVITE_PATH_RE = re.compile(r"^/(?:invite/)?[a-zA-Z0-9-]{2,64}/?$")

# Bilingual (ES + EN) selectors for Discord Web SPA
_SEL_ACCEPT_INVITE = (
    'button:has-text("Aceptar invitación"), button:has-text("Accept Invite"), '
    'button:has-text("Continuar a Discord"), button:has-text("Continue to Discord")'
)
_SEL_VOICE_CONNECTED = (
    'button[aria-label*="Desconectar" i], button[aria-label*="Disconnect" i], '
    ':text-is("Voz conectada"), :text-is("Voice Connected")'
)
_SEL_JOIN_VOICE = (
    'button:has-text("Unirse al chat de voz"), button:has-text("Unirse a voz"), '
    'button:has-text("Unirse al canal de voz"), '
    'button:has-text("Join Voice Chat"), button:has-text("Join Voice"), '
    'button[aria-label*="Unirse al chat de voz" i], button[aria-label*="Unirse a voz" i], '
    'button[aria-label*="Unirse al canal de voz" i], button[aria-label*="Join Voice" i], '
    'button[aria-label*="Iniciar llamada de voz" i], button[aria-label*="Start Voice Call" i]'
)
_SEL_DISCONNECT = (
    'button[aria-label*="Desconectar" i], button[aria-label*="Disconnect" i], '
    'button[aria-label*="Abandonar llamada" i], button[aria-label*="Leave Call" i]'
)
_SEL_MUTE_TOGGLE = (
    'button[aria-label*="Silenciar" i], button[aria-label*="Dejar de silenciar" i], '
    'button[aria-label*="Desactivar silencio" i], '
    'button[aria-label*="Mute" i], button[aria-label*="Unmute" i]'
)


def validate_discord_url(channel_url_or_invite: str) -> str:
    """Validate and normalize a Discord channel, DM/group, or invite URL."""
    raw = (channel_url_or_invite or "").strip()
    if not raw:
        raise ValueError("Discord channel URL or server invite is required.")
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = parsed.netloc.lower()
    path = parsed.path or ""

    if parsed.scheme != "https":
        raise ValueError(f"Only https:// Discord URLs are allowed (got: {channel_url_or_invite!r}).")

    if host in _DISCORD_INVITE_HOSTS:
        if not _INVITE_PATH_RE.match(path) or path in ("/", "/invite", "/invite/"):
            raise ValueError(f"Invalid Discord invite URL: {channel_url_or_invite!r}")
        return raw

    if host in _DISCORD_APP_HOSTS:
        if _CHANNEL_PATH_RE.match(path):
            return raw
        if path.lower().startswith("/invite/") and _INVITE_PATH_RE.match(path):
            return raw
        raise ValueError(
            "Discord URL must be /channels/<guild>/<channel>, /channels/@me/<id>, "
            f"or /invite/<code> (got: {channel_url_or_invite!r})."
        )

    raise ValueError(f"Only discord.com or discord.gg URLs are allowed (got: {channel_url_or_invite!r}).")


_first_visible = human_driver.first_visible


def _extract_channel_id(url: str) -> str | None:
    parsed = urlparse(url)
    parts = [p for p in (parsed.path or "").split("/") if p]
    if len(parts) >= 3 and parts[0].lower() == "channels" and parts[2].isdigit():
        return parts[2]
    return None


class DiscordWebAdapter:
    """Async lifecycle manager for a Discord Web voice session sharing IdentityBrowserManager."""

    def __init__(
        self,
        profile_dir: Path | None = None,
        *,
        browser_manager: human_driver.IdentityBrowserManager | None = None,
    ) -> None:
        self._profile_dir_override = profile_dir
        self._owns_browser = browser_manager is None
        self._browser = browser_manager or human_driver.IdentityBrowserManager(profile_dir=profile_dir)
        self._page: Any | None = None
        self._url: str | None = None
        self._call_active: bool = False
        self._muted: bool = False

    @property
    def profile_dir(self) -> Path:
        if self._profile_dir_override is not None:
            return self._profile_dir_override
        return self._browser.profile_dir

    @property
    def call_active(self) -> bool:
        return self._call_active

    @property
    def active(self) -> bool:
        return self._call_active

    async def _is_voice_connected(self, page: Any) -> bool:
        return (await _first_visible(page, _SEL_VOICE_CONNECTED)) is not None

    async def join_channel(
        self,
        channel_url_or_invite: str,
        *,
        headless: bool = False,
        hydration_timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Navigate organically to a Discord channel/DM/invite, wait for SPA hydration, and join voice."""
        target_url = validate_discord_url(channel_url_or_invite)

        if self._call_active:
            await self.leave_channel()

        page = await self._browser.open_tab("discord", headless=headless)
        await page.goto(target_url, wait_until="domcontentloaded")
        await human_driver.human_pause(0.45, 0.90)

        parsed_host = urlparse(target_url).netloc.lower()
        is_invite = parsed_host in _DISCORD_INVITE_HOSTS or "/invite/" in target_url.lower()
        channel_id = _extract_channel_id(target_url)

        # Wait for real Discord SPA hydration (up to hydration_timeout_s)
        deadline = time.monotonic() + max(0.5, float(hydration_timeout_s))
        invite_accepted = False
        already_connected = False
        join_btn: Any | None = None

        while True:
            auth_reason = await human_driver.detect_auth_challenge(page)
            if auth_reason:
                self._page = page
                self._url = None
                self._call_active = False
                return {
                    "active": False,
                    "call_active": False,
                    "auth_challenge": auth_reason,
                    "url": target_url,
                    "joined_clicked": False,
                    "already_connected": False,
                    "muted": self._muted,
                    "profile_dir": str(self.profile_dir),
                }

            if is_invite and not invite_accepted:
                accept_btn = await _first_visible(page, _SEL_ACCEPT_INVITE)
                if accept_btn is not None:
                    await human_driver.human_move_and_click(page, accept_btn, timeout=5000)
                    invite_accepted = True
                    await human_driver.human_pause(0.60, 1.10)
                    continue

            join_btn = await _first_visible(page, _SEL_JOIN_VOICE)
            if join_btn is not None:
                break

            if await self._is_voice_connected(page):
                already_connected = True
                break

            # Fallback: if navigating directly to a voice channel URL opened the guild sidebar,
            # clicking the sidebar voice channel entry joins voice directly.
            if channel_id and time.monotonic() > (deadline - max(2.0, hydration_timeout_s * 0.45)):
                sidebar_sel = (
                    f'a[data-list-item-id="channels___{channel_id}"], '
                    f'a[href*="/channels/"][href$="/{channel_id}"]'
                )
                sidebar_item = await _first_visible(page, sidebar_sel)
                if sidebar_item is not None:
                    join_btn = sidebar_item
                    break

            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.4)

        self._page = page
        joined_clicked = False

        if already_connected:
            # Already connected to voice: keep connected without clicking disconnect
            pass
        elif join_btn is not None:
            try:
                await human_driver.human_move_and_click(page, join_btn, timeout=5000)
                joined_clicked = True
                # Brief confirmation poll for "Voz conectada" / "Voice Connected"
                confirm_deadline = time.monotonic() + 6.0
                while time.monotonic() < confirm_deadline:
                    if await self._is_voice_connected(page):
                        break
                    # Some channels show a secondary "Unirse a voz" / "Join Voice" confirmation button
                    nested_join = await _first_visible(page, _SEL_JOIN_VOICE)
                    if nested_join is not None and nested_join is not join_btn:
                        try:
                            await human_driver.human_move_and_click(page, nested_join, timeout=3000)
                        except Exception:
                            pass
                        join_btn = nested_join
                    await asyncio.sleep(0.35)
            except Exception:
                pass

        voice_connected = already_connected or await self._is_voice_connected(page)
        self._url = target_url
        self._call_active = True
        self._muted = False
        return {
            "active": True,
            "call_active": True,
            "url": target_url,
            "joined_clicked": joined_clicked,
            "already_connected": already_connected,
            "voice_connected": voice_connected,
            "muted": self._muted,
            "profile_dir": str(self.profile_dir),
        }

    async def leave_channel(self) -> dict[str, Any]:
        """Disconnect from Discord Web voice organically and close the Discord tab."""
        if self._page is not None:
            try:
                disc_btn = await _first_visible(self._page, _SEL_DISCONNECT)
                if disc_btn is not None:
                    await human_driver.human_move_and_click(self._page, disc_btn, timeout=2500)
                    await human_driver.human_pause(0.20, 0.45)
            except Exception:
                pass

        await self._browser.close_tab("discord")
        if self._owns_browser:
            await self._browser.shutdown()

        self._page = None
        self._url = None
        self._call_active = False
        self._muted = False
        return {"active": False, "call_active": False}

    async def speak(
        self,
        text_or_pcm: str | np.ndarray,
        *,
        src_sr: int = 24000,
        device_name: str | None = None,
        synthesizer: Any | None = None,
    ) -> dict[str, Any]:
        """Route 24 kHz TTS (or raw PCM) -> 48 kHz -> VB-Cable virtual mic."""
        if not self._call_active:
            raise RuntimeError("No active Discord Web voice session. Call join_channel first.")

        if isinstance(text_or_pcm, str):
            clean = text_or_pcm.strip()
            if not clean:
                return {"spoken": False, "detail": "Empty speech text."}
            if synthesizer is None:
                from core.voice_bridge import _synthesize_tts_24k

                synthesizer = _synthesize_tts_24k
            audio, sr = await asyncio.to_thread(synthesizer, clean)
        else:
            audio = np.asarray(text_or_pcm, dtype=np.float32)
            sr = int(src_sr)

        if audio.size == 0:
            return {"spoken": False, "detail": "Empty audio buffer."}

        ok, msg = await asyncio.to_thread(
            audio_router.play_to_virtual_mic,
            audio,
            sr,
            device_name=device_name,
            target_sr=48000,
        )
        return {"spoken": ok, "detail": msg}

    async def toggle_mute(self) -> dict[str, Any]:
        """Toggle Discord Web microphone mute organically (ES + EN)."""
        if not self._call_active or self._page is None:
            raise RuntimeError("No active Discord Web voice session.")
        try:
            mute_btn = await _first_visible(self._page, _SEL_MUTE_TOGGLE)
            if mute_btn is not None:
                await human_driver.human_move_and_click(self._page, mute_btn, timeout=2500)
        except Exception:
            pass
        self._muted = not self._muted
        return {"active": True, "muted": self._muted}

    def status(self) -> dict[str, Any]:
        return {
            "active": self._call_active,
            "call_active": self._call_active,
            "url": self._url,
            "muted": self._muted,
            "profile_dir": str(self.profile_dir),
            "has_playwright": self._browser.has_playwright(),
        }
