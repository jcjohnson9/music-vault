"""Local search projection: canonical navigation, no media or artwork I/O."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
from threading import Event

from .discovery import read_index
from .discovery_terms import DiscoveryFilter, key as term_key
from .library_availability import hidden_track_ids
from .library_browser import (
    AlbumSummary, ArtistSummary, open_readonly_database,
    query_album_summaries, query_artist_summaries,
)
from .navigation import Route
from .quick_search import LocalSearchIndex, SearchEntity


DESTINATIONS = {
    "library": "Library", "albums": "Albums", "artists": "Artists",
    "recent": "Recently Added", "downloaded": "Downloaded",
    "liked": "Liked Tracks", "recently_played": "Recently Played", "rediscover": "Rediscover",
    "sync": "Sync Center", "settings": "Settings",
}
_ACTIONS = (
    ("play_pause", "Play / pause"), ("next", "Next track"), ("previous", "Previous track"),
    ("queue", "Open queue"), ("party", "Toggle Party Mode"), ("history", "Listening history"),
)


def library_stamp(db) -> tuple[int, int]:
    """Compare data_version only on the original connection, never across workers."""
    conn = db.conn
    if conn.in_transaction:
        raise sqlite3.OperationalError("Library update pending")
    # Exclusive writers mustn't stall typing or playback for the normal
    # five-second timeout. Do not process GUI events inside this guard.
    timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    try:
        conn.execute("PRAGMA busy_timeout=0")
        external = conn.execute("PRAGMA data_version").fetchone()[0]
    finally:
        conn.execute(f"PRAGMA busy_timeout={int(timeout)}")
    listening = getattr(db, "listening", None)
    return conn.total_changes - getattr(listening, "write_count", 0), external


@dataclass(frozen=True, slots=True)
class SearchCatalog:
    index: LocalSearchIndex
    albums: tuple[AlbumSummary, ...]
    artists: tuple[ArtistSummary, ...]


def load_search_catalog(db_path: Path, cancelled: Event) -> SearchCatalog:
    """Read one committed snapshot. Release the reader before indexing text."""
    with open_readonly_database(db_path, timeout=1) as conn:
        conn.set_progress_handler(cancelled.is_set, 1000)
        conn.execute("BEGIN")
        tracks = conn.execute("""
            SELECT id, title, artist, album, CASE WHEN title IS NULL OR title = ''
                THEN path END AS fallback_path FROM tracks
            ORDER BY artist COLLATE NOCASE, album COLLATE NOCASE, title COLLATE NOCASE
        """).fetchall()
        albums = query_album_summaries(conn, include_covers=False)
        artists = query_artist_summaries(conn)
        playlists = conn.execute("SELECT id, name FROM playlists ORDER BY name COLLATE NOCASE").fetchall()
        discovery = read_index(conn, cancelled)
        hidden = hidden_track_ids(conn)

    def entities():
        for track_id, title, artist, album, path in tracks:
            yield SearchEntity(
                "track", str(track_id), title or Path(path).stem,
                " · ".join(filter(None, (artist, album))), track_id=track_id,
                aliases=discovery.facts[track_id].aliases() if track_id not in hidden else (),
            )
        for item in albums:
            route = Route("album_tracks", entity_key=item.key, label=item.album_title)
            yield SearchEntity("album", item.browser_key, item.album_title, item.album_artist, payload=route)
        for item in artists:
            route = Route("artist_tracks", entity_key=item.key, label=item.display_name)
            yield SearchEntity("artist", item.browser_key, item.display_name, f"{item.track_count} tracks", payload=route)
        for playlist_id, name in playlists:
            route = Route("custom", playlist_id, label=name)
            yield SearchEntity("playlist", str(playlist_id), name, "Playlist", payload=route)
        for kind, label in DESTINATIONS.items():
            yield SearchEntity("action", kind, label, "Open view", payload=Route(kind, label=label))
        for token, tracks_in_group in discovery.postings.items():
            kind, word = token
            selection = DiscoveryFilter("all", (token,))
            label = discovery.label(token)
            count = len(tracks_in_group - hidden)
            if not count:
                continue
            yield SearchEntity(
                "discovery", f"{kind}:{word}", label,
                f"{kind.title()} · {count} {'track' if count == 1 else 'tracks'}",
                payload=Route("rediscover", entity_key=selection, section="all", label=label),
                aliases=(f"{kind} {label}",),
            )
        for name, selection in discovery.saved:
            yield SearchEntity(
                "discovery", "saved:" + term_key(name), name, "Saved filter",
                payload=Route("rediscover", entity_key=selection, section=selection.shelf, label=name),
            )
        for key, label in _ACTIONS:
            yield SearchEntity("action", key, label, "Playback action")
        yield SearchEntity("action", "android", "Send to Android", "Phone sync · offline playlists")

    def active_entities():
        # Closing the dialog can also stop CPU work after SQLite has closed.
        for entity in entities():
            if cancelled.is_set():
                raise InterruptedError
            yield entity

    return SearchCatalog(LocalSearchIndex(active_entities()), albums, artists)
