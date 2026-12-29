"""Listening surfaces delegating to the window's existing playback authority.

Navigation never captures playback, search never starts provider work, and queue
editing uses the same list consumed by the existing transport methods.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
from functools import partial
import sqlite3
from weakref import ref

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QInputDialog

from music_vault.core.library_browser import (
    artist_credit_is_browser_visible, normalize_identity, query_album_tracks,
    query_artist_track_sections,
)
from music_vault.core.navigation import NavigationHistory, Route, ViewState
from music_vault.metadata.canonical_albums import is_uncatalogued_album
from music_vault.core.playback_state import is_track_file
from music_vault.core.queue_editor import preview_continuation
from music_vault.core.quick_search import LocalSearchIndex, SearchEntity
from music_vault.ui.queue_panel import QueuePanel, QueueTrackLabel
from music_vault.core.search_catalog import load_search_catalog
from music_vault.ui.track_list import TrackRow
from music_vault.ui.icons import ui_icon
from music_vault.ui.listening_room import ArrowButton, RoomSearch
from music_vault.ui.metadata_tasks import MetadataTaskRunner
from music_vault.ui.quick_search import QuickSearchDialog
from music_vault.ui.media_grid import MediaRole
from music_vault.ui.search_session import SearchCache, SearchSession


def _unavailable(paths, cancelled):
    """Offline disks may block a stat. Never make a transport click wait on one."""
    missing = set()
    for track_id, path in paths.items():
        if cancelled.is_set():
            break
        if not is_track_file(path):
            missing.add(track_id)
    return missing


class ListeningController(QObject):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.history = NavigationHistory()
        self.restoring = False
        self.panel = None
        self._search_cache = SearchCache(host.db)
        self._search_dialog = None
        self._shortcuts = []
        self.content_route = Route()
        self._browser_restore = None
        self._focus_history = OrderedDict()
        self._queue_return = None
        self._related = MetadataTaskRunner(self, max_workers=1)
        self._related.completed.connect(self._related_loaded)
        self._link = None
        self._queue_check = MetadataTaskRunner(self, max_workers=1)
        self._queue_check.completed.connect(self._checked_queue)
        self._probe_id = None
        self._presentation = None

    def navigation_bar(self):
        bar = QFrame(self.host)
        bar.setObjectName("RoomNavigation")
        bar.setFixedHeight(60)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        self.back_button = ArrowButton(-1, bar)
        self.forward_button = ArrowButton(1, bar)
        for button, label, callback in (
            (self.back_button, "Back (Alt+Left)", self.back),
            (self.forward_button, "Forward (Alt+Right)", self.forward),
        ):
            button.setFixedWidth(36)
            button.setAccessibleName(label)
            button.setToolTip(label)
            button.clicked.connect(callback)
            layout.addWidget(button)
        self.search = RoomSearch(self.host, bar)
        layout.addSpacing(6)
        layout.addWidget(self.search, 10)
        self.search_button = QPushButton("Ctrl+K", bar)
        self.search_button.setAccessibleName("Search all music and commands")
        self.search_button.setToolTip("Search all music and commands (Ctrl+K)")
        self.search_button.setCursor(Qt.PointingHandCursor)
        self.search_button.setFixedHeight(32)
        self.search_button.clicked.connect(self.search.global_search)
        layout.addWidget(self.search_button)
        layout.addStretch(1)
        self.host.import_btn.setFixedHeight(32)
        layout.addWidget(self.host.import_btn)
        self.queue_button = QPushButton("0", bar)
        self.queue_button.setIcon(ui_icon("queue-next", 17))
        self.queue_button.setObjectName("QueueButton")
        self.queue_button.setAccessibleName("Show playback queue")
        self.queue_button.setCheckable(True)
        self.queue_button.setToolTip("Show or hide queue (Ctrl+Shift+Q)")
        self.queue_button.clicked.connect(self.toggle_queue)
        for sequence, callback in (
            ("Ctrl+K", self.search.global_search), ("Ctrl+F", self.search.focus_filter),
            ("Alt+Left", self.back), ("Alt+Right", self.forward),
            ("Ctrl+Shift+Q", self.toggle_queue),
        ):
            shortcut = QShortcut(QKeySequence(sequence), self.host)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)
        self._update_navigation()
        return bar

    def update_toolbar(self, *_args):
        local = self.host.pages.currentIndex() == 0
        self.search.update_scope()
        self.search_button.setText("Ctrl+K" if local else "Search all music    Ctrl+K")
        self.host.import_btn.setVisible(local)
        self.host.import_btn.setText("Import" if self.host.width() >= 1220 else "")
        if self.panel:
            self.host.position_queue()

    def queue_panel(self):
        self.panel = QueuePanel(self.host, cache=self.host.thumbnail_cache)
        self.panel.remove_requested.connect(lambda token, rev: self._edit_queue("remove", token, rev))
        self.panel.move_requested.connect(lambda token, before, rev: self._edit_queue("move", token, before, rev))
        self.panel.clear_requested.connect(lambda rev: self._edit_queue("clear", rev))
        self.panel.undo_requested.connect(lambda rev: self._edit_queue("undo", rev))
        self.panel.return_context_requested.connect(self.return_to_context)
        self.panel.close_requested.connect(self.hide_queue)
        self.panel.hide()
        return self.panel

    def toggle_queue(self):
        if self.panel is not None and self.panel.isVisible():
            self.hide_queue()
        else:
            self.open_queue()

    def _focus_ref(self):
        widget = self.host.focusWidget()
        return ref(widget) if widget is not None else None

    @staticmethod
    def _restore_focus(saved, fallback=None):
        target = saved() if saved else None
        try:
            if target is not None and target.isVisible() and target.isEnabled():
                target.setFocus(Qt.ShortcutFocusReason)
                return
        except RuntimeError:
            # Lazy controls can be replaced while another page owns focus.
            pass
        if fallback is not None and fallback.isVisible():
            fallback.setFocus(Qt.ShortcutFocusReason)

    def hide_queue(self):
        self._queue_check.cancel_all()
        self._probe_id = self._presentation = None
        self.panel.hide()
        self.queue_button.setChecked(False)
        self._restore_focus(self._queue_return, self.queue_button)
        self._queue_return = None

    def open_queue(self):
        if self.panel is not None:
            if not self.panel.isVisible():
                self._queue_return = self._focus_ref()
            self.host.position_queue()
            self.panel.show()
            self.queue_button.setChecked(True)
            self.refresh_queue()
            control = self.panel.queue_list if self.host.manual_queue else self.panel.close_button
            control.setFocus(Qt.ShortcutFocusReason)

    def _edit_queue(self, method, *args):
        editor = self.host._manual_queue_editor()
        changed = getattr(editor, method)(*args)
        if changed:
            self.host.update_queue_label()
            self.host.write_app_status()
        else:
            self.refresh_queue()

    def refresh_queue(self):
        if self.panel is None or not self.panel.isVisible():
            return
        host = self.host
        context = host.base_playback_context or {}
        snapshot = host._manual_queue_editor().snapshot()
        continuation = preview_continuation(
            context.get("track_ids", ()), context.get("current_track_id"),
            host.shuffle_enabled, host.autoplay_enabled, host.repeat_mode,
            host.current_track_id is not None,
        )
        labels = {}
        ids = {entry.track_id for entry in snapshot.entries}
        ids.update(continuation.track_ids[:self.panel.PREVIEW_LIMIT])
        if host.current_track_id is not None:
            ids.add(host.current_track_id)
        rows = []
        ordered = sorted(ids)
        try:
            for start in range(0, len(ordered), 450):
                chunk = ordered[start:start + 450]
                keys = ",".join("?" for _ in chunk)
                rows.extend(host.db.conn.execute(
                    f"""SELECT id, title, artist, path, cover_path, duration_seconds
                        FROM tracks WHERE id IN ({keys})""", chunk,
                ))
            rows = host._with_cover_sources(rows)
        except sqlite3.Error:
            host.statusBar().showMessage("Queue details are temporarily unavailable.", 3000)
            rows = []
        paths = {}
        for row in rows:
            track = TrackRow.from_record(row)
            paths[track.id] = row["path"]
            labels[track.id] = QueueTrackLabel(
                track.title, track.artist, True, track.duration, track.cover_path, track.cover_alternatives,
            )
        self._queue_check.cancel_all()
        self._probe_id = None
        self._presentation = (
            snapshot, labels, host.current_track_id, continuation,
            str(context.get("playlist_name") or "No playback context"),
            isinstance(context.get("route"), Route),
        )
        self._show_queue(*self._presentation)
        if paths:
            self._probe_id = self._queue_check.submit("queue_paths", partial(_unavailable, paths))

    def _show_queue(self, snapshot, labels, current_id, continuation, context, can_return):
        current = labels.get(current_id)
        self.panel.set_snapshot(
            snapshot, labels, current.title if current else None,
            current.artist if current else None, continuation, context, can_return, current=current,
        )

    def _checked_queue(self, result):
        if self._probe_id != result.request_id or not self._presentation or not result.value:
            return
        snapshot, labels, *rest = self._presentation
        for key in result.value:
            labels[key] = replace(labels[key], available=False)
        self._show_queue(snapshot, labels, *rest)

    def _capture_view(self):
        host = self.host
        if self.history.current.route.kind == "rediscover" and host.listening_library.discovery.loading:
            return replace(self.history.current, query=host.search_box.text())
        pending = self._browser_restore
        if pending is not None and pending.route == self.history.current.route:
            # Leaving a loading browser must not replace its saved canonical
            # selection/scroll with the transient empty model.
            return replace(pending, query=host.search_box.text())
        table = host.library_table
        browser = self.history.current.route.kind in {"albums", "artists"}
        scroll = host.browser_view.verticalScrollBar() if browser else table.verticalScrollBar()
        return ViewState(
            self.history.current.route, host.search_box.text(),
            tuple(table.selected_track_ids()), table.current_track_id(),
            scroll.value(), table.proxy_model.sortColumn(),
            table.proxy_model.sortOrder() == Qt.SortOrder.DescendingOrder,
            host.browser_view.currentIndex().data(MediaRole.KEY) if browser else None,
        )

    def _remember(self):
        if not self.restoring:
            state = self._capture_view()
            self.history.save(state)
            saved = self._focus_ref()
            if saved and saved() not in (self.back_button, self.forward_button):
                self._focus_history[state.route] = saved
                self._focus_history.move_to_end(state.route)
                if len(self._focus_history) > self.history.limit:
                    self._focus_history.popitem(last=False)

    def navigate(self, route: Route):
        if self.panel.isVisible() and (self.host._floating_queue or route.kind in {"settings", "sync"}):
            self.hide_queue()
        self._remember()
        self._show(self.history.visit(route))

    def back(self):
        self._remember()
        state = self.history.back()
        if state is not None:
            self._show(state, restore_focus=True)

    def forward(self):
        self._remember()
        state = self.history.forward()
        if state is not None:
            self._show(state, restore_focus=True)

    def _show(self, state: ViewState, *, restore_focus=False):
        host, route = self.host, state.route
        self._cancel_link()
        self._browser_restore = state if route.kind in {"albums", "artists"} else None
        self.restoring = True
        try:
            collections = getattr(host, "listening_library", None)
            if collections is not None:
                collections.update_controls(route.kind)
            if route.kind not in {"sync", "settings"}:
                self.content_route = route
                host.current_view_kind = route.kind
                host.current_playlist_id = route.playlist_id
                host.current_playlist_name = route.label
                host._detail_browser_context = None
            host.search_box.blockSignals(True)
            host.search_box.setText(state.query)
            host.search_box.blockSignals(False)
            table = host.library_table
            if state.sort_column < 0:
                table.clear_sort()
            else:
                table.set_sort(state.sort_column, Qt.SortOrder.DescendingOrder if state.descending else Qt.SortOrder.AscendingOrder)
            if route.kind in {"sync", "settings"}:
                host.pages.setCurrentIndex(1 if route.kind == "sync" else 2)
            else:
                host.pages.setCurrentIndex(0)
                if route.kind == "album_tracks":
                    host._detail_browser_context = (route.kind, route.entity_key, route.label)
                    host.load_library(query_album_tracks(host.db.conn, route.entity_key), route.label, "Album view")
                elif route.kind == "artist_tracks":
                    self._show_artist(route)
                else:
                    host.refresh_current_view()
                host.filter_library(state.query)
                if route.kind not in {"albums", "artists"}:
                    table.restore_selection(state.selected_ids, state.current_id)
                    table.verticalScrollBar().setValue(state.scroll)
            host.update_sidebar_navigation_state()
        finally:
            self.restoring = False
        self._update_navigation()
        if restore_focus:
            fallback = host.browser_view if route.kind in {"albums", "artists"} else host.library_table
            self._restore_focus(self._focus_history.get(route), fallback)

    def restore_browser_view(self, kind):
        """Restore canonical selection only after an accepted summary is applied."""
        state = self._browser_restore
        if state is None or state.route.kind != kind:
            return

        def restore():
            if self._browser_restore is not state or self.history.current.route != state.route:
                return
            host = self.host
            proxy = host._browser_proxy(kind)
            if host.browser_view.model() is not proxy:
                return
            # Keys, not row numbers, survive asynchronous refresh and resorting.
            if state.browser_key is not None:
                source = host._browser_model(kind).index_for_key(state.browser_key)
                index = proxy.mapFromSource(source)
                if index.isValid():
                    host.browser_view.setCurrentIndex(index)
            host._browser_scroll_positions[kind] = state.scroll
            host.browser_view.verticalScrollBar().setValue(state.scroll)
            self._browser_restore = None

        QTimer.singleShot(0, restore)

    def _show_artist(self, route):
        host = self.host
        host._detail_browser_context = (route.kind, route.entity_key, route.label)
        sections = query_artist_track_sections(host.db.conn, route.entity_key)
        selector = host.artist_section_selector
        selector.blockSignals(True)
        try:
            selector.clear()
            for name, label in (("tracks", "Tracks"), ("featured_on", "Featured On"), ("collaborations", "Collaborations"), ("group_appearances", "Group Appearances")):
                if name == "tracks" or getattr(sections, name):
                    selector.addItem(label, name)
            index = selector.findData(route.section)
            if route.section == "tracks" and not sections.tracks and selector.count() > 1:
                index = 1
            selector.setCurrentIndex(max(0, index))
        finally:
            selector.blockSignals(False)
        selector.setVisible(selector.count() > 1)
        rows = getattr(sections, selector.currentData() or "tracks")
        host.load_library(rows, route.label, f"Artist view • {selector.currentText()}")

    def _update_navigation(self):
        if hasattr(self, "back_button"):
            self.back_button.setEnabled(self.history.can_back)
            self.forward_button.setEnabled(self.history.can_forward)

    def return_to_context(self):
        host = self.host
        context = host.base_playback_context or {}
        route = context.get("route")
        if not isinstance(route, Route):
            host.statusBar().showMessage("Start a track to return to its list.", 3000)
            return
        self._remember()
        state = self.history.visit(route)
        view = context.get("view")
        if isinstance(view, ViewState) and view.route == route:
            state = view
            self.history.save(state)
        self._show(state)
        track_id = context.get("current_track_id")
        if route.kind == "rediscover" and host.listening_library.discovery.loading:
            host.listening_library.discovery.return_to_track(track_id)
            return
        if track_id is not None and host.library_table.select_track(track_id):
            host.library_table.scroll_to_track(track_id)
            host.library_table.setFocus(Qt.ShortcutFocusReason)

    def search_index(self) -> LocalSearchIndex:
        return self._search_cache.get_index()

    def close_search(self):
        if self._search_dialog is not None:
            self._search_dialog.reject()
        self._cancel_link()
        self._queue_check.cancel_all()
        self._probe_id = self._presentation = None

    def open_search(self, _checked=False, *, query=""):
        if self._search_dialog is not None:
            self._search_dialog.query_edit.setFocus()
            return
        origin = self._focus_ref()
        dialog = QuickSearchDialog(None, self.host)
        self._search_dialog = dialog
        session = SearchSession(dialog, self._search_cache)
        dialog.action_requested.connect(self.search_action)
        collections = getattr(self.host, "listening_library", None)
        if collections is not None:
            dialog.favorite_lookup = collections.store.is_favorite
        if query:
            dialog.query_edit.setText(query)
        try:
            if not dialog.exec():
                self._restore_focus(origin)
        finally:
            self._search_dialog = None
            session.close()
            dialog.deleteLater()

    def dispatch(self, action: str):
        host = self.host
        callbacks = {
            "play_pause": host.toggle_play, "next": host.play_next,
            "previous": host.play_previous, "party": host.toggle_party_mode,
            "queue": self.open_queue, "search": self.open_search,
            "android": lambda: host.send_to_android(),
            "back": self.back, "forward": self.forward,
        }
        collections = getattr(host, "listening_library", None)
        if collections is not None:
            callbacks["history"] = collections.open_history
        callback = callbacks.get(action)
        if callback is not None:
            callback()

    def search_action(self, action, entity, ordered_ids):
        if not isinstance(entity, SearchEntity):
            return
        host = self.host
        catalog = self._search_cache.catalog
        if catalog is not None:
            catalog.index.mark_used(entity.kind, entity.key)
        if action == "play_track" and entity.track_id is not None:
            self.play_explicit_context(entity.track_id, ordered_ids, "Search results")
        elif action == "queue_track" and entity.track_id is not None:
            host.queue_track_by_id(entity.track_id)
        elif action in {"open_entity", "invoke_action"}:
            if isinstance(entity.payload, Route):
                self.navigate(entity.payload)
            elif entity.kind == "action":
                self.dispatch(entity.key)
        elif action == "add_to_playlist" and entity.track_id is not None:
            host.add_track_to_playlist_by_id(entity.track_id)
        elif action == "toggle_favorite" and entity.track_id is not None:
            host.listening_library.toggle_favorite(entity.track_id)
        elif action in {"go_artist", "go_album"} and entity.track_id is not None:
            self._go_related(entity.track_id, action == "go_artist")

    def play_explicit_context(self, track_id, ordered_ids, label):
        """Capture context before synchronous Qt source/position notifications."""
        host = self.host
        previous = host.base_playback_context
        ids = tuple(dict.fromkeys(ordered_ids))
        host.base_playback_context = {
            "kind": "search", "playlist_id": None,
            "playlist_name": label, "track_ids": list(ids),
            "current_track_id": track_id,
            "route": Route("search", entity_key=ids, label=label),
        }
        try:
            played = host.play_track_by_id(track_id, capture_base_context=False)
        except Exception:
            host.base_playback_context = previous
            raise
        if not played:
            host.base_playback_context = previous
        self.refresh_queue()
        return played

    def row_action(self, track_id, action):
        host = self.host
        if host.pages.currentIndex() != 0 or not host.library_table_is_currently_visible():
            return
        if track_id is None or host.library_table.row_for_track_id(track_id) is None:
            return
        self._cancel_link()
        if action == "like":
            host.listening_library.toggle_favorite(track_id)
        elif action == "play":
            host.play_track_by_id(track_id)
        elif action in ("artist", "album"):
            host.library_table.select_track(track_id)
            self._go_related(track_id, action == "artist")

    def detail_summary(self):
        route = self.content_route
        kind = {"album_tracks": "albums", "artist_tracks": "artists"}.get(route.kind)
        if not kind:
            return None
        if self.host._browser_model_revisions[kind] is not None:
            summary = self.host._browser_summary_maps[kind].get(route.entity_key.browser_key)
            if summary:
                return summary
        catalog = self._search_cache.catalog
        if catalog:
            try:
                if self._search_cache.stamp == self._search_cache.revision():
                    return next((item for item in getattr(catalog, kind) if item.key == route.entity_key), None)
            except sqlite3.Error:
                pass
        return None

    def _cancel_link(self):
        self._link = None
        self._related.cancel_all()

    def _go_related(self, track_id, artist):
        self._cancel_link()
        cache = self._search_cache
        try:
            stamp = cache.revision()
            if cache.catalog is not None and cache.stamp == stamp:
                self._open_credit(track_id, artist, cache.catalog)
                return
        except sqlite3.Error:
            self._link_unavailable()
            return
        # A click from a cold library must not build the full search index
        # on the GUI thread. The worker sees only a path and cancellation flag.
        job = self._related.submit("local_catalog", partial(load_search_catalog, cache.db.db_path))
        self._link = job, stamp, track_id, artist

    def _link_unavailable(self):
        self.host.statusBar().showMessage("The library changed or is busy. Try that link again.", 4000)

    def _related_loaded(self, result):
        if not self._link or self._link[0] != result.request_id:
            return
        _, stamp, track_id, artist = self._link
        self._link = None
        cache = self._search_cache
        try:
            if result.error or stamp != cache.revision():
                self._link_unavailable()
                return
            cache.catalog, cache.stamp = result.value, stamp
            self._open_credit(track_id, artist, cache.catalog)
        except sqlite3.Error:
            self._link_unavailable()

    def _open_credit(self, track_id, artist, catalog):
        row = self.host.db.get_track(track_id)
        if row is None:
            return
        conn = self.host.db.conn
        if artist:
            credits = conn.execute(
                """SELECT artist_id, role, provenance, is_manual, is_locked
                   FROM track_artist_credits WHERE track_id=?""", (track_id,),
            ).fetchall()
            if credits:
                ids = {
                    int(item[0]) for item in credits if item[1] == "primary"
                    and artist_credit_is_browser_visible(*item[2:])
                }
                choices = [
                    item for item in catalog.artists
                    if ids.intersection(item.key.cluster_artist_ids or (item.key.artist_id,))
                ]
            else:
                field = conn.execute(
                    """SELECT provenance, is_manual, is_locked FROM track_metadata_fields
                       WHERE track_id=? AND field_name='artist'""", (track_id,),
                ).fetchone()
                choices = []
                if field is None or artist_credit_is_browser_visible(*field):
                    choices = [
                        item for item in catalog.artists
                        if item.key.normalized_name == normalize_identity(row["artist"])
                    ]
            if not choices:
                self.host.statusBar().showMessage("No verified artist for this track. Check Edit Metadata.", 4000)
                return
        else:
            ids = {int(item[0]) for item in conn.execute(
                "SELECT canonical_album_id FROM track_album_memberships WHERE track_id=?", (track_id,)
            )}
            choices = [item for item in catalog.albums if item.key.canonical_album_id in ids]
            if not ids and is_uncatalogued_album(row["album"]):
                choices = [item for item in catalog.albums if item.key.virtual_kind == "singles_uncatalogued"]
            elif not ids:
                key = (
                    normalize_identity(row["album"]),
                    normalize_identity(row["album_artist"]) or normalize_identity(row["artist"]),
                    str(row["year"] or "").strip(),
                )
                choices = [
                    item for item in catalog.albums
                    if not item.key.canonical_album_id
                    and (item.key.title_key, item.key.artist_key, item.key.year_key) == key
                ]
        if not choices:
            self.navigate(Route("albums", label="Albums"))
            return
        selected = choices[0]
        if len(choices) > 1:
            labels = [
                f"{index + 1}. " + (item.display_name if artist else " · ".join(filter(None, (
                    item.album_title, item.album_artist, str(item.canonical_year or ""),
                ))))
                for index, item in enumerate(choices)
            ]
            choice, accepted = QInputDialog.getItem(self.host, "Choose context", "Related artist" if artist else "Related album", labels, 0, False)
            if not accepted:
                return
            selected = choices[labels.index(choice)]
        self.navigate(Route("artist_tracks" if artist else "album_tracks", entity_key=selected.key, label=selected.display_name if artist else selected.album_title))
