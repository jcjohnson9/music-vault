"""Read-only, display-only fallback references; never use these as metadata evidence."""
from __future__ import annotations

from collections.abc import Iterable
import sqlite3


def source_fallbacks(conn: sqlite3.Connection, track_ids: Iterable[int]) -> dict[int, tuple[str, ...]]:
    """Alternates for a broken display choice without opening a file or contacting a provider.

    A manual clear is a real choice; no thumbnail may resurrect it. An accepted
    front may fall back to its own source, not another song on the same album.
    Filter out the current display path in SQL so the common case (one original)
    allocates no per-track objects. Preserve the SQLite parameter limit.
    """
    ids = tuple(dict.fromkeys(int(track) for track in track_ids))
    result: dict[int, list[str]] = {}
    for start in range(0, len(ids), 800):
        group = ids[start:start + 800]
        rows = conn.execute(
            f"""
            SELECT o.track_id, o.value
            FROM track_metadata_observations o JOIN tracks t ON t.id=o.track_id
            WHERE o.field_name='artwork'
              AND o.track_id IN ({','.join('?' for _ in group)})
              AND NULLIF(TRIM(t.cover_path), '') IS NOT NULL
              AND NULLIF(TRIM(o.value), '') IS NOT NULL AND o.value <> t.cover_path
              AND (o.provider='embedded' OR (
                   o.provider IN ('youtube', 'youtube_thumbnail')
                   AND t.source_kind='youtube'
                   AND NULLIF(o.provider_reference, '')=NULLIF(t.source_video_id, '')
              ))
            ORDER BY o.track_id, o.provider!='embedded', o.observed_at DESC, o.id DESC
            """, group,
        )
        for track_id, path in rows:
            values = result.setdefault(track_id, [])
            if len(values) < 8 and path not in values:
                values.append(path)
    return {track: tuple(values) for track, values in result.items()}


def display_references(conn: sqlite3.Connection, track_id: int | None,
                       selected_path: str | None) -> tuple[str, ...]:
    """Selected image first. Consumers validate and decode only as needed."""
    if not selected_path:
        return ()
    current = (str(selected_path),)
    if track_id is None:
        return current
    try:
        return current + source_fallbacks(conn, (track_id,)).get(int(track_id), ())
    except sqlite3.Error:
        # A transient busy database cannot hold up presentation/playback.
        return current
