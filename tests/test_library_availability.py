from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import stat
import wave

import pytest

from music_vault.core import library_availability as availability
from music_vault.core.db import MusicVaultDB
from music_vault.core.library_availability import AvailabilityError, LibraryAvailability
from music_vault.core.listening_store import ListeningStore
from music_vault.core.media_quality_schema import upsert_track_media_quality
from music_vault.core.playlist_membership import PlaylistMembershipService
from music_vault.core.sync_sources import SyncSourceService


@pytest.fixture
def db(tmp_path):
    database = MusicVaultDB(tmp_path / "library.sqlite3")
    yield database
    database.close()


def recording(path, duration=1):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 8000, 0, "NONE", "none"))
        stream.writeframes(b"\0\0" * (duration * 8000))
    return path


def dump(db):
    return list(db.conn.iterdump())


def test_review_distinguishes_absent_parent_and_leaf_without_opening_media(db, tmp_path, monkeypatch):
    missing = db.upsert_track(tmp_path / "absent.wav")
    offline = db.upsert_track(tmp_path / "old-drive/absent.wav")
    available = db.upsert_track(recording(tmp_path / "present.wav"))
    before = dump(db)
    service = LibraryAvailability(db)
    with monkeypatch.context() as patch:
        patch.setattr(availability, "inspect_audio_file", lambda *_: pytest.fail("Unexpected inspection"))
        patch.setattr(Path, "open", lambda *_: pytest.fail("Unexpected media read"))
        rows = service.scan()
    assert [(row.track_id, row.state) for row in rows] == [
        (missing, "missing"), (offline, "offline"), (available, "available")
    ]
    for row in rows[1:]:
        with pytest.raises(AvailabilityError):
            service.hide(row)
    assert dump(db) == before


@pytest.mark.parametrize("issue", ["denied", "reparse", "offline", "remote", "link"])
def test_inaccessible_parent_never_allows_hiding(db, tmp_path, monkeypatch, issue):
    path = tmp_path / "media/absent.wav"
    path.parent.mkdir()
    service = LibraryAvailability(db)
    item = service.snapshot(db.upsert_track(path))
    assert item.state == "missing"
    original = Path.lstat

    def changed(target):
        if target != path.parent:
            return original(target)
        if issue == "denied":
            raise PermissionError()
        if issue == "link":
            return SimpleNamespace(st_mode=stat.S_IFLNK)
        return SimpleNamespace(
            st_mode=stat.S_IFDIR,
            st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            if issue == "reparse" else stat.FILE_ATTRIBUTE_OFFLINE,
        )

    if issue == "remote":
        monkeypatch.setattr(availability, "_local_drive", lambda *_: False)
    else:
        monkeypatch.setattr(Path, "lstat", changed)
    assert service.scan()[0].state == {
        "denied": "unreadable", "reparse": "unsafe", "offline": "offline",
        "remote": "offline", "link": "unsafe",
    }[issue]
    with pytest.raises(AvailabilityError):
        service.hide(item)
    assert not service.hidden_track_ids()


@pytest.mark.parametrize("path", ["relative/file.wav", "../file.wav", "//host/share/file.wav"])
def test_nonlocal_or_ambiguous_paths_are_not_probed(path, monkeypatch):
    monkeypatch.setattr(Path, "lstat", lambda *_: pytest.fail("Unexpected filesystem access"))
    assert availability._probe(Path(path)) == "unsafe"


def test_visibility_is_explicit_reversible_and_path_scoped(db, tmp_path):
    service = LibraryAvailability(db)
    path = tmp_path / "absent.wav"
    track = db.upsert_track(path, title="Fixture")
    db.add_track_to_playlist(db.create_playlist("Test"), track)
    before = dump(db)
    hidden = service.hide(service.snapshot(track))
    assert hidden.hidden and service.hidden_track_ids() == {track}
    assert LibraryAvailability(db).scan() == (hidden,)
    assert db.get_track(track)["title"] == "Fixture"
    recording(path)
    assert service.unhide(hidden).state == "available"
    assert not service.hidden_track_ids()
    assert dump(db) == before
    other = service.hide(service.snapshot(db.upsert_track(tmp_path / "other.wav")))
    with db.conn:
        db.conn.execute("UPDATE tracks SET path=? WHERE id=?", (str(tmp_path / "changed.wav"), other.track_id))
    assert not service.hidden_track_ids()
    with pytest.raises(AvailabilityError, match="changed"):
        service.unhide(other)


