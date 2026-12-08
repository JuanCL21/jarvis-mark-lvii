"""gui/hud.py — The centre of the HUD: the decoupled avatar (`face` or `orb`),
the state line, and the audio waveform.

Both visualization modes share the exact same state indicator and bottom
waveform. Switching to low-power `orb` mode tears down and frees the temporary
3D face renderer (`FaceAvatarRenderer`) completely; switching back to `face`
recreates it immediately without reloading the application.
"""
from __future__ import annotations

import math
import time

from PyQt6.QtCore import QLineF, QRectF, Qt, QTimer
from PyQt6.QtGui import QBrush, QFont, QLinearGradient, QPainter, QPen
from PyQt6.QtWidgets import QSizePolicy, QWidget

from gui.avatar_modes import (
    AvatarRenderer,
    FaceAvatarRenderer,
    create_avatar_renderer,
)
from gui.style import blend, px_font, with_alpha
from gui.theme import C, UI_BORDER_W, UI_RADIUS, qcol

_STYLE_ALIASES = {"core": "orb", "cara": "face", "orbe": "orb"}


class HudCanvas(QWidget):
    def __init__(self, face_path: str, assistant_name: str = "J.A.R.V.I.S", parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setMinimumSize(300, 300)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self.muted    = False
        self.speaking = False
        self.state    = "INITIALISING"
        self._assistant_name = assistant_name

        self._hud_style: str = "face"
        self._renderer: AvatarRenderer | None = None

        self._tick       = 0
        self._step_t     = time.time()
        self._blink      = True
        self._blink_tick = 0
        self._paint_tick = 0

        # Live audio reactivity: _live_amp is written from audio threads
        # (0.0–1.0), _amp_disp is the smoothed value the paint code reads.
        self._live_amp  = 0.0
        self._amp_disp  = 0.0
        # (frames, start_time, hop) posted by playback thread in face mode.
        self._visemes = None
        self._vis_i = None

        try:
            from memory.config_manager import get_hud_style
            initial_style = get_hud_style()
        except Exception:
            initial_style = "face"
        self.set_hud_style(initial_style)

        self._paused = False
        self._tmr = QTimer(self)
        self._tmr.timeout.connect(self._step)
        self._tmr.start(16)

    @property
    def is_paused(self) -> bool:
        return self._paused

    def set_paused(self, paused: bool) -> None:
        """Pause/resume the 60 FPS orb/face render timer (low-power minimized mode)."""
        want = bool(paused)
        if want == self._paused:
            return
        self._paused = want
        if want:
            self._tmr.stop()
        else:
            self._step_t = time.time()
            self._tmr.start(16)
            self.update()

    @property
    def hud_style(self) -> str:
        return self._hud_style

    @hud_style.setter
    def hud_style(self, value: str) -> None:
        self.set_hud_style(value)

    @property
    def _avatar(self):
        """Active `HoloAvatar` instance when in `face` mode, or `None` in `orb` mode."""
        if isinstance(self._renderer, FaceAvatarRenderer):
            return self._renderer.avatar
        return None

    def set_hud_style(self, style: str) -> None:
        """Switch visualization mode (`face` / `orb`) live and release inactive resources."""
        want = str(style or "face").strip().lower()
        want = _STYLE_ALIASES.get(want, want)
        if want not in ("face", "orb"):
            want = "face"

        if self._renderer is not None and self._hud_style == want:
            return

        if self._renderer is not None:
            try:
                self._renderer.release()
            except Exception:
                pass
            self._renderer = None

        if want != "face":
            # Drop any queued lip-sync frames when the 3D face is off.
            self._visemes = None
            self._vis_i = None

        self._hud_style = want
        self._renderer = create_avatar_renderer(want)
        self.update()

    def closeEvent(self, event) -> None:
        try:
            self._tmr.stop()
        except Exception:
            pass
        if self._renderer is not None:
            try:
                self._renderer.release()
            except Exception:
                pass
            self._renderer = None
        super().closeEvent(event)

    def glance(self, dx: float, dy: float, hold: float = 1.1) -> None:
        """Ask the active avatar renderer to glance in a direction (face mode)."""
        try:
            if self._renderer is not None:
                self._renderer.glance(dx, dy, hold)
        except Exception:
            pass

    def push_visemes(self, frames, hop: float, at: float) -> None:
        """Thread-safe: post (level, openness, width) mouth frames for speech.

        In `face` mode, extends the continuous viseme timeline. In `orb` mode,
        discards mouth geometry and only tracks the peak audio level for the
        orb pulse and bottom waveform.
        """
        try:
            if not frames:
                return
            if self._hud_style != "face":
                peak = max(float(f[0]) for f in frames)
                if peak > self._live_amp:
                    self._live_amp = min(1.0, max(0.0, peak))
                return
            hop = max(1e-3, float(hop))
            at = float(at)
            new = list(frames)
            cur = self._visemes
            if cur is not None:
                old, t0, ohop = cur
                if abs(ohop - hop) < 1e-6:
                    i = int(round((at - t0) / hop))
                    if 0 <= i <= len(old) + 1:
                        merged = old[:i] + new
                        played = int((time.time() - t0) / hop) - 2
                        if played > 60:
                            merged = merged[played:]
                            t0 += played * hop
                            if self._vis_i is not None:
                                self._vis_i = max(0, self._vis_i - played)
                        self._visemes = (merged, t0, hop)
                        return
            self._visemes = (new, at, hop)
            self._vis_i = None
        except Exception:
            pass

    def set_audio_level(self, level: float) -> None:
        """Thread-safe entry point for live audio levels (0.0–1.0)."""
        try:
            lv = float(level)
        except (TypeError, ValueError):
            return
        if lv < 0.0:
            lv = 0.0
        elif lv > 1.0:
            lv = 1.0
        if lv > self._live_amp:
            self._live_amp = lv

    def _step(self) -> None:
        self._tick += 1
        now = time.time()

        v_open = v_wide = v_level = None
        v_seq = None
        sched = self._visemes if self._hud_style == "face" else None
        if sched is not None:
            frames, t0, hop = sched
            i = int((now - t0) / hop)
            if 0 <= i < len(frames):
                j = self._vis_i if self._vis_i is not None else i
                v_seq = frames[max(0, j):i + 1]
                self._vis_i = max(j, i + 1)
                v_level, v_open, v_wide = frames[i]
                if v_seq:
                    peak = max(f[0] for f in v_seq)
                    if peak > self._live_amp:
                        self._live_amp = peak
            elif i >= len(frames):
                self._visemes = None
                self._vis_i = None

        self._live_amp *= 0.86
        self._amp_disp += (self._live_amp - self._amp_disp) * 0.45
        amp = self._amp_disp

        dt = now - self._step_t
        self._step_t = now

        if self._renderer is not None:
            self._renderer.step(
                dt,
                amp,
                speaking=self.speaking,
                muted=self.muted,
                state=self.state,
                v_open=v_open,
                v_wide=v_wide or 0.0,
                v_level=v_level,
                v_seq=v_seq,
                v_hop=(sched[2] if sched is not None else 0.02),
            )

        self._blink_tick += 1
        if self._blink_tick >= 38:
            self._blink = not self._blink
            self._blink_tick = 0
            _blinked = True
        else:
            _blinked = False

        self._paint_tick = (self._paint_tick + 1) % 6
        active = (self.speaking or amp > 0.02
                  or self.state in ("THINKING", "PROCESSING"))
        if _blinked or (self._paint_tick % 2 == 0 if active
                        else self._paint_tick % 3 == 0):
            if self._on_screen():
                self.update()

    def _on_screen(self) -> bool:
        """True only when this canvas can actually be seen by the user."""
        try:
            if not self.isVisible():
                return False
            win = self.window()
            return not (win.isMinimized() or win.isHidden())
        except Exception:
            return True

    def _state_colours(self):
        if self.muted:
            return qcol(C.MUTED_C), qcol(C.MUTED_C), "MUTED", qcol(C.MUTED_C)
        if self.speaking:
            return qcol(C.PRI), qcol(C.ACC), "SPEAKING", qcol(C.ACC)
        if self.state in ("THINKING", "PROCESSING"):
            return qcol(C.PRI), qcol(C.ACC2), str(self.state), qcol(C.ACC2)
        if self.state == "LISTENING":
            return qcol(C.PRI), qcol(C.GREEN), "LISTENING", qcol(C.GREEN)
        return qcol(C.PRI), qcol(C.PRI), str(self.state), qcol(C.PRI)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()

        # Solid black default background — no bokeh, blur, glow, or floor grid.
        p.fillRect(self.rect(), qcol(C.BG))

        # Sober rounded-square container border aligned with all other panels.
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(qcol(C.BORDER), UI_BORDER_W))
        p.drawRoundedRect(QRectF(0.5, 0.5, W - 1.0, H - 1.0), UI_RADIUS, UI_RADIUS)

        p.setFont(px_font(10, QFont.Weight.DemiBold, spacing=2.0))
        p.setPen(QPen(qcol(C.TEXT_DIM)))
        p.drawText(QRectF(14, 8, 240, 18), Qt.AlignmentFlag.AlignVCenter, "VOICE INTERFACE")

        cx, cy = W / 2.0, H / 2.0
        fw = min(W, H)
        sy = min(cy + fw * 0.38, H - 74.0)
        band_t = 30.0
        band_h = max(60.0, sy - 14.0 - band_t)

        main, acc, txt, col = self._state_colours()

        if self._renderer is not None:
            self._renderer.paint(
                p, cx, band_t, band_h, float(W), float(H),
                main, acc, qcol(C.BG),
            )

        # State line: spaced capitals flanked by subtle horizontal rules
        p.setFont(px_font(12, QFont.Weight.DemiBold, spacing=4.5))
        tw = p.fontMetrics().horizontalAdvance(txt)
        p.setPen(QPen(col))
        p.drawText(QRectF(0, sy, W, 22), Qt.AlignmentFlag.AlignCenter, txt)
        pulse = 0.50 if (self._blink or self.speaking or self.muted) else 0.28
        rule = min(96.0, W * 0.11)
        for sgn in (-1, 1):
            x0 = cx + sgn * (tw / 2.0 + 14.0)
            lg = QLinearGradient(x0, 0, x0 + sgn * rule, 0)
            lg.setColorAt(0.0, with_alpha(col, pulse))
            lg.setColorAt(1.0, with_alpha(col, 0.0))
            p.setPen(QPen(QBrush(lg), 1))
            p.drawLine(QLineF(x0, sy + 11, x0 + sgn * rule, sy + 11))

        # Audio waveform — identical in both CARA and ORBE modes
        wy = sy + 50
        N = 48
        span = min(W * 0.60, 420.0)
        bw = span / N
        amp = self._amp_disp
        mid = (N - 1) / 2.0
        wx0 = cx - span / 2.0
        for i in range(N):
            if self.muted:
                hgt, c = 1.5, qcol(C.MUTED_C)
            else:
                env = (1.0 - abs(i - mid) / mid) ** 0.7
                shimmer = 0.55 + 0.45 * math.sin(self._tick * 0.18 + i * 0.7)
                idle = 1.8 + 1.2 * math.sin(self._tick * 0.09 + i * 0.6)
                hgt = max(1.5, min(24.0, idle + amp * 22.0 * env * shimmer))
                c = (blend(col, 0.35 + 0.65 * env) if amp > 0.05
                     else blend(C.PRI, 0.22 + 0.16 * env))
            x = wx0 + i * bw
            w = max(1.5, bw - 2.0)
            p.fillRect(QRectF(x, wy - hgt, w, hgt), c)
            p.fillRect(QRectF(x, wy + 1.5, w, hgt * 0.45), blend(c, 0.25))

        p.end()
