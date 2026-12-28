"""Synthetic search sessions only: no media, player, settings or provider access."""
from __future__ import annotations

from contextlib import closing
import sqlite3
from threading import Event, get_ident
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from music_vault.core import search_catalog
from music_vault.core.db import MusicVaultDB
from music_vault.core.navigation import Route
from music_vault.core.quick_search import LocalSearchIndex, SearchEntity
from music_vault.metadata import canonical_albums
from music_vault.ui import search_session
from music_vault.ui.listening_controller import ListeningController
from music_vault.ui.quick_search import QuickSearchDialog
from music_vault.ui.search_session import SearchCache, SearchSession


def wait_for(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "Timed out waiting for local search"
        QApplication.processEvents()
        time.sleep(0.005)


@pytest.fixture
def db(tmp_path):
    database = MusicVaultDB(tmp_path / "synthetic # search.sqlite3")
    database.upsert_track(tmp_path / "one.wav", title="Alpha", artist="Artist One", album="First album")
    database.upsert_track(tmp_path / "two.wav", title="Beta", artist="Artist Two", album="Second album")
    database.create_playlist("Synthetic collection")
    yield database
    database.close()


@pytest.fixture
def search(db, qapp):
    dialog = QuickSearchDialog(None)
    session = SearchSession(dialog, SearchCache(db))
    requests = []
    dialog.action_requested.connect(lambda *args: requests.append(args))
    yield dialog, session, requests
    dialog.reject()
    dialog.deleteLater()


def search_for(dialog, query):
    dialog.query_edit.setText(query)
    dialog.refresh_results()
    wait_for(lambda: dialog.results_list.isEnabled())


def test_keyboard_works_while_catalog_builds_in_one_read_only_transaction(search, monkeypatch):
    dialog, session, requests = search
    gui_thread = get_ident()
    entered, release = Event(), Event()
    original = search_catalog.query_album_summaries
    observations = []

    def record(conn, **kwargs):
        observations.append((get_ident() != gui_thread, conn.in_transaction,
                             conn.execute("PRAGMA query_only").fetchone()[0], kwargs["include_covers"]))
        entered.set()
        assert release.wait(5)
        return original(conn, **kwargs)

    def no_art(*args, **kwargs):
        raise AssertionError("Search must not request album artwork")

    monkeypatch.setattr(search_catalog, "query_album_summaries", record)
    monkeypatch.setattr(canonical_albums, "representative_album_covers", no_art)
    dialog.show()
    try:
        wait_for(entered.is_set)
        assert "Preparing" in dialog.empty_label.text()
        QTest.keyClicks(dialog.query_edit, "beta")
        QTest.keyClick(dialog.query_edit, Qt.Key.Key_Return)
        assert dialog.query_edit.text() == "beta" and not dialog.queue_button.isEnabled()
        assert not requests and not dialog.results and dialog.isVisible()
    finally:
        release.set()
    wait_for(lambda: dialog.selected_entity() is not None)
    assert observations == [(True, True, 1, False)]
    assert dialog.selected_entity().label == "Beta"
    assert not requests and not session._timer.isActive()
    assert all(item.representative_cover_path is None for item in session.cache.catalog.albums)
    search_for(dialog, "collection")
    assert dialog.selected_entity().payload == Route("custom", 1)
    search_for(dialog, "First album")
    album = next(result for result in dialog.results if result.kind == "album")
    assert album.payload.kind == "album_tracks" and album.key == album.payload.entity_key.browser_key
    assert len(observations) == 1


def test_queries_coalesce_even_if_latest_text_is_identical_to_obsolete_query(search, monkeypatch):
    dialog, session, requests = search
    dialog.show()
    wait_for(lambda: bool(dialog.results))
    original = LocalSearchIndex.search
    started, release = Event(), Event()
    gui_thread = get_ident()
    calls = []

    def query(index, text, **kwargs):
        calls.append((text, get_ident() != gui_thread))
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
            return (SearchEntity("track", "999", "Obsolete", track_id=999),)
        return original(index, text, **kwargs)

    monkeypatch.setattr(LocalSearchIndex, "search", query)
    dialog.query_edit.setText("alpha")
    dialog.refresh_results()
    try:
        wait_for(started.is_set)
        dialog.query_edit.setText("beta")
        dialog.refresh_results()
        dialog.query_edit.setText("alpha")
        QTest.keyClick(dialog.query_edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        assert not requests and dialog.selected_entity() is None
        assert not dialog.primary_button.isEnabled() and not dialog.queue_button.isEnabled()
    finally:
        release.set()
    wait_for(lambda: dialog.selected_entity() is not None)
    assert calls == [("alpha", True), ("alpha", True)]
    assert dialog.selected_entity().label == "Alpha" and not requests
    assert not session._timer.isActive()


def test_database_change_during_build_restarts_once_before_publish(search, db, monkeypatch):
    dialog, session, requests = search
    original = search_session.load_search_catalog
    ready, release = Event(), Event()
    calls = []

    def delayed(*args):
        snapshot = original(*args)
        calls.append(snapshot)
        if len(calls) == 1:
            ready.set()
            assert release.wait(5)
        return snapshot

    monkeypatch.setattr(search_session, "load_search_catalog", delayed)
    dialog.query_edit.setText("alpha")
    dialog.show()
    try:
        wait_for(ready.is_set)
        db.create_playlist("New Alpha playlist")
        assert session.cache.catalog is None
    finally:
        release.set()
    wait_for(lambda: bool(dialog.results))
    assert [entity.kind for entity in dialog.results] == ["track", "playlist"]
    assert len(calls) == 2 and session.cache.catalog is calls[1]
    assert not requests


def test_external_change_blocks_action_and_refreshes_explicit_selection(search, db):
    dialog, session, requests = search
    dialog.show()
    search_for(dialog, "Alpha")
    old = session.cache.catalog
    track_id = dialog.selected_entity().track_id
    db.listening.set_favorite(track_id, True)
    assert session.cache.get_index() is old.index
    with closing(sqlite3.connect(db.db_path)) as other:
        with other:
            other.execute("UPDATE tracks SET title='Fresh title' WHERE id=?", (track_id,))
    dialog.queue_button.click()
    assert not requests and not dialog.results_list.isEnabled()
    wait_for(lambda: dialog.results_list.isEnabled())
    assert session.cache.catalog is not old and not dialog.results
    assert "No local matches" in dialog.empty_label.text()
    assert not requests


def test_enter_while_clearing_query_never_opens_an_unseen_action(search):
    dialog, session, requests = search
    dialog.show()
    search_for(dialog, "Alpha")
    dialog.query_edit.clear()
    QTest.keyClick(dialog.query_edit, Qt.Key.Key_Return)
    assert not requests and dialog.isVisible()
    assert dialog.selected_entity().kind == "action"
    assert not session._timer.isActive()


def test_query_snapshot_isolates_recent_items_and_search_diagnostics():
    entity = SearchEntity("track", "5", "Recent", track_id=5)
    index = LocalSearchIndex([entity])
    snapshot = index.query_snapshot()
    index.mark_used(*entity.identity)
    assert snapshot.search("") == () and index.search("") == (entity,)
    assert snapshot.search("Recent") == (entity,)
    assert index.last_search_stats.lexical_candidates == 0


def test_catalog_exception_never_discloses_sqlite_text_and_next_query_retries(search, monkeypatch):
    dialog, session, requests = search

    def fail(*args):
        raise sqlite3.OperationalError("private/fixture.sqlite3")

    with monkeypatch.context() as patch:
        patch.setattr(search_session, "load_search_catalog", fail)
        dialog.show()
        wait_for(lambda: "unavailable" in dialog.empty_label.text())
        assert not dialog.primary_button.isEnabled() and not requests
        assert "private" not in dialog.empty_label.text() and not session._timer.isActive()
    search_for(dialog, "alpha")
    assert dialog.selected_entity().label == "Alpha"


def test_exclusive_writer_never_changes_owner_busy_timeout(search, db):
    dialog, session, requests = search
    original = db.conn.execute("PRAGMA busy_timeout").fetchone()[0]
    with closing(sqlite3.connect(db.db_path)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        dialog.show()
        assert "unavailable" in dialog.empty_label.text()
        assert not session._timer.isActive() and not requests
        assert db.conn.execute("PRAGMA busy_timeout").fetchone()[0] == original
    search_for(dialog, "alpha")
    assert dialog.selected_entity().label == "Alpha"


def test_escape_during_build_cannot_publish_to_closed_session(search, monkeypatch):
    dialog, session, requests = search
    entered, cancelled = Event(), Event()

    def wait_for_cancel(path, stop):
        entered.set()
        if stop.wait(5):
            cancelled.set()
        raise InterruptedError

    monkeypatch.setattr(search_session, "load_search_catalog", wait_for_cancel)
    dialog.show()
    wait_for(entered.is_set)
    QTest.keyClick(dialog.query_edit, Qt.Key.Key_Escape)
    wait_for(cancelled.is_set)
    assert not dialog.isVisible() and not session._timer.isActive()
    assert session.cache.catalog is None and not requests


def test_controller_uses_async_path_and_preserves_explicit_fifo_queue_order(db, qapp, monkeypatch):
    host = QWidget()
    host.db = db
    controller = ListeningController(host)
    queue = []
    host.queue_track_by_id = queue.append
    monkeypatch.setattr(controller, "search_index", lambda: pytest.fail("Blocking index build"))

    def interact(dialog):
        dialog.show()
        wait_for(lambda: bool(dialog.results))
        assert dialog.query_edit.text() == "artist"
        QTest.keyClick(dialog.query_edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(dialog.query_edit, Qt.Key.Key_Down)
        dialog.queue_button.click()
        assert dialog.isVisible() and queue == [1, 2]
        controller.close_search()
        assert not dialog.isVisible()

    monkeypatch.setattr(QuickSearchDialog, "exec", interact)
    controller.open_search(query="artist")
    assert controller._search_dialog is None and controller._search_cache.catalog.index.recent_count == 2
    host.deleteLater()
