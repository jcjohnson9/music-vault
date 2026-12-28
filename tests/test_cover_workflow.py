"""Integration boundaries for artwork. No provider, playback or real library."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtGui import QImage

from music_vault.app import MusicVaultWindow
from music_vault.core import importer
from music_vault.core.db import MusicVaultDB
from music_vault.core.library_browser import BrowserInvalidationReason, query_album_summaries
from music_vault.core.runtime_policy import RuntimePolicy
from music_vault.core.settings_store import read_config, write_config
from music_vault.metadata.display_sources import display_references, source_fallbacks
from music_vault.metadata.intelligence_settings import normalize_metadata_intelligence_settings
from music_vault.metadata.service import MetadataAction, MetadataService
from music_vault.ui.metadata_tasks import MetadataTaskResult


UPGRADE = "metadata_upgrade_source_thumbnails_enabled"
OPT_IN = {
    "metadata_intelligence_enabled": True, "metadata_intelligence_consent_version": 1,
    "metadata_discogs_enabled": True, "metadata_discogs_consent_version": 1,
    "metadata_fill_missing_artwork_enabled": True,
}


class Host:
    multi_source_sync_finished = MusicVaultWindow.multi_source_sync_finished
    wake_metadata_intelligence = MusicVaultWindow.wake_metadata_intelligence
    completed = MusicVaultWindow.on_metadata_intelligence_task_completed
    _metadata_wake_requested = _metadata_closing = False

    def __init__(self):
        self.runtime_policy = RuntimePolicy()
        self.config = dict(OPT_IN)
        self.metadata_intelligence_tasks = SimpleNamespace(pending_count=0, submit=Mock())
        self.sync_source_service = SimpleNamespace(list_active=lambda: [])
        self.load_playlists = Mock()
        self.refresh_current_view = Mock()
        self.refresh_settings_status = Mock()
        self.write_app_status = Mock()
        self.invalidate_browser_data = Mock()
        self.refresh_metadata_intelligence_status = Mock()
        self.current_track_id = None


def test_partial_multi_source_import_wakes_once_even_during_busy_review(monkeypatch):
    monkeypatch.setattr("music_vault.app.QMessageBox.warning", Mock())
    host = Host()
    tasks = host.metadata_intelligence_tasks
    host.multi_source_sync_finished(SimpleNamespace(total_imported=0))
    tasks.submit.assert_not_called()
    tasks.pending_count = 2
    for _ in range(3):
        host.multi_source_sync_finished(SimpleNamespace(total_imported=4, status="partial"))
    assert host._metadata_wake_requested
    tasks.pending_count = 1
    host.completed(MetadataTaskResult("metadata_existing_library", 1))
    tasks.submit.assert_not_called()
    tasks.pending_count = 0
    host.refresh_current_view.reset_mock()
    host.completed(MetadataTaskResult("metadata_automatic_imports", 2, value=SimpleNamespace(processed=0)))
    assert not host._metadata_wake_requested
    tasks.submit.assert_called_once()
    assert tasks.submit.call_args.args[0] == "metadata_automatic_imports"
    host.refresh_current_view.assert_not_called()
    host.completed(MetadataTaskResult("metadata_automatic_imports", 3, value=SimpleNamespace(processed=0, artwork_updated=1)))
    host.invalidate_browser_data.assert_called_with(BrowserInvalidationReason.METADATA_ENRICHMENT)
    host.refresh_current_view.assert_called_once()
    tasks.submit.assert_called_once()


@pytest.mark.parametrize("stop", ["consent", "migration", "offline", "secrets", "closing", "shutdown"])
def test_wake_rechecks_consent_and_policy_after_an_intervening_change(stop):
    host = Host()
    tasks = host.metadata_intelligence_tasks
    tasks.pending_count = 1
    host.wake_metadata_intelligence()
    assert host._metadata_wake_requested
    tasks.pending_count = 0
    host.config["metadata_intelligence_enabled"] = stop != "consent"
    host._metadata_closing = stop == "closing"
    host._close_after_sync = stop == "shutdown"
    host.runtime_policy = RuntimePolicy(
        acceptance_no_secrets=stop == "secrets", acceptance_no_network=stop == "offline",
        migration_performed=stop == "migration",
    )
    host.completed(MetadataTaskResult("metadata_automatic_imports", 1, value=SimpleNamespace(processed=0)))
    tasks.submit.assert_not_called()


def test_old_fill_gaps_setting_never_enables_thumbnail_replacement(tmp_path):
    normalize = normalize_metadata_intelligence_settings
    assert not normalize(OPT_IN)[UPGRADE]
    assert not normalize({**OPT_IN, UPGRADE: 1})[UPGRADE]
    assert not normalize({**OPT_IN, UPGRADE: "true"})[UPGRADE]
    settings = {**OPT_IN, UPGRADE: True}
    assert normalize(settings)[UPGRADE]
    for name in OPT_IN:
        assert not normalize({**settings, name: False})[UPGRADE]
    path = tmp_path / "settings.json"
    write_config(path, settings)
    write_config(path, settings)
    path.write_text("broken", encoding="utf8")
    recovered, source = read_config(path)
    assert source == "recovered" and recovered[UPGRADE] is False


def image_payload(tmp_path, color=0x345792):
    image = QImage(65, 38, QImage.Format.Format_RGB32)
    image.fill(color)
    path = tmp_path / "prepared.png"
    assert image.save(str(path), "PNG")
    return path.read_bytes()


def test_import_prefers_front_without_recompression_or_sibling_guess(tmp_path, monkeypatch):
    monkeypatch.setattr(importer, "covers_dir", lambda: tmp_path / "covers")
    other, front = image_payload(tmp_path), image_payload(tmp_path, 0x993322)

    def picture(kind, data):
        return SimpleNamespace(type=kind, data=data, mime="image/jpeg")

    assert importer._front_picture([picture(4, front), picture(8, front)]) is None
    path = Path(importer._front_picture([
        picture(0, other), picture(3, b"not an image"), picture(3, front),
    ]))
    assert path.suffix == ".png" and path.read_bytes() == front
    assert len(list(path.parent.iterdir())) == 1
    monkeypatch.setattr(importer, "_COVER_LIMIT", 50)
    assert importer._save_private_cover_reference(tmp_path / "prepared.png") is None
    assert importer._save_cover(other) is None


def test_unavailable_or_over_budget_image_is_never_an_import_gap(tmp_path, monkeypatch):
    assert not importer._can_fill_cover(str(tmp_path / "disconnected" / "cover.jpg"))
    assert importer._can_fill_cover(str(tmp_path / "cover.jpg"))
    reference = tmp_path / "broken.jpg"
    reference.write_bytes(b"not an image")
    assert importer._can_fill_cover(str(reference))
    monkeypatch.setattr("music_vault.metadata.artwork.MAX_ARTWORK_BYTES", 5)
    assert not importer._can_fill_cover(str(reference))


def test_alternates_follow_the_same_track_and_source_and_cannot_undo_manual_clear(tmp_path):
    with closing(MusicVaultDB(tmp_path / "library.sqlite3")) as db:
        db.conn.execute(
            "INSERT INTO tracks(path,title,source_kind,source_video_id) VALUES(?,?,?,?)",
            (str(tmp_path / "synthetic.wav"), "Fixture", "youtube", "ABCDEFGHIJK"),
        )
        service = MetadataService(db)
        service.ensure_field_states(1)
        for source, reference, path in (
            ("youtube", "ABCDEFGHIJK", "thumbnail.png"),
            ("youtube", "ZYXWVUTSRQP", "different.png"),
            ("embedded", None, "front.png"),
        ):
            service.record_source_observations(
                1, provider=source, provider_reference=reference,
                values={"artwork": path}, apply_effective=False, reason="fixture",
            )
        service.apply_manual_patch(1, {"artwork": "chosen.png"})
        assert display_references(db.conn, 1, "chosen.png") == ("chosen.png", "front.png", "thumbnail.png")
        assert source_fallbacks(db.conn, range(1, 1700)) == {1: ("front.png", "thumbnail.png")}
        service.apply_manual_actions(1, {"artwork": MetadataAction.clear()})
        assert display_references(db.conn, 1, None) == ()
        assert not source_fallbacks(db.conn, [1])


def test_album_action_anchors_to_selected_track_not_the_whole_card(tmp_path, monkeypatch):
    with closing(MusicVaultDB(tmp_path / "library.sqlite3")) as db:
        for i in (1, 2):
            db.conn.execute(
                "INSERT INTO tracks(path,title,artist,album,cover_path) VALUES(?,?,?,?,?)",
                (str(tmp_path / f"{i}.wav"), "Same", "Artist", "Pressings", f"{i}.png"),
            )
        summary, = query_album_summaries(db.conn)
        assert summary.representative_cover_path == "1.png"
        assert summary.cover_alternatives == ("2.png",)
        host = SimpleNamespace(db=db, find_album_art=Mock())
        for accepted in (False, True):
            def select(*args):
                assert args[3][0] != args[3][1]
                return args[3][1], accepted
            monkeypatch.setattr("music_vault.app.QInputDialog.getItem", select)
            MusicVaultWindow.find_album_art_for_group(host, summary)
        host.find_album_art.assert_called_once_with(2)
