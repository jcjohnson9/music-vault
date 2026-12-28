"""Local discovery controller. Expensive evidence reads run off the GUI thread."""
from __future__ import annotations

from datetime import date
from html import escape
import sqlite3

from PySide6.QtCore import QObject, QSignalBlocker, Qt
from PySide6.QtWidgets import QComboBox, QFrame, QHBoxLayout, QLayout, QMenu, QPushButton, QSizePolicy

from music_vault.core.discovery import collections, read_index
from music_vault.core.discovery_store import DiscoveryStore
from music_vault.core.discovery_terms import DiscoveryFilter, SHELVES
from music_vault.core.library_availability import LibraryAvailability
from music_vault.core.library_browser import open_readonly_database
from music_vault.core.navigation import Route
from music_vault.core.search_catalog import library_stamp
from .components import ElidedLabel
from .metadata_tasks import MetadataTaskRunner


def _read(path, cancelled):
    with open_readonly_database(path, timeout=1) as conn:
        conn.set_progress_handler(cancelled.is_set, 500)
        conn.execute("BEGIN")
        return read_index(conn, cancelled)


class _Choices(QFrame):
    """Show only chips that actually fit beside the collection controls."""
    def __init__(self, controller):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout = QHBoxLayout(self)
        layout.setSizeConstraint(QLayout.SetNoConstraint)
        layout.setSpacing(6)
        layout.setContentsMargins(0, 0, 0, 0)
        self._labels = ()
        self.buttons = []
        for _ in range(3):
            chip = QPushButton()
            chip.setStyleSheet("""
                QPushButton {color:#a5efcd;background:#243b33;border-radius:14px;
                             border:1px solid transparent;padding:0 9px;min-height:26px;}
                QPushButton:hover, QPushButton:focus {border-color:#73e8b6;}
            """)
            chip.clicked.connect(lambda checked=False, item=chip: controller.remove_filter(item.token))
            layout.addWidget(chip)
            self.buttons.append(chip)
            chip.hide()
        self.note = ElidedLabel()
        self.note.setObjectName("RoomInfo")
        layout.addWidget(self.note, 1)

    def show_choices(self, labels=(), hint=""):
        self._labels = labels
        self._hint = hint
        self._arrange()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()

    def _arrange(self):
        room, shown = self.width(), 0
        for button in self.buttons:
            overflow = len(self._labels) > shown + 1
            space = min(room - (48 if overflow else 0), 186)
            if shown >= len(self._labels) or space < 92:
                button.hide()
                continue
            button.token, name = self._labels[shown]
            text = button.fontMetrics().elidedText(name, Qt.ElideRight, space - 44)
            button.setText(text.replace("&", "&&") + "  ×")
            button.setAccessibleName("Remove " + name)
            button.setToolTip(f"<qt>Remove {escape(name)}</qt>")
            button.show()
            room -= button.sizeHint().width() + 6
            shown += 1
        more = "   ·   ".join(name for _, name in self._labels[shown:])
        self.note.setText(more or getattr(self, "_hint", ""))


