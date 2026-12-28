"""All covers and providers are synthetic. No playback, provider I/O or media writes."""
from dataclasses import replace
from pathlib import Path
import sqlite3
import threading
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QMessageBox

from music_vault.core.db import MusicVaultDB
from music_vault.core.runtime_policy import RuntimePolicy
from music_vault.metadata import artwork
from music_vault.metadata.artwork_review import (
    ReviewedImage, apply_artwork, edition_targets, inspect_assets, review_scope, undo_artwork,
)
from music_vault.metadata.materializer import StaleMetadataProposal, capture_metadata_state
from music_vault.metadata.musicbrainz_enricher import MetadataCandidate
from music_vault.metadata.service import MetadataAction, MetadataService
from music_vault.ui.artwork_review import ArtworkReviewDialog
from music_vault.ui.metadata_editor import MetadataEditorDialog
from music_vault.ui.metadata_tasks import MetadataTaskResult


RELEASE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
POLICY = RuntimePolicy()


def image(color=0xFF39ACAD):
    source = QImage(180, 132, QImage.Format.Format_ARGB32)
    source.fill(color)
    data = QByteArray()
    buffer = QBuffer(data)
    assert buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert source.save(buffer, "PNG")
    buffer.close()
    return artwork.prepare_artwork_bytes(bytes(data))


@pytest.fixture
def library(tmp_path, monkeypatch, qapp):
    monkeypatch.setattr(artwork, "cover_art_archive_dir", lambda: tmp_path / "archive")
    monkeypatch.setattr(artwork, "manual_covers_dir", lambda: tmp_path / "manual")
    db = MusicVaultDB(tmp_path / "library.sqlite3", backup_dir=tmp_path / "backups")
    cover = tmp_path / "previous.png"
    cover.write_bytes(image(0xFF043001).data)
    tracks = tuple(
        db.upsert_track(
            tmp_path / f"unused-{index}.flac", title=f"Synthetic {index}", artist="Artist & Alias",
            album="Shared family", release_date="2011", cover_path=cover,
        ) for index in range(6)
    )
    service = MetadataService(db)
    with db.conn:
        for track, edition in zip(tracks, (RELEASE, RELEASE, OTHER, RELEASE, RELEASE, None)):
            db.conn.execute("UPDATE tracks SET musicbrainz_release_id=? WHERE id=?", (edition, track))
        db.conn.execute("UPDATE tracks SET discogs_release_id='325' WHERE id=?", (tracks[4],))
    service.apply_manual_actions(tracks[3], {"artwork": MetadataAction.clear()})
    try:
        yield service, tracks, cover
    finally:
        db.close()


def _review(service, track):
    scope = review_scope(service, track)
    return scope, inspect_assets(scope)


def _wait(dialog):
    for _ in range(250):
        if dialog._active is None:
            return
        QTest.qWait(10)
    pytest.fail("Synthetic artwork task never finished.")


def _dump(service):
    return tuple(service.conn.iterdump())


def test_edition_only_targets_equal_release_protects_locks_and_has_individual_undo(library, monkeypatch):
    service, tracks, cover = library
    current, peer, *_ = tracks
    monkeypatch.setattr(service, "finalize_identity", lambda *a, **kw: pytest.fail("Unexpected identity update"))
    scope, assets = _review(service, current)
    selection = ReviewedImage(image(), RELEASE)
    assert [target.track_id for target in edition_targets(scope, assets, selection)] == [current, peer]
    assert scope.excluded == 2
    before = [capture_metadata_state(service.conn, track) for track in tracks]
    # Even rewriting a row back to exactly the same identity is disallowed.
    for table in ("track_artist_credits", "track_album_memberships", "track_release_context"):
        for verb in ("INSERT", "UPDATE", "DELETE"):
            service.conn.execute(
                f"CREATE TEMP TRIGGER guard_{table}_{verb} BEFORE {verb} ON {table} "
                "BEGIN SELECT RAISE(ABORT, 'unrelated identity write'); END"
            )
    service.conn.execute(
        "CREATE TEMP TRIGGER protect_artist BEFORE UPDATE OF artist,title,album ON tracks "
        "BEGIN SELECT RAISE(ABORT,'unexpected identity change'); END"
    )
    changes = apply_artwork(service, scope, assets, selection, policy=POLICY, edition=True)
    assert [change.track_id for change in changes] == [current, peer]
    assert changes[0].change_group_id != changes[1].change_group_id
    for change in changes:
        assert change.changed_fields == {"artwork"}
        art = change.after.fields["artwork"]
        assert art.provenance == "cover_art_archive" and art.provider_reference == RELEASE
        assert art.is_locked and not art.is_manual
        assert Path(art.value).read_bytes() == selection.image.data
    assert [capture_metadata_state(service.conn, track) for track in tracks[2:]] == before[2:]
    peer_after = capture_metadata_state(service.conn, peer)
    undo_artwork(service, *_review(service, current), policy=POLICY)
    assert capture_metadata_state(service.conn, current) == before[0]
    assert capture_metadata_state(service.conn, peer) == peer_after
    assert cover.read_bytes() == image(0xFF043001).data


