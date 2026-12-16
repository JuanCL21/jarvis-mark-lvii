"""Google Meet browser adapter using shared persistent browser identity & human driver.

Credentials are NEVER handled in code or LLM prompts: the user authenticates once
manually in the per-profile persistent browser directory (%APPDATA%\\Jarvis\\profiles\\<id>\\identity_browser_profile).
"""

from __future__ import annotations

import asyncio
import collections
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from core.voice_bridge import human_driver

_MEET_HOSTS = frozenset({"meet.google.com"})
_MEET_CODE_RE = re.compile(r"^/[a-z0-9-]+$", re.IGNORECASE)

# Bilingual (ES + EN) selectors for Google Meet
_SEL_JOIN_MEET = (
    'button:has-text("Unirse ahora"), button:has-text("Solicitar unirse"), '
    'button:has-text("Join now"), button:has-text("Ask to join")'
)
_SEL_LEAVE_MEET = (
    'button[aria-label*="Salir de la llamada" i], '
    'button[aria-label*="Abandonar la llamada" i], '
    'button[aria-label*="Abandonar" i], '
    'button[aria-label*="Leave call" i]'
)
_SEL_CAM_ON = (
    'div[aria-label*="camera" i][data-is-muted="false"], '
    'button[aria-label*="camera" i][data-is-muted="false"], '
    'div[aria-label*="cámara" i][data-is-muted="false"], '
    'button[aria-label*="cámara" i][data-is-muted="false"]'
)
_SEL_MIC_ON = (
    'div[aria-label*="microphone" i][data-is-muted="false"], '
    'button[aria-label*="microphone" i][data-is-muted="false"], '
    'div[aria-label*="micrófono" i][data-is-muted="false"], '
    'button[aria-label*="micrófono" i][data-is-muted="false"]'
)
_SEL_CAPTIONS = (
    'button[aria-label*="captions" i], button[aria-label*="subtítulos" i]'
)


def _try_import_async_playwright() -> Any | None:
    return human_driver._try_import_async_playwright()


