"""Offline, synthetic regression checks for startup and local scans."""
from __future__ import annotations

from contextlib import closing
import sqlite3
from threading import Event, get_ident
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMainWindow

from music_vault.app import MusicVaultWindow
from music_vault.core import importer
from music_vault.core.db import MusicVaultDB
from music_vault.core.library_browser import BrowserInvalidationReason
from music_vault.metadata.artist_images import (
    ArtistIdentity, ArtistImageCache, SyntheticArtistImageProvider,
)
from music_vault.metadata.service import MetadataAction, MetadataService


def _portraits(cache):
    groups = []
    for artist in (1, 2):
        old = ArtistIdentity.from_display_name(f"Alias {artist}", discogs_artist_id=str(artist))
        new = ArtistIdentity.from_display_name(
            f"Artist {artist}", discogs_artist_id=str(artist), canonical_artist_id=artist,
            historical_aliases=(old.display_name,), allow_historical_alias_cache=True,
        )
        cache.store(SyntheticArtistImageProvider().resolve(old))
        cache.set_pinned(old, True, expected_revision=cache.selection(old).revision)
        groups.append(((old,), new))
    return groups


def test_portrait_rekey_writes_once_then_zero_and_preserves_pins(tmp_path, monkeypatch):
    cache = ArtistImageCache(tmp_path)
    groups = _portraits(cache)
    write = Mock(wraps=cache._write_manifest)
    monkeypatch.setattr(cache, "_write_manifest", write)
    assert cache.rekey_many(groups) == 2
    assert write.call_count == 1
    restarted = ArtistImageCache(tmp_path)
    monkeypatch.setattr(restarted, "_write_manifest", lambda: pytest.fail("unchanged cache rewritten"))
    assert restarted.rekey_many(groups) == 2
    for (old,), new in groups:
        assert restarted.selection(new).pinned
        assert restarted.lookup(new).cache_file == restarted.lookup(old).cache_file


def test_portrait_rekey_failure_restores_original_manifest(tmp_path, monkeypatch):
    cache = ArtistImageCache(tmp_path)
    groups = _portraits(cache)
    original = cache.index_path.read_bytes()
    monkeypatch.setattr(cache, "_write_manifest", Mock(side_effect=OSError("synthetic")))
    with pytest.raises(OSError):
        cache.rekey_many(groups)
    assert cache._load() == ArtistImageCache(tmp_path)._load()
    assert cache.index_path.read_bytes() == original


def test_import_connection_cannot_create_or_migrate(tmp_path):
    target = tmp_path / "new.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        MusicVaultDB.open_existing_for_import(target)
    assert not target.exists()
    with closing(sqlite3.connect(target)) as conn:
        conn.execute("PRAGMA user_version=1")
    before = target.read_bytes()
    with pytest.raises(RuntimeError):
        MusicVaultDB.open_existing_for_import(target)
    assert target.read_bytes() == before
    assert not (tmp_path / "backups").exists()


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(importer, "covers_dir", lambda: tmp_path / "covers")
    monkeypatch.setattr(importer, "read_audio_metadata", lambda p: {
        "title": p.stem, "duration_seconds": 1.0,
    })
    with closing(MusicVaultDB(tmp_path / "library.sqlite3")) as database:
        yield database


def _cover(path):
    picture = QImage(20, 20, QImage.Format.Format_RGB32)
    picture.fill(0x4477AA)
    assert picture.save(str(path), "PNG")
    return str(path)


@pytest.mark.parametrize("youtube", [False, True])
def test_manual_image_is_never_recorded_as_reset_evidence(db, tmp_path, monkeypatch, youtube):
    source = importer.ImportSourceContext("youtube", "abcdefghijk") if youtube else None
    track = tmp_path / "track.mp3"
    track.touch()
    embedded = _cover(tmp_path / "original.png")
    manual = _cover(tmp_path / "manual.png")
    monkeypatch.setattr(importer, "extract_embedded_cover", lambda _: embedded)
    assert importer.import_file(db, track, source)
    track_id = db.list_tracks()[0]["id"]
    service = MetadataService(db)
    service.apply_manual_patch(track_id, {"artwork": manual})
    assert importer.import_file(db, track)
    assert importer.refresh_covers_for_library(db) == 0
    assert service.snapshot(track_id).value("artwork") == manual
    assert {obs.value for obs in service.observations(track_id, "artwork")} == {embedded}
    service.apply_manual_actions(track_id, {"artwork": MetadataAction.reset()})
    assert service.snapshot(track_id).value("artwork") == embedded


def test_recheck_identity_and_cover_authority_during_media_read(db, tmp_path, monkeypatch):
    media = tmp_path / "track.mp3"
    media.touch()
    track = db.upsert_track(media, source_kind="youtube", source_video_id="abcdefghijk")
    cover = _cover(tmp_path / "source.png")
    monkeypatch.setattr(importer, "extract_embedded_cover", lambda _: cover)
    assert importer.refresh_covers_for_library(db) == 1
    service = MetadataService(db)
    assert service.snapshot(track).fields["artwork"].provenance == "youtube_thumbnail"
    assert service.best_automatic_value(track, "artwork").provider_reference == "abcdefghijk"

    with closing(MusicVaultDB.open_existing_for_import(db.db_path)) as worker:
        def select_new_cover(_):
            service.apply_manual_actions(track, {"artwork": MetadataAction.clear()})
            return _cover(tmp_path / "stale.png")

        monkeypatch.setattr(importer, "extract_embedded_cover", select_new_cover)
        assert importer.refresh_covers_for_library(worker) == 0
        assert service.snapshot(track).value("artwork") is None
        assert {obs.value for obs in service.observations(track, "artwork")} == {cover}

        def relink(_):
            with db.conn:
                db.conn.execute("UPDATE tracks SET path=? WHERE id=?", (str(tmp_path / "new.mp3"), track))
            return {"title": "stale", "duration_seconds": 1.0}

        monkeypatch.setattr(importer, "read_audio_metadata", relink)
        assert not importer.import_file(worker, media)
        assert len(db.list_tracks()) == 1
        assert not worker.conn.in_transaction


