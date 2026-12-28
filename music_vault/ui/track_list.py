from __future__ import annotations

from dataclasses import dataclass
from html import escape
from math import isfinite
from pathlib import PurePosixPath, PureWindowsPath
import unicodedata
from typing import Iterable, Mapping

from PySide6.QtCore import (
    QAbstractTableModel, QEvent, QItemSelection, QItemSelectionModel, QModelIndex,
    QRect, QSortFilterProxyModel, QTimer, Qt, Signal,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView, QStyle, QStyledItemDelegate,
    QMenu, QTableView, QToolTip,
)

from music_vault.ui.row_paint import TrackHeader, duration_text, heart, sleeve, text
from music_vault.ui.room_style import CURRENT, HOVER, INK, JADE, QUIET, SECONDARY, SELECTED
from music_vault.ui.theme import COLORS
from music_vault.ui.thumbnail_cache import ThumbnailCache


TRACK_ID_ROLE = int(Qt.ItemDataRole.UserRole)
NOW_PLAYING_ROLE = TRACK_ID_ROLE + 1


def normalize_track_text(value: str) -> str:
    """Literal, accent-insensitive local matching; never a regular expression."""
    if isinstance(value, str) and value.isascii():
        return value.casefold()
    return "".join(
        char for char in unicodedata.normalize("NFKD", str(value).casefold())
        if not unicodedata.combining(char)
    )


@dataclass(frozen=True, slots=True)
class TrackRow:
    id: int
    title: str
    artist: str = ""
    album: str = ""
    year: str = ""
    cover_path: str | None = None
    cover_alternatives: tuple[str, ...] = ()
    duration: int = 0

    @classmethod
    def from_record(cls, record: TrackRow | Mapping) -> TrackRow:
        if isinstance(record, cls):
            return record
        # sqlite3.Row has keys/__getitem__, but deliberately has no .get().
        keys = record.keys()

        def value(key: str):
            return record[key] if key in keys else None

        title = value("title")
        if not title:
            path = str(value("path") or "")
            title = (PureWindowsPath(path) if "\\" in path else PurePosixPath(path)).stem
        cover = value("cover_path")
        try:
            duration = float(value("duration_seconds"))
            duration = round(duration) if isfinite(duration) and 0 < duration < 10**7 else 0
        except (TypeError, ValueError, OverflowError):
            duration = 0
        return cls(
            int(record["id"]), str(title or "Untitled"),
            str(value("artist") or ""), str(value("album") or ""),
            str(value("year") or ""), str(cover) if cover else None,
            tuple(value("cover_alternatives") or ()), duration,
        )


