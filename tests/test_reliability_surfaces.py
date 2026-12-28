"""No real media playback, user profiles, network, or shell actions."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt, QUrl
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QLabel

from music_vault import app
from music_vault.core import importer
from music_vault.core.library_availability import LibraryAvailability
from music_vault.core.playback_state import is_track_file
from music_vault.core.sync_result import MultiSourceSyncResult, SyncFailure, SyncResult
from music_vault.ui.party_mode import PartyModeWindow
from music_vault.ui.sync_center import sync_outcome_summary
from test_ui_system import isolated_ui_window


def test_full_bleed_vault_mark_at_windows_scalings_and_sidebar(isolated_ui_window):
    window = isolated_ui_window.window
    icon = window.windowIcon()
    sizes = {size.width() for size in icon.availableSizes()}
    assert {16, 20, 24, 32, 40, 48, 64, 96, 128, 256} <= sizes
    for size in sizes:
        image = icon.pixmap(size, size).toImage()
        center = image.height() // 2
        occupied = sum(image.pixelColor(x, center).alpha() >= 96 for x in range(image.width()))
        assert occupied >= image.width() * 0.89
        assert image.pixelColor(0, 0).alpha() < 64
    badge = window.findChild(QLabel, "LogoBadge")
    assert badge.width() == badge.height() == 56
    assert badge.pixmap().deviceIndependentSize().width() >= 53


def test_mute_survives_party_and_slider_without_changing_gain(isolated_ui_window):
    w = isolated_ui_window.window
    party = PartyModeWindow(w)
    try:
        held = w.audio_output.volume()
        party.volume_label.click()
        assert w.audio_output.isMuted()
        assert w.audio_output.volume() == held
        assert w.volume_icon.icon_name == party.volume_label.icon_name == "volume-muted"
        assert w.volume_icon.accessibleName() == "Unmute"
        assert party.volume_label.accessibleName() == "Unmute"
        w.volume_slider.setValue(45)
        assert w.audio_output.isMuted()
        assert w.volume_icon.icon_name == "volume-muted"
        w.volume_icon.click()
        assert not w.audio_output.isMuted()
        assert w.audio_output.volume() == pytest.approx(0.45)
        assert party.volume_label.icon_name == w.volume_icon.icon_name == "volume"
        w.volume_slider.setValue(0)
        assert w.volume_icon.accessibleName() == "Mute"
        assert "0%" in w.volume_icon.toolTip()
    finally:
        party.shutdown()


def test_reveal_never_creates_configured_or_legacy_folder(isolated_ui_window, monkeypatch):
    w = isolated_ui_window.window
    w.settings_btn.click()
    assert w.pages.currentWidget() is w.settings_page
    folder = Path(w.config["download_folder"])
    opened = []
    monkeypatch.setattr(app.QDesktopServices, "openUrl", lambda url: opened.append(Path(url.toLocalFile())) or True)
    w.open_source_download_root()
    assert opened == [folder]
    w.settings_download_folder.setText(str(folder / "missing"))
    w.open_default_download_folder()
    assert not (folder / "missing").exists()
    assert not (folder / "sources").exists()
    assert opened == [folder]


def test_unavailable_library_row_remains_in_playlist_and_capture(isolated_ui_window):
    w = isolated_ui_window.window
    track_id = isolated_ui_window.track_ids[0]
    service = LibraryAvailability(w.db)
    path = Path(w.db.get_track(track_id)["path"])
    path.rename(path.with_suffix(".offline"))
    w.manual_queue.append(track_id)
    service.hide(service.snapshot(track_id))
    w.load_library()
    assert w.library_table.visible_track_count() == 17
    assert w.manual_queue == [track_id]
    w.current_view_kind = "custom"
    w.current_playlist_id = w.db.list_playlists()[0]["id"]
    w.load_library([w.db.get_track(track_id)])
    assert w.library_table.visible_track_count() == 1
    assert w.db.get_track(track_id)
    w.current_view_kind = "library"
    service.unhide(service.snapshot(track_id))
    w.load_library()
    assert w.library_table.visible_track_count() == 18


def test_directory_and_staging_files_are_not_play_or_import_candidates(tmp_path, monkeypatch):
    assert not is_track_file(tmp_path)
    assert not is_track_file(None)
    assert not is_track_file("broken\x00file")
    stage = tmp_path / ".MV-Stage-incomplete"
    stage.mkdir()
    (stage / "incomplete.opus").touch()
    visible = tmp_path / "finished.opus"
    visible.touch()
    seen = []
    monkeypatch.setattr(importer, "import_file", lambda db, path, **kw: seen.append(path) or True)
    assert importer.import_folder(object(), tmp_path) == 1
    assert seen == [visible]


@pytest.fixture
def decoder(isolated_ui_window, monkeypatch):
    w = isolated_ui_window.window
    ids = isolated_ui_window.track_ids[:4]
    w.base_playback_context = {"track_ids": list(ids[:3]), "current_track_id": ids[0]}
    w.repeat_mode = "all"
    w.autoplay_enabled = True
    pending = []
    started = []
    loaded = [QUrl()]
    finished = []
    from contextlib import nullcontext
    with monkeypatch.context() as p:
        p.setattr(w, "listening_history", SimpleNamespace(
            prepare_track=lambda *_args, **_kwargs: None,
            finish=finished.append,
            intent=lambda **kwargs: nullcontext(),
        ))
        p.setattr(w.player, "source", lambda: loaded[0])
        p.setattr(w.player, "setSource", lambda url: loaded.__setitem__(0, url))
        p.setattr(w.player, "play", lambda: started.append(w.current_track_id))
        p.setattr(w.player, "error", lambda: QMediaPlayer.Error.NoError)
        p.setattr(app, "QTimer", SimpleNamespace(singleShot=lambda _, ctx, fn: pending.append(fn)))
        assert w.play_track_by_id(ids[0], capture_base_context=False)
        yield w, ids, started, pending, finished


@pytest.mark.parametrize("shuffle", [True, False])
def test_decoder_errors_stop_after_bounded_cycle_and_deliberate_retry(decoder, shuffle):
    w, ids, started, pending, finished = decoder
    w.shuffle_enabled = shuffle
    w.autoplay_enabled = not shuffle
    for _ in range(3):
        w.on_media_error(QMediaPlayer.Error.NoError)
        assert not pending
        w.on_media_status_changed(QMediaPlayer.MediaStatus.InvalidMedia)
        w.on_media_error(QMediaPlayer.Error.FormatError)
        w.on_media_status_changed(QMediaPlayer.EndOfMedia)
        assert len(pending) == 1
        pending.pop()()
    assert sorted(started) == sorted(ids[:3])
    assert finished == ["error"] * 3
    assert not pending
    assert "Playback stopped" in w.statusBar().currentMessage()
    w.toggle_play()
    assert started[-2] == started[-1]
    assert not w._recovery.failed


def test_delayed_callback_does_not_skip_new_selection_or_repeat_same_id(decoder):
    w, ids, started, pending, finished = decoder
    w.manual_queue[:] = [ids[3], ids[3]]
    w.on_media_error(QMediaPlayer.Error.FormatError)
    old = pending.pop()
    assert w.play_track_by_id(ids[0], capture_base_context=False)
    w.on_media_error(QMediaPlayer.Error.FormatError)
    old()
    assert w.manual_queue == [ids[3], ids[3]]
    pending.pop()()
    assert w.manual_queue == [ids[3]]
    w.on_media_error(QMediaPlayer.Error.FormatError)
    pending.pop()()
    assert started == [ids[0], ids[0], ids[3], ids[3]]
    assert w.base_playback_context["current_track_id"] == ids[0]
    w.on_media_status_changed(QMediaPlayer.EndOfMedia)
    assert started[-1] == ids[1]
    assert not w._recovery.failed
    w.on_media_error(QMediaPlayer.Error.FormatError)
    w._recovery.close()
    pending.pop()()
    assert started[-1] == ids[1]


def test_per_run_summary_never_confuses_private_with_download_failure():
    one = SyncResult("complete_with_issues", None, None, imported_count=2, existing_count=12)
    for category in ["download"] * 18 + ["unavailable"] * 9:
        one.add_failure(SyncFailure(None, "private title", "bad", category))
    summary = sync_outcome_summary(MultiSourceSyncResult.from_outcomes(
        [one], selected_source_count=1, started_at=one.started_at))
    assert "2 added or refreshed · 18 could not download · 9 unavailable" in summary
    assert "private title" not in summary
    assert "12 existing files found" in summary


def test_sync_files_show_actual_copy_and_do_not_revive_cleared_failures(isolated_ui_window, monkeypatch):
    w = isolated_ui_window.window
    w.sync_btn_nav.click()
    assert w.pages.currentWidget() is w.sync_page
    track = w.db.get_track(isolated_ui_window.track_ids[0])
    center = w.sync_center
    center.set_source_detail({"id": 1, "failed_count": 7, "unresolved_failure_count": 0},
                             linked_files=[track])
    assert center.detail_metric_labels["failed"].text() == "0"
    item = center.linked_files.item(0)
    assert str(Path(track["path"]).parent) in item.text()
    assert item.data(Qt.ItemDataRole.UserRole) == track["id"]
    calls = []
    monkeypatch.setattr(app.QDesktopServices, "openUrl", lambda url: calls.append(url) or True)
    center.linked_files.itemActivated.emit(item)
    assert calls == [QUrl.fromLocalFile(str(Path(track["path"]).parent))]
    center.append_activity("An <i>untrusted</i> title")
    assert "<i>untrusted</i>" in center.activity_log.toPlainText()
