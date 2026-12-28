"""A signal-only listening queue surface; the host remains playback authority."""

from __future__ import annotations

import html
from collections.abc import Mapping
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from music_vault.core.queue_editor import ContinuationPreview, QueueSnapshot
from music_vault.ui.components import ElidedLabel
from music_vault.ui.icons import render_icon_pixmap
from music_vault.ui.queue_rows import QueueList
from music_vault.ui.room_style import INK, JADE, PANEL, QUIET, SECONDARY
from music_vault.ui.row_paint import duration_text
from music_vault.ui.theme import COLORS
from music_vault.ui.thumbnail_cache import SleeveBinding


@dataclass(frozen=True)
class QueueTrackLabel:
    title: str
    artist: str = ""
    available: bool = True
    duration: int = 0
    cover_path: str | None = None
    alternatives: tuple[str, ...] = ()


class QueuePanel(QWidget):
    remove_requested = Signal(int, int)
    move_requested = Signal(int, object, int)
    clear_requested = Signal(int)
    undo_requested = Signal(int)
    return_context_requested = Signal()
    close_requested = Signal()

    PREVIEW_LIMIT = 12

    def __init__(self, parent: QWidget | None = None, *, cache=None) -> None:
        super().__init__(parent)
        self.setObjectName("ListeningQueuePanel")
        # A plain QWidget subclass must paint its own QSS background when
        # floating over the library instead of beside it in the layout.
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setAccessibleName("Playback queue")
        self.setMinimumWidth(270)
        self._snapshot = QueueSnapshot(0, (), False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 11, 12, 14)
        layout.setSpacing(6)

        heading = QHBoxLayout()
        heading.setContentsMargins(7, 0, 0, 0)
        heading.addWidget(self._label("Queue", "QueueTitle"), 1)
        self.close_button = QPushButton("×", self)
        self.close_button.setObjectName("Dismiss")
        self.close_button.setFixedWidth(32)
        self.close_button.setToolTip("Close queue (Esc)")
        self.close_button.setAccessibleName("Close queue")
        self.close_button.clicked.connect(self.close_requested.emit)
        heading.addWidget(self.close_button)
        layout.addLayout(heading)
        layout.addSpacing(8)
        layout.addWidget(self._label("Now playing", "Section"))
        now = QHBoxLayout()
        now.setContentsMargins(7, 4, 7, 9)
        now.setSpacing(10)
        self.art = QLabel()
        self.art.setAlignment(Qt.AlignCenter)
        self.art.setObjectName("QueueSleeve")
        self.art.setFixedSize(54, 54)
        self.binding = SleeveBinding(cache, self.art, 54, radius=6,
            placeholder=render_icon_pixmap("music-note", 24, QUIET)) if cache else None
        now.addWidget(self.art)
        data = QVBoxLayout()
        data.setSpacing(1)
        self.now_title = ElidedLabel("Nothing playing")
        self.now_title.setObjectName("OnDeck")
        self.now_artist = ElidedLabel()
        self.now_artist.setObjectName("MutedLabel")
        data.addStretch()
        data.addWidget(self.now_title)
        data.addWidget(self.now_artist)
        data.addStretch()
        now.addLayout(data, 1)
        self.now_time = self._label("", "MutedLabel")
        self.now_time.setWordWrap(False)
        now.addWidget(self.now_time)
        layout.addLayout(now)

        added_heading = QHBoxLayout()
        added_heading.setSpacing(1)
        self.added_heading = self._label("Added by you · 0", "Section")
        added_heading.addWidget(self.added_heading, 1)
        self.clear_button = QPushButton("Clear", self)
        self.clear_button.setAccessibleName("Clear queued tracks")
        self.clear_button.clicked.connect(lambda: self.clear_requested.emit(self._snapshot.revision))
        added_heading.addWidget(self.clear_button)
        self.undo_button = QPushButton("Undo", self)
        self.undo_button.setAccessibleName("Undo last queue edit")
        self.undo_button.setToolTip("Undo last edit (Ctrl+Z). Expires when the queue advances or grows.")
        self.undo_button.clicked.connect(self._undo)
        added_heading.addWidget(self.undo_button)
        layout.addLayout(added_heading)
        self.queue_explanation = self._label("", "MutedLabel")
        layout.addWidget(self.queue_explanation)

        self.queue_list = QueueList(self, cache)
        self.queue_list.setAccessibleName("Tracks added by you")
        self.queue_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.queue_list.setDragDropMode(QAbstractItemView.DragDropMode.NoDragDrop)
        self.queue_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.queue_list.setMinimumHeight(52)
        self.queue_list.currentRowChanged.connect(self._update_controls)
        layout.addWidget(self.queue_list, 3)
        self.empty_label = self._label("Use Add to queue on any track to play it next.", "MutedLabel")
        layout.addWidget(self.empty_label)

        edits = QHBoxLayout()
        self.up_button = QPushButton("Move up", self)
        self.down_button = QPushButton("Move down", self)
        self.remove_button = QPushButton("Remove", self)
        self.up_button.setAccessibleName("Move selected queued occurrence up")
        self.down_button.setAccessibleName("Move selected queued occurrence down")
        self.remove_button.setAccessibleName("Remove selected queued occurrence")
        self.up_button.setToolTip("Move up (Ctrl+Up)")
        self.down_button.setToolTip("Move down (Ctrl+Down)")
        self.remove_button.setToolTip("Remove from queue (Delete); the current song is unaffected.")
        self.up_button.clicked.connect(lambda: self._move(-1))
        self.down_button.clicked.connect(lambda: self._move(1))
        self.remove_button.clicked.connect(self._remove)
        for button in (self.up_button, self.down_button, self.remove_button):
            edits.addWidget(button)
        layout.addLayout(edits)

        divider = QWidget()
        divider.setObjectName("QueueDivider")
        divider.setFixedHeight(1)
        layout.addSpacing(5)
        layout.addWidget(divider)
        following = QHBoxLayout()
        self.context_label = ElidedLabel("No playback context")
        self.context_label.setObjectName("Section")
        following.addWidget(self.context_label, 1)
        self.return_button = QPushButton("Go back", self)
        self.return_button.setObjectName("Context")
        self.return_button.setToolTip("Return to the original list without changing playback")
        self.return_button.setAccessibleName("Return to original playback context without changing playback")
        self.return_button.clicked.connect(self.return_context_requested.emit)
        following.addWidget(self.return_button)
        layout.addLayout(following)
        self.continuation_explanation = self._label("", "MutedLabel")
        layout.addWidget(self.continuation_explanation)
        self.following_list = QueueList(self, cache)
        self.following_list.setAccessibleName("Following from the captured playback context")
        self.following_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.following_list.setMinimumHeight(52)
        layout.addWidget(self.following_list, 2)
        self.more_label = self._label("", "MutedLabel")
        layout.addWidget(self.more_label)
        layout.addStretch(0)

        # QListWidget also consumes Escape to cancel editing. Neither list is
        # editable here; make Escape unambiguous for a focused viewport.
        for items in (self.queue_list, self.following_list):
            items.installEventFilter(self)
        self._shortcuts: list[QShortcut] = []
        for sequence, callback in (("Ctrl+Up", lambda: self._move(-1)), ("Ctrl+Down", lambda: self._move(1)), ("Delete", self._remove)):
            shortcut = QShortcut(QKeySequence(sequence), self.queue_list)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)
        for sequence, callback in (("Ctrl+Z", self._undo), ("Escape", self.close_requested.emit)):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)

        self.setStyleSheet(f"""
            QWidget#ListeningQueuePanel {{background:{PANEL};border-left:1px solid #333336;}}
            QListWidget {{background:transparent; border:1px solid transparent; outline:0; padding:0;}}
            QListWidget::item {{padding:0; border:0;}}
            QListWidget:focus {{border-color:{COLORS['focus_ring']};border-radius:7px;}}
            QWidget#QueueDivider {{background:#333336;}}
            QLabel#QueueTitle {{font-size:20px; font-weight:700; color:{INK};}}
            QLabel#OnDeck {{font-size:15px; font-weight:600; color:{JADE};}}
            QLabel#Section {{font-size:13px; font-weight:600; color:{INK};padding-left:7px;}}
            QLabel#MutedLabel {{color:{SECONDARY};font-size:12px;}}
            QLabel#QueueSleeve {{background:#302F31;border-radius:6px;}}
            QPushButton {{padding:0 7px; min-height:30px; font-size:12px; font-weight:500; background:transparent;
                color:{SECONDARY}; border-radius:10px; border:1px solid transparent;}}
            QPushButton#Dismiss {{font-size:19px; padding:0;}}
            QPushButton#Context {{color:{JADE};}}
            QPushButton:disabled {{color:#827F83;}}
            QPushButton:hover {{background:#2C2E30;color:{INK};}}
            QPushButton:focus {{border:1px solid {COLORS['focus_ring']};}}
        """)
        self._update_controls()

    def eventFilter(self, watched, event):  # noqa: N802
        if (event.type() == QEvent.KeyPress and event.key() == Qt.Key_Escape
                and event.modifiers() == Qt.NoModifier
                and watched in (self.queue_list, self.following_list)):
            self.close_requested.emit()
            return True
        return super().eventFilter(watched, event)

    @staticmethod
    def _label(text: str, object_name: str = "") -> QLabel:
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        if object_name:
            label.setObjectName(object_name)
        return label

    @staticmethod
    def _track_item(label: QueueTrackLabel, prefix: str = "") -> QListWidgetItem:
        title = label.title or "Untitled track"
        detail = label.artist
        if not label.available:
            detail = "Unavailable · " + detail if detail else "Unavailable"
        text = prefix + title + ("\n" + detail if detail else "")
        item = QListWidgetItem(text)
        item.setToolTip("<qt>" + html.escape(text).replace("\n", "<br>") + "</qt>")
        item.setData(Qt.ItemDataRole.AccessibleTextRole, text)
        return item

    def set_snapshot(
        self,
        snapshot: QueueSnapshot,
        track_labels: Mapping[int, QueueTrackLabel],
        now_title: str | None,
        now_artist: str | None,
        continuation: ContinuationPreview,
        context_label: str,
        can_return_to_context: bool,
        *,
        current: QueueTrackLabel | None = None,
    ) -> None:
        previous = self.queue_list.currentItem()
        previous_token = previous.data(Qt.ItemDataRole.UserRole) if previous else None
        previous_row = self.queue_list.currentRow()
        self._snapshot = snapshot
        self.now_title.setText(now_title or "Nothing playing")
        self.now_artist.setText(now_artist or "")
        self.now_artist.setVisible(bool(now_artist))
        self.now_time.setText(duration_text(current.duration) if current else "")
        if self.binding:
            self.binding.show_source(current.cover_path if current else None,
                                     alternatives=current.alternatives if current else ())
        self.added_heading.setText(f"Added by you · {len(snapshot.entries)}")
        self.added_heading.setToolTip(continuation.queue_explanation)
        self.queue_explanation.setText("Repeat One is on. Use Next to skip." if continuation.repeat_one_blocks
                                       else "Use Next to start the queue." if not now_title else "")
        self.queue_explanation.setVisible(bool(snapshot.entries and self.queue_explanation.text()))
        with QSignalBlocker(self.queue_list):
            self.queue_list.clear()
            selected_row = -1
            for index, entry in enumerate(snapshot.entries):
                label = track_labels.get(entry.track_id, QueueTrackLabel("Unavailable track", available=False))
                item = self._track_item(label, f"{index + 1}. ")
                item.setData(Qt.ItemDataRole.UserRole, entry.token)
                self.queue_list.add_track(item, label)
                if entry.token == previous_token:
                    selected_row = index
            if selected_row < 0 and snapshot.entries:
                selected_row = min(max(0, previous_row), len(snapshot.entries) - 1)
            self.queue_list.setCurrentRow(selected_row)
        self.empty_label.setVisible(not snapshot.entries)
        self.queue_list.setVisible(bool(snapshot.entries))
        for widget in (self.up_button, self.down_button, self.remove_button, self.clear_button):
            widget.setVisible(bool(snapshot.entries))
        self.undo_button.setVisible(bool(snapshot.entries or snapshot.can_undo))
        heading = "Shuffle from" if continuation.mode == "shuffle" else "Then from"
        self.context_label.setText(f"{heading} {context_label}" if context_label and can_return_to_context
                                   else "Following")
        self.context_label.setAccessibleDescription(continuation.explanation)
        if continuation.mode == "empty":
            explanation = "Start a track to see what follows."
        elif not continuation.track_ids:
            explanation = "End of this list."
        elif continuation.mode == "shuffle":
            explanation = "Possible tracks · next not chosen yet."
        elif continuation.repeat_one_blocks and not snapshot.entries:
            explanation = "Repeat One is on. Use Next to skip."
        elif continuation.wraps:
            explanation = "Repeat All · wraps to the beginning."
        elif not continuation.automatic and not continuation.repeat_one_blocks:
            explanation = "Use Next to continue from this list."
        else:
            explanation = ""
        self.continuation_explanation.setText(explanation)
        self.continuation_explanation.setToolTip(continuation.explanation)
        self.continuation_explanation.setVisible(bool(explanation))
        self.following_list.setVisible(bool(continuation.track_ids))
        self.following_list.clear()
        for index, track_id in enumerate(continuation.track_ids[: self.PREVIEW_LIMIT]):
            label = track_labels.get(track_id, QueueTrackLabel("Unavailable track", available=False))
            prefix = "• " if continuation.mode == "shuffle" else f"{index + 1}. "
            self.following_list.add_track(self._track_item(label, prefix), label)
        remaining = len(continuation.track_ids) - self.PREVIEW_LIMIT
        self.more_label.setText(f"{remaining} more in this context" if remaining > 0 else "")
        self.more_label.setVisible(remaining > 0)
        self.return_button.setEnabled(can_return_to_context)
        self.return_button.setVisible(can_return_to_context)
        self.layout().setStretch(self.layout().count() - 1, int(not (snapshot.entries or continuation.track_ids)))
        self._update_controls()

    def _update_controls(self, _row: int = -1) -> None:
        row = self.queue_list.currentRow()
        count = len(self._snapshot.entries)
        selected = 0 <= row < count
        self.up_button.setEnabled(selected and row > 0)
        self.down_button.setEnabled(selected and row + 1 < count)
        self.remove_button.setEnabled(selected)
        self.clear_button.setEnabled(bool(count))
        self.undo_button.setEnabled(self._snapshot.can_undo)

    def _remove(self) -> None:
        row = self.queue_list.currentRow()
        if 0 <= row < len(self._snapshot.entries):
            self.remove_requested.emit(self._snapshot.entries[row].token, self._snapshot.revision)

    def _move(self, direction: int) -> None:
        row = self.queue_list.currentRow()
        entries = self._snapshot.entries
        if not 0 <= row < len(entries) or not 0 <= row + direction < len(entries):
            return
        destination = row - 1 if direction < 0 else row + 2
        before = entries[destination].token if destination < len(entries) else None
        self.move_requested.emit(entries[row].token, before, self._snapshot.revision)

    def _undo(self) -> None:
        if self._snapshot.can_undo:
            self.undo_requested.emit(self._snapshot.revision)