class TrackTableModel(QAbstractTableModel):
    """One immutable display row per track. Paths are not exposed as Qt roles."""

    HEADERS = ("Title", "Artist", "Album", "Year", "Liked", "Duration")

    def __init__(self, tracks: Iterable = (), parent=None) -> None:
        super().__init__(parent)
        self._tracks: list[TrackRow] = []
        self._rows_by_id: dict[int, int] = {}
        self._search_text: list[str] = []
        self._sort_values: list[tuple[str, ...]] = []
        self._now_playing: int | None = None
        self.favorites: set[int] = set()
        self.set_tracks(tracks)

    @staticmethod
    def _normalized_values(track: TrackRow) -> tuple[str, ...]:
        return tuple(normalize_track_text(value) for value in (
            track.title, track.artist, track.album, track.year,
        ))

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._tracks)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.HEADERS)

    def data(self, index, role=int(Qt.ItemDataRole.DisplayRole)):
        if not index.isValid() or not 0 <= index.row() < len(self._tracks):
            return None
        track = self._tracks[index.row()]
        if role == TRACK_ID_ROLE:
            return track.id
        if role == NOW_PLAYING_ROLE:
            return track.id == self._now_playing
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            if index.column() == 4:
                return "Liked" if track.id in self.favorites else "Not liked"
            if index.column() == 5:
                return duration_text(track.duration)
            return (track.title, track.artist, track.album, track.year)[index.column()]
        if role == Qt.ItemDataRole.AccessibleTextRole:
            label = ", ".join(value for value in (track.title, track.artist, track.album, track.year) if value)
            if track.duration:
                label += f", {duration_text(track.duration)}"
            if index.column() == 4:
                label += ", Unlike track" if track.id in self.favorites else ", Like track"
            return f"Now playing: {label}" if track.id == self._now_playing else label
        if track.id == self._now_playing:
            if role == Qt.ItemDataRole.ForegroundRole:
                return QColor(COLORS["now_playing"])
            if role == Qt.ItemDataRole.FontRole:
                font = QFont()
                font.setWeight(QFont.Weight.DemiBold)
                return font
        return None

    def roleNames(self):  # noqa: N802
        return {**super().roleNames(), TRACK_ID_ROLE: b"trackId", NOW_PLAYING_ROLE: b"nowPlaying"}

    def headerData(self, section, orientation, role=int(Qt.ItemDataRole.DisplayRole)):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section] if 0 <= section < len(self.HEADERS) else None
        return super().headerData(section, orientation, role)

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def set_tracks(self, tracks: Iterable) -> None:
        prepared = [TrackRow.from_record(track) for track in tracks]
        rows = {track.id: row for row, track in enumerate(prepared)}
        if len(rows) != len(prepared):
            raise ValueError("Track IDs must be unique within a playback view.")
        sort_values = [self._normalized_values(track) for track in prepared]
        self.beginResetModel()
        self._tracks = prepared
        self._rows_by_id = rows
        self._sort_values = sort_values
        self._search_text = ["\n".join(values) for values in sort_values]
        self.endResetModel()

    def rows(self) -> tuple[TrackRow, ...]:
        return tuple(self._tracks)

    def set_favorites(self, ids: set[int]) -> None:
        if ids == self.favorites:
            return
        self.favorites = ids
        if self._tracks:
            self.dataChanged.emit(self.index(0, 4), self.index(len(self._tracks) - 1, 4))

    def replace_track(self, record) -> bool:
        track = TrackRow.from_record(record)
        row = self.source_row_for_track_id(track.id)
        if row is None:
            return False
        self._tracks[row] = track
        self._sort_values[row] = self._normalized_values(track)
        self._search_text[row] = "\n".join(self._sort_values[row])
        self.dataChanged.emit(self.index(row, 0), self.index(row, len(self.HEADERS) - 1))
        return True

    def source_row_for_track_id(self, track_id: int) -> int | None:
        return self._rows_by_id.get(track_id)

    def track_for_id(self, track_id: int) -> TrackRow | None:
        row = self.source_row_for_track_id(track_id)
        return self._tracks[row] if row is not None else None

    def set_now_playing(self, track_id: int | None) -> None:
        if track_id == self._now_playing:
            return
        previous, self._now_playing = self._now_playing, track_id
        for changed in (previous, track_id):
            row = self.source_row_for_track_id(changed)
            if row is not None:
                self.dataChanged.emit(self.index(row, 0), self.index(row, len(self.HEADERS) - 1), [
                    NOW_PLAYING_ROLE, int(Qt.ItemDataRole.ForegroundRole),
                    int(Qt.ItemDataRole.FontRole), int(Qt.ItemDataRole.AccessibleTextRole),
                ])


