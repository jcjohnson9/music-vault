"""Deterministic local placeholders. Never imply that a track cover is a portrait."""
from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap


def initials(name):
    words = [word.strip("-.()[]") for word in name.split() if word[:1].isalnum()]
    return "".join(word[0] for word in words[:2]).upper()[:2] or "?"


def paint_placeholder(painter, area, name, *, portrait):
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    clip = QPainterPath()
    if portrait:
        clip.addEllipse(area)
    else:
        clip.addRoundedRect(area, 9, 9)
    painter.setClipPath(clip, Qt.IntersectClip)
    painter.translate(area.left(), area.top())
    painter.scale(area.width() / 160, area.height() / 160)
    palette = (
        ("#615182", "#292737"), ("#385270", "#1D273A"), ("#85513F", "#352320"),
        ("#775569", "#362534"), ("#425D52", "#202D2B"), ("#846634", "#31291D"),
    )
    a, b = palette[sum(ord(c) * i for i, c in enumerate(name.casefold(), 1)) % len(palette)]
    wash = QLinearGradient(28, 0, 90, 160)
    wash.setColorAt(0, QColor(a))
    wash.setColorAt(1, QColor(b))
    painter.fillRect(0, 0, 160, 160, wash)
    if portrait:
        font = painter.font()
        font.setPixelSize(48)
        font.setWeight(QFont.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor("#FAF1E6"))
        painter.drawText(QRectF(0, 0, 160, 160), Qt.AlignCenter, initials(name))
    else:
        painter.setBrush(QColor(8, 9, 14, 115))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QRectF(15, 15, 130, 130))
        painter.setPen(QPen(QColor(248, 241, 224, 18), 1))
        for i in range(19, 54, 4):
            painter.drawEllipse(QRectF(i, i, 160 - 2 * i, 160 - 2 * i))
        painter.setBrush(QColor(a))
        painter.drawEllipse(QRectF(57, 57, 46, 46))
        painter.setBrush(QColor("#F4E7D4"))
        painter.drawEllipse(QRectF(77, 77, 6, 6))
    painter.restore()


def placeholder(name, size, dpr, *, portrait):
    edge = round(size * dpr)
    image = QPixmap(edge, edge)
    image.fill(Qt.transparent)
    image.setDevicePixelRatio(dpr)
    with QPainter(image) as painter:
        paint_placeholder(painter, QRectF(0, 0, size, size), name, portrait=portrait)
    return image
