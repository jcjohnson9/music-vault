"""Consistent text and graphics for track rows, queue entries and listening controls."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QHeaderView

from .icons import render_icon_pixmap
from .room_style import JADE, QUIET, SECONDARY


def text(painter, rect, value, px=13, *, strong=False, color=SECONDARY, align=Qt.AlignLeft, link=False):
    if not value or rect.width() <= 0:
        return
    font = painter.font()
    font.setPixelSize(px)
    font.setWeight(QFont.DemiBold if strong else QFont.Normal)
    font.setUnderline(link)
    painter.setFont(font)
    painter.setPen(QColor(color))
    label = QFontMetrics(font).elidedText(value, Qt.ElideRight, rect.width())
    painter.drawText(rect, align | Qt.AlignVCenter | Qt.TextSingleLine, label)


def heart(painter, point, liked):
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.translate(point.x() - 8, point.y() - 8)
    path = QPainterPath()
    path.moveTo(8, 14.3)
    path.cubicTo(3.9, 10.8, 0.6, 8, 0.6, 5.1)
    path.cubicTo(0.6, 1.2, 5, -0.6, 8, 3.1)
    path.cubicTo(11, -0.6, 15.4, 1.2, 15.4, 5.1)
    path.cubicTo(15.4, 8, 12.1, 10.8, 8, 14.3)
    painter.setPen(QPen(QColor(JADE if liked else QUIET), 1.35))
    painter.setBrush(QColor(JADE) if liked else Qt.NoBrush)
    painter.drawPath(path)
    painter.restore()


def sleeve(painter, rect, pixmap, dpr):
    painter.save()
    painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
    path = QPainterPath()
    path.addRoundedRect(QRectF(rect), 5, 5)
    if pixmap is None or pixmap.isNull():
        painter.fillPath(path, QColor("#313032"))
        painter.drawPixmap(rect.x() + (rect.width() - 18) // 2, rect.y() + (rect.height() - 18) // 2,
                           render_icon_pixmap("music-note", 18, QUIET, dpr))
    else:
        painter.setClipPath(path, Qt.IntersectClip)
        painter.drawPixmap(rect, pixmap)
    painter.restore()


def duration_text(seconds: int) -> str:
    if not seconds:
        return "—"
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}:{seconds:02d}"


class TrackHeader(QHeaderView):
    """Clickable model columns with a lightweight indicator and explicit sort state."""

    def __init__(self, view):
        super().__init__(Qt.Horizontal, view)
        self.table = view
        self.setFixedHeight(36)
        self.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.setMinimumSectionSize(34)
        self.setSectionsClickable(True)
        self.setHighlightSections(False)

    def paintSection(self, painter, rect, section):  # noqa: N802
        if not rect.isValid():
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QColor("#383637"))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        target = rect.adjusted(0, 0, -10, -3)
        if section == 0:
            text(painter, QRect(rect.left(), rect.top(), 38, target.height()), "#", 12,
                 color=QUIET, align=Qt.AlignCenter)
            target.adjust(self.table.title_indent(), 0, 0, 0)
        active = self.isSortIndicatorShown() and section == self.sortIndicatorSection()
        color = JADE if active else QUIET
        if section == 5:
            x, y = rect.right() - 29, target.center().y()
            painter.setPen(QPen(QColor(color), 1.3))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(x, y), 6.3, 6.3)
            painter.drawLine(x, y, x, y - 4)
            painter.drawLine(x, y, x + 3, y + 1)
        elif section != 4:
            label = self.model().headerData(section, Qt.Horizontal)
            text(painter, target.adjusted(0, 0, -10 if active else 0, 0), label, 12, strong=True, color=color)
        if active:
            x, y = rect.right() - 11, target.center().y()
            dy = 2 if self.sortIndicatorOrder() == Qt.AscendingOrder else -2
            painter.setPen(QPen(QColor(JADE), 1.6))
            painter.drawLine(x - 4, y + dy, x, y - dy)
            painter.drawLine(x, y - dy, x + 4, y + dy)
        painter.restore()