def test_hidden_selection_rolls_back_if_any_path_returns(db, tmp_path):
    service = LibraryAvailability(db)
    db.upsert_track(tmp_path / "one.wav")
    db.upsert_track(tmp_path / "two.wav")
    batch = service.scan()
    before = dump(db)
    recording(tmp_path / "two.wav")
    with pytest.raises(AvailabilityError):
        service.hide_many(batch)
    assert dump(db) == before
    assert not db.conn.in_transaction


def test_caller_transaction_is_not_committed_or_rolled_back(db, tmp_path):
    service = LibraryAvailability(db)
    item = service.snapshot(db.upsert_track(tmp_path / "one.wav"))
    db.conn.execute("INSERT INTO app_meta VALUES ('other_pending','value')")
    with pytest.raises(AvailabilityError, match="current database operation"):
        service.hide(item)
    assert db.conn.in_transaction
    assert db.conn.execute("SELECT value FROM app_meta WHERE key='other_pending'").fetchone()[0] == "value"
    db.conn.rollback()


def test_relink_preserves_every_table_and_media_except_path_and_explicit_unhide(db, tmp_path):
    original = tmp_path / "Test [abcdefghijk].wav"
    track = db.upsert_track(original, title="Test", artist="Fixture", source_kind="youtube",
                            source_video_id="abcdefghijk", duration_seconds=1)
    playlist = db.create_playlist("Managed and manual")
    db.add_track_to_playlist(playlist, track)
    source = SyncSourceService(db).create_source(
        "PLsyntheticCheck", destination_kind="playlist", destination_playlist_id=playlist,
    )
    PlaylistMembershipService(db).set_source_origins(source.id, playlist, [(track, 0)])
    ListeningStore(db.conn).set_favorite(track, True)
    with db.conn:
        db.conn.execute("""
            INSERT INTO listening_events(event_id, run_id, track_id, recorded_track_id,
              title_at_start, artist_at_start, album_at_start, started_at, last_observed_at,
              listened_ms, playback_origin, update_sequence)
            VALUES ('event', 'run', ?, ?, 'Test', 'Fixture', '', '2026-01-01', '2026-01-01', 0, 'manual', 1)
        """, (track, track))
        db.conn.execute("""
            INSERT INTO sync_source_items(source_id,source_item_id,video_id,source_position,
              availability_status,track_id,first_seen_at,last_seen_at,created_at,updated_at)
            VALUES (?, 'item','abcdefghijk',0,'available',?, '1','1','1','1')
        """, (source.id, track))
    moved = recording(tmp_path / "new" / original.name)
    before_file = (moved.read_bytes(), moved.stat().st_mtime_ns)
    before = dump(db)
    service = LibraryAvailability(db)
    hidden = service.hide(service.snapshot(track))
    result = service.relink(hidden, moved)
    assert not result.hidden and result.state == "available" and result.track_id == track
    assert result == service.snapshot(track)
    assert dump(db) == [
        line.replace(str(original), str(moved)) if line.startswith('INSERT INTO "tracks"') else line
        for line in before
    ]
    assert not db.conn.execute("PRAGMA foreign_key_check").fetchall()
    assert (moved.read_bytes(), moved.stat().st_mtime_ns) == before_file


