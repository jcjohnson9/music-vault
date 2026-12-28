"""Offline browser reads, pin authority and cache ownership boundaries."""
import json
import threading

import pytest
from PySide6.QtTest import QTest

from music_vault.metadata.artist_images import (
    ArtistIdentity, ArtistImageCache, ArtistImageService, ArtistImageStatus,
    StalePortraitSelection,
)
from test_portrait_selection import payload, portrait


@pytest.fixture
def local(tmp_path):
    cache = ArtistImageCache(tmp_path / "portraits")
    artist = ArtistIdentity.from_display_name("Local subject", canonical_artist_id=8)
    return cache, artist, cache.store(portrait(artist))


def test_clear_owns_only_referenced_content(local):
    cache, _, stored = local
    others = [cache.files_dir / ("a" * 64 + ".png"), cache.files_dir / ".upload.tmp",
              cache.root / "notes.txt", cache.files_dir / "probe"]
    for path in others:
        path.write_bytes(b"unrelated")
    assert cache.statistics()["file_count"] == 1
    cache.clear()
    assert not stored.cache_file.exists()
    assert all(path.read_bytes() == b"unrelated" for path in others)
    assert cache.statistics() == {"file_count": 0, "entry_count": 0, "total_bytes": 0}


@pytest.mark.parametrize("damage", ["invalid", "schema", "pin", "undo"])
def test_unreadable_index_cannot_be_replaced_or_start_a_lookup(local, damage):
    cache, artist, stored = local
    doc = json.loads(cache.index_path.read_bytes())
    record = next(iter(doc["entries"].values()))
    if damage == "schema":
        doc["schema_version"] = 9876
    if damage == "pin":
        record["pin_override"] = "yes"
    if damage == "undo":
        record["previous_selection"] = ["unknown"]
    before = b"{" if damage == "invalid" else json.dumps(doc).encode()
    cache.index_path.write_bytes(before)
    reopened = ArtistImageCache(cache.root)
    service = ArtistImageService(None, reopened, provider_factory=lambda: pytest.fail("provider was created"))
    try:
        result = service._resolve_job(artist, force=True, network_enabled=True,
                                      cancel_event=threading.Event(), generation=0)
        assert result.status == ArtistImageStatus.UNAVAILABLE and reopened.index_unavailable
        with pytest.raises(OSError):
            reopened.clear()
        with pytest.raises(OSError):
            reopened.store(portrait(artist, "green"))
    finally:
        service.shutdown()
    assert cache.index_path.read_bytes() == before and stored.cache_file.is_file()


def test_stale_cache_cannot_clear_or_replace_new_pin(local):
    cache, artist, stored = local
    stale = ArtistImageCache(cache.root)
    assert stale.lookup(artist).resolved
    cache.set_pinned(artist, True, expected_revision=cache.selection(artist).revision)
    before = cache.index_path.read_bytes()
    with pytest.raises(StalePortraitSelection):
        stale.clear()
    with pytest.raises(StalePortraitSelection):
        stale.store(portrait(artist, "blue"), replace_existing=True)
    assert cache.index_path.read_bytes() == before and stored.cache_file.is_file()
    assert ArtistImageCache(cache.root).lookup(artist).pinned


def test_substitution_with_valid_image_fails_closed_and_keeps_pin(local):
    cache, artist, stored = local
    cache.set_pinned(artist, True, expected_revision=cache.selection(artist).revision)
    before = cache.index_path.read_bytes()
    stored.cache_file.write_bytes(payload("green"))
    actual = cache.lookup(artist)
    assert actual.pinned and not actual.resolved and not actual.cache_file
    assert cache.index_path.read_bytes() == before and stored.cache_file.exists()


def test_substituted_file_is_not_deleted_during_cache_repair(local):
    cache, artist, stored = local
    replacement = payload("green")
    stored.cache_file.write_bytes(replacement)
    assert cache.lookup(artist) is None
    assert stored.cache_file.read_bytes() == replacement


def test_repair_cannot_overwrite_an_existing_backup(local, tmp_path):
    cache, artist, _ = local
    new = ArtistIdentity.from_display_name("Local subject", canonical_artist_id=9)
    backup = tmp_path / "existing.json"
    backup.write_bytes(b"prior backup")
    original = cache.index_path.read_bytes()
    with pytest.raises(OSError, match="portrait_backup"):
        cache.repair_index({new: (artist,)}, backup_path=backup)
    assert backup.read_bytes() == b"prior backup"
    assert cache.index_path.read_bytes() == original


def test_cached_read_decodes_off_thread_and_delivers_on_gui(local, monkeypatch, qapp):
    cache, artist, stored = local
    readers, deliveries = [], []
    read = cache._read_portrait

    def observe(*args):
        readers.append(threading.get_ident())
        return read(*args)

    monkeypatch.setattr(cache, "_read_portrait", observe)
    service = ArtistImageService(None, cache, provider_factory=lambda: pytest.fail("provider was created"))
    gui = threading.get_ident()
    try:
        service.read_cached(artist, lambda value: deliveries.append((threading.get_ident(), value.cache_file)))
        for _ in range(300):
            if deliveries:
                break
            QTest.qWait(10)
        assert readers and gui not in readers
        assert deliveries == [(gui, stored.cache_file)]
    finally:
        service.shutdown()


def test_missing_only_and_queued_read_never_refresh_a_new_choice(local, monkeypatch):
    cache, artist, stored = local
    service = ArtistImageService(None, cache, provider_factory=lambda: pytest.fail("provider was created"))
    options = dict(force=True, network_enabled=True, cancel_event=threading.Event(), generation=0)
    try:
        assert service._resolve_job(artist, missing_only=True, **options).cache_file == stored.cache_file
        stamp = cache.revision_token(artist)
        original = cache.selection

        def selection_after_clear(identity):
            monkeypatch.setattr(cache, "selection", original)
            cache.clear()
            return original(identity)

        monkeypatch.setattr(cache, "selection", selection_after_clear)
        _, result = service._queued_lookup(artist, stamp, **options)
        assert not result.resolved and cache.lookup(artist) is None
    finally:
        service.shutdown()
