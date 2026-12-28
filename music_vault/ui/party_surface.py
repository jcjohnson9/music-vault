"""Optional, native Qt paint surface; the player and simulation stay on the host."""

from __future__ import annotations

import os

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication, QOffscreenSurface, QOpenGLContext
from PySide6.QtWidgets import QWidget


def _desktop_context_available() -> bool:
    """Avoid attaching a GL child to the window on unsupported desktops."""
    probe = QOpenGLContext()
    if not probe.create() or probe.isOpenGLES() or probe.format().version() < (3, 3):
        return False
    target = QOffscreenSurface()
    target.setFormat(probe.format())
    target.create()
    try:
        if not target.isValid() or not probe.makeCurrent(target):
            return False
        probe.doneCurrent()
        return True
    finally:
        target.destroy()


def create_surface(canvas: QWidget) -> QWidget | None:
    """Only probe when opening the presentation, never on library startup."""
    if (
        QGuiApplication.platformName() != "windows"
        or os.environ.get("MUSIC_VAULT_PARTY_SOFTWARE") == "1"
        or QGuiApplication.testAttribute(Qt.AA_UseSoftwareOpenGL)
    ):
        return None
    try:
        from PySide6.QtOpenGLWidgets import QOpenGLWidget

        if not _desktop_context_available():
            return None
    except (ImportError, OSError, RuntimeError):
        return None

    class LightSurface(QOpenGLWidget):
        # Render underneath the regular QWidget lyrics and controls. Never
        # take focus/input, run another timer, or own any playback state.
        def paintGL(self) -> None:
            self.parentWidget()._paint_frame(self)

        def showEvent(self, event) -> None:
            super().showEvent(event)
            QTimer.singleShot(0, self, self._validate)

        def _validate(self) -> None:
            if self.isVisible() and not self.isValid():
                self.parentWidget()._use_software()

    surface = LightSurface(canvas)
    surface.setAttribute(Qt.WA_TransparentForMouseEvents)
    surface.setFocusPolicy(Qt.NoFocus)
    fmt = surface.format()
    fmt.setSamples(4)
    surface.setFormat(fmt)
    surface.setGeometry(canvas.rect())
    return surface