def test_local_rename_requires_confirmation(db, tmp_path):
    service = LibraryAvailability(db)
    item = service.snapshot(db.upsert_track(tmp_path / "old.wav"))
    target = recording(tmp_path / "new.wav")
    with pytest.raises(AvailabilityError, match="Confirm"):
        service.relink(item, target)
    assert service.relink(item, target, confirm_renamed=True).path == str(target)


def test_legacy_source_claim_cannot_take_another_canonical_recording(db, tmp_path):
    canonical = db.upsert_track(tmp_path / "one.wav", source_kind="youtube",
                                source_video_id="abcdefghijk")
    legacy = db.upsert_track(tmp_path / "two.wav")
    with db.conn:
        db.conn.execute("UPDATE tracks SET source_kind='youtube',source_video_id=? WHERE id=?",
                        ("abcdefghijk", legacy))
    target = recording(tmp_path / "new/track [abcdefghijk].wav")
    service = LibraryAvailability(db)
    before = dump(db)
    with pytest.raises(AvailabilityError, match="source ID"):
        service.relink(service.snapshot(legacy), target, confirm_renamed=True)
    assert canonical != legacy and dump(db) == before


def test_disallow_hard_links_and_redirected_candidates_before_read(db, tmp_path, monkeypatch):
    service = LibraryAvailability(db)
    item = service.snapshot(db.upsert_track(tmp_path / "original.wav"))
    target = recording(tmp_path / "new/original.wav")
    original_stat = Path.lstat
    with monkeypatch.context() as patch:
        patch.setattr(availability, "inspect_audio_file", lambda *_: pytest.fail("Unexpected inspection"))
        patch.setattr(Path, "lstat", lambda p: SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=2)
                      if p == target else original_stat(p))
        with pytest.raises(AvailabilityError, match="hard links"):
            service.relink(item, target)
    with monkeypatch.context() as patch:
        original_resolve = Path.resolve
        patch.setattr(Path, "resolve", lambda p, **kwargs: tmp_path / "other.wav" if p == target
                      else original_resolve(p, **kwargs))
        with pytest.raises(AvailabilityError, match="aliases"):
            service.relink(item, target)


@pytest.mark.parametrize("extension", [".webm", ".m4a"])
def test_unverified_container_never_runs_a_probe(db, tmp_path, monkeypatch, extension):
    service = LibraryAvailability(db)
    item = service.snapshot(db.upsert_track(tmp_path / ("old" + extension)))
    target = recording(tmp_path / "new" / ("old" + extension))
    monkeypatch.setattr(availability, "inspect_audio_file", lambda *a, **kw: pytest.fail("Unexpected probe"))
    with pytest.raises(AvailabilityError, match="ffprobe"):
        service.relink(item, target)
    service.ffprobe_path = tmp_path / "synthetic-probe"
    with pytest.raises(AvailabilityError, match="not WebM|not M4A"):
        service.relink(item, target)


@pytest.mark.parametrize("extension", [".webm", ".m4a"])
def test_relink_verified_cover_not_video_and_matching_stored_codec(db, tmp_path, monkeypatch, extension):
    probe = tmp_path / "synthetic-probe"
    probe.touch()
    service = LibraryAvailability(db, ffprobe_path=probe)
    item = service.snapshot(db.upsert_track(tmp_path / ("old" + extension)))
    target = tmp_path / "new" / ("old" + extension)
    target.parent.mkdir()
    target.write_bytes(b"\x1a\x45\xdf\xa3" if extension == ".webm" else b"\x00\x00\x00\x18ftypM4A ")
    codec = "opus" if extension == ".webm" else "aac"
    streams = [{"codec_type": "audio", "codec_name": codec}, {"codec_type": "video"}]
    with db.conn:
        upsert_track_media_quality(db.conn, item.track_id, acquisition_profile="best_original",
                                   inspection_state="inspected", transformation_kind="none",
                                   provenance="fixture", stored_codec=codec)

    def inspect(command, **kwargs):
        assert command[1:4] == ["-protocol_whitelist", "file", "-f"]
        assert command[4] == ("mov" if extension == ".m4a" else "matroska")
        assert not kwargs["shell"] and kwargs["timeout"] <= 10
        return SimpleNamespace(returncode=0, stdout=json.dumps({"streams": streams, "format": {"duration": "1"}}))

    monkeypatch.setattr(availability, "subprocess", SimpleNamespace(run=inspect))
    before = dump(db)
    with pytest.raises(AvailabilityError, match="one readable"):
        service.relink(item, target)
    streams[1]["disposition"] = {"attached_pic": 1}
    streams[0]["codec_name"] = "mp3"
    with pytest.raises(AvailabilityError, match="differs"):
        service.relink(item, target)
    assert dump(db) == before
    streams[0]["codec_name"] = codec
    assert service.relink(item, target).state == "available"


