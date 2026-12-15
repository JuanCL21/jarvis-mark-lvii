"""Google Meet browser adapter using Playwright + real Chrome persistent profile.

Credentials are NEVER handled in code or LLM prompts: the user authenticates once
manually in the per-profile persistent Chrome directory (%APPDATA%\\Jarvis\\profiles\\<id>\\meet_browser_profile).
"""

from __future__ import annotations

import asyncio
import collections
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from config import paths

_MEET_HOSTS = frozenset({"meet.google.com"})
_MEET_CODE_RE = re.compile(r"^/[a-z0-9-]+$", re.IGNORECASE)


def _try_import_async_playwright() -> Any | None:
    try:
        from playwright.async_api import async_playwright
        return async_playwright
    except ImportError:
        return None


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


class GoogleMeetAdapter:
    """Async lifecycle manager for a Google Meet browser session with persistent profile."""

    def __init__(self, profile_dir: Path | None = None) -> None:
        self._profile_dir_override = profile_dir
        self._pw: Any | None = None
        self._context: Any | None = None
        self._page: Any | None = None
        self._meeting_url: str | None = None
        self._muted: bool = True
        self._captions: collections.deque[str] = collections.deque(maxlen=200)
        self._seen_recent: collections.deque[str] = collections.deque(maxlen=60)
        self._caption_task: asyncio.Task[Any] | None = None

    @property
    def profile_dir(self) -> Path:
        return self._profile_dir_override or paths.meet_browser_profile_dir()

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
    ) -> dict[str, Any]:
        """Launch persistent Chrome profile and join the specified Google Meet call."""
        meet_url = validate_meet_url(url)
        async_pw = _try_import_async_playwright()
        if async_pw is None:
            raise RuntimeError("playwright is not installed. Run: pip install playwright")

        if self.active:
            await self.leave()

        prof_dir = self.profile_dir
        prof_dir.mkdir(parents=True, exist_ok=True)

        launch_args = [
            "--use-fake-ui-for-media-stream",
            "--disable-blink-features=AutomationControlled",
            "--autoplay-policy=no-user-gesture-allowed",
        ]

        pw = await async_pw().start()
        try:
            try:
                context = await pw.chromium.launch_persistent_context(
                    user_data_dir=str(prof_dir),
                    headless=headless,
                    channel="chrome",
                    args=launch_args,
                )
            except Exception:
                context = await pw.chromium.launch_persistent_context(
                    user_data_dir=str(prof_dir),
                    headless=headless,
                    args=launch_args,
                )
        except Exception:
            await pw.stop()
            raise

        page = context.pages[0] if getattr(context, "pages", None) else await context.new_page()
        await page.goto(meet_url, wait_until="domcontentloaded")

        self._pw = pw
        self._context = context
        self._page = page
        self._meeting_url = meet_url
        self._muted = bool(start_muted)
        self._captions.clear()
        self._seen_recent.clear()

        # Best-effort camera off + mic pre-join state
        try:
            cam_btn = page.locator(
                'div[aria-label*="camera" i][data-is-muted="false"], '
                'div[aria-label*="cámara" i][data-is-muted="false"]'
            ).first
            if await cam_btn.count() > 0:
                await cam_btn.click(timeout=2000)
        except Exception:
            pass

        if start_muted:
            try:
                mic_btn = page.locator(
                    'div[aria-label*="microphone" i][data-is-muted="false"], '
                    'div[aria-label*="micrófono" i][data-is-muted="false"]'
                ).first
                if await mic_btn.count() > 0:
                    await mic_btn.click(timeout=2000)
            except Exception:
                pass

        # Click Join / Ask to join (EN + ES)
        joined_clicked = False
        try:
            join_btn = page.locator(
                'button:has-text("Join now"), button:has-text("Ask to join"), '
                'button:has-text("Unirse ahora"), button:has-text("Solicitar unirse")'
            ).first
            if await join_btn.count() > 0:
                await join_btn.click(timeout=5000)
                joined_clicked = True
        except Exception:
            pass

        if enable_captions:
            try:
                cc_btn = page.locator(
                    'button[aria-label*="captions" i], button[aria-label*="subtítulos" i]'
                ).first
                if await cc_btn.count() > 0:
                    await cc_btn.click(timeout=2000)
            except Exception:
                pass
            self._caption_task = asyncio.create_task(
                self._poll_captions_loop(), name="meet-captions"
            )

        return {
            "active": True,
            "meeting_url": meet_url,
            "joined_clicked": joined_clicked,
            "muted": self._muted,
            "profile_dir": str(prof_dir),
        }

    async def set_muted(self, muted: bool) -> dict[str, Any]:
        """Set Google Meet microphone mute state."""
        if not self.active or self._page is None:
            raise RuntimeError("No active Google Meet session.")
        want_muted = bool(muted)
        target_state = "false" if want_muted else "true"
        try:
            btn = self._page.locator(
                f'button[aria-label*="microphone" i][data-is-muted="{target_state}"], '
                f'button[aria-label*="micrófono" i][data-is-muted="{target_state}"], '
                f'div[aria-label*="microphone" i][data-is-muted="{target_state}"], '
                f'div[aria-label*="micrófono" i][data-is-muted="{target_state}"]'
            ).first
            if await btn.count() > 0:
                await btn.click(timeout=2000)
        except Exception:
            pass
        self._muted = want_muted
        return {"active": True, "muted": self._muted}

    def read_captions(self, limit: int = 15) -> list[str]:
        """Return up to *limit* most recent deduplicated caption lines."""
        n = max(1, min(int(limit), 100))
        return list(self._captions)[-n:]

    async def leave(self) -> dict[str, Any]:
        """Leave Google Meet call and close persistent browser context cleanly."""
        if self._caption_task is not None and not self._caption_task.done():
            self._caption_task.cancel()
            try:
                await self._caption_task
            except BaseException:
                pass
        self._caption_task = None

        if self._page is not None:
            try:
                leave_btn = self._page.locator(
                    'button[aria-label*="Leave call" i], button[aria-label*="Abandonar" i]'
                ).first
                if await leave_btn.count() > 0:
                    await leave_btn.click(timeout=1500)
            except Exception:
                pass

        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass

        self._page = None
        self._context = None
        self._pw = None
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
