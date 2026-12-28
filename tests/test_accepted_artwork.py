"""Offline first-acceptance and restart tests: only synthetic catalogue data."""
from dataclasses import replace
import json
from threading import Event

import pytest

from music_vault.core.db import MusicVaultDB
from music_vault.core.runtime_policy import RuntimePolicy
from music_vault.metadata.artwork import MAX_ARTWORK_BYTES
from music_vault.metadata.discogs_artwork import DiscogsArtworkError
from music_vault.metadata.intelligence import MetadataIntelligenceService
from music_vault.metadata.intelligence_schema import MetadataIntelligenceJobStore
from music_vault.metadata.materializer import capture_metadata_state
from music_vault.metadata.service import MetadataAction, MetadataService
from test_batch10_1_acceptance import FakeDiscogs, TokenStore, config, youtube_track
from test_presentation_art import candidate, image, staged


class Catalogue(FakeDiscogs):
    def __init__(self):
        super().__init__((candidate(),))
        self.editions = []
        self.payload = {"id": 202, "master_id": 303,
                        "images": [{"type": "primary", "uri": candidate().artwork.source_url}]}

    def get_release(self, release_id, *, cancel_event):
        self.editions.append(release_id)
        return self.payload


class NoTags:
    def supports(self, *_):
        pytest.fail("Cover processing cannot initiate a tag write")


class FrontStore:
    def __init__(self, tmp_path):
        self.record = staged(tmp_path)
        self.calls = 0
        self.callback = lambda: None

    def stage_accepted_front(self, front, *, accepted_release_id, provider_score):
        self.calls += 1
        assert front.release_id == accepted_release_id == self.record.release_id
        assert provider_score == 97
        self.callback()
        return self.record


@pytest.fixture
def setup(tmp_path):
    db = MusicVaultDB(tmp_path / "catalogue.sqlite3", backup_dir=tmp_path / "backups")
    settings = config(metadata_fill_missing_artwork_enabled=True,
                      metadata_upgrade_source_thumbnails_enabled=True)
    catalogue = Catalogue()
    cache = FrontStore(tmp_path)
    tokens = TokenStore()

    def service():
        return MetadataIntelligenceService(
            db, lambda: settings, runtime_policy=RuntimePolicy(), token_store=tokens,
            discogs_provider_factory=lambda _token: catalogue,
            artwork_store_factory=lambda _token: cache, tag_writer=NoTags(),
        )

    try:
        yield db, settings, catalogue, cache, tokens, service
    finally:
        db.close()


def saved(db, track):
    return db.conn.execute(
        "SELECT * FROM metadata_intelligence_items WHERE track_id=?", (track,),
    ).fetchone()


def queue(db, tmp_path, cover=None, index=1):
    track = youtube_track(db, tmp_path, index=index, cover_path=str(cover) if cover else None)
    MetadataIntelligenceJobStore(db).enqueue_track(track)
    return track


@pytest.mark.parametrize("with_thumbnail", [True, False])
def test_first_pass_commits_identity_then_art_with_independent_history(setup, tmp_path, with_thumbnail):
    db, _settings, catalogue, cache, _tokens, service = setup
    original = image(tmp_path / "original.png", 640, 360, 0xFF112233) if with_thumbnail else None
    track = queue(db, tmp_path, original)
    observed = []

    def while_staging():
        # Independent connection can both see the committed edition and take
        # the writer lock while the front provider is working.
        db.conn.execute("PRAGMA busy_timeout=50")
        db.conn.execute("BEGIN IMMEDIATE")
        try:
            row = saved(db, track)
            assert row["artwork_result"] == "pending_front"
            assert row["state"] in {"applied", "applied_with_gaps"}
            assert row["discogs_release_id"] == db.get_track(track)["discogs_release_id"] == "202"
            assert "i.discogs.com" not in row["field_proposal"]
            assert "source_url" not in row["field_proposal"]
            assert json.loads(row["field_proposal"])["_artwork"]["intent"]["journal"] == row["applied_history_group"]
            observed.append(capture_metadata_state(db.conn, track))
        finally:
            db.conn.rollback()

    cache.callback = while_staging
    result = service().process_automatic_queue()
    assert result.failed == 0 and result.applied == result.artwork_updated == 1
    assert len(observed) == len(catalogue.calls) == 1 and not catalogue.editions
    assert db.get_track(track)["cover_path"] == str(cache.record.path)
    row = saved(db, track)
    assert row["artwork_result"] == ("upgraded_source_thumbnail" if with_thumbnail else "filled")
    proposal = json.loads(row["field_proposal"])
    assert proposal["_presentation_art_history_group"] == row["applied_history_group"]
    assert proposal["_presentation_art_release_witness"] in proposal["_review_previous_applied_history_groups"]
    assert "intent" not in proposal["_artwork"]
    assert MetadataService(db).undo_last_change(track).changed_fields == {"artwork"}
    assert capture_metadata_state(db.conn, track) == observed[0]
    assert MetadataService(db).undo_last_change(track).changed
    assert db.get_track(track)["discogs_release_id"] is None
    assert db.get_track(track)["cover_path"] == (str(original) if original else None)