def test_local_edition_requires_exact_discogs_and_never_claims_online_provenance(library):
    service, tracks, _ = library
    with service.conn:
        service.conn.execute("UPDATE tracks SET musicbrainz_release_id=NULL")
        service.conn.execute("UPDATE tracks SET discogs_release_id='97' WHERE id IN (?,?)", tracks[:2])
    scope, assets = _review(service, tracks[0])
    changes = apply_artwork(service, scope, assets, ReviewedImage(image()), policy=POLICY, edition=True)
    assert tuple(change.track_id for change in changes) == tracks[:2]
    assert all(change.after.fields["artwork"].is_manual for change in changes)
    assert all(change.after.fields["artwork"].provider_reference is None for change in changes)


@pytest.mark.parametrize("interference", ["lock", "membership", "bytes", "add", "late_error"])
def test_stale_or_failing_edition_is_atomic(library, interference):
    service, tracks, cover = library
    scope, assets = _review(service, tracks[0])
    with service.conn:
        if interference == "lock":
            service.apply_manual_actions(tracks[1], {"artwork": MetadataAction.clear()})
        if interference == "membership":
            service.conn.execute("UPDATE tracks SET musicbrainz_release_id=? WHERE id=?", (OTHER, tracks[1]))
        if interference == "bytes":
            cover.write_bytes(image(0xFF002234).data)
        if interference == "add":
            service.conn.execute("UPDATE tracks SET musicbrainz_release_id=? WHERE id=?", (RELEASE, tracks[5]))
        if interference == "late_error":
            service.conn.execute(
                f"CREATE TEMP TRIGGER fail_peer BEFORE UPDATE OF cover_path ON tracks WHEN OLD.id={tracks[1]} "
                "BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
            )
    before = _dump(service)
    with pytest.raises((StaleMetadataProposal, sqlite3.IntegrityError)):
        apply_artwork(service, scope, assets, ReviewedImage(image(), RELEASE), policy=POLICY, edition=True)
    assert _dump(service) == before


def test_manual_clear_needs_override_and_can_be_restored_without_unlocking(library):
    service, tracks, _ = library
    track = tracks[3]
    scope, assets = _review(service, track)
    before = capture_metadata_state(service.conn, track)
    assert scope.current.protected
    with pytest.raises(ValueError, match="protected"):
        apply_artwork(service, scope, assets, ReviewedImage(image()), policy=POLICY)
    with pytest.raises(ValueError):
        apply_artwork(service, scope, assets, ReviewedImage(image()), policy=POLICY, edition=True, override_protected=True)
    apply_artwork(service, scope, assets, ReviewedImage(image()), policy=POLICY, override_protected=True)
    undo_artwork(service, *_review(service, track), policy=POLICY)
    assert capture_metadata_state(service.conn, track) == before


def test_different_release_or_missing_id_never_authorizes_bulk_or_rebind(library):
    service, tracks, _ = library
    for track in (tracks[0], tracks[-1]):
        scope, assets = _review(service, track)
        selection = ReviewedImage(image(), OTHER)
        assert not edition_targets(scope, assets, selection)
        with pytest.raises(ValueError):
            apply_artwork(service, scope, assets, selection, policy=POLICY, edition=True)
        change, = apply_artwork(service, scope, assets, selection, policy=POLICY)
        assert change.before.musicbrainz_release_id == change.after.musicbrainz_release_id
        assert change.after.fields["artwork"].provider_reference == OTHER
        assert change.before.value("album") == change.after.value("album")


