"""Send to Android: a finite, revocable, user-reviewed local session."""
from __future__ import annotations

from pathlib import Path
from html import escape
from queue import Empty, SimpleQueue
import sqlite3
import threading
import time

from PySide6.QtCore import QEvent, QRunnable, Qt, QThreadPool, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QStyledItemDelegate, QVBoxLayout,
)

from music_vault.phone.selection import SelectionError, available_playlists, snapshot
from music_vault.ui.room_style import CURRENT, HOVER, INK, JADE, PANEL, SECONDARY
from music_vault.ui.theme import _qss_asset_url

_CHECK = Qt.CheckState.Checked
_ALIGN = Qt.AlignmentFlag.AlignCenter


def _interfaces():
    from PySide6.QtNetwork import QNetworkInterface

    from music_vault.phone.transport import Interface

    for adapter in QNetworkInterface.allInterfaces():
        flags = QNetworkInterface.InterfaceFlag
        kind = QNetworkInterface.InterfaceType
        if (not adapter.flags() & flags.IsRunning or not adapter.flags() & flags.IsUp
                or adapter.type() not in (kind.Ethernet, kind.Wifi)):
            continue
        for record in adapter.addressEntries():
            endpoint = Interface(record.ip().toString(), record.prefixLength())
            if endpoint.allowed():
                yield f"{adapter.humanReadableName()}  ·  {endpoint.address}", endpoint


def _code(invitation: str) -> QPixmap:
    import io

    import segno

    png = io.BytesIO()
    segno.make_qr(invitation, error="m").save(png, kind="png", scale=5, border=4)
    image = QPixmap()
    if not image.loadFromData(png.getvalue(), "PNG"):
        raise ValueError("Cannot render code")
    return image


def _size(size: int) -> str:
    if size >= 1024**3:
        return f"{size / 1024**3:.2f} GB"
    if size < 1024**2:
        return f"{max(1, size // 1024)} KB"
    return f"{size / 1024**2:.1f} MB"


class _CheckRow(QStyledItemDelegate):
    """A click anywhere on a row means select, not merely highlight."""

    def editorEvent(self, event, model, option, index):
        if (event.type() == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton
                and option.rect.contains(event.position().toPoint())
                and index.flags() & Qt.ItemFlag.ItemIsEnabled
                and index.flags() & Qt.ItemFlag.ItemIsUserCheckable):
            role = Qt.ItemDataRole.CheckStateRole
            value = Qt.CheckState.Unchecked if index.data(role) == _CHECK.value else _CHECK
            return model.setData(index, value.value, role)
        return super().editorEvent(event, model, option, index)


class _Worker(QRunnable):
    """No Qt objects or database connections shared across threads."""

    def __init__(self, results, cancel, *, path=None, selected=None, session=None):
        super().__init__()
        self.results, self.cancel = results, cancel
        self.path, self.selected, self.session = path, selected, session

    def emit(self, kind, value):
        if not self.cancel.is_set():
            self.results.put((kind, value))

    def run(self):
        from music_vault.phone.manifest import Cancelled, prepare

        try:
            if self.cancel.is_set():
                return
            if self.session:
                self.session.run(self.emit)
                return
            selection = snapshot(self.path, self.selected)
            share = prepare(
                selection, self.path.parent, cancelled=self.cancel.is_set,
                progress=lambda i, n: self.emit("checking", (i, n)),
            )
            self.emit("prepared", share)
        except Cancelled:
            return
        except SelectionError as exc:
            self.emit("error", str(exc))
        except Exception:
            self.emit("error", (
                "Couldn’t open a private connection. Check your network and try again."
                if self.session else "Couldn’t prepare the selection. Check your local files and try again."
            ))


