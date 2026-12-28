
from __future__ import annotations

import base64
import hashlib
import os
import stat
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from mutagen import File as MutagenFile, MutagenError
from mutagen.id3 import ID3, ID3NoHeaderError
from mutagen.flac import Picture
from music_vault.metadata.artwork import ArtworkError, local_artwork_condition, store_art_bytes
from music_vault.metadata.display_decoder import read_artwork
from .library_availability import _probe

from .audio_inspection import is_verified_audio_only_webm
from .ffmpeg import discover_ffmpeg
from .paths import covers_dir
from .safety import normalize_source_upload_date
from .discovery_terms import labels
from music_vault.metadata.service import MetadataService
from music_vault.metadata.intelligence_schema import MetadataIntelligenceJobStore
from music_vault.metadata.artist_credits import seed_existing_artist_credits


AUDIO_EXTENSIONS = {
    ".mp3",
    ".m4a",
    ".flac",
    ".wav",
    ".ogg",
    ".opus",
    ".aac",
    ".webm",
}


@dataclass(frozen=True)
class ImportSourceContext:
    source_kind: str
    source_video_id: str | None = None
    source_upload_date: str | None = None
    private_cover_path: str | None = None
    ffprobe_path: str | Path | None = field(
        default=None,
        compare=False,
        repr=False,
    )


def _clean_text(value) -> str | None:
    if value is None:
        return None

    if isinstance(value, (list, tuple)):
        if not value:
            return None
        value = value[0]

    value = str(value).strip()

    return value or None


def _first_tag(tags, *names: str) -> str | None:
    if not tags:
        return None

    for name in names:
        value = tags.get(name)

        if value:
            return _clean_text(value)

    return None


def read_audio_metadata(path: str | Path) -> dict:
    path = Path(path)

    audio = MutagenFile(str(path), easy=True)

    if not audio:
        return {
            "title": path.stem,
            "artist": None,
            "album": None,
            "album_artist": None,
            "release_date": None,
            "year": None,
            "duration_seconds": None,
            "title_provenance": "filename",
        }

    tags = audio.tags or {}

    embedded_title = _first_tag(tags, "title")
    title = embedded_title or path.stem
    artist = _first_tag(tags, "artist")
    album = _first_tag(tags, "album")
    album_artist = _first_tag(tags, "albumartist", "album_artist")
    release_date = _first_tag(tags, "date", "year")

    duration = None

    if getattr(audio, "info", None) is not None:
        duration = getattr(audio.info, "length", None)

    return {
        "title": title,
        "artist": artist,
        "album": album,
        "album_artist": album_artist,
        "release_date": release_date,
        "year": release_date,
        "duration_seconds": duration,
        "title_provenance": "embedded" if embedded_title else "filename",
        "genres": labels(tags.get("genre")),
        "styles": labels(tags.get("style")),
    }


_COVER_LIMIT = 25 * 1024 * 1024


def _save_cover(data: bytes, mime: str | None = None) -> str | None:
    # The MIME label can be absent or wrong. Preserve valid original bytes,
    # never replace, downsample or recompress a cached image during import.
    if not data or len(data) > _COVER_LIMIT:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        ext = ".png"
    elif data.startswith(b"\xff\xd8\xff"):
        ext = ".jpg"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        ext = ".webp"
    else:
        return None
    if read_artwork(data, 64).isNull():
        return None
    digest = hashlib.sha256(data).hexdigest()[:24]
    try:
        return str(store_art_bytes(covers_dir(), f"cover_{digest}{ext}", data))
    except ArtworkError:
        return None


def _save_private_cover_reference(path: str | Path | None) -> str | None:
    """Copy only an explicitly verified download item, never a folder guess."""
    if not path:
        return None
    try:
        source = Path(path)
        if _probe(source) != "available":
            return None
        with source.open("rb") as stream:
            data = stream.read(_COVER_LIMIT + 1)
        return _save_cover(data, source.suffix)
    except (OSError, RuntimeError, ValueError):
        # A cover is optional. A failed image must not invalidate the audio.
        return None


def _existing_cover_path(value: object) -> str | None:
    return str(value) if value and not read_artwork(str(value), 64).isNull() else None


