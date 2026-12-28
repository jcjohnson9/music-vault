from dataclasses import replace
from datetime import date
from threading import Event
from types import SimpleNamespace

import pytest

from music_vault.core import importer
from music_vault.core.db import MusicVaultDB
from music_vault.core.discovery import collections, read_index
from music_vault.core.discovery_store import DiscoveryStore, StaleDiscovery
from music_vault.core.discovery_terms import DiscoveryFilter, Origin, Term, labels
from music_vault.metadata.evidence import normalize_candidate
from music_vault.metadata.materializer import capture_metadata_state
from music_vault.metadata.musicbrainz_enricher import MusicBrainzProvider
from music_vault.metadata.providers import ProviderQuery
from music_vault.metadata.providers.discogs import parse_discogs_release
from music_vault.metadata.service import MetadataAction, MetadataService
from test_accepted_artwork import queue, setup
from test_presentation_art import candidate


@pytest.fixture
def db(tmp_path):
    library = MusicVaultDB(tmp_path / "offline.sqlite3")
    try:
        yield library
    finally:
        library.close()


def tokens(db, track):
    return set(read_index(db.conn).facts[track].tokens())


def test_bounded_native_terms_and_unchanged_metadata_evidence():
    genre = "R&B / Soul"
    assert labels([genre, genre, " Hip-Hop ", "\x00", 42, "a" * 100]) == (genre, "Hip-Hop")
    assert len(labels([str(n) for n in range(80)])) == 24
    assert labels(["ß" * 96, "Name\r\n", "C:/folder", "https://example.invalid"]) == ()
    term = Term("genre", "CAFÉ")
    assert term.token == Term("genre", "Cafe\u0301").token
    assert DiscoveryFilter.decode(DiscoveryFilter("all", (term.token,)).encoded()).choices == (term.token,)
    for malformed in ('[true,"daily",[]]', '[1,"daily",["ab"]]', '[1,"daily",["genre","rock"]]'):
        with pytest.raises(ValueError):
            DiscoveryFilter.decode(malformed)
    value = candidate()
    assert normalize_candidate(value).to_dict() == normalize_candidate(
        replace(value, genres=("Rock",), styles=("New Wave",))
    ).to_dict()
    payload = {"id": 123, "title": "Fixture", "artists": [{"name": "Example"}],
               "tracklist": [{"title": "Synthetic", "position": "1"}],
               "genres": ["R&B", "Electronic"], "styles": ["Punk / Ska", "House"]}
    release = parse_discogs_release(payload, ProviderQuery("Synthetic", "Example"))
    assert release.genres == ("R&B", "Electronic") and release.styles == ("Punk / Ska", "House")