class TransferDialog(QDialog):
    def __init__(self, db, policy, parent=None):
        super().__init__(parent)
        self.policy = policy
        self.path = Path(db.db_path).absolute()
        self._share = self._session = self._expires = None
        self._sent = 0
        self._results, self._cancel = SimpleQueue(), threading.Event()
        self.setWindowTitle("Music Vault  ·  Send to Android")
        self.setMinimumWidth(456)
        self.resize(528, 582)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        kicker = QLabel("OFFLINE   /   ANDROID")
        kicker.setStyleSheet(f"color:{JADE}; font-size:12px; font-weight:700;")
        layout.addWidget(kicker)
        self.headline = QLabel("Take playlists with you")
        self.headline.setStyleSheet("font-weight:650; font-size:24px;")
        layout.addWidget(self.headline)
        self.detail = QLabel()
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.detail)
        self.items = QListWidget()
        self.items.setItemDelegate(_CheckRow(self.items))
        self.items.setAccessibleName("Playlists to send")
        check = _qss_asset_url("check.svg")
        self.items.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.items.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.items.setStyleSheet(f"""
            QListWidget {{background:{PANEL}; border:1px solid #393839; border-radius:12px; padding:5px;}}
            QListWidget::item {{padding:9px; color:{INK}; border-radius:7px;}}
            QListWidget::item:hover {{background:{HOVER};}}
            QListWidget::item:selected {{background:{CURRENT};}}
            QListWidget::item:disabled {{color:{SECONDARY};}}
            QListWidget::indicator {{width:17px; height:17px; border:1px solid #898989;
                background:#1C1D1F; border-radius:5px;}}
            QListWidget::indicator:checked {{background:{JADE}; border-color:{JADE}; image:url("{check}");}}
        """)
        layout.addWidget(self.items, 1)
        self.code = QLabel()
        self.code.setAlignment(_ALIGN)
        self.code.setAccessibleName("Private QR code for the Music Vault phone app")
        self.code.hide()
        layout.addWidget(self.code, 1)
        self.network = QComboBox()
        self.network.setAccessibleName("Home network address")
        self.network.hide()
        layout.addWidget(self.network)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        self.cancel = QPushButton("Close")
        self.cancel.setAutoDefault(False)
        self.cancel.clicked.connect(self.reject)
        self.change = QPushButton("Change selection")
        self.change.setAutoDefault(False)
        self.change.clicked.connect(self._choose_again)
        self.change.hide()
        self.action = QPushButton("Review transfer")
        self.action.setObjectName("PrimaryButton")
        self.action.setEnabled(False)
        self.action.setAutoDefault(False)
        self.action.clicked.connect(self._advance)
        buttons.addWidget(self.cancel)
        buttons.addStretch()
        buttons.addWidget(self.change)
        buttons.addWidget(self.action)
        layout.addLayout(buttons)

        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._poll)
        self.finished.connect(self.revoke)
        QApplication.instance().aboutToQuit.connect(self.revoke)
        self._instructions = (
            "Select playlists you have permission to copy. Only local songs and covers "
            "are included. Your originals, including embedded tags, are copied as they are."
        )
        self.detail.setText(self._instructions)
        try:
            self.choices = available_playlists(db.conn)
        except sqlite3.Error:
            self.status.setText("Couldn’t read playlists. Close this window and try again.")
            return
        for playlist in self.choices:
            kind = "Source" if playlist.source else "Playlist"
            label = f"{playlist.name}\n{kind}   ·   {playlist.count} local"
            item = QListWidgetItem(label, self.items)
            item.setToolTip("<qt>" + escape(label).replace("\n", "<br>") + "</qt>")
            item.setCheckState(Qt.CheckState.Unchecked)
            if not playlist.count:
                item.setFlags(Qt.ItemFlag.NoItemFlags)
        self.items.itemChanged.connect(self._selected)
        self._selected()

    def _choices(self):
        return tuple(p for i, p in enumerate(self.choices) if self.items.item(i).checkState() == _CHECK)

    def _selected(self):
        if not self.policy.background_provider_work_allowed:
            self.status.setText("Local sharing is disabled for this guarded startup.")
            self.items.setEnabled(False)
        elif not any(p.count for p in self.choices):
            self.status.setText("Add local songs to a playlist first, then return here.")
        else:
            count = len(self._choices())
            self.status.setText(f"{count} selected  ·  Nothing is shared until you show the code.")
            self.action.setEnabled(bool(count))

    def revoke(self):
        self._timer.stop()
        self._cancel.set()
        if self._session:
            self._session.stop()
        self._session = self._expires = self._share = None
        self.code.clear()
        self.code.hide()
        self._results = SimpleQueue()

    def _advance(self):
        if (not self.policy.background_provider_work_allowed or self._cancel.is_set()
                or not self.action.isEnabled() or self._session is not None):
            return
        self.action.setEnabled(False)
        self.items.setEnabled(False)
        if self._share is None:
            self.status.setText("Checking selected files…")
            worker = _Worker(self._results, self._cancel, path=self.path, selected=self._choices())
        else:
            try:
                from music_vault.phone.transport import Session

                self._session = Session(self._share, self.network.currentData(), self.policy)
            except Exception:
                self._finish("Can’t start sharing", "Reconnect to your home network and try again.")
                return
            self.network.hide()
            self.change.hide()
            self.action.hide()
            self.status.setText("Creating a private invitation…")
            worker = _Worker(self._results, self._cancel, session=self._session)
        self._timer.start()
        QThreadPool.globalInstance().start(worker)

    def _choose_again(self):
        if self._session is not None or self._cancel.is_set() or self._timer.isActive():
            return
        self._share = None
        self.change.hide()
        self.network.hide()
        self.network.clear()
        self.headline.setText("Take playlists with you")
        self.detail.setText(self._instructions)
        self.action.setText("Review transfer")
        for i in range(self.items.count()):
            self.items.item(i).setHidden(False)
        self.items.setEnabled(True)
        self._selected()

    def _review(self, share):
        self._timer.stop()
        self._share = share
        self.headline.setText("Review transfer")
        self.detail.setText(
            "Use your trusted home Wi-Fi. Select this PC’s Wi-Fi or Ethernet address. "
            "If Windows asks, allow private networks only. Anyone who can see the code "
            "can pair first. The invitation ends when you close this window or after 30 minutes."
        )
        self.items.clearSelection()
        for i in range(self.items.count()):
            item = self.items.item(i)
            item.setHidden(item.checkState() != _CHECK)
        self.status.setText(
            f"{share.tracks} unique " + ("song" if share.tracks == 1 else "songs")
            + f"  ·  {_size(share.total_bytes)} before reuse"
            + (f"  ·  {share.skipped} hidden or unavailable entries excluded" if share.skipped else "")
        )
        try:
            for label, endpoint in _interfaces():
                self.network.addItem(label, endpoint)
        except Exception:
            self._finish("Can’t open sharing", "Network support is unavailable. Check your installation.")
            return
        if not self.network.count():
            self._finish("Connect to home Wi-Fi", "No private IPv4 Wi-Fi or Ethernet network found. Reopen to retry.")
            return
        self.network.show()
        self.change.show()
        self.action.setText("Show pairing code")
        self.action.setEnabled(True)

    def _finish(self, title, message):
        self.revoke()
        self.headline.setText(title)
        self.detail.setText(message)
        self.network.hide()
        self.change.hide()
        self.action.hide()
        self.items.show()
        self.cancel.setText("Close")
        self.status.setText("Sharing is off.")

    def _poll(self):
        try:
            while True:
                event, value = self._results.get_nowait()
                if event == "checking":
                    self.status.setText(f"Checking local files  ·  {value[0]} of {value[1]}")
                elif event == "prepared":
                    self._review(value)
                elif event == "ready":
                    try:
                        self.code.setPixmap(_code(value[0]))
                    except Exception:
                        self._finish("Can’t show pairing code", "Check the installation and try again.")
                        return
                    self._expires = value[1]
                    self.items.hide()
                    self.code.show()
                    self.headline.setText("Scan with Music Vault")
                    self.detail.setText(
                        "On your Android phone, tap Sync from PC. Scan here, review your "
                        "playlists, then tap Save offline. Keep this window open."
                    )
                    self.cancel.setText("Stop sharing")
                elif event == "paired":
                    self.code.clear()
                    self.code.hide()
                    self.items.show()
                    self.headline.setText("Phone connected")
                    self.detail.setText("Review on your phone. Keep this window open until saving finishes.")
                elif event == "sent":
                    self._sent += value
                elif event == "complete":
                    self._finish("Saved on your phone", "The selected playlists are ready offline.")
                    return
                elif event == "error":
                    self._finish("Transfer stopped", value)
                    return
                elif event == "expired":
                    self._finish("Code expired", "Start again to get a new code. Completed files can be reused.")
                    return
        except Empty:
            pass
        if self._expires is not None:
            seconds = max(0, int(self._expires - time.monotonic()))
            if not seconds:
                self._finish("Code expired", "Reopen the transfer to pair again.")
                return
            prefix = f"{_size(self._sent)} sent  ·  " if self._sent else ""
            self.status.setText(f"{prefix}Sharing ends in {seconds // 60}:{seconds % 60:02d} or when you close this window.")
