"""Organic human-like Playwright interaction primitives and shared Chrome identity manager.

NEVER attempts to bypass CAPTCHAs, 2FA, or login walls. When an auth challenge is
detected, callers pause cleanly and ask the user to complete it manually in the open
persistent Chrome window.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import sys
from pathlib import Path
from typing import Any

from config import paths

logger = logging.getLogger(__name__)

_DEFAULT_VIEWPORT = {"width": 1280, "height": 800}
_DEFAULT_LAUNCH_ARGS = (
    "--use-fake-ui-for-media-stream",
    "--disable-blink-features=AutomationControlled",
    "--autoplay-policy=no-user-gesture-required",
)
_PUNCTUATION_CHARS = frozenset(" ,.!?;:\n\t")

# Track last cursor position per Playwright Page instance id to build continuous Bézier paths.
_CURSOR_POS: dict[int, tuple[float, float]] = {}

_AUTH_URL_PATTERNS: tuple[tuple[str, str], ...] = (
    ("accounts.google.com/signin", "Google sign-in required"),
    ("accounts.google.com/v3/signin", "Google sign-in required"),
    ("accounts.google.com/servicelogin", "Google sign-in required"),
    ("accounts.google.com/challenge", "Google 2FA/verification challenge detected"),
    ("discord.com/login", "Discord login required"),
    ("discord.com/register", "Discord login/registration required"),
    ("hcaptcha", "hCaptcha verification detected"),
    ("recaptcha", "reCAPTCHA verification detected"),
    ("captcha", "CAPTCHA verification detected"),
)

_AUTH_DOM_SELECTORS: tuple[tuple[str, str], ...] = (
    ('iframe[src*="hcaptcha" i], div.h-captcha', "hCaptcha verification detected"),
    ('iframe[src*="recaptcha" i], div.g-recaptcha', "reCAPTCHA verification detected"),
    ('[class*="captcha" i], [id*="captcha" i]', "CAPTCHA verification detected"),
    (
        'input[autocomplete="one-time-code"], input[placeholder*="6-digit" i], '
        'input[placeholder*="código" i]',
        "Two-factor authentication (2FA) prompt detected",
    ),
    (
        'form input[type="password"]',
        "Login password prompt detected",
    ),
    (
        ':text("¿Ya tienes una cuenta?"), :text("Already have an account?"), '
        'button:has-text("Continue in Browser"), a:has-text("Continue in Browser")',
        "Discord guest/login wall detected",
    ),
    (
        'input[placeholder*="¿Cómo te llamas?" i], input[placeholder*="What\'s your name?" i], '
        'input[aria-label*="¿Cómo te llamas?" i], input[aria-label*="Your name" i]',
        "Google Meet guest prompt detected (sign-in required)",
    ),
)

_DISCORD_INVITE_DOM_SELECTORS: tuple[tuple[str, str], ...] = (
    (
        'button:has-text("Inicia sesión"), a:has-text("Inicia sesión"), '
        'button:has-text("Iniciar sesión"), a:has-text("Iniciar sesión"), '
        'button:has-text("Log In"), a:has-text("Log In")',
        "Discord invite login required",
    ),
)

_MEET_SIGNIN_DOM_SELECTORS: tuple[tuple[str, str], ...] = (
    (
        'a:has-text("Sign in"), button:has-text("Sign in"), '
        'a:has-text("Iniciar sesión"), button:has-text("Iniciar sesión")',
        "Google Meet sign-in required",
    ),
)


def _try_import_async_playwright() -> Any | None:
    try:
        from playwright.async_api import async_playwright

        return async_playwright
    except ImportError:
        return None


def _clipped_gauss(min_v: float, max_v: float, *, rng: random.Random | None = None) -> float:
    lo = min(float(min_v), float(max_v))
    hi = max(float(min_v), float(max_v))
    if hi <= lo:
        return lo
    gen = rng or random
    mid = (lo + hi) * 0.5
    sigma = (hi - lo) / 4.0
    sample = gen.gauss(mid, sigma)
    return max(lo, min(hi, sample))


async def human_pause(
    min_s: float = 0.25,
    max_s: float = 0.85,
    *,
    rng: random.Random | None = None,
) -> float:
    """Async sleep using a clipped Gaussian distribution (never a fixed static delay)."""
    delay = _clipped_gauss(min_s, max_s, rng=rng)
    await asyncio.sleep(delay)
    return delay


def _cubic_bezier(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    t: float,
) -> tuple[float, float]:
    u = 1.0 - t
    u2 = u * u
    t2 = t * t
    x = (u2 * u * p0[0]) + (3.0 * u2 * t * p1[0]) + (3.0 * u * t2 * p2[0]) + (t2 * t * p3[0])
    y = (u2 * u * p0[1]) + (3.0 * u2 * t * p1[1]) + (3.0 * u * t2 * p2[1]) + (t2 * t * p3[1])
    return (x, y)


def _ease_in_out_cubic(t: float) -> float:
    if t < 0.5:
        return 4.0 * t * t * t
    return 1.0 - ((-2.0 * t + 2.0) ** 3) / 2.0


def build_bezier_trajectory(
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    steps: int = 14,
    rng: random.Random | None = None,
) -> list[tuple[float, float]]:
    """Compute a slightly curved cubic Bézier mouse trajectory with eased progress."""
    gen = rng or random
    n = max(4, int(steps))
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    dist = math.hypot(dx, dy)
    spread = max(12.0, min(90.0, dist * 0.22))

    # Control points offset smoothly from the straight segment
    p1 = (
        start[0] + dx * gen.uniform(0.22, 0.42) + gen.uniform(-spread, spread),
        start[1] + dy * gen.uniform(0.22, 0.42) + gen.uniform(-spread, spread),
    )
    p2 = (
        start[0] + dx * gen.uniform(0.58, 0.80) + gen.uniform(-spread, spread),
        start[1] + dy * gen.uniform(0.58, 0.80) + gen.uniform(-spread, spread),
    )

    pts: list[tuple[float, float]] = []
    for i in range(1, n + 1):
        u = _ease_in_out_cubic(i / float(n))
        pts.append(_cubic_bezier(start, p1, p2, end, u))
    return pts


async def human_move_and_click(
    page: Any,
    locator: Any,
    *,
    steps: int = 14,
    timeout: float = 5000,
    rng: random.Random | None = None,
) -> tuple[float, float] | None:
    """Scroll element into view, glide along a cubic Bézier curve into its inner 60%, and click."""
    gen = rng or random
    try:
        scroll_fn = getattr(locator, "scroll_into_view_if_needed", None)
        if callable(scroll_fn):
            await scroll_fn(timeout=timeout)
    except Exception:
        pass

    bbox: dict[str, float] | None = None
    bbox_fn = getattr(locator, "bounding_box", None)
    if callable(bbox_fn):
        try:
            bbox = await bbox_fn(timeout=timeout)
        except TypeError:
            bbox = await bbox_fn()
        except Exception:
            bbox = None

    mouse = getattr(page, "mouse", None)
    if not isinstance(bbox, dict) or not all(k in bbox for k in ("x", "y", "width", "height")) or mouse is None:
        # Fallback for simplified mocks or elements without layout box
        await locator.click(timeout=timeout)
        return None

    # Target inside inner 60% of the bounding box [0.20, 0.80]
    target_x = float(bbox["x"]) + float(bbox["width"]) * gen.uniform(0.20, 0.80)
    target_y = float(bbox["y"]) + float(bbox["height"]) * gen.uniform(0.20, 0.80)

    page_key = id(page)
    start = _CURSOR_POS.get(page_key)
    if start is None:
        vp = _DEFAULT_VIEWPORT
        start = (
            gen.uniform(vp["width"] * 0.15, vp["width"] * 0.85),
            gen.uniform(vp["height"] * 0.15, vp["height"] * 0.85),
        )

    trajectory = build_bezier_trajectory(start, (target_x, target_y), steps=steps, rng=gen)
    for px, py in trajectory:
        await mouse.move(px, py)
        await human_pause(0.012, 0.028, rng=gen)

    _CURSOR_POS[page_key] = (target_x, target_y)

    # Pre-click settle pause (80–220 ms)
    await human_pause(0.080, 0.220, rng=gen)
    await mouse.down()
    # Button press hold (40–110 ms)
    await human_pause(0.040, 0.110, rng=gen)
    await mouse.up()
    return (target_x, target_y)


async def human_type(
    page: Any,
    locator: Any,
    text: str,
    *,
    rng: random.Random | None = None,
) -> None:
    """Click target organically, then type char-by-char with human cadence."""
    gen = rng or random
    await human_move_and_click(page, locator, rng=gen)
    await human_pause(0.090, 0.220, rng=gen)
    keyboard = getattr(page, "keyboard", None)
    if keyboard is None:
        await locator.fill(text)
        return
    for ch in str(text):
        await keyboard.type(ch)
        if ch in _PUNCTUATION_CHARS:
            await human_pause(0.140, 0.260, rng=gen)
        else:
            await human_pause(0.045, 0.135, rng=gen)


async def first_visible(page: Any, selector: str, *, max_check: int = 5) -> Any | None:
    """Return the first visible locator matching *selector*, or None."""
    try:
        loc = page.locator(selector)
        count = await loc.count()
        if count <= 0:
            return None
        candidates = [loc.first] if count == 1 else [loc.nth(i) for i in range(min(count, max_check))]
        for cand in candidates:
            is_vis = getattr(cand, "is_visible", None)
            if callable(is_vis):
                try:
                    res = is_vis()
                    if asyncio.iscoroutine(res):
                        res = await res
                    if isinstance(res, bool):
                        if res:
                            return cand
                        continue
                    return cand
                except Exception:
                    return cand
            return cand
    except Exception:
        return None
    return None


async def detect_auth_challenge(page: Any) -> str | None:
    """Inspect URL and DOM for login, 2FA, or CAPTCHA gates; return reason or None."""
    if page is None:
        return None

    raw_url = str(getattr(page, "url", "") or "").lower()
    for needle, reason in _AUTH_URL_PATTERNS:
        if needle in raw_url:
            return reason

    locator_fn = getattr(page, "locator", None)
    if not callable(locator_fn):
        return None

    for selector, reason in _AUTH_DOM_SELECTORS:
        try:
            loc = locator_fn(selector)
            if await loc.count() > 0:
                return reason
        except Exception:
            continue

    if "discord.com/invite" in raw_url or "discord.gg/" in raw_url:
        for selector, reason in _DISCORD_INVITE_DOM_SELECTORS:
            try:
                loc = locator_fn(selector)
                if await loc.count() > 0:
                    return reason
            except Exception:
                continue

    if "meet.google.com" in raw_url:
        for selector, reason in _MEET_SIGNIN_DOM_SELECTORS:
            try:
                loc = locator_fn(selector)
                if await loc.count() > 0:
                    return reason
            except Exception:
                continue

    return None


_MEDIA_PERMISSION_ORIGINS: tuple[str, ...] = (
    "https://discord.com",
    "https://meet.google.com",
)


def _is_profile_locked(prof_dir: Path) -> bool:
    """Return True if another running browser holds an exclusive lock on *prof_dir*."""
    if sys.platform == "win32":
        lockfile = prof_dir / "lockfile"
        if not lockfile.exists():
            return False
        try:
            with open(lockfile, "r+b") as fh:
                try:
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    return True
            return False
        except OSError:
            return True

    singleton = prof_dir / "SingletonLock"
    if singleton.is_symlink():
        try:
            target = os.readlink(singleton)
            pid_str = target.rsplit("-", 1)[-1]
            if pid_str.isdigit():
                os.kill(int(pid_str), 0)
                return True
        except ProcessLookupError:
            return False
        except OSError:
            return True
    return False


def _find_brave_executable() -> Path | None:
    """Return path to installed Brave browser on Windows if present."""
    candidates: list[Path] = [
        Path(r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"),
    ]
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(
            Path(local_app_data) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe"
        )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


class IdentityBrowserManager:
    """Shared persistent browser context manager for Discord Web and Google Meet tabs."""

    def __init__(
        self,
        profile_dir: Path | None = None,
        *,
        viewport: dict[str, int] | None = None,
    ) -> None:
        self._profile_dir_override = profile_dir
        self._viewport = dict(viewport or _DEFAULT_VIEWPORT)
        self._pw: Any | None = None
        self._context: Any | None = None
        self._launched_browser: str | None = None
        self._tabs: dict[str, Any] = {}
        self._lock = asyncio.Lock()

    @property
    def profile_dir(self) -> Path:
        return self._profile_dir_override or paths.identity_browser_profile_dir()

    @property
    def active(self) -> bool:
        return self._context is not None

    @property
    def launched_browser(self) -> str | None:
        return self._launched_browser

    def has_playwright(self) -> bool:
        return _try_import_async_playwright() is not None

    async def ensure_context(self, *, headless: bool = False) -> Any:
        """Launch (or reuse) the single persistent browser context with real-browser fallback."""
        async with self._lock:
            if self._context is not None:
                return self._context

            async_pw = _try_import_async_playwright()
            if async_pw is None:
                raise RuntimeError("playwright is not installed. Run: pip install playwright")

            prof_dir = self.profile_dir
            prof_dir.mkdir(parents=True, exist_ok=True)
            if _is_profile_locked(prof_dir):
                raise RuntimeError(
                    f"Persistent browser profile '{prof_dir.name}' is locked by another running "
                    "Edge/Chrome window. Close only that JARVIS browser window (using "
                    f"{prof_dir}) and retry."
                )

            launch_args = list(_DEFAULT_LAUNCH_ARGS)
            if "--use-fake-ui-for-media-stream" not in launch_args:
                launch_args.insert(0, "--use-fake-ui-for-media-stream")
            sandbox_kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                # Avoid --no-sandbox on Windows (Playwright injects it by default unless chromium_sandbox=True,
                # which causes STATUS_BREAKPOINT / exitCode=2147483651 on persistent contexts).
                launch_args = [a for a in launch_args if a != "--no-sandbox"]
                sandbox_kwargs["chromium_sandbox"] = True

            attempts: list[tuple[str, dict[str, Any]]] = [
                ("channel=chrome", {"channel": "chrome"}),
                ("channel=msedge", {"channel": "msedge"}),
            ]
            brave_exe = _find_brave_executable()
            if brave_exe is not None:
                attempts.append((f"brave ({brave_exe})", {"executable_path": str(brave_exe)}))
            attempts.append(("playwright-chromium", {}))

            pw = await async_pw().start()
            context: Any | None = None
            errors: list[str] = []
            launched_label: str | None = None
            try:
                for label, extra_kwargs in attempts:
                    try:
                        context = await pw.chromium.launch_persistent_context(
                            user_data_dir=str(prof_dir),
                            headless=headless,
                            viewport=self._viewport,
                            args=launch_args,
                            **sandbox_kwargs,
                            **extra_kwargs,
                        )
                        launched_label = label
                        logger.info(
                            "[IdentityBrowser] Launched persistent context via %s (profile=%s)",
                            label,
                            prof_dir,
                        )
                        break
                    except Exception as exc:
                        err_summary = f"{label}: {exc}"
                        errors.append(err_summary)
                        logger.warning("[IdentityBrowser] Launch failed for %s", err_summary)
                if context is None:
                    detail = " | ".join(errors) or "unknown error"
                    raise RuntimeError(f"All browser launch attempts failed: {detail}")

                grant_fn = getattr(context, "grant_permissions", None)
                if callable(grant_fn):
                    for origin in _MEDIA_PERMISSION_ORIGINS:
                        try:
                            await grant_fn(["microphone", "camera"], origin=origin)
                        except Exception as exc:
                            logger.debug(
                                "[IdentityBrowser] grant_permissions failed for %s: %s",
                                origin,
                                exc,
                            )
            except Exception:
                await pw.stop()
                raise

            self._pw = pw
            self._context = context
            self._launched_browser = launched_label
            return context

    async def open_tab(self, name: str, *, headless: bool = False) -> Any:
        """Return a dedicated Playwright Page for *name* (e.g. 'discord', 'meet')."""
        context = await self.ensure_context(headless=headless)
        existing = self._tabs.get(name)
        if existing is not None:
            is_closed = getattr(existing, "is_closed", None)
            if not (callable(is_closed) and is_closed()):
                return existing

        # Reuse initial blank page only if no other tab owns it yet
        pages = list(getattr(context, "pages", []) or [])
        owned = set(self._tabs.values())
        for candidate in pages:
            if candidate not in owned:
                cand_url = str(getattr(candidate, "url", "") or "")
                if cand_url in ("", "about:blank"):
                    self._tabs[name] = candidate
                    return candidate

        page = await context.new_page()
        self._tabs[name] = page
        return page

    async def close_tab(self, name: str) -> None:
        """Close only the named tab without tearing down sibling tabs or Chrome."""
        page = self._tabs.pop(name, None)
        if page is None:
            return
        _CURSOR_POS.pop(id(page), None)
        close_fn = getattr(page, "close", None)
        if callable(close_fn):
            try:
                await close_fn()
            except Exception:
                pass

    async def shutdown(self) -> None:
        """Close all managed tabs, persistent context, and Playwright cleanly."""
        for name in list(self._tabs.keys()):
            await self.close_tab(name)
        self._tabs.clear()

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
        self._context = None
        self._pw = None
        self._launched_browser = None

    def status(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "launched_browser": self._launched_browser,
            "open_tabs": sorted(self._tabs.keys()),
            "profile_dir": str(self.profile_dir),
            "has_playwright": self.has_playwright(),
        }