@pytest.mark.parametrize("setting", [False, "true", 1, None])
def test_valid_unlocked_thumbnail_requires_additional_boolean_consent(setup, tmp_path, setting):
    db, settings, _catalogue, cache, _tokens, service = setup
    if setting is None:
        del settings["metadata_upgrade_source_thumbnails_enabled"]
    else:
        settings["metadata_upgrade_source_thumbnails_enabled"] = setting
    source = image(tmp_path / "source.png")
    track = queue(db, tmp_path, source)
    result = service().process_automatic_queue()
    assert result.applied == 1 and result.artwork_updated == cache.calls == 0
    assert saved(db, track)["artwork_result"] == "preserved_existing"
    settings["metadata_upgrade_source_thumbnails_enabled"] = True
    assert service().process_automatic_queue().artwork_updated == cache.calls == 0
    assert db.get_track(track)["cover_path"] == str(source)


def interrupt(setup, tmp_path, *, source=None, existing=False):
    db, settings, _catalogue, cache, _tokens, service = setup
    if existing:
        settings["metadata_scan_existing_after_setup"] = True
        track = youtube_track(db, tmp_path)
        run = service().analyze_existing_library
    else:
        track = queue(db, tmp_path, source)
        run = service().process_automatic_queue
    cancel = Event()
    cache.callback = cancel.set
    result = run(cancel_event=cancel)
    assert result.failed == result.artwork_updated == 0 and result.applied == cache.calls == 1
    assert saved(db, track)["artwork_result"] == "pending_front"
    assert db.get_track(track)["cover_path"] == (str(source) if source else None)
    cache.callback = lambda: None
    return track


@pytest.mark.parametrize("existing", [False, True])
def test_interrupted_front_recovers_once_without_search_replay_or_text_tags(setup, tmp_path, existing):
    db, settings, catalogue, cache, tokens, service = setup
    track = interrupt(setup, tmp_path, existing=existing)
    old = saved(db, track)
    settings["metadata_writeback_enabled"] = True
    disabled = "metadata_scan_existing_after_setup" if existing else "metadata_discogs_enabled"
    settings[disabled] = False
    assert not service().process_automatic_queue().artwork_updated
    assert tokens.read_count == 1 and not catalogue.editions
    settings[disabled] = True
    result = service().process_automatic_queue()
    assert result.processed == result.failed == 0 and result.artwork_updated == 1
    assert db.get_track(track)["cover_path"] == str(cache.record.path)
    new = saved(db, track)
    for field in ("state", "attempt_count", "completed_at", "file_write_result", "review_reason"):
        assert old[field] == new[field]
    assert old["applied_history_group"] != new["applied_history_group"]
    assert not service().process_automatic_queue().artwork_updated
    assert len(catalogue.calls) == 1 and catalogue.editions == ["202"] and cache.calls == 2


@pytest.mark.parametrize("change", [
    {"id": "204"}, {"master_id": 305}, {"master_id": None},
    {"images": [{"type": "secondary", "uri": candidate().artwork.source_url}]},
])
def test_recovery_never_swaps_edition_family_or_primary_image(setup, tmp_path, change):
    db, _settings, catalogue, cache, _tokens, service = setup
    track = interrupt(setup, tmp_path)
    catalogue.payload.update(change)
    result = service().process_automatic_queue()
    assert catalogue.editions == ["202"] and cache.calls == 1
    assert result.processed == result.artwork_updated == 0
    assert saved(db, track)["artwork_result"] in {"artwork_rejected", "not_available"}
    assert db.get_track(track)["cover_path"] is None


