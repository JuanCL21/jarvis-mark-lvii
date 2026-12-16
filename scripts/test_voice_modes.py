"""Side-by-side CLI diagnostic & comparison harness for JARVIS voice_comms modes.

Usage (from repo root):
    .venv\\Scripts\\python.exe scripts/test_voice_modes.py --check
    .venv\\Scripts\\python.exe scripts/test_voice_modes.py --login
    .venv\\Scripts\\python.exe scripts/test_voice_modes.py --test-human-driver
    .venv\\Scripts\\python.exe scripts/test_voice_modes.py --test-discord-bot <channel_id>
    .venv\\Scripts\\python.exe scripts/test_voice_modes.py --test-discord-web <url> --hold 30
    .venv\\Scripts\\python.exe scripts/test_voice_modes.py --test-meet <url> --hold 0
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
import shutil
import sys
import time
from pathlib import Path

# Ensure repo root is importable when executed as a script
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from config import paths  # noqa: E402
from core.voice_bridge import audio_router, discord_bot, discord_web, human_driver, meet_client  # noqa: E402


def _has_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def run_check() -> int:
    """Verify runtime dependencies, tokens, VB-Cable devices, and persistent profile path."""
    pycord_ok = _has_module("discord")
    davey_ok = _has_module("davey")
    soxr_ok = _has_module("soxr")
    pw_ok = _has_module("playwright")
    ffmpeg_path = shutil.which("ffmpeg")
    token_present = bool(discord_bot._get_discord_bot_token())
    profile_dir = paths.identity_browser_profile_dir()
    meet_alias = paths.meet_browser_profile_dir()

    vdevs = audio_router.list_virtual_devices()
    mic_idx = audio_router.find_virtual_mic_device()
    in_idx = audio_router.find_virtual_input_device()

    print("=== JARVIS VOICE_COMMS DIAGNOSTIC CHECK ===")
    print(f"py-cord (discord)       : {'OK' if pycord_ok else 'MISSING'}")
    print(f"davey (DAVE E2EE)       : {'OK' if davey_ok else 'MISSING'}")
    print(f"soxr (resampler)        : {'OK' if soxr_ok else 'MISSING (numpy fallback active)'}")
    print(f"ffmpeg                  : {ffmpeg_path or 'MISSING'}")
    print(f"playwright              : {'OK' if pw_ok else 'MISSING'}")
    print(f"DISCORD_BOT_TOKEN       : {'CONFIGURED' if token_present else 'NOT SET'}")
    print(f"VB-Cable Input (tx)     : {f'device #{mic_idx}' if mic_idx is not None else 'NOT FOUND'}")
    print(f"VB-Cable Output (rx)    : {f'device #{in_idx}' if in_idx is not None else 'NOT FOUND'}")
    print(f"Virtual audio devices   : {len(vdevs)}")
    for d in vdevs:
        print(
            f"  - #{d['index']}: {d['name']} "
            f"(in={d['max_input_channels']}, out={d['max_output_channels']}, sr={int(d['default_samplerate'])})"
        )
    print(f"Identity profile dir    : {profile_dir} (exists={profile_dir.exists()})")
    print(f"Meet alias matches      : {meet_alias == profile_dir}")
    return 0


async def _demo_human_driver() -> int:
    """Run a 5-second local HTML demo in Chrome showing Bézier cursor & organic typing."""
    html = """<!doctype html>