def test_observation_rescan_manual_authority_undo_and_conflicts(db, tmp_path):
    track = db.upsert_track(tmp_path / "one.media", title="One")
    store = DiscoveryStore(db.conn)
    previous = capture_metadata_state(db.conn, track)
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        first = store.observe(track, ["Hip-Hop", "R&B", "HIP HOP"], ["Deep House"])
        assert first and not store.observe(track, ["R&B", "HIP HOP", "Hip-Hop"], ["Deep House"])
    origin = Origin("embedded", Term("style", "Deep House"))
    genre = Term("genre", "Electronic")
    assert tokens(db, track) == {("style", "deep house"), ("genre", "hip hop"),
                                 ("genre", "r&b"), genre.token, ("decade", "")}
    hide = store.mapping(origin, genre, False)
    assert genre.token not in tokens(db, track)
    extra = store.mapping(origin, Term("genre", "Groove"), True)
    assert ("genre", "groove") in tokens(db, track)
    store.undo(hide)
    assert genre.token in tokens(db, track)
    store.undo(extra)
    revision = store.revision()
    veto = store.decide(track, genre, "exclude", expected=revision, request_id="stable")
    assert not store.decide(track, genre, "exclude", expected=revision, request_id="stable")
    with pytest.raises(StaleDiscovery):
        store.decide(track, genre, "include", expected=revision)
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        second = store.observe(track, ["Electronic"], [])
        assert second
    assert tokens(db, track) == {("genre", ""), ("style", ""), ("decade", "")}
    assert db.conn.execute("SELECT COUNT(*) FROM track_facet_observations WHERE active=0").fetchone()[0] == 4
    reset = store.decide(track, genre, None)
    assert genre.token in tokens(db, track)
    with pytest.raises(StaleDiscovery):
        store.undo(veto)
    store.undo(reset)
    store.undo(veto)
    store.undo(second)
    assert ("genre", "r&b") in tokens(db, track)
    assert capture_metadata_state(db.conn, track) == previous
    assert db.conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_importer_preserves_multiple_values_never_uses_uploads(db, tmp_path, monkeypatch):
    tags = {"genre": ["R&B", "Pop"], "style": ["Dance / Soul"], "date": ["2003-07"]}
    audio = SimpleNamespace(tags=tags, info=None)
    monkeypatch.setattr(importer, "MutagenFile", lambda *a, **k: audio)
    monkeypatch.setattr(importer, "extract_embedded_cover", lambda *_: None)
    for i, source in enumerate((None, importer.ImportSourceContext("youtube", "abcdefghijk"))):
        assert importer.import_file(db, tmp_path / f"test{i}.mp3", source)
    a, b = [row[0] for row in db.conn.execute("SELECT id FROM tracks ORDER BY id")]
    assert tokens(db, a) == {("genre", "pop"), ("genre", "r&b"), ("style", "dance / soul"), ("decade", "2000s")}
    assert tokens(db, b) == {("genre", ""), ("style", ""), ("decade", "")}
    store = DiscoveryStore(db.conn)
    store.decide(a, Term("genre", "Pop"), "exclude")
    tags["genre"] = ["Pop", "Electronic"]
    assert importer.import_file(db, tmp_path / "test0.mp3")
    assert tokens(db, a) == {("genre", "electronic"), ("style", "dance / soul"), ("decade", "2000s")}
    with db.conn:
        db.conn.execute("UPDATE tracks SET source_kind='youtube' WHERE id=?", (a,))
    assert tokens(db, a) == {("genre", ""), ("style", ""), ("decade", "")}


def test_atomic_outer_rollback_and_detached_collection(db, tmp_path):
    track = db.upsert_track(tmp_path / "offline", title="Synthetic")
    store = DiscoveryStore(db.conn)
    selection = DiscoveryFilter("all", (("decade", ""), ("style", "Deep House")))
    assert DiscoveryFilter.decode(selection.encoded()) == selection
    db.conn.execute("BEGIN IMMEDIATE")
    store.save("Soft", selection)
    store.observe(track, ["Pop"], ["One"])
    store.decide(track, Term("style", "Deep House"), "include")
    assert db.conn.in_transaction
    db.conn.rollback()
    assert not list(store.saved()) and store.revision() == (0, 0)
    assert not read_index(db.conn).facts[track].terms
    action = store.save("Soft", selection)
    assert list(store.saved()) == [("Soft", selection)]
    assert not store.save("Soft", selection)
    assert not db.list_playlists()
    drop = store.save("Soft", None)
    assert not list(store.saved())
    store.undo(drop)
    store.undo(action)
    assert not list(store.saved())


def test_counts_unknowns_multiple_values_and_daily_order(db, tmp_path):
    tracks = [db.upsert_track(tmp_path / str(i), title=f"Synthetic {i}") for i in range(10)]
    a, b, c = tracks[:3]
    with db.conn:
        db.conn.execute("BEGIN")
        store = DiscoveryStore(db.conn)
        store.observe(a, ("Hip-Hop", "Hip Hop"), ("Alternative Rock",))
        store.observe(b, ("Rock",), ("Punk",))
        store.observe(c, ("Pop",), ("Punk",))
    index = read_index(db.conn)
    filters = DiscoveryFilter("all", (("genre", "ROCK"), ("genre", "Hip Hop"), ("style", "Punk")))
    assert index.select(filters, tracks + tracks) == [b]
    assert index.counts(filters, "genre", tracks) == {("genre", "rock"): 1, ("genre", "pop"): 1}
    assert index.counts(filters, "style", tracks)[("style", "punk")] == 1
    assert index.counts(filters, "style", tracks)[("style", "alternative rock")] == 1
    assert index.counts(DiscoveryFilter(), "genre", tracks)["genre", "hip hop"] == 1
    assert index.select(DiscoveryFilter("all", (("genre", ""),)), tracks) == tracks[3:]
    assert index.select(DiscoveryFilter("all", (("style", "missing"),)), tracks) == []
    day = date(2026, 5, 5)
    first = collections(db.conn, day=day)
    assert first == collections(db.conn, day=day)
    assert first.orders["daily"][0] == tracks[-1] and len(set(first.orders["daily"])) == 10
    assert first.orders["no_recorded_plays"] != collections(db.conn, day=date(2026, 5, 6)).orders["no_recorded_plays"]
    cancel = Event()
    cancel.set()
    with pytest.raises(InterruptedError):
        read_index(db.conn, cancel)