def test_stale_history_group_and_tampered_current_art_never_undo_a_different_edit(library):
    service, tracks, _ = library
    track = tracks[0]
    apply_artwork(service, *_review(service, track), ReviewedImage(image()), policy=POLICY)
    scope, assets = _review(service, track)
    Path(scope.current.reference).write_bytes(image(0xFFFF0000).data)
    with pytest.raises(StaleMetadataProposal):
        undo_artwork(service, scope, assets, policy=POLICY)
    with pytest.raises(StaleMetadataProposal):
        undo_artwork(service, *_review(service, track), policy=POLICY)
    service.apply_manual_actions(track, {"title": MetadataAction.set("New protected title")})
    before = _dump(service)
    with pytest.raises(StaleMetadataProposal):
        service.undo_last_change(track, expected_group_id=scope.undo_group)
    assert _dump(service) == before


def test_unvalidated_or_cross_edition_evidence_is_rejected(library):
    service, tracks, _ = library
    before = _dump(service)
    with pytest.raises(ValueError, match="edition"):
        service.apply_confirmed_candidate(
            tracks[0], {}, recording_id=None, release_id=OTHER, confidence=None,
            artwork_path="synthetic.png", candidate={"provider": "musicbrainz", "release_id": RELEASE},
        )
    with pytest.raises(artwork.ArtworkError, match="validation_mismatch"):
        apply_artwork(
            service, *_review(service, tracks[0]), ReviewedImage(replace(image(), width=1), RELEASE), policy=POLICY,
        )
    assert _dump(service) == before


@pytest.mark.parametrize("policy", [
    RuntimePolicy(migration_performed=True),
    RuntimePolicy(acceptance_no_network=True),
    RuntimePolicy(acceptance_no_secrets=True),
])
def test_policy_prevents_online_search_or_fetch_in_both_surfaces(library, policy):
    service, tracks, _ = library
    search, archive = Mock(), Mock()
    for factory in (ArtworkReviewDialog, MetadataEditorDialog):
        dialog = factory(service, tracks[0], runtime_policy=policy,
                         musicbrainz_provider=search, cover_provider=archive)
        try:
            if factory is ArtworkReviewDialog:
                _wait(dialog)
                assert not dialog.search.isEnabled() and not dialog.preview.isEnabled()
                dialog._search()
                dialog._preview_release()
                assert dialog.local.isEnabled() != policy.migration_performed
            else:
                assert not dialog.search_button.isEnabled()
                dialog.start_musicbrainz_search()
        finally:
            dialog.reject()
    assert not search.mock_calls and not archive.mock_calls
    with pytest.raises(ValueError):
        apply_artwork(service, *_review(service, tracks[0]), ReviewedImage(image(), RELEASE), policy=policy)


def test_search_preview_apply_and_undo_are_distinct_and_exact(library, monkeypatch, tmp_path):
    service, tracks, _ = library
    search, archive = Mock(), Mock()
    candidate = MetadataCandidate("Synthetic", "Alias", "Deluxe", "2013", "recording", OTHER,
                                  94, country="US", release_status="Official")
    search.search.return_value = [candidate, candidate, replace(candidate, release_id="invalid")]
    archive.fetch.return_value = image()
    dialog = ArtworkReviewDialog(service, tracks[-1], musicbrainz_provider=search, cover_provider=archive)
    batches = []
    dialog.applied_batch.connect(batches.append)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.Yes)
    try:
        _wait(dialog)
        assert not search.mock_calls and not archive.mock_calls
        before = _dump(service)
        dialog.search.click()
        _wait(dialog)
        assert dialog.releases.count() == 1 and not archive.mock_calls
        dialog.releases.setCurrentIndex(0)
        assert not archive.mock_calls and "Deluxe" in dialog.releases.currentText()
        dialog.preview.click()
        _wait(dialog)
        archive.fetch.assert_called_once_with(OTHER)
        assert not dialog.proposed.pixmap().isNull()
        assert "180 × 132" in dialog.proposed_info.text()
        assert not dialog.apply_edition.isEnabled() and dialog.apply_track.isEnabled()
        assert _dump(service) == before and not (tmp_path / "archive").exists()
        dialog.apply_track.click()
        _wait(dialog)
        assert len(batches) == 1 and batches[0][0].changed_fields == {"artwork"}
        assert service.snapshot(tracks[-1]).musicbrainz_release_id is None
        dialog.undo.click()
        _wait(dialog)
        assert len(batches) == 2 and batches[1][0].changed_fields == {"artwork"}
        assert batches[1][0].after == batches[0][0].before
    finally:
        dialog.reject()