def _can_fill_cover(value: str | None) -> bool:
    # A disconnected directory, legacy format or decoder budget is not a
    # reason to replace an existing image during an unrelated reimport.
    return not value or (
        not _existing_cover_path(value) and local_artwork_condition(value) in {"missing", "invalid"}
    )


def _front_picture(pictures) -> str | None:
    # ID3, FLAC and Ogg share picture types 3 (front) and 0 (untyped).
    # Never quietly present a back, artist photo, leaflet or disc as a front.
    candidates = [picture for picture in pictures if getattr(picture, "type", 0) in (0, 3)]
    for picture in sorted(candidates, key=lambda image: getattr(image, "type", 0) != 3):
        saved = _save_cover(picture.data, picture.mime)
        if saved:
            return saved
    return None


def extract_embedded_cover(path: str | Path) -> str | None:
    path = Path(path)

    # MP3 ID3 APIC artwork
    if path.suffix.lower() == ".mp3":
        try:
            tags = ID3(str(path))

            apic_frames = tags.getall("APIC")

            if apic_frames:
                return _front_picture(apic_frames)
        except ID3NoHeaderError:
            pass
        except Exception:
            pass

    # FLAC native pictures
    if path.suffix.lower() == ".flac":
        try:
            audio = MutagenFile(str(path))

            if getattr(audio, "pictures", None):
                return _front_picture(audio.pictures)
        except Exception:
            pass

    # MP4/M4A covr atom and OGG/OPUS metadata_block_picture
    try:
        audio = MutagenFile(str(path))

        if not audio or not audio.tags:
            return None

        tags = audio.tags

        # MP4/M4A
        covr = tags.get("covr")

        if covr:
            for cover in covr:
                if saved := _save_cover(bytes(cover)):
                    return saved

        # OGG/OPUS/Vorbis
        block = tags.get("metadata_block_picture")

        if block:
            pictures = []
            for encoded in block[:16]:
                if len(encoded) > (_COVER_LIMIT + 65536) * 4 // 3:
                    continue
                try:
                    pictures.append(Picture(base64.b64decode(encoded, validate=True)))
                except (ValueError, MutagenError):
                    continue
            return _front_picture(pictures)

    except Exception:
        return None

    return None


def _is_verified_audio_only_webm(
    path: Path,
    *,
    ffprobe_path: str | Path | None = None,
) -> bool:
    """Fail closed unless read-only inspection proves a safe audio WebM."""

    if ffprobe_path is None:
        try:
            discovery = discover_ffmpeg()
        except (OSError, RuntimeError, ValueError):
            return False
        if not discovery.ready or discovery.ffprobe_path is None:
            return False
        ffprobe_path = discovery.ffprobe_path
    return is_verified_audio_only_webm(
        path,
        ffprobe_path=ffprobe_path,
    )


_IMPORT_STATE = """
    SELECT t.id, t.path, t.source_kind, t.source_video_id, t.source_upload_date,
           t.cover_path, t.metadata_updated_at, f.is_locked, f.is_manual, f.provenance
    FROM tracks t LEFT JOIN track_metadata_fields f
      ON f.track_id=t.id AND f.field_name='artwork'
"""


def _protected_art(row) -> bool:
    return row is not None and bool(
        row["is_manual"] or row["is_locked"] or row["provenance"] == "manual"
        or str(row["provenance"]).endswith("_confirmed")
    )