class TrackFilterProxyModel(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._tokens: tuple[str, ...] = ()
        self._filter_text = ""
        self.setDynamicSortFilter(True)

    def set_filter(self, text: str) -> None:
        self._filter_text = str(text)
        tokens = tuple(normalize_track_text(text).split())
        if tokens == self._tokens:
            return
        if hasattr(self, "beginFilterChange"):
            self.beginFilterChange()
            self._tokens = tokens
            self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        else:
            self._tokens = tokens
            self.invalidateFilter()

    def filter_text(self) -> str:
        return self._filter_text

    def filterAcceptsRow(self, source_row, source_parent):  # noqa: N802
        if not self._tokens:
            return True
        text = self.sourceModel()._search_text[source_row]
        return all(token in text for token in self._tokens)

    def lessThan(self, left, right):  # noqa: N802
        model = self.sourceModel()
        if left.column() == 5:
            left_value, right_value = model._tracks[left.row()].duration, model._tracks[right.row()].duration
        elif left.column() == 4:
            left_value = model._tracks[left.row()].id in model.favorites
            right_value = model._tracks[right.row()].id in model.favorites
        else:
            left_value = model._sort_values[left.row()][left.column()]
            right_value = model._sort_values[right.row()][right.column()]
        if left_value != right_value:
            return left_value < right_value
        # Qt reverses the comparator for descending order. Equal labels retain
        # original context order in either direction, not reverse playlist order.
        return left.row() < right.row() if self.sortOrder() == Qt.SortOrder.AscendingOrder else left.row() > right.row()


class TrackDelegate(QStyledItemDelegate):
    ART_SIZE = 42

    def __init__(self, view):
        super().__init__(view)
        self._view = view

    def paint(self, painter, option, index):
        view = self._view
        track = view.track_model.track_for_id(index.data(TRACK_ID_ROLE))
        if track is None:
            return
        painter.save()
        try:
            painter.setRenderHint(QPainter.Antialiasing)
            rect, col = option.rect, index.column()
            painter.setClipRect(rect, Qt.IntersectClip)
            active = bool(index.data(NOW_PLAYING_ROLE))
            hover = view.hot_row == index.row()
            selected = bool(option.state & QStyle.State_Selected)
            if active or hover or selected:
                color = CURRENT if active else SELECTED if selected else HOVER
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(color))
                band = QRect(0, rect.y() + 1, view.viewport().width() - 2, rect.height() - 2)
                painter.drawRoundedRect(band, 8, 8)
                if active and selected:
                    painter.setBrush(Qt.NoBrush)
                    painter.setPen(QPen(QColor("#558D78"), 1))
                    painter.drawRoundedRect(band.adjusted(1, 1, -1, -1), 7, 7)
            if option.state & QStyle.State_HasFocus:
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(JADE), 1.5))
                painter.drawRoundedRect(rect.adjusted(1, 2, -3, -3), 7, 7)
            mid = rect.y() + rect.height() // 2
            if col == 0:
                if active:
                    painter.setPen(QPen(QColor(JADE), 2.2, Qt.SolidLine, Qt.RoundCap))
                    for i, length in enumerate((3, 6, 4, 2)):
                        x = rect.x() + 13 + i * 4
                        painter.drawLine(x, mid - length, x, mid + length)
                else:
                    text(painter, QRect(rect.x(), rect.y(), 38, rect.height()), str(index.row() + 1),
                         12, color=QUIET, align=Qt.AlignCenter)
                if view.show_sleeves:
                    sleeve(painter, QRect(rect.x() + 42, mid - 20, 40, 40),
                           view.thumbnail_for_track(track.id), view.devicePixelRatioF())
                area = rect.adjusted(view.title_indent(), 0, -12, 0)
                if view.stacked:
                    area.setTop(mid - 21)
                    area.setHeight(21)
                    link = hover and view.hot_action == "artist"
                    text(painter, area.translated(0, 20), track.artist or "Unknown Artist", 12,
                         color=INK if link else SECONDARY, link=link)
                text(painter, area, track.title, 14, strong=True, color=JADE if active else INK)
            elif col == 4:
                heart(painter, rect.center(), track.id in view.track_model.favorites)
            elif col == 5:
                text(painter, rect.adjusted(0, 0, -13, 0), duration_text(track.duration), align=Qt.AlignRight)
            else:
                link = hover and col in (1, 2) and view.hot_action == ("artist" if col == 1 else "album")
                text(painter, rect.adjusted(0, 0, -12, 0), index.data() or "—",
                     color=INK if link else SECONDARY, link=link)
        finally:
            painter.restore()

    def helpEvent(self, event, view, option, index):  # noqa: N802
        action = view.link_at(index, event.pos())
        track = view.track_model.track_for_id(index.data(TRACK_ID_ROLE))
        if track is None:
            return False
        if action == "like":
            hint = "Unlike track" if track.id in view.track_model.favorites else "Like track"
        elif action == "artist":
            hint = f"Go to artist: {track.artist}"
        elif action == "album":
            hint = f"Go to album: {track.album}"
        else:
            hint = index.data(Qt.ToolTipRole)
        if hint:
            QToolTip.showText(event.globalPos(), f"<qt>{escape(str(hint))}</qt>", view)
            return True
        return False


