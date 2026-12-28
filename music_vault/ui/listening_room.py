"""Listening Room presentation. No playback state, database or network ownership."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPointF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QMenu, QPushButton,
    QSizePolicy, QStyle, QStyleOptionButton, QStylePainter,
)

from .artwork_display import sleeve_pixmap
from .components import ElidedLabel
from .icons import render_icon_pixmap, ui_icon
from .room_style import BACKGROUND, INK, JADE, SECONDARY
from .sleeve_placeholders import placeholder
from .theme import repolish
from .thumbnail_cache import MasterBinding


class RoomSurface(QFrame):
    """A low-contrast wash derived from a small sample of the current sleeve."""

    def __init__(self):
        super().__init__()
        self._track = self._cover = None
        self.detail = False

    @staticmethod
    def tint(pixmap):
        if pixmap.isNull():
            return None
        image = pixmap.toImage().scaled(8, 8, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        samples = [image.pixelColor(x, y) for y in range(8) for x in range(8)]
        samples = [c for c in samples if c.alpha() > 150 and c.hsvHue() >= 0]
        if not samples:
            return None
        # Favor a chromatic midtone over bright lettering or black borders.
        tone = max(samples, key=lambda c: c.hsvSaturation() * min(c.value(), 330 - c.value()))
        if tone.hsvSaturation() < 35:
            return None
        return QColor.fromHsv(tone.hsvHue(), min(130, tone.hsvSaturation()), 80)

    def set_track(self, pixmap):
        self._track = self.tint(pixmap)
        if not self.detail:
            self.update()

    def set_cover(self, pixmap):
        self._cover = self.tint(pixmap)
        self.update()

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(BACKGROUND))
        sample = self._cover if self.detail else self._track
        color = QColor(sample or "#492F29")
        color.setAlpha(226 if self.detail and sample else 162 if sample else 92)
        blend = QLinearGradient(0, 0, 65, max(330, self.height() * 0.85))
        blend.setColorAt(0, color)
        color.setAlpha(int(color.alpha() * 0.28))
        blend.setColorAt(0.46, color)
        color.setAlpha(0)
        blend.setColorAt(1, color)
        painter.fillRect(self.rect(), blend)
        painter.end()


class DestinationButton(QPushButton):
    """Use native focus/hover chrome and a stable baseline for every destination."""

    def __init__(self, label, icon):
        super().__init__(label)
        self.asset = icon
        self.setObjectName("SidebarButton")
        self.setAccessibleName(label)
        self.setToolTip(label)
        self.setIcon(ui_icon(icon, 19))
        self.setIconSize(QSize(19, 19))
        self.setCursor(Qt.PointingHandCursor)
        self.setCheckable(True)

    def paintEvent(self, event):  # noqa: N802
        option = QStyleOptionButton()
        self.initStyleOption(option)
        painter = QStylePainter(self)
        option.text = ""
        option.icon = QIcon()
        painter.drawControl(QStyle.CE_PushButton, option)
        color = JADE if self.isChecked() else SECONDARY
        pixmap = render_icon_pixmap(self.asset, 19, color, self.devicePixelRatioF())
        painter.drawPixmap(11, (self.height() - 19) // 2, pixmap)
        painter.setPen(QColor(INK if self.isChecked() or self.underMouse() else SECONDARY))
        painter.drawText(self.rect().adjusted(40, 0, -4, 0), Qt.AlignLeft | Qt.AlignVCenter, self.text())
        painter.end()


class ArrowButton(QPushButton):
    def __init__(self, direction, parent):
        super().__init__(parent)
        self.setObjectName("HistoryArrow")
        self.setFixedSize(34, 34)
        self.direction = direction
        self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor(INK if self.isEnabled() else "#858281"), 1.9, Qt.SolidLine, Qt.RoundCap))
        p.translate(self.width() / 2, self.height() / 2)
        p.drawPolyline([QPointF(-3 * self.direction, -6), QPointF(3 * self.direction, 0),
                        QPointF(-3 * self.direction, 6)])
        p.end()


class RoomSearch(QFrame):
    """The visible scope is a view filter. Esc clears it, Ctrl+K searches everywhere."""

    LABELS = {
        "custom": "In this playlist", "album_tracks": "In this album", "artist_tracks": "This artist",
        "artists": "Artists", "albums": "Albums", "library": "Tracks", "recent": "Recent additions",
        "downloaded": "Downloaded", "liked": "Liked", "recently_played": "Recent plays",
        "rediscover": "Rediscover", "search": "In these results",
    }

    def __init__(self, host, parent):
        super().__init__(parent)
        self.host = host
        self.setObjectName("RoomSearch")
        self.setFixedHeight(40)
        self.setMaximumWidth(495)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 6, 0)
        layout.setSpacing(3)
        self.edit = host.search_box
        self.edit.setMinimumWidth(65)
        self.edit.setFixedHeight(34)
        self.edit.installEventFilter(self)
        layout.addWidget(self.edit, 1)
        self.scope = QPushButton(self)
        self.scope.setObjectName("ScopeButton")
        self.scope.setFixedHeight(27)
        self.scope.setIcon(ui_icon("chevron-down", 13))
        self.scope.setIconSize(QSize(13, 13))
        self.scope.setLayoutDirection(Qt.RightToLeft)
        self.scope.setCursor(Qt.PointingHandCursor)
        menu = QMenu(self.scope)
        menu.setLayoutDirection(Qt.LeftToRight)
        self.local_action = menu.addAction("Filter this view")
        self.local_action.triggered.connect(self.focus_filter)
        menu.addAction("All music and actions    Ctrl+K", self.global_search)
        menu.addAction("Clear filter    Esc", self.reset)
        self.scope.setMenu(menu)
        layout.addWidget(self.scope)
        self.update_scope()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.FocusIn, QEvent.FocusOut):
            self.setProperty("editing", event.type() == QEvent.FocusIn)
            repolish(self)
        return False

    def update_scope(self):
        local = self.host.pages.currentIndex() == 0
        label = self.LABELS.get(self.host.current_view_kind, "This view")
        self.scope.setText(label)
        self.scope.setAccessibleName(f"Search scope: {label}")
        self.scope.setToolTip(f"Filter {label.lower()} or search everything (Ctrl+K)")
        self.local_action.setText(f"Filter: {label}")
        self.edit.setPlaceholderText("Search tracks, artists and albums" if label == "Tracks" else "Filter this view")
        self.edit.setAccessibleName(f"Filter: {label} (Ctrl+F)")
        self.edit.setToolTip("Type to filter here. Search the entire library and commands with Ctrl+K.")
        self.setVisible(local)

    def global_search(self):
        self.host.listening.open_search(query=self.edit.text() if self.isVisible() else "")

    def reset(self):
        self.edit.clear()
        self.focus_filter()

    def focus_filter(self):
        if self.host.pages.currentIndex() != 0:
            self.host.listening.open_search()
            return
        self.edit.setFocus(Qt.ShortcutFocusReason)
        self.edit.selectAll()


class ContextLink(QObject):
    """Make the existing labels reachable, including via keyboard."""

    def __init__(self, widget, activate):
        super().__init__(widget)
        self.activate = activate
        widget.setProperty("contextLink", True)
        widget.setFocusPolicy(Qt.StrongFocus)
        widget.setCursor(Qt.PointingHandCursor)
        widget.setAccessibleDescription("Return to playback context")
        widget.installEventFilter(self)

    def eventFilter(self, widget, event):
        if ((event.type() == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton
             and widget.rect().contains(event.position().toPoint()))
                or (event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter))):
            self.activate()
            return True
        return False


class TrackHeading(QFrame):
    """One header for tracks, collections and exact album or artist details."""

    def __init__(self, host):
        super().__init__()
        self.host = host
        self.setObjectName("RoomHeading")
        self.detail = False
        self._mode = None
        self._meta = ""
        self._master = MasterBinding(host.thumbnail_cache, self)
        self._master.changed.connect(self._art)
        self._pixmap = QPixmap()
        self.cover = QLabel(self)
        self.cover.setAlignment(Qt.AlignCenter)
        self.cover.setObjectName("HeadingArt")
        self.cover.hide()
        self.kind = QLabel(self)
        self.kind.setObjectName("RoomKind")
        self.title = ElidedLabel("Tracks", self)
        self.title.setObjectName("RoomTitle")
        self.title.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.count = QLabel(self)
        self.count.setObjectName("RoomCount")
        self.info = ElidedLabel("", self)
        self.info.setObjectName("RoomInfo")
        self.grid = QGridLayout(self)
        self.grid.setVerticalSpacing(1)
        self.grid.setHorizontalSpacing(0)
        self.grid.setContentsMargins(0, 5, 0, 5)
        self.head = QFrame(self)
        title = QHBoxLayout(self.head)
        title.setContentsMargins(0, 0, 0, 0)
        title.setSpacing(9)
        title.addWidget(self.title, 1000)
        title.addWidget(self.count)
        title.addWidget(host.playlist_managed_badge)
        title.addStretch(1)
        self.actions = QFrame(self)
        self.controls = QHBoxLayout(self.actions)
        self.controls.setContentsMargins(0, 0, 0, 0)
        self.controls.setSpacing(7)
        self.aux = QFrame(self)
        aux = QHBoxLayout(self.aux)
        aux.setContentsMargins(0, 0, 0, 0)
        aux.setSpacing(8)
        host.listening_library.collection_controls(aux)
        aux.addStretch()
        self.aux.hide()
        self.grid.setColumnStretch(1, 1)

    def _art(self, pixmap):
        self._pixmap = pixmap
        self.host.room.set_cover(pixmap)
        self._render()

    def _render(self):
        if not self.detail:
            return
        dpr = self.devicePixelRatioF()
        edge = self.cover.width()
        portrait = self.host.current_view_kind == "artist_tracks"
        if self._pixmap.isNull():
            self.cover.setPixmap(placeholder(self._label, edge, dpr, portrait=portrait))
        else:
            self.cover.setPixmap(sleeve_pixmap(
                self._pixmap, edge, dpr=dpr, radius=edge // 2 if portrait else 10,
            ))

    def show_artist(self, route, path):
        if self.detail and self.host.listening.content_route == route and route.kind == "artist_tracks":
            self._master.set_sources((path,))

    def show_view(self, title, tracks, summary=None):
        host = self.host
        kind = host.current_view_kind
        browsing = kind in ("albums", "artists")
        detail = kind in ("artist_tracks", "album_tracks")
        self.detail = host.room.detail = detail
        self._label = "Tracks" if kind == "library" else (title or host.current_playlist_name or "Tracks")
        self.title.setText(self._label)
        self.kind.setText("ARTIST" if kind == "artist_tracks" else "ALBUM")
        self.kind.setVisible(detail)
        self.cover.setVisible(detail)
        self._meta = ""
        refs = ()
        if detail:
            route = host.listening.content_route
            self.cover.setAccessibleName(f"{self.kind.text().title()} artwork: {self._label}")
            if kind == "album_tracks":
                if getattr(route.entity_key, "virtual_kind", ""):
                    self.kind.setText("COLLECTION")
                else:
                    if summary is not None:
                        self._meta = "    ·    ".join(filter(None, (summary.album_artist, str(summary.canonical_year or ""))))
                        if summary.representative_cover_path:
                            refs = (summary.representative_cover_path, *summary.cover_alternatives)
                    if tracks and not refs:
                        first = next((t for t in tracks if t.cover_path), None)
                        if first:
                            refs = (first.cover_path, *first.cover_alternatives)
                if tracks and all(t.duration for t in tracks):
                    total = sum(t.duration for t in tracks)
                    duration = f"{total // 60} min" if total >= 60 else f"{total} sec"
                    self._meta = "    ·    ".join(filter(None, (self._meta, duration)))
            elif summary is not None:
                card = host.artist_browser_model.item_for_key(summary.browser_key)
                if card and card.artwork_path:
                    refs = (card.artwork_path,)
                else:
                    identity = host.artist_image_identity(summary)
                    host.artist_image_service.read_cached(
                        identity, lambda result: self.show_artist(route, result.cache_file) if result.resolved else None,
                    )
        self._master.set_sources(refs)
        host.room.update()
        one_sleeve = bool(refs and tracks and all(t.cover_path == refs[0] for t in tracks))
        host.library_table.set_track_layout(album=kind == "album_tracks" and not getattr(
            host.listening.content_route.entity_key, "virtual_kind", ""),
            show_sleeves=not (kind == "album_tracks" and one_sleeve))
        for widget in (host.context_play_btn, host.context_shuffle_btn, host.queue_next_btn):
            widget.setVisible(not browsing)
        host.browser_action_btn.setVisible(kind == "artists" and not host.config.get("artist_image_fetch_enabled"))
        host.uncatalogued_btn.hide()
        host.retry_browser_btn.hide()
        self.aux.setVisible(kind in ("liked", "recently_played", "rediscover", "artist_tracks"))
        self.info.setVisible(detail)
        self.count.setVisible(not detail)
        self.set_count(len(tracks), len(tracks))
        self._mode = None
        self.arrange()

    def set_count(self, count, total):
        label = f"{count} of {total}" if count != total else str(total)
        kinds = {"albums": "albums", "artists": "artists"}
        unit = kinds.get(self.host.current_view_kind, "tracks")
        if count == total == 1:
            unit = unit[:-1]
        self.count.setText(label)
        self.count.setAccessibleName(f"{label} {unit}")
        self.info.setText("    ·    ".join(filter(None, (self._meta, f"{label} {unit}"))))
        if hasattr(self.host, "context_play_btn"):
            self.host.context_play_btn.setEnabled(count > 0)
            self.host.context_shuffle_btn.setEnabled(count > 0)
        self.fit_title()

    def fit_title(self):
        if self.head.width() <= 0:
            return
        extra = 10
        for widget in (self.count, self.host.playlist_managed_badge):
            if not widget.isHidden():
                extra += widget.sizeHint().width() + 10
        desired = self.title.fontMetrics().horizontalAdvance(self.title.fullText()) + 3
        self.title.setMaximumWidth(max(1, min(desired + 1, self.head.width() - extra)))
        self.title.setText(self.title.fullText())

    def arrange(self):
        detail = self.detail
        narrow = self.width() < 720
        mode = (detail, narrow, self.host.current_view_kind, self.width() < 515)
        if self._mode == mode:
            return
        self._mode = mode
        for widget in (self.head, self.kind, self.cover, self.info, self.actions, self.aux):
            self.grid.removeWidget(widget)
        self.title.setProperty("detail", detail)
        self.title.setProperty("compact", narrow)
        repolish(self.title)
        self.host.queue_next_btn.setText("" if narrow else "Add to queue")
        self.host.queue_next_btn.setFixedSize(34 if narrow else 128, 34)
        self.host.context_shuffle_btn.setText("" if self.width() < 515 else "Shuffle")
        self.host.context_shuffle_btn.setFixedWidth(48 if self.width() < 515 else 104)
        self.grid.setHorizontalSpacing(0)
        self.grid.setColumnMinimumWidth(0, 0)
        if detail:
            edge = 115 if narrow else 160
            self.cover.setFixedSize(edge, edge)
            self.grid.setColumnMinimumWidth(0, edge + (14 if narrow else 21))
            self.grid.addWidget(self.cover, 0, 0, 4, 1, Qt.AlignLeft | Qt.AlignVCenter)
            self.grid.addWidget(self.kind, 0, 1, 1, 2)
            self.grid.addWidget(self.head, 1, 1, 1, 2)
            self.grid.addWidget(self.info, 2, 1, 1, 2)
            self.grid.addWidget(self.actions, 3, 1, 1, 2, Qt.AlignLeft)
            self.grid.addWidget(self.aux, 4, 1, 1, 2)
            self._render()
        else:
            self.grid.addWidget(self.head, 0, 1)
            self.grid.addWidget(self.actions, 0, 2, Qt.AlignRight)
            self.grid.addWidget(self.aux, 1, 1, 1, 2)
        has_aux = self.host.current_view_kind in ("liked", "recently_played", "rediscover") or not self.host.artist_section_selector.isHidden()
        self.aux.setVisible(has_aux)
        self.setFixedHeight((151 if narrow else 194) + 40 * has_aux if detail else 78 + 38 * has_aux)
        QTimer.singleShot(0, self, self.fit_title)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self.arrange()
        self.fit_title()

    def event(self, event):
        if event.type() == QEvent.DevicePixelRatioChange and hasattr(self, "_master"):
            self._render()
        return super().event(event)

class Notice(ElidedLabel):
    """Transient status without reserving space under the player or moving the list."""

    def __init__(self, host):
        super().__init__("", host.centralWidget())
        self.host = host
        self.setObjectName("ListeningNotice")
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.hide()
        host.statusBar().messageChanged.connect(self.display)

    def display(self, message):
        if not message:
            self.hide()
            return
        self.setFixedSize(min(self.host.width() - 48, self.fontMetrics().horizontalAdvance(message) + 52), 40)
        self.setText(message)
        self.reposition()
        self.show()
        self.raise_()

    def reposition(self):
        self.move((self.host.width() - self.width()) // 2, self.host.height() - self.host.player_bar.height() - 51)