def test_original_vs_edition_lock_and_untrusted_decades(db, tmp_path):
    track = db.upsert_track(tmp_path / "1990.media", title="1992", source_kind="youtube",
                            source_upload_date="2024-10-09", source_video_id="abcdefghijk")
    assert read_index(db.conn).facts[track].musical_date is None
    service = MetadataService(db)
    service.apply_manual_actions(track, {"release_date": MetadataAction.set("2021-08"),
                                         "original_release_date": MetadataAction.set("1979")})
    facts = read_index(db.conn).facts[track]
    assert facts.original.decade == "1970s" and facts.edition.decade == "2020s"
    assert facts.musical_date is facts.original and ("decade", "2020s") not in facts.tokens()
    service.apply_manual_actions(track, {"original_release_date": MetadataAction.clear()})
    assert read_index(db.conn).facts[track].musical_date.reason == "Your edition date"
    with db.conn:
        db.conn.execute("UPDATE tracks SET release_date='not-a-date'")
    assert read_index(db.conn).facts[track].musical_date is None


def test_recording_confirmation_preserves_legacy_fields_and_discovery_undo(db, tmp_path, monkeypatch):
    track = db.upsert_track(tmp_path / "song", title="Test", artist="Singer")
    monkeypatch.setattr(MusicBrainzProvider, "_payload", lambda *_: {"recordings": [{
        "id": "rec-1", "score": 98, "title": "Example", "genres": [{"name": "Jazz"}],
        "tags": [{"name": "ignore this"}], "releases": [{"id": "edition-1", "title": "Example"}],
    }]})
    candidate = MusicBrainzProvider().search("Example", "Singer")[0]
    assert candidate.genres == ("Jazz",)
    service = MetadataService(db)
    service.apply_confirmed_candidate(track, {"title": "Example"}, recording_id="rec-1",
                                      release_id=None, confidence=98, candidate=candidate)
    assert ("genre", "jazz") in tokens(db, track)
    store = DiscoveryStore(db.conn)
    store.decide(track, Term("style", "Trip Hop"), "include")
    assert service.undo_last_change(track).changed
    facts = read_index(db.conn).facts[track]
    assert facts.inactive and facts.terms == (Term("style", "Trip Hop"),)
    assert db.get_track(track)["title"] == "Test"


@pytest.mark.parametrize("compilation", [False, True])
def test_discogs_only_after_accepted_edition_and_version(setup, tmp_path, compilation):
    db, settings, catalogue, _, _, service = setup
    settings["metadata_fill_missing_artwork_enabled"] = False
    catalogue.candidates = (candidate(genres=("Dance", "Pop"), styles=("Deep House",),
                                      is_compilation=compilation, artwork=None),)
    track = queue(db, tmp_path)
    assert not service().process_automatic_queue().failed
    if compilation:
        assert not read_index(db.conn).facts[track].raw
        return
    facts = read_index(db.conn).facts[track]
    assert len(facts.raw) == 3
    assert facts.original.decade == "1990s"
    assert ("genre", "electronic") in facts.tokens()
    with db.conn:
        db.conn.execute("UPDATE tracks SET version_type='remix' WHERE id=?", (track,))
    stale = read_index(db.conn).facts[track]
    assert not stale.terms and not stale.musical_date and stale.inactive
    with db.conn:
        db.conn.execute("UPDATE tracks SET version_type='studio' WHERE id=?", (track,))
    assert MetadataService(db).undo_last_change(track).changed
    assert not read_index(db.conn).facts[track].terms