def test_unverified_video_count_is_not_audio_only(db, tmp_path, monkeypatch):
    service = LibraryAvailability(db, ffprobe_path=tmp_path / "synthetic-probe")
    item = service.snapshot(db.upsert_track(tmp_path / "old.m4a"))
    target = tmp_path / "new/old.m4a"
    target.parent.mkdir()
    target.write_bytes(b"\x00\x00\x00\x18ftypM4A ")
    monkeypatch.setattr(availability, "inspect_audio_file", lambda *a, **kw: SimpleNamespace(
        duration_seconds=1, audio_stream_count=1, video_stream_count=None, codec="aac"
    ))
    with pytest.raises(AvailabilityError, match="one readable"):
        service.relink(item, target)


def test_rejects_renamed_container_and_staging_directory(db, tmp_path):
    service = LibraryAvailability(db)
    item = service.snapshot(db.upsert_track(tmp_path / "old.mp3"))
    target = recording(tmp_path / "new/old.mp3")
    with pytest.raises(AvailabilityError, match="verified"):
        service.relink(item, target)
    target = recording(tmp_path / ".mv-stage-fixture/old.mp3")
    with pytest.raises(AvailabilityError, match="temporary download"):
        service.relink(item, target)


@pytest.mark.parametrize("failure", [
    "duplicate", "fake_audio", "changed_track", "changed_file", "missing",
    "duration", "bad_extension", "youtube_id", "youtube_no_id", "link",
])
def test_relink_refusals_make_no_changes(db, tmp_path, monkeypatch, failure):
    service = LibraryAvailability(db)
    path = tmp_path / "track.wav"
    params = {}
    if failure.startswith("youtube"):
        params = dict(source_kind="youtube", source_video_id="abcdefghijk")
    item = service.snapshot(db.upsert_track(path, duration_seconds=1, **params))
    target = recording(tmp_path / "new" / path.name)
    if failure == "duplicate":
        db.upsert_track(target)
    elif failure == "fake_audio":
        target.write_bytes(b"this is not audio")
    elif failure == "changed_track":
        with db.conn:
            db.conn.execute("UPDATE tracks SET path=? WHERE id=?", (str(tmp_path / "different.wav"), item.track_id))
    elif failure == "changed_file":
        original = availability.inspect_audio_file

        def changed(*args, **kwargs):
            inspection = original(*args, **kwargs)
            recording(target, duration=2)
            return inspection

        monkeypatch.setattr(availability, "inspect_audio_file", changed)
    elif failure == "missing":
        target = tmp_path / "new/missing.wav"
    elif failure == "duration":
        recording(target, duration=8)
    elif failure == "bad_extension":
        target = recording(tmp_path / "new/bad.exe")
    elif failure == "youtube_id":
        target = recording(tmp_path / "new/other [lmnopqrstuv].wav")
    elif failure == "link":
        original_stat = Path.lstat
        monkeypatch.setattr(Path, "lstat", lambda p: SimpleNamespace(st_mode=stat.S_IFLNK)
                            if p == target else original_stat(p))
    before = dump(db)
    with pytest.raises(AvailabilityError):
        service.relink(item, target, confirm_renamed=True)
    assert dump(db) == before and not db.conn.in_transaction