def validate_meet_url(url: str) -> str:
    """Ensure target URL is a valid https://meet.google.com/... meeting URL."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Google Meet URL is required.")
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    parsed = urlparse(raw)
    if parsed.scheme != "https" or parsed.netloc.lower() not in _MEET_HOSTS:
        raise ValueError(f"Only https://meet.google.com/ URLs are allowed (got: {url!r}).")
    if not parsed.path or parsed.path == "/":
        raise ValueError("Google Meet URL must include a meeting code.")
    return raw


_first_visible = human_driver.first_visible


class GoogleMeetAdapter:
    """Async lifecycle manager for a Google Meet browser tab sharing IdentityBrowserManager."""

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
        self._meeting_url: str | None = None
        self._muted: bool = True
        self._captions: collections.deque[str] = collections.deque(maxlen=200)
        self._seen_recent: collections.deque[str] = collections.deque(maxlen=60)
        self._caption_task: asyncio.Task[Any] | None = None

    @property
    def profile_dir(self) -> Path:
        if self._profile_dir_override is not None:
            return self._profile_dir_override
        return self._browser.profile_dir

    @property
    def active(self) -> bool:
        return self._page is not None and self._meeting_url is not None

    def _record_caption(self, text: str) -> bool:
        clean = " ".join((text or "").split()).strip()
        if not clean or clean in self._seen_recent:
            return False
        self._seen_recent.append(clean)
        self._captions.append(clean)
        return True

    async def _poll_captions_loop(self) -> None:
        selectors = (
            '[jsname="tgaKEf"]',
            ".iOzk7",
            'div[aria-live="polite"] span',
        )
        while self._page is not None:
            try:
                for sel in selectors:
                    loc = self._page.locator(sel)
                    count = await loc.count()
                    if count > 0:
                        for i in range(max(0, count - 6), count):
                            txt = await loc.nth(i).inner_text()
                            self._record_caption(txt)
                        break
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(1.0)

    async def join(
        self,
        url: str,
        *,
        headless: bool = False,
        start_muted: bool = True,
        enable_captions: bool = True,
        hydration_timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Open Google Meet tab in shared persistent browser, wait for lobby hydration, and join."""
        meet_url = validate_meet_url(url)

        if self.active:
            await self.leave()

        page = await self._browser.open_tab("meet", headless=headless)
        await page.goto(meet_url, wait_until="domcontentloaded")
        await human_driver.human_pause(0.45, 0.90)

        # Wait for Google Meet lobby/in-call controls to hydrate (ES + EN)
        deadline = time.monotonic() + max(0.5, float(hydration_timeout_s))
        join_btn: Any | None = None
        already_in_call = False

        while True:
            auth_reason = await human_driver.detect_auth_challenge(page)
            if auth_reason:
                self._page = page
                self._meeting_url = None
                return {
                    "active": False,
                    "auth_challenge": auth_reason,
                    "meeting_url": meet_url,
                    "joined_clicked": False,
                    "muted": bool(start_muted),
                    "profile_dir": str(self.profile_dir),
                }

            join_btn = await _first_visible(page, _SEL_JOIN_MEET)
            if join_btn is not None:
                break

            if (await _first_visible(page, _SEL_LEAVE_MEET)) is not None:
                already_in_call = True
                break

            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.4)

        self._page = page
        self._meeting_url = meet_url
        self._muted = bool(start_muted)
        self._captions.clear()
        self._seen_recent.clear()

        # Best-effort camera off + mic pre-join state via human-like clicks
        try:
            cam_btn = await _first_visible(page, _SEL_CAM_ON)
            if cam_btn is not None:
                await human_driver.human_move_and_click(page, cam_btn, timeout=2000)
                await human_driver.human_pause(0.20, 0.45)
        except Exception:
            pass

        if start_muted:
            try:
                mic_btn = await _first_visible(page, _SEL_MIC_ON)
                if mic_btn is not None:
                    await human_driver.human_move_and_click(page, mic_btn, timeout=2000)
                    await human_driver.human_pause(0.20, 0.45)
            except Exception:
                pass

        # Click Join / Ask to join (ES + EN)
        joined_clicked = False
        if not already_in_call:
            try:
                btn = join_btn or await _first_visible(page, _SEL_JOIN_MEET)
                if btn is not None:
                    await human_driver.human_move_and_click(page, btn, timeout=5000)
                    joined_clicked = True
                    await human_driver.human_pause(0.80, 1.40)
            except Exception:
                pass

        in_call = already_in_call or (await _first_visible(page, _SEL_LEAVE_MEET)) is not None

        if enable_captions:
            try:
                cc_btn = await _first_visible(page, _SEL_CAPTIONS)
                if cc_btn is not None:
                    await human_driver.human_pause(0.25, 0.55)
                    await human_driver.human_move_and_click(page, cc_btn, timeout=2000)
            except Exception:
                pass
            self._caption_task = asyncio.create_task(
                self._poll_captions_loop(), name="meet-captions"
            )

        return {
            "active": True,
            "meeting_url": meet_url,
            "joined_clicked": joined_clicked,
            "in_call": in_call,
            "muted": self._muted,
            "profile_dir": str(self.profile_dir),
        }

    async def set_muted(self, muted: bool) -> dict[str, Any]:
        """Set Google Meet microphone mute state organically (ES + EN)."""
        if not self.active or self._page is None:
            raise RuntimeError("No active Google Meet session.")
        want_muted = bool(muted)
        target_state = "false" if want_muted else "true"
        try:
            btn = await _first_visible(
                self._page,
                f'button[aria-label*="microphone" i][data-is-muted="{target_state}"], '
                f'button[aria-label*="micrófono" i][data-is-muted="{target_state}"], '
                f'div[aria-label*="microphone" i][data-is-muted="{target_state}"], '
                f'div[aria-label*="micrófono" i][data-is-muted="{target_state}"]',
            )
            if btn is not None:
                await human_driver.human_move_and_click(self._page, btn, timeout=2000)
        except Exception:
            pass
        self._muted = want_muted
        return {"active": True, "muted": self._muted}

    def read_captions(self, limit: int = 15) -> list[str]:
        """Return up to *limit* most recent deduplicated caption lines."""
        n = max(1, min(int(limit), 100))
        return list(self._captions)[-n:]

    async def leave(self) -> dict[str, Any]:
        """Leave Google Meet call organically (ES + EN) and close the Meet tab."""
        if self._caption_task is not None and not self._caption_task.done():
            self._caption_task.cancel()
            try:
                await self._caption_task
            except BaseException:
                pass
        self._caption_task = None

        if self._page is not None:
            try:
                leave_btn = await _first_visible(self._page, _SEL_LEAVE_MEET)
                if leave_btn is not None:
                    await human_driver.human_move_and_click(self._page, leave_btn, timeout=2000)
                    await human_driver.human_pause(0.20, 0.45)
            except Exception:
                pass

        await self._browser.close_tab("meet")
        if self._owns_browser:
            await self._browser.shutdown()

        self._page = None
        self._meeting_url = None
        self._muted = True
        return {"active": False}

    def status(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "meeting_url": self._meeting_url,
            "muted": self._muted,
            "captions_buffered": len(self._captions),
            "profile_dir": str(self.profile_dir),
            "has_playwright": _try_import_async_playwright() is not None,
        }
