"""Presentation-only artwork. Originals never change and only portraits crop."""
from __future__ import annotations

import math
from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPainterPath, QPixmap

from music_vault.metadata.display_decoder import _MAX_OUTPUT_EDGE, _fit_size, read_artwork


_FORMAT = QImage.Format.Format_ARGB32_Premultiplied
_SMOOTH = Qt.TransformationMode.SmoothTransformation


def normalized_dpr(value: float) -> float:
    try:
        dpr = float(value)
    except (TypeError, ValueError, OverflowError):
        return 1.0
    return max(0.01, round(min(dpr, 4.0), 2)) if math.isfinite(dpr) and dpr > 0 else 1.0


def _center_square(image: QImage) -> QImage:
    side = min(image.width(), image.height())
    return image.copy((image.width() - side) // 2, (image.height() - side) // 2, side, side)


def compose_sleeve(image: QImage, edge: int, *, portrait: bool = False) -> QImage:
    """Fit the full frame over a dim, diffused sample of its own colours.

    All drawing here targets QImage and can run once on a decode worker.
    The small colour study is smoothly interpolated, never a per-frame effect.
    """
    if image.isNull() or not 0 < edge <= _MAX_OUTPUT_EDGE:
        return QImage()
    image = image.convertToFormat(_FORMAT)
    image.setDevicePixelRatio(1.0)
    if portrait:
        image = _center_square(image)
    size = _fit_size(image.width(), image.height(), edge)
    content = image.scaled(size, Qt.AspectRatioMode.IgnoreAspectRatio, _SMOOTH)
    if size == QSize(edge, edge):
        return content

    matte = QImage(edge, edge, _FORMAT)
    matte.fill(QColor("#11151C"))
    sample = _center_square(content).scaled(7, 7, Qt.AspectRatioMode.IgnoreAspectRatio, _SMOOTH)
    shade = QLinearGradient(0, 0, 0, edge)
    shade.setColorAt(0, QColor(9, 13, 21, 128))
    shade.setColorAt(1, QColor(6, 9, 15, 192))
    with QPainter(matte) as painter:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(matte.rect(), sample)
        painter.fillRect(matte.rect(), shade)
        painter.drawImage((edge - size.width()) // 2, (edge - size.height()) // 2, content)
    return matte


def sleeve_pixmap(
    source: QImage | QPixmap | str | Path | bytes | None, size: int, *,
    dpr: float = 1.0, radius: float = 0.0,
) -> QPixmap:
    """GUI-thread preview or final rounding of an already composed cache hit."""
    if source is None:
        return QPixmap()
    dpr = normalized_dpr(dpr)
    edge = min(_MAX_OUTPUT_EDGE, math.ceil(size * dpr))
    if isinstance(source, QPixmap):
        image = source.toImage()
    elif isinstance(source, QImage):
        image = source
    else:
        image = read_artwork(source, edge)
    sleeve = compose_sleeve(image, edge)
    if sleeve.isNull():
        return QPixmap()
    if radius > 0:
        rounded = QImage(edge, edge, _FORMAT)
        rounded.fill(Qt.GlobalColor.transparent)
        mask = QPainterPath()
        mask.addRoundedRect(QRectF(rounded.rect()), radius * dpr, radius * dpr)
        with QPainter(rounded) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setClipPath(mask)
            painter.drawImage(0, 0, sleeve)
        sleeve = rounded
    pixmap = QPixmap.fromImage(sleeve)
    pixmap.setDevicePixelRatio(dpr)
    return pixmap