<html><head><meta charset="utf-8"><title>JARVIS Human Driver Demo</title>
<style>
body { font-family: system-ui, sans-serif; background: #0d1117; color: #e6edf3; padding: 40px; }
#canvas { position: fixed; inset: 0; pointer-events: none; }
.card { position: relative; z-index: 2; max-width: 520px; background: #161b22; padding: 24px; border-radius: 12px; border: 1px solid #30363d; }
input { width: 100%; padding: 10px; font-size: 16px; margin: 12px 0; border-radius: 6px; border: 1px solid #30363d; background: #0d1117; color: #e6edf3; }
button { padding: 10px 20px; font-size: 15px; border-radius: 6px; border: none; background: #238636; color: #fff; cursor: pointer; }
#log { margin-top: 12px; font-family: monospace; color: #58a6ff; }
</style></head>
<body>
<canvas id="canvas"></canvas>
<div class="card">
  <h2>JARVIS Human Driver — Bézier + Typing Cadence</h2>
  <input id="box" placeholder="Organic typing target..." />
  <button id="btn">Confirm Action</button>
  <div id="log">Waiting...</div>
</div>
<script>
const c = document.getElementById('canvas');
c.width = window.innerWidth; c.height = window.innerHeight;
const ctx = c.getContext('2d');
let last = null;
document.addEventListener('mousemove', e => {
  if (last) {
    ctx.strokeStyle = '#58a6ff'; ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(last[0], last[1]); ctx.lineTo(e.clientX, e.clientY); ctx.stroke();
  }
  ctx.fillStyle = '#3fb950'; ctx.beginPath(); ctx.arc(e.clientX, e.clientY, 2.5, 0, Math.PI*2); ctx.fill();
  last = [e.clientX, e.clientY];
});
document.getElementById('btn').addEventListener('click', () => {
  document.getElementById('log').textContent = 'Clicked organically at ' + new Date().toLocaleTimeString();
});
</script></body></html>"""

    mgr = human_driver.IdentityBrowserManager()
    t0 = time.perf_counter()
    try:
        page = await mgr.open_tab("demo", headless=False)
        await page.set_content(html)
        await human_driver.human_pause(0.3, 0.5)
        await human_driver.human_type(page, page.locator("#box"), "Hola Juan, movimiento organico.")
        await human_driver.human_pause(0.25, 0.45)
        pt = await human_driver.human_move_and_click(page, page.locator("#btn"), steps=16)
        elapsed = time.perf_counter() - t0
        print(f"[human-driver] clicked_at={pt} elapsed={elapsed:.2f}s")
        remaining = max(0.5, 5.0 - elapsed)
        await asyncio.sleep(remaining)
        return 0
    finally:
        await mgr.shutdown()


async def _wait_hold(hold_seconds: int) -> None:
    if hold_seconds <= 0:
        await asyncio.to_thread(input, "Presiona ENTER para salir de la llamada...")
    else:
        await asyncio.sleep(float(hold_seconds))


async def _interactive_login() -> int:
    """Open persistent browser at Google and Discord login pages for manual one-time sign-in."""
    mgr = human_driver.IdentityBrowserManager()
    try:
        g_page = await mgr.open_tab("google_login", headless=False)
        await g_page.goto("https://accounts.google.com", wait_until="domcontentloaded")
        d_page = await mgr.open_tab("discord_login", headless=False)
        await d_page.goto("https://discord.com/login", wait_until="domcontentloaded")
        print(f"[login] Browser={mgr.launched_browser} profile={mgr.profile_dir}")
        await asyncio.to_thread(input, "Presiona ENTER cuando termines de iniciar sesión...")
        return 0
    finally:
        await mgr.shutdown()


async def _smoke_discord_bot(channel_id: int, *, hold: int = 2) -> int:
    adapter = discord_bot.DiscordVoiceAdapter()
    t0 = time.perf_counter()
    try:
        res = await adapter.join(channel_id)
        latency_ms = (time.perf_counter() - t0) * 1000.0
        print(
            f"[discord-bot] connected={res.get('connected')} channel_id={res.get('channel_id')} "
            f"dave_e2ee={res.get('dave_e2ee')} audio_route=discord-opus-48k "
            f"latency_ms={latency_ms:.1f}"
        )
        await _wait_hold(hold)
        return 0
    finally:
        await adapter.close()


async def _smoke_discord_web(url: str, *, hold: int = 2) -> int:
    mgr = human_driver.IdentityBrowserManager()
    adapter = discord_web.DiscordWebAdapter(browser_manager=mgr)
    mic_idx = audio_router.find_virtual_mic_device()
    t0 = time.perf_counter()
    try:
        res = await adapter.join_channel(url, headless=False)
        latency_ms = (time.perf_counter() - t0) * 1000.0
        auth = res.get("auth_challenge") or "OK"
        route = f"VB-Cable #{mic_idx}" if mic_idx is not None else "NO_VB_CABLE"
        print(
            f"[discord-web] active={res.get('active')} joined_clicked={res.get('joined_clicked')} "
            f"already_connected={res.get('already_connected')} voice_connected={res.get('voice_connected')} "
            f"auth={auth} audio_route={route} latency_ms={latency_ms:.1f}"
        )
        await _wait_hold(hold)
        return 0
    finally:
        await adapter.leave_channel()
        await mgr.shutdown()


async def _smoke_meet(url: str, *, hold: int = 2) -> int:
    mgr = human_driver.IdentityBrowserManager()
    adapter = meet_client.GoogleMeetAdapter(browser_manager=mgr)
    mic_idx = audio_router.find_virtual_mic_device()
    t0 = time.perf_counter()
    try:
        res = await adapter.join(url, headless=False, start_muted=True, enable_captions=True)
        latency_ms = (time.perf_counter() - t0) * 1000.0
        auth = res.get("auth_challenge") or "OK"
        route = f"VB-Cable #{mic_idx}" if mic_idx is not None else "NO_VB_CABLE"
        print(
            f"[google-meet] active={res.get('active')} joined_clicked={res.get('joined_clicked')} "
            f"in_call={res.get('in_call')} auth={auth} audio_route={route} latency_ms={latency_ms:.1f}"
        )
        await _wait_hold(hold)
        return 0
    finally:
        await adapter.leave()
        await mgr.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="JARVIS voice_comms diagnostic & comparison harness.")
    parser.add_argument("--check", action="store_true", help="Verify deps, tokens, VB-Cable, and profile path.")
    parser.add_argument("--login", action="store_true", help="Open persistent browser for manual Google & Discord login.")
    parser.add_argument("--test-human-driver", action="store_true", help="Run 5s local Bézier & typing demo.")
    parser.add_argument("--test-discord-bot", type=int, metavar="CHANNEL_ID", help="Live smoke test for Discord Bot.")
    parser.add_argument("--test-discord-web", type=str, metavar="URL", help="Live smoke test for Discord Web.")
    parser.add_argument("--test-meet", type=str, metavar="URL", help="Live smoke test for Google Meet.")
    parser.add_argument(
        "--hold",
        type=int,
        default=2,
        metavar="SECONDS",
        help="Seconds to keep call open during live tests (0 = wait for ENTER). Default: 2.",
    )
    args = parser.parse_args(argv)

    if not any(
        [
            args.check,
            args.login,
            args.test_human_driver,
            args.test_discord_bot is not None,
            args.test_discord_web,
            args.test_meet,
        ]
    ):
        parser.print_help()
        return 0

    rc = 0
    if args.check:
        rc |= run_check()
    if args.login:
        rc |= asyncio.run(_interactive_login())
    if args.test_human_driver:
        rc |= asyncio.run(_demo_human_driver())
    if args.test_discord_bot is not None:
        rc |= asyncio.run(_smoke_discord_bot(args.test_discord_bot, hold=args.hold))
    if args.test_discord_web:
        rc |= asyncio.run(_smoke_discord_web(args.test_discord_web, hold=args.hold))
    if args.test_meet:
        rc |= asyncio.run(_smoke_meet(args.test_meet, hold=args.hold))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
