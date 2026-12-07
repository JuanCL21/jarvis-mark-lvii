"""gui/avatar_modes.py — Decoupled HUD avatar renderers (`face` and `orb`).

The HUD canvas (`gui/hud.py`) talks only to the `AvatarRenderer` interface.
This keeps the temporary 3D software face (`FaceAvatarRenderer`) completely
isolated so it can later be replaced by a Blender-authored model without
touching the HUD layout, state wiring, or controls.

Switching to `orb` mode tears down `FaceAvatarRenderer` completely (dropping
all NumPy mesh buffers, brush caches, and the cached head mesh) so low-power
mode genuinely frees resources.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import gc

from PyQt6.QtGui import QColor, QPainter

from gui.orbs import MODE_FRAMES, paint_orb_frame, resolve_preset
from gui.theme import C, HoloAvatar, qcol

AVATAR_MODES = ("face", "orb")


def _mix_color(a: QColor, b: QColor, f: float) -> QColor:
    k = max(0.0, min(1.0, float(f)))
    return QColor(
        int(a.red() + (b.red() - a.red()) * k + 0.5),
        int(a.green() + (b.green() - a.green()) * k + 0.5),
        int(a.blue() + (b.blue() - a.blue()) * k + 0.5),
    )


class AvatarRenderer(ABC):
    """Contract shared by every HUD centerpiece visualization."""

    mode: str = ""

    @abstractmethod
    def step(
        self,
        dt: float,
        amp: float,
        *,
        speaking: bool = False,
        muted: bool = False,
        state: str = "LISTENING",
        v_open: float | None = None,
        v_wide: float = 0.0,
        v_level: float | None = None,
        v_seq=None,
        v_hop: float = 0.02,
    ) -> None:
        """Advance internal animation state by `dt` seconds."""

    @abstractmethod
    def paint(
        self,
        p: QPainter,
        cx: float,
        band_t: float,
        band_h: float,
        canvas_w: float,
        canvas_h: float,
        primary: QColor,
        accent: QColor,
        bg: QColor,
    ) -> None:
        """Paint the avatar centered horizontally at `cx` inside `[band_t, band_t + band_h]`."""

    def glance(self, dx: float, dy: float, hold: float = 1.1) -> None:
        """Optional gaze nudge (no-op for non-directional avatars)."""

    @abstractmethod
    def release(self) -> None:
        """Stop and free all geometry, buffers, and caches owned by this renderer."""


class FaceAvatarRenderer(AvatarRenderer):
    """TEMPORARY 3D face mode wrapping `core.avatar.HoloAvatar`.

    Replace this adapter (keeping the `AvatarRenderer` interface) when the
    Blender model is ready.
    """

    mode = "face"

    def __init__(self) -> None:
        if HoloAvatar is None:
            raise RuntimeError("HoloAvatar renderer unavailable")
        self._avatar = HoloAvatar()

    @property
    def avatar(self):
        return self._avatar

    def step(
        self,
        dt: float,
        amp: float,
        *,
        speaking: bool = False,
        muted: bool = False,
        state: str = "LISTENING",
        v_open: float | None = None,
        v_wide: float = 0.0,
        v_level: float | None = None,
        v_seq=None,
        v_hop: float = 0.02,
    ) -> None:
        if self._avatar is None:
            return
        self._avatar.step(
            dt,
            amp,
            speaking=speaking,
            muted=muted,
            state=state,
            v_open=v_open,
            v_wide=v_wide,
            v_level=v_level,
            v_seq=v_seq,
            v_hop=v_hop,
        )

    def paint(
        self,
        p: QPainter,
        cx: float,
        band_t: float,
        band_h: float,
        canvas_w: float,
        canvas_h: float,
        primary: QColor,
        accent: QColor,
        bg: QColor,
    ) -> None:
        if self._avatar is None:
            return
        fw = min(canvas_w, canvas_h)
        r_head = min(fw * 0.355, band_h / (self._avatar.SPAN + 0.08))
        head_cy = band_t + (band_h - self._avatar.SPAN * r_head) / 2.0 + r_head
        self._avatar.paint(p, cx, head_cy, r_head, primary, accent, bg)

    def glance(self, dx: float, dy: float, hold: float = 1.1) -> None:
        if self._avatar is not None:
            self._avatar.glance(dx, dy, hold)

    def release(self) -> None:
        if self._avatar is not None:
            try:
                self._avatar.release()
            except Exception:
                pass
            self._avatar = None
        try:
            from core.avatar_mesh import clear_head_mesh_cache
            clear_head_mesh_cache()
        except Exception:
            pass
        gc.collect()


class OrbAvatarRenderer(AvatarRenderer):
    """Low-power orb mode using `thinking-orbs` `"connecting"` (`web`) preset.

    Reuses the exact 64px `connecting` preset (48 dots + dynamic edges) from
    `gui/orbs.py` while keeping all other eight orb modes available in code.
    """

    mode = "orb"

    def __init__(self, orb_state: str = "connecting", preset_size: int = 64) -> None:
        self._preset = resolve_preset(orb_state, preset_size)
        self._frame_fn = MODE_FRAMES[self._preset.mode]
        self._phase = 0.6     # start on a rich, balanced constellation instant
        self._amp = 0.0
        self._scale_pulse = 1.0
        self._state = "INITIALISING"
        self._speaking = False
        self._muted = False
        self._released = False

    def step(
        self,
        dt: float,
        amp: float,
        *,
        speaking: bool = False,
        muted: bool = False,
        state: str = "LISTENING",
        v_open: float | None = None,
        v_wide: float = 0.0,
        v_level: float | None = None,
        v_seq=None,
        v_hop: float = 0.02,
    ) -> None:
        if self._released:
            return
        dt = max(0.0, min(0.10, float(dt)))
        amp = max(0.0, min(1.0, float(amp)))
        self._amp = amp
        self._state = str(state or "LISTENING").upper()
        self._speaking = bool(speaking)
        self._muted = bool(muted)

        # Integrated cadence so state transitions stay smooth and never jump.
        if self._muted:
            tempo = 0.18
            target_scale = 0.96
        elif self._speaking:
            tempo = 0.85 + 1.15 * amp
            target_scale = 1.0 + 0.09 * amp
        elif self._state in ("THINKING", "PROCESSING", "CONNECTING"):
            tempo = 1.15
            target_scale = 1.02
        elif self._state == "SLEEPING":
            tempo = 0.22
            target_scale = 0.95
        elif self._state == "LISTENING":
            tempo = 0.55 + 0.70 * amp
            target_scale = 1.0 + 0.05 * amp
        else:
            tempo = 0.75
            target_scale = 1.0

        self._phase += dt * self._preset.speed * tempo
        self._scale_pulse += (target_scale - self._scale_pulse) * min(1.0, dt * 10.0)

    def _resolve_colors(self, primary: QColor, accent: QColor) -> tuple[QColor, QColor, QColor]:
        """Return (node_col, line_col, signal_col) honoring state & sober look.

        In normal/connecting/listening states the constellation stays faithful
        to the clean silver-white look of `thinking-orbs` with a subtle accent
        hint, while clearly reflecting `MUTED`, `SPEAKING`, and `THINKING`.
        """
        white = qcol(C.WHITE)
        if self._muted:
            muted = qcol(C.MUTED_C)
            return (_mix_color(muted, white, 0.12),
                    _mix_color(muted, white, 0.05),
                    _mix_color(muted, white, 0.35))
        if self._speaking:
            return (_mix_color(white, primary, 0.25),
                    _mix_color(white, primary, 0.35),
                    _mix_color(accent, white, 0.22))
        if self._state in ("THINKING", "PROCESSING"):
            return (_mix_color(white, primary, 0.20),
                    _mix_color(white, primary, 0.30),
                    _mix_color(accent, white, 0.18))
        if self._state == "LISTENING":
            # Crisp neutral-cool constellation faithful to screenshot 3
            return (_mix_color(white, primary, 0.14),
                    _mix_color(white, primary, 0.22),
                    _mix_color(white, accent, 0.22 if self._amp > 0.08 else 0.06))
        return (_mix_color(white, primary, 0.12),
                _mix_color(white, primary, 0.18),
                white)

    def paint(
        self,
        p: QPainter,
        cx: float,
        band_t: float,
        band_h: float,
        canvas_w: float,
        canvas_h: float,
        primary: QColor,
        accent: QColor,
        bg: QColor,
    ) -> None:
        if self._released:
            return
        frame = self._frame_fn(float(self._preset.size), self._phase, self._preset.opts)
        orb_cy = band_t + band_h * 0.5
        base_diam = min(canvas_w * 0.72, band_h * 0.90, 340.0)
        diam = max(72.0, base_diam * self._scale_pulse)
        node_col, line_col, signal_col = self._resolve_colors(primary, accent)
        paint_orb_frame(
            p,
            frame,
            cx,
            orb_cy,
            diam,
            float(self._preset.size),
            node_col,
            line_col,
            signal_col,
        )

    def release(self) -> None:
        self._released = True


def create_avatar_renderer(mode: str) -> AvatarRenderer:
    """Instantiate the requested renderer (`face` or `orb`), falling back safely."""
    want = str(mode or "face").strip().lower()
    if want == "face":
        try:
            return FaceAvatarRenderer()
        except Exception:
            return OrbAvatarRenderer()
    return OrbAvatarRenderer()
