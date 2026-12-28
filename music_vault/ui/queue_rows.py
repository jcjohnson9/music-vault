"""Small, bounded cover requests for the two non-playing queue lists."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QListWidget, QStyle, QStyledItemDelegate

from .room_style import CURRENT, HOVER, INK, QUIET
from .row_paint import duration_text, sleeve, text


class QueueDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):  # noqa: N802
        return QSize(140, 50)

    def paint(self, p, option, index):
        view = self.parent()
        row = index.row()
        if not 0 <= row < len(view.labels):
            return
        label = view.labels[row]
        r = option.rect
        p.save()
        p.setClipRect(r)
        p.setRenderHint(QPainter.Antialiasing)
        if option.state & (QStyle.State_Selected | QStyle.State_MouseOver):
            p.setBrush(QColor(CURRENT if option.state & QStyle.State_Selected else HOVER))
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(r.adjusted(0, 1, 0, -1), 7, 7)
        pix = view.cache.peek(view.keys[row]) if row in view.keys else None
        sleeve(p, QRect(r.left() + 7, r.top() + 7, 36, 36), pix, view.devicePixelRatioF())
        artist = label.artist if label.available else "Unavailable"
        title = r.adjusted(53, 4, -50, -25)
        if not artist:
            title = r.adjusted(53, 0, -50, 0)
        text(p, title, label.title or "Untitled track", 13, strong=True, color=INK)
        text(p, r.adjusted(53, 24, -48, -4), artist, 12)
        text(p, r.adjusted(r.width() - 48, 0, -7, 0),
             duration_text(label.duration), 11, color=QUIET, align=Qt.AlignRight)
        p.restore()


class QueueList(QListWidget):
    """Keep the accessible QListWidget text and opaque occurrence token intact."""

    def __init__(self, parent, cache):
        super().__init__(parent)
        self.cache = cache
        self.labels = []
        self.keys = {}
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.request_art)
        self.verticalScrollBar().valueChanged.connect(self.schedule)
        self.setUniformItemSizes(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.setMouseTracking(True)
        self.setItemDelegate(QueueDelegate(self))
        if cache is not None:
            cache.thumbnail_ready.connect(self.ready)
            cache.master_invalidated.connect(self.schedule)

    def schedule(self, *_args):
        if self.cache is not None and not self.timer.isActive():
            self.timer.start(0)

    def event(self, event):
        result = super().event(event)
        if (event.type() in (QEvent.Show, QEvent.Resize, QEvent.DevicePixelRatioChange)
                and hasattr(self, "timer")):
            self.schedule()
        return result

    def clear(self):
        self.labels.clear()
        self.keys.clear()
        super().clear()

    def add_track(self, item, label):
        self.labels.append(label)
        self.addItem(item)
        self.schedule()

    def ready(self, key, _pixmap, generation):
        if generation == self.cache.generation and key in self.keys.values():
            self.viewport().update()

    def request_art(self):
        if not self.isVisible():
            return
        first = max(0, self.indexAt(self.viewport().rect().topLeft()).row())
        last = min(len(self.labels), first + self.viewport().height() // 50 + 3)
        self.keys = {}
        for row in range(max(first - 1, 0), last):
            label = self.labels[row]
            if label.cover_path:
                self.keys[row] = self.cache.request(
                    label.cover_path, 42, self.devicePixelRatioF(),
                    generation=self.cache.generation, alternatives=label.alternatives,
                )
        self.viewport().update()
