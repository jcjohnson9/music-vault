"""Only local playlist memberships. No providers, database startup or writes."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, replace
import math
from pathlib import Path
import re
import sqlite3

from music_vault.core.library_availability import hidden_track_ids
from music_vault.metadata.display_sources import source_fallbacks


class SelectionError(ValueError):
    """Messages suitable for display without disclosing paths or identifiers."""


@dataclass(frozen=True)
class Playlist:
    source: bool
    number: int
    name: str
    count: int

    @property
    def key(self) -> str:
        return ("s" if self.source else "p") + str(self.number)


@dataclass(frozen=True, repr=False)
class Song:
    number: int
    title: str
    artist: str
    album: str
    duration_ms: int
    path: Path
    cover: Path | None
    alternates: tuple[Path, ...] = ()


@dataclass(frozen=True, repr=False)
class Selection:
    playlists: tuple[tuple[Playlist, tuple[int, ...]], ...]
    songs: dict[int, Song]


def _label(value, fallback: str = "") -> str:
    text = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(value or "")).split())
    if re.search(r"(?:[a-zA-Z]:[\\/]|^/|\\{2}|://)", text):
        return fallback
    return text[:256] or fallback


def _duration(value) -> int:
    try:
        number = float(value)
        if math.isfinite(number) and 0 < number <= 7 * 86400:
            return round(number * 1000)
    except (ValueError, TypeError, OverflowError):
        pass
    return 0


def available_playlists(conn: sqlite3.Connection) -> tuple[Playlist, ...]:
    """Counts use the same canonical item semantics as the Sync Center."""
    local = conn.execute("""
        SELECT p.id, p.name, COUNT(pt.track_id)
        FROM playlists p LEFT JOIN playlist_tracks pt ON p.id=pt.playlist_id
        GROUP BY p.id ORDER BY p.name COLLATE NOCASE, p.id
    """)
    sources = conn.execute("""
        SELECT s.id, COALESCE(NULLIF(trim(s.label), ''), s.remote_title),
               COUNT(DISTINCT i.track_id)
        FROM sync_sources s LEFT JOIN sync_source_items i
          ON s.id=i.source_id AND i.removed_at IS NULL
        WHERE s.archived_at IS NULL
        GROUP BY s.id ORDER BY s.sort_order, s.id
    """)
    return tuple(
        Playlist(source, number, _label(name, "Source" if source else "Playlist"), count)
        for source, rows in ((False, local), (True, sources))
        for number, name, count in rows
    )


def _rows(conn: sqlite3.Connection, playlist: Playlist):
    fields = "t.id, t.title, t.artist, t.album, t.duration_seconds, t.path, t.cover_path"
    if playlist.source:
        sql = f"""
            SELECT {fields} FROM sync_source_items i JOIN tracks t ON i.track_id=t.id
            WHERE i.source_id=? AND i.removed_at IS NULL
            GROUP BY t.id ORDER BY MIN(i.source_position), t.id
        """
    else:
        sql = f"""
            SELECT {fields} FROM playlist_tracks pt JOIN tracks t ON pt.track_id=t.id
            WHERE pt.playlist_id=?
            ORDER BY pt.position, t.artist COLLATE NOCASE, t.title COLLATE NOCASE
        """
    return conn.execute(sql, (playlist.number,))


def snapshot(db_path: Path, requested: tuple[Playlist, ...]) -> Selection:
    """Release SQLite's read lock before doing any file hashing or network I/O."""
    if not 1 <= len(requested) <= 100 or len(set(p.key for p in requested)) != len(requested):
        raise SelectionError("Choose between 1 and 100 different playlists.")
    if sum(p.count for p in requested) > 50000:
        raise SelectionError("Choose fewer playlists (up to 50,000 entries at a time).")
    songs: dict[int, Song] = {}
    playlists = []
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("BEGIN")
        current = set(available_playlists(conn))
        hidden = hidden_track_ids(conn)
        for playlist in requested:
            if playlist not in current or not playlist.count:
                raise SelectionError("A playlist changed or is empty. Reopen Send to Android.")
            order = []
            for number, title, artist, album, seconds, path, cover in _rows(conn, playlist):
                if number in hidden:
                    continue
                order.append(number)
                if number not in songs:
                    songs[number] = Song(
                        number, _label(title, "Untitled"), _label(artist), _label(album),
                        _duration(seconds), Path(path), Path(cover) if cover else None,
                    )
            playlists.append((playlist, tuple(order)))
        # Same narrow fallback as the dock: an observation from this track
        # only. A deliberately cleared image stays clear.
        for number, paths in source_fallbacks(conn, songs).items():
            songs[number] = replace(songs[number], alternates=tuple(map(Path, paths)))
    if len(songs) > 10000:
        raise SelectionError("Transfer up to 10,000 songs at a time.")
    return Selection(tuple(playlists), songs)