@pytest.mark.parametrize("race", ["locked", "changed", "consent", "undo", "item", "paused", "cancelled"])
def test_changes_during_provider_work_cannot_be_overwritten(setup, tmp_path, race):
    db, settings, _catalogue, cache, _tokens, service = setup
    source = image(tmp_path / "source.png", 640, 360, 0xFFAABBCC)
    track = queue(db, tmp_path, source)
    revised = []

    def edit():
        if race == "locked":
            MetadataService(db).apply_manual_actions(track, {"artwork": MetadataAction.clear()})
        elif race == "changed":
            image(source, color=0xFF778899)
        elif race == "consent":
            settings["metadata_upgrade_source_thumbnails_enabled"] = False
        elif race == "undo":
            MetadataService(db).undo_last_change(track)
        elif race == "item":
            db.conn.execute("UPDATE metadata_intelligence_items SET field_proposal='{}'")
        else:
            db.conn.execute("UPDATE metadata_intelligence_jobs SET status=?", (race,))
        db.conn.commit()
        revised.append(capture_metadata_state(db.conn, track))

    cache.callback = edit
    result = service().process_automatic_queue()
    assert cache.calls == 1 and revised
    assert result.failed == result.artwork_updated == 0
    assert capture_metadata_state(db.conn, track) == revised[0]
    assert saved(db, track)["artwork_result"] not in {"filled", "upgraded_source_thumbnail"}
    service().process_automatic_queue()
    assert cache.calls == 1 and capture_metadata_state(db.conn, track) == revised[0]


@pytest.mark.parametrize("case", ["offline", "too_large", "low_score", "wrong_id", "ambiguous", "legacy"])
def test_rejected_or_unavailable_art_is_not_acquired(setup, tmp_path, case):
    db, _settings, catalogue, cache, _tokens, service = setup
    path = None
    if case == "offline":
        path = tmp_path / "unmounted" / "cover.png"
    elif case == "too_large":
        path = tmp_path / "oversized.png"
        with path.open("wb") as stream:
            stream.truncate(MAX_ARTWORK_BYTES + 1)
    elif case == "low_score":
        catalogue.candidates = (candidate(provider_score=84.99),)
    elif case == "wrong_id":
        catalogue.candidates = (candidate(artwork=replace(candidate().artwork, release_id="203")),)
    elif case == "ambiguous":
        catalogue.candidates = (candidate(reasons=("release_ambiguous",)),)
    track = queue(db, tmp_path, path)
    if case == "legacy":
        db.conn.execute("UPDATE tracks SET discogs_release_id='202',discogs_master_id='303'")
        db.conn.commit()
    result = service().process_automatic_queue()
    assert result.failed == result.artwork_updated == cache.calls == 0
    assert db.get_track(track)["cover_path"] == (str(path) if path else None)
    assert saved(db, track)["artwork_result"] != "filled"


def test_art_error_leaves_metadata_and_retries_bounded_without_provider_detail(setup, tmp_path):
    db, _settings, catalogue, cache, _tokens, service = setup
    track = queue(db, tmp_path)

    def fail():
        raise OSError("provider payload must stay private")

    cache.callback = fail
    for _ in range(6):
        result = service().process_automatic_queue()
        assert result.failed == result.artwork_updated == 0
    assert cache.calls == 3 and catalogue.editions == ["202", "202"]
    row = saved(db, track)
    assert row["artwork_result"] == "artwork_unavailable"
    assert "provider payload" not in row["field_proposal"] and row["last_error"] is None
    assert row["state"] in {"applied", "applied_with_gaps"}
    assert db.get_track(track)["discogs_release_id"] == "202"
    assert db.get_track(track)["cover_path"] is None