def import_file(
    db,
    path: str | Path,
    source: ImportSourceContext | None = None,
    *,
    ffprobe_path: str | Path | None = None,
) -> bool:
    path = Path(path)

    if path.suffix.lower() not in AUDIO_EXTENSIONS:
        return False
    effective_ffprobe_path = ffprobe_path or (
        source.ffprobe_path if source is not None else None
    )
    if path.suffix.lower() == ".webm" and not _is_verified_audio_only_webm(
        path,
        ffprobe_path=effective_ffprobe_path,
    ):
        return False

    resolved_path = str(path.resolve())
    lookup = _IMPORT_STATE + " WHERE t.path=?"
    existing = db.conn.execute(lookup, (resolved_path,)).fetchone()
    metadata = read_audio_metadata(path)
    # The displayed image is not an embedded observation. In particular, a
    # manual or catalogue choice must never become its own Reset fallback.
    cover_path = None
    if not _protected_art(existing) and (
        existing is None or _can_fill_cover(existing["cover_path"])
    ):
        cover_path = extract_embedded_cover(path)
        if cover_path is None and source is not None:
            cover_path = _save_private_cover_reference(source.private_cover_path)
    source_upload_date = None
    raw_release_date = metadata.get("release_date", metadata.get("year"))

    is_new_track = existing is None
    raw_source_kind = (
        source.source_kind
        if source is not None
        else (existing["source_kind"] if existing is not None else None)
    )
    effective_source_kind = str(raw_source_kind or "").strip().casefold() or None
    is_youtube = effective_source_kind == "youtube"
    source_video_id = (
        source.source_video_id
        if source is not None
        else (existing["source_video_id"] if existing is not None else None)
    )

    if is_youtube:
        # yt-dlp commonly writes the source upload date to the generic date tag.
        # That date is useful provenance, but it is not a canonical release year.
        source_upload_date = normalize_source_upload_date(
            (source.source_upload_date if source is not None else None)
            or (existing["source_upload_date"] if existing is not None else None)
            or raw_release_date
        )

    provider = "youtube" if is_youtube else "embedded"
    import_reason = (
        ("youtube_import" if is_youtube else "embedded_import")
        if existing is not None
        else ("initial_youtube_import" if is_youtube else "initial_embedded_import")
    )
    filename_title = (
        metadata.get("title")
        if not is_youtube and metadata.get("title_provenance") == "filename"
        else None
    )
    values = {
        "title": None if filename_title is not None else metadata.get("title"),
        "artist": metadata.get("artist"),
        "album": metadata.get("album"),
        "album_artist": metadata.get("album_artist"),
        "release_date": None if is_youtube else raw_release_date,
        "artwork": cover_path,
    }
    if is_youtube:
        values.update(
            {
                "source_video_id": source_video_id,
                "source_upload_date": source_upload_date,
            }
        )
    change_group_id = str(uuid.uuid4())
    with db.conn:
        if not db.conn.in_transaction:
            db.conn.execute("BEGIN IMMEDIATE")
        # A relink, removal, provider change or manual edit made while reading
        # tags supersedes this observation. Do not recreate an old path.
        if db.conn.execute(lookup, (resolved_path,)).fetchone() != existing:
            return False
        track_id = db.upsert_track(
            resolved_path,
            duration_seconds=metadata["duration_seconds"],
            source_kind=effective_source_kind,
            source_video_id=source_video_id,
            source_upload_date=source_upload_date,
            commit=False,
        )
        service = MetadataService(db)
        service.record_source_observations(
            track_id,
            provider=provider,
            values=values,
            provider_reference=source_video_id,
            apply_effective=True,
            reason=import_reason,
            change_group_id=change_group_id,
            commit=False,
        )
        if filename_title is not None:
            service.record_source_observations(
                track_id,
                provider="filename",
                values={"title": filename_title},
                apply_effective=True,
                reason=import_reason,
                change_group_id=change_group_id,
                commit=False,
            )
        seed_existing_artist_credits(db.conn, (track_id,))
        if not is_youtube and ("genres" in metadata or "styles" in metadata):
            from .discovery_store import DiscoveryStore

            DiscoveryStore(db.conn).observe(track_id, metadata.get("genres"), metadata.get("styles"))

    if is_new_track:
        # Provider work is deliberately outside the ordinary import
        # transaction. Enqueue failure must never roll back or fail a local
        # import, and no network request is performed here.
        try:
            MetadataIntelligenceJobStore(db).enqueue_track(
                track_id,
                reason="new_import",
            )
        except Exception:
            pass

    return True