class _Host(QMainWindow):
    # A real Qt signal receiver without any audio, provider or runtime startup.
    library_scan_active = MusicVaultWindow.library_scan_active
    cancel_library_scan = MusicVaultWindow.cancel_library_scan
    _start_library_scan = MusicVaultWindow._start_library_scan
    _library_scan_finished = MusicVaultWindow._library_scan_finished
    refresh_artwork = MusicVaultWindow.refresh_artwork
    sync_worker = sync_center_controller = _metadata_remediation_dialog = None
    current_track_id = _last_ffmpeg_discovery = None
    config = {}

    def __init__(self, db):
        super().__init__()
        self.db = db
        self.metadata_intelligence_tasks = SimpleNamespace(pending_count=0)
        self.invalidate_browser_data = Mock()
        self.refresh_current_view = Mock()
        self.write_app_status = Mock()
        self.wake_metadata_intelligence = Mock()


def _wait(condition):
    deadline = monotonic() + 10
    while not condition() and monotonic() < deadline:
        QTest.qWait(10)
    assert condition()


def test_scan_serializes_and_reports_partial_commits_on_stop(qapp, db, tmp_path, monkeypatch):
    host = _Host(db)
    folder = tmp_path / "folder"
    folder.mkdir()
    for name in ("first.mp3", "second.mp3"):
        (folder / name).touch()
    entered, release = Event(), Event()
    workers = []

    def read(_):
        workers.append(get_ident())
        entered.set()
        assert release.wait(10)
        return {"title": "Synthetic", "duration_seconds": 2.0}

    monkeypatch.setattr(importer, "read_audio_metadata", read)
    monkeypatch.setattr(importer, "extract_embedded_cover", lambda _: None)
    host.sync_center_controller = SimpleNamespace(_batch_running=lambda: True)
    assert not host._start_library_scan(str(folder))
    host.sync_center_controller = None
    assert host._start_library_scan(str(folder))
    try:
        _wait(entered.is_set)
        assert workers[0] != get_ident()
        assert not host._start_library_scan(None)
        host.cancel_library_scan()
        assert host.library_scan_active()
    finally:
        release.set()
        _wait(lambda: not host.library_scan_active())
    assert len(db.list_tracks()) == 1
    assert "stopped" in host.statusBar().currentMessage()
    host.invalidate_browser_data.assert_called_once_with(BrowserInvalidationReason.IMPORT_FOLDER)
    host.refresh_current_view.assert_called_once()
    host.wake_metadata_intelligence.assert_not_called()
    host.deleteLater()


def test_refresh_worker_dispatches_art_invalidation_once(qapp, db, tmp_path, monkeypatch):
    host = _Host(db)
    media = tmp_path / "track.mp3"
    media.touch()
    db.upsert_track(media)
    calls = []
    cover = _cover(tmp_path / "art.png")
    monkeypatch.setattr(importer, "extract_embedded_cover", lambda _: calls.append(get_ident()) or cover)
    host.refresh_artwork()
    _wait(lambda: not host.library_scan_active())
    assert len(calls) == 1 and calls[0] != get_ident()
    host.invalidate_browser_data.assert_called_once_with(BrowserInvalidationReason.ARTWORK_REFRESH)
    host.refresh_current_view.assert_called_once()
    host.wake_metadata_intelligence.assert_not_called()
    host.deleteLater()


def test_cancel_pending_setup_finishes_before_close_without_starting_io(qapp, db, tmp_path, monkeypatch):
    host = _Host(db)
    host.close = Mock()
    host.metadata_intelligence_tasks.pending_count = 1
    open_library = Mock(side_effect=AssertionError("cancelled before starting"))
    monkeypatch.setattr(MusicVaultDB, "open_existing_for_import", open_library)
    assert not host._start_library_scan(str(tmp_path))
    assert host._start_library_scan(str(tmp_path), wait_for_metadata=True)
    host.cancel_library_scan(close_when_finished=True)
    assert host.library_scan_active() and not host.close.called
    _wait(lambda: host.close.called)
    assert not host.library_scan_active()
    open_library.assert_not_called()
    host.refresh_current_view.assert_not_called()
    host.wake_metadata_intelligence.assert_not_called()
    host.deleteLater()


def test_failed_probe_does_not_fall_back_or_retry_per_file(tmp_path, db, monkeypatch):
    for name in ("first.webm", "second.webm"):
        (tmp_path / name).touch()
    monkeypatch.setattr(importer, "discover_ffmpeg", lambda: pytest.fail("unexpected fallback"))
    probe = Mock(return_value=None)
    progress = importer.ScanProgress()
    assert importer.import_folder(db, tmp_path, resolve_probe=probe, progress=progress) == 0
    assert progress.checked == progress.skipped == 2
    probe.assert_called_once()
