"""Read-only, size-bounded local raster decoding for display, not metadata."""
from __future__ import annotations

import math
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QFile, QIODevice, QSize
from PySide6.QtGui import QImage, QImageReader


_MAX_BYTES = 25 * 1024 * 1024
_MAX_PIXELS = 64_000_000
_MAX_OUTPUT_EDGE = 2048
_RASTER_FORMATS = {b"png", b"jpeg", b"jpg", b"webp", b"bmp", b"gif"}


def _fit_size(width: int, height: int, edge: int) -> QSize:
    factor = edge / max(width, height)
    return QSize(max(1, round(width * factor)), max(1, round(height * factor)))


def local_artwork_path(source: str | Path, *, report_missing: bool = False) -> Path | None:
    """Reject linked, remote, offline and non-file references before opening."""
    from music_vault.core.library_availability import _probe

    try:
        path = Path(source).expanduser().absolute()
        state = _probe(path)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    if state == "missing" and report_missing:
        raise FileNotFoundError
    return path if state == "available" else None


def read_artwork(
    source: str | Path | bytes, edge: int, *, portrait: bool = False, report_missing: bool = False,
) -> QImage:
    """Bound both the input and Qt decode size. Never resolve URLs or parse SVG."""
    edge = min(_MAX_OUTPUT_EDGE, max(1, int(edge)))
    if isinstance(source, bytes):
        if not 0 < len(source) <= _MAX_BYTES:
            return QImage()
        device = QBuffer()
        device.setData(QByteArray(source))
    else:
        path = local_artwork_path(source, report_missing=report_missing)
        if path is None:
            return QImage()
        # Supplying a device avoids Qt's filename-extension guessing.
        device = QFile(str(path))
    if not device.open(QIODevice.OpenModeFlag.ReadOnly) or not 0 < device.size() <= _MAX_BYTES:
        return QImage()
    reader = QImageReader(device)
    reader.setDecideFormatFromContent(True)
    reader.setAutoTransform(True)
    if bytes(reader.format()).lower() not in _RASTER_FORMATS:
        return QImage()
    size = reader.size()
    width, height = size.width(), size.height()
    if min(width, height) <= 0 or max(width, height) > 32_768 or width * height > _MAX_PIXELS:
        return QImage()
    # Allow extra resolution for an artist portrait crop without ever asking
    # the decoder to allocate a huge intermediate for a panoramic image.
    if portrait:
        edge = min(_MAX_OUTPUT_EDGE, math.ceil(edge * max(width, height) / min(width, height)))
    if max(width, height) > edge:
        reader.setScaledSize(_fit_size(width, height, edge))
    image = reader.read()
    if image.isNull():
        return image
    image.setDevicePixelRatio(1.0)
    return image