@pytest.mark.parametrize("trigger", [
    "SELECT RAISE(ABORT,'synthetic failure')",
    "UPDATE tracks SET cover_path=NULL WHERE id=NEW.track_id",
])
def test_art_item_write_failure_rolls_back_only_art_then_recovers(setup, tmp_path, trigger):
    db, _settings, _catalogue, _cache, _tokens, service = setup
    track = queue(db, tmp_path)
    db.conn.execute(f"""CREATE TRIGGER reject_art_completion AFTER UPDATE ON metadata_intelligence_items
                        WHEN NEW.artwork_result='filled' BEGIN {trigger}; END""")
    db.conn.commit()
    result = service().process_automatic_queue()
    assert result.failed == result.artwork_updated == 0 and result.applied == 1
    assert saved(db, track)["artwork_result"] == "pending_front"
    assert db.get_track(track)["discogs_release_id"] == "202"
    assert db.get_track(track)["cover_path"] is None
    assert db.conn.execute("SELECT COUNT(*) FROM metadata_materializations").fetchone()[0] == 1
    db.conn.execute("DROP TRIGGER reject_art_completion")
    db.conn.commit()
    assert service().process_automatic_queue().artwork_updated == 1


@pytest.mark.parametrize("payload", [b"GIF89a", b"BM", b"II*\x00", b"\x00\x00\x00\x08ftyp"])
def test_unsupported_local_images_are_not_missing_even_with_upgrade_consent(setup, tmp_path, payload):
    db, _settings, _catalogue, cache, _tokens, service = setup
    local = tmp_path / "existing.bin"
    local.write_bytes(payload + bytes(100))
    track = queue(db, tmp_path, local)
    result = service().process_automatic_queue()
    assert not result.failed and cache.calls == result.artwork_updated == 0
    assert db.get_track(track)["cover_path"] == str(local)


def test_busy_private_cache_is_retried_on_next_wake_only(setup, tmp_path):
    db, _settings, catalogue, cache, _tokens, service = setup
    track = queue(db, tmp_path)

    def busy():
        raise DiscogsArtworkError("discogs_artwork_index_busy")

    cache.callback = busy
    assert not service().process_automatic_queue().artwork_updated
    assert saved(db, track)["artwork_result"] == "pending_front"
    assert cache.calls == 1 and not catalogue.editions
    cache.callback = lambda: None
    assert service().process_automatic_queue().artwork_updated == 1
    assert len(catalogue.calls) == 1 and catalogue.editions == ["202"]


def test_malformed_pending_rows_never_starve_real_work_or_request_a_provider(setup, tmp_path):
    db, _settings, catalogue, cache, tokens, service = setup
    from music_vault.metadata.accepted_artwork import _RESUME_LIMIT

    valid = interrupt(setup, tmp_path)
    template = saved(db, valid)
    for index in range(_RESUME_LIMIT):
        track = youtube_track(db, tmp_path, index=index + 2)
        malformed = json.loads(template["field_proposal"])
        del malformed["_artwork"]["intent"]["version"]
        item = MetadataIntelligenceJobStore(db).enqueue_track(track)
        db.conn.execute(
            """UPDATE metadata_intelligence_items SET state=?, artwork_result='pending_front',
               field_proposal=?, updated_at='2000' WHERE id=?""",
            (template["state"], json.dumps(malformed), item.id),
        )
    db.conn.commit()
    assert service().process_automatic_queue().artwork_updated == 0
    assert tokens.read_count == 1 and cache.calls == 1 and not catalogue.editions
    assert service().process_automatic_queue().artwork_updated == 1
    assert tokens.read_count == 2 and catalogue.editions == ["202"]
    assert saved(db, valid)["artwork_result"] == "filled"


@pytest.mark.parametrize("policy", [
    RuntimePolicy(acceptance_no_network=True), RuntimePolicy(acceptance_no_secrets=True),
    RuntimePolicy(migration_performed=True),
])
def test_resume_runtime_policy_blocks_even_token_reads(setup, tmp_path, policy):
    db, _settings, catalogue, cache, tokens, service = setup
    track = interrupt(setup, tmp_path)
    before = saved(db, track)
    request = service()
    request.runtime_policy = policy
    assert not request.process_automatic_queue().artwork_updated
    assert tokens.read_count == 1 and cache.calls == 1 and not catalogue.editions
    assert saved(db, track) == before