class DiscoveryController(QObject):
    def __init__(self, host, layout):
        super().__init__(host)
        self.host = host
        self.store = DiscoveryStore(host.db.conn)
        self._runner = None
        self._request = self._intent = None
        self._stamp = self._index = self._shelves = self._shelf_stamp = None
        self._dialog = None
        self._saved = ()
        self.selection = DiscoveryFilter()
        self.selector = QComboBox()
        self.selector.setAccessibleName("Rediscovery collection")
        self.selector.setMinimumWidth(127)
        self.selector.setMaximumWidth(217)
        self.selector.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.selector.setMinimumContentsLength(16)
        self.selector.currentIndexChanged.connect(self._switch)
        self.filters = QPushButton("Filters")
        self.filters.setObjectName("SoftButton")
        self.filters.setAccessibleName("Filter by genre, style and decade")
        self.filters.setToolTip("Filter by genre, style and decade")
        self.filters.clicked.connect(lambda: self._obtain("filters"))
        self.saved = QPushButton("Saved")
        self.saved.setObjectName("SoftButton")
        self.saved.setStyleSheet("QPushButton::menu-indicator {image:none; width:0;}")
        self.saved.setAccessibleName("Saved collections")
        self.menu = QMenu(self.saved)
        self.menu.aboutToShow.connect(self._populate)
        self.saved.setMenu(self.menu)
        self.chips = _Choices(self)
        self.note = self.chips.note
        self._return_id = None
        self.clear = QPushButton("Clear")
        self.clear.setAccessibleName("Clear discovery filters")
        self.clear.clicked.connect(lambda: self.go(DiscoveryFilter(self.selection.shelf)))
        self._widgets = (self.selector, self.filters, self.clear, self.saved, self.chips)
        for widget in self._widgets:
            layout.addWidget(widget, 100 if widget is self.chips else 0)
            widget.hide()

    def visible(self, yes):
        for widget in self._widgets:
            widget.setVisible(yes and (widget is not self.clear or bool(self.selection.choices)))
        if not yes:
            self.cancel()

    def cancel(self):
        if self._request is not None:
            self._runner.cancel_all()
        self._request = self._intent = None
        self.filters.setEnabled(True)

    def close(self):
        self.cancel()
        if self._runner:
            self._runner.close()
        if self._dialog:
            self._dialog.reject()

    @property
    def loading(self):
        return self._intent is not None and self._intent[0] == "route"

    def return_to_track(self, track_id):
        self._return_id = track_id

    def remove_filter(self, token):
        self.go(DiscoveryFilter(self.selection.shelf, tuple(t for t in self.selection.choices if t != token)))

    def go(self, selection):
        label = next((name for name, item in self._saved if item == selection), SHELVES[selection.shelf])
        self.host.listening.navigate(Route("rediscover", entity_key=selection, section=selection.shelf, label=label))

    def _switch(self):
        if self.host.current_view_kind == "rediscover" and self.selector.currentData():
            self.go(DiscoveryFilter(self.selector.currentData(), self.selection.choices))

    def _populate(self):
        self.menu.clear()
        for name, selection in self._saved:
            self.menu.addAction(name.replace("&", "&&")).triggered.connect(
                lambda _checked=False, choice=selection: self.go(choice)
            )
        if self._saved:
            self.menu.addSeparator()
        self.menu.addAction("Save or manage filters…").triggered.connect(lambda: self._obtain("filters"))

    def _current_index(self):
        if self._index and self._stamp == library_stamp(self.host.db):
            return self._index
        return None

    def _collections(self):
        db = self.host.db
        stamp = library_stamp(db), db.listening.revision, date.today()
        if self._shelf_stamp != stamp:
            self._shelves = collections(db.conn, day=stamp[-1])
            hidden = LibraryAvailability(db).hidden_track_ids()
            if hidden:
                for name, order in self._shelves.orders.items():
                    self._shelves.orders[name] = tuple(n for n in order if n not in hidden)
            self._shelf_stamp = stamp
        return self._shelves

    def show(self):
        self._return_id = None
        self.cancel()
        route = self.host.listening.content_route
        shelves = self._collections()
        self._saved = tuple(self.store.saved())
        mode = route.section
        if mode not in SHELVES:
            mode = "favorites_to_revisit" if shelves.orders["favorites_to_revisit"] else "daily"
        self.selection = route.entity_key if isinstance(route.entity_key, DiscoveryFilter) else DiscoveryFilter(mode)
        with QSignalBlocker(self.selector):
            self.selector.clear()
            for name in ("favorites_to_revisit", "no_recorded_plays", "daily", "out_of_rotation",
                         "recent_artist", "recent", "all"):
                if name in ("daily", "all", self.selection.shelf) or shelves.orders[name]:
                    self.selector.addItem(SHELVES[name], name)
            self.selector.setCurrentIndex(self.selector.findData(self.selection.shelf))
        self.visible(True)
        self.filters.setText(f"Filters · {len(self.selection.choices)}" if self.selection.choices else "Filters")
        index = self._current_index()
        if self.selection.choices and not index:
            self.host.load_library([], "Rediscover", "Checking local music dates and styles…")
            empty = self.host.library_empty_state
            empty.title_label.setText("Finding tracks")
            empty.description_label.setText("Reading saved facts from this library…")
            self.chips.show_choices(hint="Checking local filters…")
            self._obtain("route")
        else:
            self._display(index)

    def _display(self, index):
        selection = self.selection
        shelf = selection.shelf
        if selection.choices:
            ids = self._shelves.ordered(index, selection)
            self.chips.show_choices([
                (token, f"{token[0].title()} · {index.label(token)}" if token[1] else index.label(token))
                for token in selection.choices
            ])
        else:
            ids = self._shelves.orders[shelf]
            if shelf in ("daily", "no_recorded_plays", "favorites_to_revisit"):
                ids = ids[:50]
            self.chips.show_choices(hint=self._shelves.reasons[shelf])
        # Only fetch the requested rows, in bounded SQL batches. Restore the
        # exact collection order independently of SQLite's result ordering.
        records = {}
        db = self.host.db
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            records.update((r["id"], r) for r in db.conn.execute(
                f"SELECT {db._track_select()} FROM tracks WHERE id IN ({marks})", chunk,
            ))
        tracks = [records[n] for n in ids if n in records]
        title = next((name for name, item in self._saved if item == selection), "Rediscover")
        self.host.load_library(tracks, title, self._shelves.reasons[shelf])
        if not tracks:
            empty = self.host.library_empty_state
            if selection.choices:
                empty.title_label.setText("No tracks match those filters")
                empty.description_label.setText("Clear the filters or try All tracks instead.")
            else:
                empty.title_label.setText("Nothing in this collection yet")
                empty.description_label.setText("Choose another collection or add music to your library.")

    def edit(self, track_id):
        if track_id is not None:
            self._obtain("track", track_id)

    def _obtain(self, action, track_id=None, *, retry=False):
        if self._dialog is not None:
            self._dialog.raise_()
            return
        self.cancel()
        try:
            index = self._current_index()
            if index:
                self._ready(action, track_id, index)
                return
            if self._runner is None:
                self._runner = MetadataTaskRunner(self, max_workers=1)
                self._runner.completed.connect(self._finished)
            path = self.host.db.db_path
            self._intent = (action, track_id, library_stamp(self.host.db), self.host.listening.content_route, retry)
            self.filters.setEnabled(False)
            self._request = self._runner.submit("discovery", lambda cancelled: _read(path, cancelled))
        except (sqlite3.Error, ValueError):
            self._failed(action)

    def _finished(self, result):
        if self._request != result.request_id:
            return
        action, track_id, stamp, route, retry = self._intent
        self.cancel()
        if route != self.host.listening.content_route or self.host.pages.currentIndex() != 0:
            return
        try:
            if result.error or result.value is None:
                self._failed(action)
            elif stamp != library_stamp(self.host.db):
                if retry:
                    self._failed(action)
                else:
                    self._obtain(action, track_id, retry=True)
            else:
                self._index, self._stamp = result.value, stamp
                if action == "route":
                    self._collections()
                    self._saved = self._index.saved
                self._ready(action, track_id, self._index)
        except (sqlite3.Error, ValueError):
            self._failed(action)

    def _failed(self, action):
        self.cancel()
        self.host.statusBar().showMessage("Could not load local filters. Try again.", 4000)
        if action == "route":
            self.host.library_empty_state.title_label.setText("Filters unavailable")
            self.host.library_empty_state.description_label.setText("Open Filters to retry or clear the selection.")
            self.chips.show_choices(hint="Try again")

    def _ready(self, action, track_id, index):
        if action == "route":
            self._display(index)
            state = self.host.listening.history.current
            table = self.host.library_table
            table.restore_selection(state.selected_ids, state.current_id)
            table.verticalScrollBar().setValue(state.scroll)
            if self._return_id is not None and table.select_track(self._return_id):
                table.scroll_to_track(self._return_id)
                table.setFocus(Qt.ShortcutFocusReason)
            self._return_id = None
            return
        from .discovery_dialogs import FilterDialog, TrackDiscoveryDialog

        if action == "track":
            row = self.host.db.get_track(track_id)
            if not row or track_id not in index.facts:
                return
            reason = ""
            if self.host.current_view_kind == "rediscover":
                reason = self._shelves.reasons[self.selection.shelf]
                if self.selection.shelf == "daily":
                    reason = self._shelves.daily_reasons.get(track_id, reason)
            dialog = TrackDiscoveryDialog(self.store, index, track_id, row["title"] or "Untitled", reason, self.host)
        else:
            dialog = FilterDialog(self.store, index, self._collections(), self.selection, self.host)
        self._dialog = dialog
        dialog.finished.connect(lambda accepted: self._dismiss(dialog, accepted))
        dialog.open()

    def _dismiss(self, dialog, accepted):
        self._dialog = None
        dialog.deleteLater()
        if self.host.current_view_kind != "rediscover" or self.host._metadata_closing:
            return
        if accepted and hasattr(dialog, "selection"):
            if dialog.changed:
                self._saved = tuple(self.store.saved())
            self.go(dialog.selection)
        elif dialog.changed:
            self.host.listening_library._refresh_collection()