@dataclass
class ScanProgress:
    """Worker-local counts. Only completed per-file transactions count."""

    cancelled: Callable[[], bool] = lambda: False
    report: Callable[[int, int, int], None] | None = None
    checked: int = 0
    changed: int = 0
    skipped: int = 0

    def record(self, changed: bool = False, *, skipped: bool = False) -> None:
        self.checked += 1
        self.changed += int(changed)
        self.skipped += int(skipped)
        if self.report:
            self.report(self.checked, self.changed, self.skipped)


def _redirected(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def import_folder(
    db,
    folder: str | Path,
    *,
    ffprobe_path: str | Path | None = None,
    resolve_probe: Callable[[], Path | None] | None = None,
    progress: ScanProgress | None = None,
) -> int:
    folder = Path(folder)
    scan = progress or ScanProgress()
    if not folder.exists() and progress is None:
        return 0
    if (not folder.is_dir() or _redirected(folder)
            or any(part.casefold().startswith(".mv-stage-") for part in folder.parts)):
        raise OSError("Choose an available music folder.")

    # Prune staging folders before descent, including an interrupted sync.
    # Avoid opening linked files or following Windows junctions into other trees.
    probe_checked = ffprobe_path is not None
    for directory, children, names in os.walk(folder, onerror=lambda _: scan.record(skipped=True)):
        if scan.cancelled():
            break
        root = Path(directory)
        safe_children = []
        for child in children:
            if scan.cancelled():
                return scan.changed
            try:
                if not child.casefold().startswith(".mv-stage-") and not _redirected(root / child):
                    safe_children.append(child)
            except OSError:
                scan.record(skipped=True)
        children[:] = safe_children
        for name in names:
            if scan.cancelled():
                return scan.changed
            path = root / name
            ext = path.suffix.lower()
            if ext not in AUDIO_EXTENSIONS:
                continue
            try:
                if _redirected(path) or not path.is_file():
                    scan.record(skipped=True)
                    continue
                if ext == ".webm" and resolve_probe is not None:
                    if not probe_checked:
                        ffprobe_path = resolve_probe()
                        probe_checked = True
                    if ffprobe_path is None:
                        # A failed configured probe must not fall through to
                        # another installation or repeat discovery per file.
                        scan.record(skipped=True)
                        continue
                success = import_file(db, path, ffprobe_path=ffprobe_path)
            except (OSError, MutagenError, ValueError):
                if progress is None:
                    raise
                scan.record(skipped=True)
            else:
                scan.record(success, skipped=not success)
    return scan.changed


def _refresh_one_cover(db, row) -> bool:
    if _protected_art(row) or (row["cover_path"]
            and local_artwork_condition(row["cover_path"]) in {"unavailable", "over_limit", "unsupported"}):
        return False
    path = Path(row["path"])
    if not path.is_file() or _redirected(path):
        return False
    cover = extract_embedded_cover(path)
    if not cover or cover == row["cover_path"] or not _existing_cover_path(cover):
        return False

    # Extraction and image decoding run outside the writer. Never publish a
    # stale result over an intervening edit, relink or change of track owner.
    with db.conn:
        if not db.conn.in_transaction:
            db.conn.execute("BEGIN IMMEDIATE")
        fresh = db.conn.execute(_IMPORT_STATE + " WHERE t.id=?", (row["id"],)).fetchone()
        if fresh != row:
            return False
        youtube = str(row["source_kind"] or "").casefold() == "youtube"
        result = MetadataService(db).record_source_observations(
            int(row["id"]),
            provider="youtube" if youtube else "embedded",
            provider_reference=row["source_video_id"] if youtube else None,
            values={"artwork": cover},
            apply_effective=True,
            reason="embedded_artwork_refresh",
            commit=False,
        )
        return "artwork" in result.changed_fields


def refresh_covers_for_library(db, *, progress: ScanProgress | None = None) -> int:
    scan = progress or ScanProgress()
    # Finish the SELECT before opening any media so readers do not block
    # concurrent commits for the duration of a library sweep.
    rows = db.conn.execute(_IMPORT_STATE + " ORDER BY t.id").fetchall()
    for row in rows:
        if scan.cancelled():
            break
        try:
            scan.record(_refresh_one_cover(db, row))
        except (OSError, MutagenError, ValueError):
            if progress is None:
                raise
            scan.record(skipped=True)
    return scan.changed