def test_saved_edition_ready_but_not_fetched_and_stale_callback_ignored(library, monkeypatch):
    service, tracks, _ = library
    provider = Mock()
    dialog = ArtworkReviewDialog(service, tracks[0], cover_provider=provider)
    _wait(dialog)
    try:
        before = _dump(service)
        assert dialog.preview.isEnabled() and not provider.mock_calls
        monkeypatch.setattr(dialog.runner, "submit", lambda *args: 995)
        dialog.preview.click()
        dialog.releases.setCurrentIndex(-1)
        dialog._completed(MetadataTaskResult("front", 995, value=ReviewedImage(image(), RELEASE)))
        assert dialog.choice is None and not dialog.apply_track.isEnabled()
        dialog.reject()
        dialog._completed(MetadataTaskResult("front", 995, value=ReviewedImage(image(), RELEASE)))
        assert _dump(service) == before
    finally:
        dialog.reject()


def test_local_image_review_respects_drafts_and_default_no_for_existing_lock(library, monkeypatch, tmp_path):
    service, tracks, _ = library
    source = tmp_path / "local.png"
    source.write_bytes(image().data)
    editor = MetadataEditorDialog(service, tracks[3])
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(source), ""))
    monkeypatch.setattr(ArtworkReviewDialog, "open", lambda self: None)
    batches = []
    editor.applied_batch.connect(batches.append)
    try:
        old = editor.field_editors["title"].value_edit.text()
        editor.field_editors["title"].value_edit.setText("Pending edit")
        editor.open_artwork_review()
        assert editor.artwork_review is None and "pending" in editor.validation_label.text()
        editor.field_editors["title"].value_edit.setText(old)
        editor.artwork_editor.find_button.click()
        dialog = editor.artwork_review
        _wait(dialog)
        dialog.local.click()
        _wait(dialog)
        assert dialog.apply_track.isEnabled() and not dialog.apply_edition.isEnabled()
        prompt = Mock(return_value=QMessageBox.No)
        monkeypatch.setattr(QMessageBox, "question", prompt)
        dialog.apply_track.click()
        assert prompt.call_args.args[-1] == QMessageBox.No
        assert "manual clear" in prompt.call_args.args[2]
        assert not batches and not (tmp_path / "manual").exists()
        prompt.return_value = QMessageBox.Yes
        dialog.apply_track.click()
        _wait(dialog)
        assert len(batches) == 1 and editor.artwork_editor.state.is_locked
        assert editor.artwork_editor.state.value == batches[0][0].after.value("artwork")
        assert source.read_bytes() == image().data
    finally:
        editor.reject()


def test_editor_requires_reviewed_bytes_on_save_and_history_undo(library, monkeypatch):
    service, tracks, cover = library
    editor = MetadataEditorDialog(service, tracks[0])
    try:
        before = _dump(service)
        editor.artwork_editor.clear_artwork()
        cover.write_bytes(image(0xFF0000AA).data)
        editor.save_manual_changes()
        assert "changed" in editor.validation_label.text() and _dump(service) == before
        apply_artwork(service, *_review(service, tracks[0]), ReviewedImage(image()), policy=POLICY)
        editor._refresh_editor_state()
        before = _dump(service)
        Path(editor.artwork_editor.state.value).write_bytes(image(0xFFaaaa00).data)
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.Yes)
        warning = Mock()
        monkeypatch.setattr(QMessageBox, "warning", warning)
        editor.undo_last_change()
        warning.assert_called_once()
        assert _dump(service) == before
    finally:
        editor.reject()


def test_closing_while_preview_is_in_flight_cancels_delivery_without_blocking_destruction(library, qapp):
    service, tracks, _ = library
    before = _dump(service)
    started, release, destroyed = threading.Event(), threading.Event(), threading.Event()
    preview = image()

    def blocked_provider(_release):
        started.set()
        release.wait(5)
        return preview

    provider = Mock()
    provider.fetch.side_effect = blocked_provider
    dialog = ArtworkReviewDialog(service, tracks[0], cover_provider=provider, runtime_policy=POLICY)
    _wait(dialog)
    batches, delivered = [], []
    dialog.applied_batch.connect(batches.append)
    runner = dialog.runner
    runner.completed.connect(delivered.append)
    runner.destroyed.connect(lambda: destroyed.set())
    try:
        dialog.preview.click()
        assert started.wait(2)
        dialog.reject()
        assert runner.pending_count == 0 and runner.parent() is qapp
        dialog.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not destroyed.is_set()
    finally:
        release.set()
    for _ in range(200):
        QTest.qWait(10)
        if destroyed.is_set():
            break
    assert destroyed.is_set() and not delivered and not batches
    assert _dump(service) == before