class TrackTableView(QTableView):
    """Stable-ID table API with bounded, visible-only thumbnail work."""

    selected_tracks_changed = Signal()
    row_action = Signal(object, str)
    ROW_HEIGHT = 54

    def __init__(self, parent=None, thumbnail_cache=None):
        super().__init__(parent)
        self.setObjectName("LibraryTable")
        self.track_model = TrackTableModel(parent=self)
        self.proxy_model = TrackFilterProxyModel(self)
        self.proxy_model.setSourceModel(self.track_model)
        self.setModel(self.proxy_model)
        self._cache = thumbnail_cache if thumbnail_cache is not None else ThumbnailCache(parent=self)
        self._owns_cache = thumbnail_cache is None
        self._thumbnail_bindings: dict[int, tuple[str, float, object]] = {}
        self._thumbnail_failures: set[object] = set()
        self._thumbnail_generation = self._cache.generation
        self._visible_timer = QTimer(self)
        self._visible_timer.setSingleShot(True)
        self._visible_timer.timeout.connect(self._request_visible_artwork)
        self._cache.thumbnail_ready.connect(self._thumbnail_ready)
        self._cache.thumbnail_failed.connect(self._thumbnail_failed)
        self.show_year = False
        self.stacked = self.show_sleeves = True
        self.album_detail = False
        self.hot_row = -1
        self.hot_action = self._pressed_link = None
        self.setMouseTracking(True)
        self.setHorizontalHeader(TrackHeader(self))
        self.setItemDelegate(TrackDelegate(self))
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setAlternatingRowColors(False)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("Music library tracks")
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalHeader().hide()
        self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.verticalHeader().setDefaultSectionSize(self.ROW_HEIGHT)
        header = self.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setContextMenuPolicy(Qt.CustomContextMenu)
        header.customContextMenuRequested.connect(self._column_menu)
        header.setToolTip("Click a column to sort. Right-click for year and sort options.")
        self._arrange_columns()
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        header.setSortIndicatorShown(False)
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self._cycle_sort)
        self.selectionModel().selectionChanged.connect(lambda *_: self.selected_tracks_changed.emit())
        self.verticalScrollBar().valueChanged.connect(self._schedule_artwork)
        for signal in (self.proxy_model.modelReset, self.proxy_model.layoutChanged,
                       self.proxy_model.rowsInserted, self.proxy_model.rowsRemoved):
            signal.connect(self._schedule_artwork)

    def title_indent(self) -> int:
        return 94 if self.show_sleeves else 42

    def set_track_layout(self, *, album=False, show_sleeves=True) -> None:
        self.album_detail = bool(album)
        self.show_sleeves = bool(show_sleeves)
        self._arrange_columns()
        self.viewport().update()
        self._schedule_artwork()

    def _arrange_columns(self) -> None:
        # Let the title absorb rounding and scrollbar width. Do not measure
        # every cell or change the sort when a column is hidden.
        width = self.viewport().width()
        year = self.show_year and width >= 600
        room = width - 108 - (65 if year else 0)
        self.stacked = room < (490 if self.album_detail else 670)
        show_album = not self.album_detail and room >= 408
        artist_width = 0 if self.stacked else int(room * (0.39 if self.album_detail else 0.26))
        album_width = int(room * (0.40 if self.stacked else 0.27)) if show_album else 0
        header = self.horizontalHeader()
        for idx, amount in enumerate((artist_width, album_width, 65 if year else 0, 43, 65), 1):
            if self.isColumnHidden(idx) != (not amount):
                self.setColumnHidden(idx, not amount)
            if amount and header.sectionSize(idx) != amount:
                header.resizeSection(idx, amount)
        header.viewport().update()

    def _column_menu(self, point):
        menu = QMenu(self)
        show = menu.addAction("Show year when there is room")
        show.setCheckable(True)
        show.setChecked(self.show_year)
        menu.addSeparator()
        choices = {}
        for index, title in enumerate(self.track_model.HEADERS):
            if index != 4:
                choices[menu.addAction(f"Sort by {title.lower()}")] = index
        restore = menu.addAction("Original order")
        chosen = menu.exec(self.horizontalHeader().mapToGlobal(point))
        if chosen == show:
            self.show_year = show.isChecked()
            self._arrange_columns()
        elif chosen == restore:
            self.clear_sort()
        elif chosen in choices:
            self._cycle_sort(choices[chosen])

    def link_at(self, index, point):
        if not index.isValid():
            return None
        col, rect = index.column(), self.visualRect(index)
        if col == 4:
            return "like"
        track = self.track_model.track_for_id(index.data(TRACK_ID_ROLE))
        if track is None or (col == 2 and not track.album) or (col in (0, 1) and not track.artist):
            return None
        offset = 0
        if col == 0:
            if not self.stacked or not rect.center().y() < point.y() <= rect.center().y() + 21:
                return None
            offset = self.title_indent()
        elif col not in (1, 2):
            return None
        label = track.album if col == 2 else track.artist
        font = self.font()
        font.setPixelSize(12 if not col else 13)
        length = QFontMetrics(font).horizontalAdvance(label)
        if 0 <= point.x() - rect.x() - offset < min(length + 4, rect.width() - offset - 12):
            return "album" if col == 2 else "artist"
        return None

    def _hover(self, row=-1, action=None):
        if (self.hot_row, self.hot_action) != (row, action):
            previous = self.hot_row
            self.hot_row, self.hot_action = row, action
            self.viewport().setCursor(Qt.PointingHandCursor if action else Qt.ArrowCursor)
            for affected in (previous, row):
                if 0 <= affected < self.visible_track_count():
                    self.viewport().update(0, self.rowViewportPosition(affected),
                                           self.viewport().width(), self.rowHeight(affected))

    def mouseMoveEvent(self, event):  # noqa: N802
        point = event.position().toPoint()
        index = self.indexAt(point)
        self._hover(index.row(), self.link_at(index, point))
        if self._pressed_link is None:
            super().mouseMoveEvent(event)

    def leaveEvent(self, event):  # noqa: N802
        self._hover()
        super().leaveEvent(event)

    def mousePressEvent(self, event):  # noqa: N802
        self._pressed_link = None
        if event.button() == Qt.LeftButton and not event.modifiers():
            point = event.position().toPoint()
            index = self.indexAt(point)
            action = self.link_at(index, point)
            if action:
                self._pressed_link = index.data(TRACK_ID_ROLE), action
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        if self._pressed_link is not None and event.button() == Qt.LeftButton:
            pressed, self._pressed_link = self._pressed_link, None
            point = event.position().toPoint()
            index = self.indexAt(point)
            if pressed == (index.data(TRACK_ID_ROLE), self.link_at(index, point)):
                self.row_action.emit(*pressed)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):  # noqa: N802
        point = event.position().toPoint()
        if event.button() == Qt.LeftButton and self.link_at(self.indexAt(point), point):
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):  # noqa: N802
        index = self.currentIndex()
        if index.isValid() and event.modifiers() == Qt.NoModifier:
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                if not event.isAutoRepeat():
                    self.row_action.emit(index.data(TRACK_ID_ROLE), "like" if index.column() == 4 else "play")
                event.accept()
                return
            if event.key() == Qt.Key_Menu:
                self.customContextMenuRequested.emit(self.visualRect(index).center())
                return
        if index.isValid() and event.modifiers() == Qt.ShiftModifier and event.key() == Qt.Key_F10:
            self.customContextMenuRequested.emit(self.visualRect(index).center())
            return
        super().keyPressEvent(event)

    def set_tracks(self, tracks: Iterable) -> None:
        self._hover()
        self._pressed_link = None
        selected, current = self.selected_track_ids(), self.current_track_id()
        self.track_model.set_tracks(tracks)
        self._thumbnail_bindings.clear()
        self._thumbnail_failures.clear()
        self.restore_selection(selected, current)
        self._schedule_artwork()

    def replace_track(self, track) -> bool:
        prepared = TrackRow.from_record(track)
        previous = self._thumbnail_bindings.pop(prepared.id, None)
        if previous is not None:
            self._thumbnail_failures.discard(previous[2])
        changed = self.track_model.replace_track(prepared)
        self._schedule_artwork()
        return changed

    def set_filter(self, text: str) -> None:
        selected, current = self.selected_track_ids(), self.current_track_id()
        self.proxy_model.set_filter(text)
        self.restore_selection(selected, current)
        self._schedule_artwork()

    def set_now_playing(self, track_id: int | None) -> None:
        self.track_model.set_now_playing(track_id)

    def track_id_at(self, proxy_row: int) -> int | None:
        return self.proxy_model.index(proxy_row, 0).data(TRACK_ID_ROLE)

    def row_for_track_id(self, track_id: int) -> int | None:
        row = self.track_model.source_row_for_track_id(track_id)
        index = self.proxy_model.mapFromSource(self.track_model.index(row, 0)) if row is not None else QModelIndex()
        return index.row() if index.isValid() else None

    def visible_track_ids(self) -> list[int]:
        model = self.track_model
        return [model._tracks[self.proxy_model.mapToSource(self.proxy_model.index(row, 0)).row()].id
                for row in range(self.visible_track_count())]

    def source_track_ids(self) -> list[int]:
        return [track.id for track in self.track_model._tracks]

    def total_track_count(self) -> int:
        return self.track_model.rowCount()

    def visible_track_count(self) -> int:
        return self.proxy_model.rowCount()

    def selected_track_ids(self) -> list[int]:
        return [index.data(TRACK_ID_ROLE) for index in sorted(self.selectionModel().selectedRows(), key=lambda item: item.row())]

    def current_track_id(self) -> int | None:
        return self.currentIndex().data(TRACK_ID_ROLE)

    def select_track(self, track_id: int, *, clear: bool = True) -> bool:
        row = self.row_for_track_id(track_id)
        if row is None:
            return False
        selection = self.selectionModel()
        flags = QItemSelectionModel.SelectionFlag.Rows | QItemSelectionModel.SelectionFlag.Select
        if clear:
            flags |= QItemSelectionModel.SelectionFlag.Clear
        selection.setCurrentIndex(self.proxy_model.index(row, 0), flags)
        return True

    def restore_selection(self, track_ids: Iterable[int], current_track_id: int | None = None) -> None:
        selected = QItemSelection()
        for track_id in track_ids:
            row = self.row_for_track_id(track_id)
            if row is not None:
                selected.select(self.proxy_model.index(row, 0), self.proxy_model.index(row, self.proxy_model.columnCount() - 1))
        selection = self.selectionModel()
        selection.select(selected, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)
        row = self.row_for_track_id(current_track_id)
        selection.setCurrentIndex(self.proxy_model.index(row, 0) if row is not None else QModelIndex(), QItemSelectionModel.SelectionFlag.NoUpdate)

    def scroll_to_track(self, track_id: int) -> bool:
        row = self.row_for_track_id(track_id)
        if row is None:
            return False
        self.scrollTo(self.proxy_model.index(row, 0), QAbstractItemView.ScrollHint.PositionAtCenter)
        return True

    def set_sort(self, column: int, order=Qt.SortOrder.AscendingOrder) -> None:
        if not 0 <= column < self.proxy_model.columnCount():
            raise ValueError("Unknown track sort column.")
        self.proxy_model.sort(column, order)
        self.horizontalHeader().setSortIndicator(column, order)
        self.horizontalHeader().setSortIndicatorShown(True)

    def clear_sort(self) -> None:
        self.proxy_model.sort(-1)
        self.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.horizontalHeader().setSortIndicatorShown(False)

    def _cycle_sort(self, column: int) -> None:
        if column == 4:
            return
        # Sorting remains opt-in: a third click restores the supplied playlist
        # order. Qt's built-in sorting would sort on view construction too.
        if self.proxy_model.sortColumn() != column:
            self.set_sort(column)
        elif self.proxy_model.sortOrder() == Qt.SortOrder.AscendingOrder:
            self.set_sort(column, Qt.SortOrder.DescendingOrder)
        else:
            self.clear_sort()

    def _schedule_artwork(self, *_):
        if not self._visible_timer.isActive():
            self._visible_timer.start(0)

    def _near_visible_ids(self) -> list[int]:
        count = self.visible_track_count()
        if not self.isVisible() or not count:
            return []
        first = max(0, self.rowAt(0))
        last = self.rowAt(max(0, self.viewport().height() - 1))
        if last < 0:
            last = min(count - 1, first + self.viewport().height() // self.ROW_HEIGHT + 1)
        return [self.track_id_at(row) for row in range(max(0, first - 2), min(count, last + 3))]

    def _request_visible_artwork(self):
        track_ids = self._near_visible_ids() if self.show_sleeves else []
        visible = set(track_ids)
        self._thumbnail_bindings = {key: value for key, value in self._thumbnail_bindings.items() if key in visible}
        generation = self._cache.generation
        if generation != self._thumbnail_generation:
            self._thumbnail_bindings.clear()
            self._thumbnail_failures.clear()
            self._thumbnail_generation = generation
        self._thumbnail_failures.intersection_update(
            binding[2] for binding in self._thumbnail_bindings.values()
        )
        dpr = round(float(self.devicePixelRatioF()), 2)
        for track_id in track_ids:
            track = self.track_model.track_for_id(track_id)
            if track is None or not (track.cover_path or track.cover_alternatives):
                continue
            source = track.cover_path or track.cover_alternatives[0]
            previous = self._thumbnail_bindings.get(track_id)
            if previous is not None and previous[:2] == (source, dpr):
                # A binding is not ownership: another browser can evict or
                # invalidate this shared-cache entry while the table is hidden.
                if self._cache.peek(previous[2]) is not None or previous[2] in self._thumbnail_failures:
                    continue
            # The cache coalesces in-flight requests, including an invalidated
            # same-path decode. Only visibility/layout events request work;
            # painting and decode callbacks never schedule retry loops.
            fallback = {"alternatives": track.cover_alternatives} if track.cover_alternatives else {}
            key = self._cache.request(source, TrackDelegate.ART_SIZE, dpr, generation=generation, **fallback)
            self._thumbnail_bindings[track_id] = (source, dpr, key)
        self.viewport().update()

    def thumbnail_for_track(self, track_id):
        binding = self._thumbnail_bindings.get(track_id)
        return self._cache.peek(binding[2]) if binding is not None else None

    def _thumbnail_ready(self, key, _pixmap, generation):
        if generation != self._thumbnail_generation:
            return
        self._thumbnail_failures.discard(key)
        self._update_thumbnail_rows(key)

    def _update_thumbnail_rows(self, key):
        for track_id, binding in self._thumbnail_bindings.items():
            if binding[2] == key:
                row = self.row_for_track_id(track_id)
                if row is not None:
                    self.viewport().update(self.visualRect(self.proxy_model.index(row, 0)))

    def _thumbnail_failed(self, key, _reason, generation):
        if generation != self._thumbnail_generation:
            return
        if any(binding[2] == key for binding in self._thumbnail_bindings.values()):
            self._thumbnail_failures.add(key)
            self._update_thumbnail_rows(key)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        # One new attempt after returning to this page allows repaired artwork
        # to recover without continuously decoding a missing/corrupt file.
        self._thumbnail_failures.clear()
        self._schedule_artwork()

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._arrange_columns()
        self._schedule_artwork()

    def event(self, event):
        handled = super().event(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange and hasattr(self, "_visible_timer"):
            self._schedule_artwork()
        return handled

    def scrollContentsBy(self, dx, dy):  # noqa: N802
        super().scrollContentsBy(dx, dy)
        self._hover()
        self._schedule_artwork()

    def closeEvent(self, event):  # noqa: N802
        if self._owns_cache:
            self._cache.close()
        super().closeEvent(event)
