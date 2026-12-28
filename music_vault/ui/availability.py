"""Explicit review of unavailable and hidden tracks, without a second player."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from queue import Empty, SimpleQueue
import sqlite3
from types import SimpleNamespace

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QRunnable, Qt, QThreadPool, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMessageBox, QPushButton, QTableView, QVBoxLayout,
)

from music_vault.core.audio_quality import SUPPORTED_STORED_AUDIO_EXTENSIONS
from music_vault.core.library_availability import AvailabilityError, LibraryAvailability, TrackAvailability


_STATES = {
    "missing": "File missing",
    "offline": "Folder offline",
    "unreadable": "Access denied",
    "unsafe": "Unsupported path",
    "available": "File found",
}
_HINTS = {
    "missing": "Locate the original audio file, or hide this track until you find it.",
    "offline": "Reconnect the drive or restore the folder, then rescan.",
    "unreadable": "Check the file or folder permissions, then rescan.",
    "unsafe": "Check for links, redirected folders or an invalid path, then rescan.",
    "available": "The file is back. Unhide this track to show it again.",
}


class _ReviewRows(QAbstractTableModel):
    headers = ("Track", "File status", "Visibility")

    def __init__(self, parent):
        super().__init__(parent)
        self.rows: list[TrackAvailability] = []

    def replace(self, rows):
        self.beginResetModel()
        self.rows = [item for item in rows if item.hidden or item.state != "available"]
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            return None
        item = self.rows[index.row()]
        return (item.title, _STATES[item.state], "Hidden" if item.hidden else "Shown")[index.column()]


class _ReviewJob(QRunnable):
    """Only immutable inputs and a Python queue cross threads.

    The worker never calls a widget or shares the main window's connection.
    Opening an existing SQLite file explicitly avoids application startup and
    migrations. Closing during a scan simply abandons its private result queue.
    """

    def __init__(self, path, ffprobe, operation, item, target, results):
        super().__init__()
        self.path, self.ffprobe = path, ffprobe
        self.operation, self.item, self.target = operation, item, target
        self.results = results

    def run(self):
        try:
            mode = "ro" if self.operation == "scan" else "rw"
            with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=2)) as conn:
                conn.execute("PRAGMA foreign_keys=ON")
                service = LibraryAvailability(SimpleNamespace(conn=conn), ffprobe_path=self.ffprobe)
                if self.operation == "scan":
                    result = service.scan()
                elif self.operation == "hide":
                    result = service.hide(self.item)
                elif self.operation == "unhide":
                    result = service.unhide(self.item)
                elif self.operation == "relink":
                    result = service.relink(self.item, self.target, confirm_renamed=True)
                else:
                    raise AvailabilityError("Unknown review action. Rescan and try again.")
        except AvailabilityError as exc:
            self.results.put((None, str(exc)))
        except Exception:
            self.results.put((None, "Could not finish checking the library. Rescan to try again."))
        else:
            self.results.put((result, None))


class LibraryAvailabilityDialog(QDialog):
    """Check changed after exec(), including after Escape or the window close button."""

    def __init__(self, service: LibraryAvailability, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Review library files")
        self.setAccessibleName("Review unavailable and hidden tracks")
        self.setModal(True)
        self.resize(760, 480)
        self.changed = False
        self._service = service
        self._operation = None
        self._close_requested = False
        self._results = None
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._finish)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        top = QHBoxLayout()
        top.addWidget(self._label("Unavailable and hidden tracks", "SectionHeaderTitle"), 1)
        self.rescan_button = self._button("Rescan", self.rescan)
        top.addWidget(self.rescan_button)
        layout.addLayout(top)
        layout.addWidget(self._label(
            "Hiding only affects Tracks, Recently Added and Downloaded. "
            "Files, playlists, likes and history stay intact."
        ))
        self.model = _ReviewRows(self)
        self.table = QTableView(self)
        self.table.setModel(self.model)
        self.table.setObjectName("LibraryTable")
        self.table.setAccessibleName("Tracks to review")
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(42)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.resizeSection(1, 174)
        header.resizeSection(2, 112)
        self.table.selectionModel().selectionChanged.connect(self._selection_changed)
        layout.addWidget(self.table, 1)
        self.path_field = QLineEdit(self)
        self.path_field.setReadOnly(True)
        self.path_field.setAccessibleName("Recorded file path")
        self.path_field.setPlaceholderText("Select a track to see its file path")
        layout.addWidget(self.path_field)
        self.status = self._label("")
        self.status.setAccessibleName("Review status")
        layout.addWidget(self.status)

        buttons = QHBoxLayout()
        self.relink_button = self._button("Locate file…", self._locate)
        self.relink_button.setObjectName("PrimaryButton")
        self.visibility_button = self._button("Hide track", self._toggle_hidden)
        self.close_button = self._button("Close", self.reject)
        buttons.addWidget(self.relink_button)
        buttons.addWidget(self.visibility_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)
        self._selection_changed()

    def _button(self, text, callback):
        button = QPushButton(text, self)
        button.setAutoDefault(False)
        button.clicked.connect(callback)
        return button

    def _label(self, text, name="MutedLabel"):
        label = QLabel(self)
        label.setObjectName(name)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setText(text)
        return label

    def showEvent(self, event):
        super().showEvent(event)
        if not event.spontaneous():
            self.rescan()

    def _selected(self):
        selected = self.table.selectionModel().selectedRows()
        return self.model.rows[selected[0].row()] if selected else None

    def _selection_changed(self):
        item = self._selected()
        self.path_field.setText(item.path if item else "")
        missing = item is not None and item.state == "missing"
        hidden = item is not None and item.hidden
        self.visibility_button.setText("Unhide track" if hidden else "Hide track")
        self.visibility_button.setEnabled(self._operation is None and (hidden or missing))
        self.relink_button.setEnabled(self._operation is None and missing)
        if self._operation is None:
            self.status.setText(_HINTS[item.state] if item else "No track selected.")

    def rescan(self):
        self._start("scan")

    def _start(self, operation, item=None, target=None):
        if self._operation:
            return
        try:
            path = self._service.conn.execute("PRAGMA database_list").fetchone()[2]
            if not path or self._service.conn.in_transaction:
                raise AvailabilityError("Library unavailable")
        except (AvailabilityError, sqlite3.Error):
            self.status.setText("The library is busy or unavailable. Rescan to try again.")
            return
        self._operation = operation
        self._results = SimpleQueue()
        self.table.setEnabled(False)
        self.rescan_button.setEnabled(False)
        self._selection_changed()
        self.status.setText("Checking file locations…" if operation == "scan" else "Checking the selected track…")
        job = _ReviewJob(Path(path), self._service.ffprobe_path, operation, item, target, self._results)
        QThreadPool.globalInstance().start(job)
        self._timer.start()

    def _finish(self):
        if self._results is None:
            return
        try:
            result, error = self._results.get_nowait()
        except Empty:
            return
        self._timer.stop()
        operation, self._operation, self._results = self._operation, None, None
        self.table.setEnabled(True)
        self.rescan_button.setEnabled(True)
        current = self._selected()
        if error:
            self.model.replace(())
            self._selection_changed()
            self.status.setText(error if "Rescan" in error else f"{error} Rescan to refresh the list.")
        else:
            if operation == "scan":
                self.model.replace(result)
            else:
                self.changed = True
                self.model.replace(result if row.track_id == result.track_id else row for row in self.model.rows)
            if self.model.rows:
                index = next((i for i, row in enumerate(self.model.rows)
                              if current and row.track_id == current.track_id), 0)
                self.table.selectRow(index)
                self.table.setFocus()
            self._selection_changed()
            if operation != "scan":
                self.status.setText({"relink": "File relinked. The track is visible.",
                                     "hide": "Track hidden. You can unhide it here.",
                                     "unhide": "Track visible again."}[operation])
            elif not self.model.rows:
                self.status.setText("All files are available. No tracks are hidden.")
        if self._close_requested:
            self._close_requested = False
            self.reject()

    def _confirm(self, text):
        box = QMessageBox(self)
        box.setWindowTitle("Review library files")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _toggle_hidden(self):
        item = self._selected()
        if not item or self._operation:
            return
        if item.hidden:
            self._start("unhide", item)
        elif item.state == "missing" and self._confirm(
            f"Hide {item.title} from Tracks, Recently Added and Downloaded?\n\n"
            "You can unhide it here at any time."
        ):
            self._start("hide", item)

    def _locate(self):
        item = self._selected()
        if not item or self._operation or item.state != "missing":
            return
        patterns = " ".join("*" + ext for ext in sorted(SUPPORTED_STORED_AUDIO_EXTENSIONS))
        path, _ = QFileDialog.getOpenFileName(
            self, "Locate original audio file", "", f"Audio files ({patterns})",
            options=QFileDialog.Option.DontResolveSymlinks,
        )
        if path and self._confirm(
            f"Is this the same recording as {item.title}?\n\n"
            f"Previous location\n{item.path}\n\nNew location\n{path}\n\n"
            "Relinking only changes the library path and unhides this track."
        ):
            self._start("relink", item, Path(path))

    def done(self, result):
        if self._operation and self._operation != "scan":
            self._close_requested = True
            self.status.setText("Finishing the selected action before closing…")
            return
        self._timer.stop()
        self._operation, self._results = None, None
        super().done(result)
