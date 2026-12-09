"""gui/tray.py — System tray icon and menu for JARVIS Mark-LVII.

Provides:
- Tray icon using `config/jarvis.ico`, switching visually to a muted-badge icon
  whenever the microphone is muted.
- Context menu:
    • Mostrar / Ocultar
    • Silenciar micrófono / Activar micrófono
    • Abrir dashboard
    • Salir (always performs a real clean shutdown)
"""
from __future__ import annotations

import os
import sys
import webbrowser
from pathlib import Path
from typing import Callable, Optional

from PyQt6.QtCore import QObject, QRectF, Qt
from PyQt6.QtGui import QAction, QBrush, QColor, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QMenu, QSystemTrayIcon


def _default_icon_path() -> Path:
    return Path(__file__).resolve().parent.parent / "config" / "jarvis.ico"


def build_muted_icon(base_icon: QIcon) -> QIcon:
    """Overlay a visible red mute indicator badge on top of the base tray icon."""
    size = 64
    pix = base_icon.pixmap(size, size)
    if pix.isNull():
        pix = QPixmap(size, size)
        pix.fill(QColor(12, 20, 32))
    else:
        pix = QPixmap(pix)

    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    # Dark translucent wash so the icon noticeably dims when muted
    p.fillRect(0, 0, size, size, QColor(0, 0, 0, 75))
    # Red circular badge in bottom-right corner with white slash
    badge = QRectF(size * 0.48, size * 0.48, size * 0.48, size * 0.48)
    p.setPen(QPen(QColor(255, 255, 255), 2.5))
    p.setBrush(QBrush(QColor(220, 38, 38)))
    p.drawEllipse(badge)
    p.setPen(QPen(QColor(255, 255, 255), 4.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawLine(
        int(badge.left() + badge.width() * 0.25),
        int(badge.bottom() - badge.height() * 0.25),
        int(badge.right() - badge.width() * 0.25),
        int(badge.top() + badge.height() * 0.25),
    )
    p.end()
    return QIcon(pix)


def open_dashboard_url(url: str) -> None:
    target = (url or "").strip() or "http://127.0.0.1:8000"
    try:
        if sys.platform == "win32":
            os.startfile(target)
            return
    except Exception:
        pass
    try:
        webbrowser.open(target)
    except Exception as e:
        print(f"[Tray] Could not open dashboard URL '{target}': {e}")


class JarvisTray(QObject):
    """Encapsulates the QSystemTrayIcon and its synchronized menu actions."""

    def __init__(
        self,
        *,
        on_toggle_visibility: Callable[[], None],
        on_toggle_mute: Callable[[], None],
        on_open_dashboard: Callable[[], None],
        on_quit: Callable[[], None],
        on_switch_profile: Callable[[], None] | None = None,
        icon_path: Path | None = None,
        assistant_name: str = "JARVIS",
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self._assistant_name = assistant_name or "JARVIS"
        self._on_toggle_visibility = on_toggle_visibility
        self._on_toggle_mute = on_toggle_mute
        self._on_open_dashboard = on_open_dashboard
        self._on_quit = on_quit
        self._on_switch_profile = on_switch_profile
        self._muted = False
        self._window_visible = True
        self._hint_shown = False

        ico = Path(icon_path) if icon_path is not None else _default_icon_path()
        self._active_icon = QIcon(str(ico)) if ico.exists() else QIcon()
        self._muted_icon = build_muted_icon(self._active_icon)

        self.available = bool(QSystemTrayIcon.isSystemTrayAvailable())
        self._tray: Optional[QSystemTrayIcon] = None
        self._menu: Optional[QMenu] = None
        self._act_show: Optional[QAction] = None
        self._act_mute: Optional[QAction] = None
        self._act_dash: Optional[QAction] = None
        self._act_quit: Optional[QAction] = None

        if not self.available:
            return

        self._menu = QMenu()
        self._act_show = self._menu.addAction("Ocultar JARVIS")
        self._act_show.triggered.connect(self._on_toggle_visibility)

        self._act_mute = self._menu.addAction("Silenciar micrófono")
        self._act_mute.triggered.connect(self._on_toggle_mute)

        self._act_dash = self._menu.addAction("Abrir dashboard")
        self._act_dash.triggered.connect(self._on_open_dashboard)

        self._act_switch: Optional[QAction] = None
        if self._on_switch_profile is not None:
            self._act_switch = self._menu.addAction("Cambiar de persona")
            self._act_switch.triggered.connect(self._on_switch_profile)

        self._menu.addSeparator()

        self._act_quit = self._menu.addAction("Salir")
        self._act_quit.triggered.connect(self._on_quit)

        self._tray = QSystemTrayIcon(self._active_icon, self)
        self._tray.setContextMenu(self._menu)
        self._tray.activated.connect(self._on_activated)
        self._update_tooltip()
        self._tray.show()

    def _on_activated(self, reason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._on_toggle_visibility()

    def _update_tooltip(self) -> None:
        if self._tray is None:
            return
        state = "Micrófono silenciado" if self._muted else "Activo"
        self._tray.setToolTip(f"{self._assistant_name} — {state}")

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if self._act_mute is not None:
            self._act_mute.setText(
                "Activar micrófono" if self._muted else "Silenciar micrófono"
            )
        if self._tray is not None:
            self._tray.setIcon(self._muted_icon if self._muted else self._active_icon)
            self._update_tooltip()

    def set_window_visible(self, visible: bool) -> None:
        self._window_visible = bool(visible)
        if self._act_show is not None:
            self._act_show.setText(
                f"Ocultar {self._assistant_name}"
                if self._window_visible
                else f"Mostrar {self._assistant_name}"
            )

    def notify_minimized_once(self) -> None:
        if self._tray is None or self._hint_shown:
            return
        self._hint_shown = True
        try:
            self._tray.showMessage(
                self._assistant_name,
                "JARVIS sigue activo en la bandeja del sistema. Usa clic derecho → Salir para cerrarlo.",
                self._muted_icon if self._muted else self._active_icon,
                3000,
            )
        except Exception:
            pass

    def hide(self) -> None:
        if self._tray is not None:
            try:
                self._tray.hide()
            except Exception:
                pass
