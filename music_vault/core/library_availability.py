"""Review missing files without deleting tracks, changing tags or rescanning media."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import math
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
from typing import Iterable

from .audio_inspection import inspect_audio_file
from .audio_quality import SUPPORTED_SOURCE_CODECS, SUPPORTED_STORED_AUDIO_EXTENSIONS, normalize_codec
from .safety import extract_source_video_id


_HIDE = "hidden_library_track_v1:"


def hidden_track_ids(conn: sqlite3.Connection) -> frozenset[int]:
    """Hidden IDs only when the accepted path still matches, with no media I/O."""
    return frozenset(row[0] for row in conn.execute(
        "SELECT t.id FROM app_meta m JOIN tracks t ON m.value=t.path "
        "WHERE m.key GLOB ? AND m.key=? || t.id", (_HIDE + "*", _HIDE),
    ))


class AvailabilityError(ValueError):
    """A repair was refused. Messages are safe to display in the review UI."""


@dataclass(frozen=True, slots=True)
class TrackAvailability:
    track_id: int
    path: str
    title: str
    state: str
    hidden: bool


def _local_drive(anchor: str) -> bool:
    if os.name != "nt":
        return True
    import ctypes

    # Include removable local volumes. Never probe a remote mapped drive.
    return ctypes.windll.kernel32.GetDriveTypeW(anchor) in (2, 3, 5, 6)


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _probe(path: Path, directories: dict[Path, str] | None = None) -> str:
    """Only a missing leaf in an accessible local parent is actionable.

    A disconnected drive and a renamed or removed *directory* are both
    uncertain. Never follow a junction to find out what lies beyond it.
    Directory observations can be reused within the display scan only.
    """
    if (not path.is_absolute() or not path.name or str(path).startswith(("\\\\", "//"))
            or any(part == ".." or ":" in part or "\x00" in part for part in path.parts[1:])
            or path.is_reserved()):
        return "unsafe"
    cache = {} if directories is None else directories
    try:
        if Path(path.anchor) not in cache and not _local_drive(path.anchor):
            return "offline"
        for directory in reversed(path.parents):
            if directory not in cache:
                try:
                    info = directory.lstat()
                    if _linked(info) or not stat.S_ISDIR(info.st_mode):
                        return "unsafe"
                    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_OFFLINE:
                        return "offline"
                    cache[directory] = "available"
                except FileNotFoundError:
                    cache[directory] = "offline"
            if cache[directory] != "available":
                return cache[directory]
        try:
            info = path.lstat()
        except FileNotFoundError:
            # Verify the immediate parent is still present and enumerable.
            # Do not iterate it or read file contents during ordinary reviews.
            if _linked(path.parent.lstat()):
                return "unsafe"
            with os.scandir(path.parent):
                return "missing"
        if _linked(info) or not stat.S_ISREG(info.st_mode):
            return "unsafe"
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_OFFLINE:
            return "offline"
        return "available" if os.access(path, os.R_OK) else "unreadable"
    except FileNotFoundError:
        return "offline"
    except OSError:
        return "unreadable"
    except ValueError:
        return "unsafe"


def _native_audio(filename: str):
    """Use the actual parser's type, not the file suffix, as container evidence."""
    from mutagen import File
    from mutagen.aac import AAC
    from mutagen.flac import FLAC
    from mutagen.mp3 import MP3
    from mutagen.oggflac import OggFLAC
    from mutagen.oggopus import OggOpus
    from mutagen.oggvorbis import OggVorbis
    from mutagen.wave import WAVE

    types = {
        ".wav": WAVE, ".aac": AAC, ".flac": FLAC, ".mp3": MP3,
        ".opus": OggOpus, ".ogg": (OggVorbis, OggOpus, OggFLAC),
    }
    audio = File(filename)
    return audio if isinstance(audio, types[Path(filename).suffix.casefold()]) else None


def _inspect_candidate(target: Path, ffprobe_path: str | Path | None):
    extension = target.suffix.casefold()
    if extension not in {".m4a", ".webm"}:
        return inspect_audio_file(target, mutagen_loader=_native_audio)
    if not ffprobe_path:
        raise AvailabilityError("Audio-only WebM and M4A verification requires a configured ffprobe.")
    with target.open("rb") as stream:
        header = stream.read(12)
    if extension == ".webm" and not header.startswith(bytes.fromhex("1a45dfa3")):
        raise AvailabilityError("The selected file is not WebM audio.")
    if extension == ".m4a" and header[4:8] != b"ftyp":
        raise AvailabilityError("The selected file is not M4A audio.")

    def local_probe(command, **kwargs):
        # Do not let a renamed playlist trigger network or arbitrary demuxers.
        demuxer = "mov" if extension == ".m4a" else "matroska"
        options = ["-protocol_whitelist", "file", "-f", demuxer]
        return subprocess.run([command[0], *options, *command[1:]], **kwargs)

    return inspect_audio_file(target, ffprobe_path=ffprobe_path, runner=local_probe)


class LibraryAvailability:
    """Explicit, reversible list visibility and one-file relink operations.

    Hide is scoped to the reviewed ID and exact path. No playlist, queue,
    source identity, metadata, or history row is touched. The caller decides
    which browsing views to filter using hidden_track_ids().
    """

    def __init__(self, db, *, ffprobe_path: str | Path | None = None):
        self.conn = db.conn
        self.ffprobe_path = ffprobe_path

    def hidden_track_ids(self) -> frozenset[int]:
        return hidden_track_ids(self.conn)

    def scan(self) -> tuple[TrackAvailability, ...]:
        hidden = self.hidden_track_ids()
        directories: dict[Path, str] = {}
        rows = self.conn.execute("SELECT id,path,title FROM tracks ORDER BY id").fetchall()
        return tuple(TrackAvailability(i, path, title or Path(path).stem,
                                       _probe(Path(path), directories), i in hidden)
                     for i, path, title in rows)

    def snapshot(self, track_id: int) -> TrackAvailability:
        row = self.conn.execute(
            "SELECT t.id, t.path, t.title, m.value FROM tracks t "
            "LEFT JOIN app_meta m ON m.key=? || t.id WHERE t.id=?", (_HIDE, track_id),
        ).fetchone()
        if row is None:
            raise AvailabilityError("The track no longer exists. Refresh the review.")
        i, path, title, hidden_path = row
        return TrackAvailability(i, path, title or Path(path).stem, _probe(Path(path)), hidden_path == path)

    @contextmanager
    def _transaction(self):
        if self.conn.in_transaction:
            raise AvailabilityError("Finish the current database operation before repairing tracks.")
        try:
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                yield
        except sqlite3.Error as exc:
            raise AvailabilityError("The library could not be updated. Refresh and try again.") from exc

    def _check(self, item: TrackAvailability, *, restoring: bool = False) -> TrackAvailability:
        fresh = self.snapshot(item.track_id)
        if fresh.path != item.path or fresh.hidden != item.hidden:
            raise AvailabilityError("The track changed. Refresh the review.")
        if not restoring and (item.state != "missing" or fresh.state != "missing"):
            raise AvailabilityError("Only a confirmed missing file in an accessible folder can be repaired.")
        return fresh

    def hide_many(self, items: Iterable[TrackAvailability]) -> tuple[TrackAvailability, ...]:
        """Recheck each selection immediately before writing. Any stale choice aborts all."""
        changed = []
        with self._transaction():
            for item in items:
                fresh = self._check(item)
                if fresh.hidden:
                    raise AvailabilityError("The track is already hidden.")
                self.conn.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES (?,?)",
                                  (_HIDE + str(fresh.track_id), fresh.path))
                changed.append(replace(fresh, hidden=True))
        return tuple(changed)

    def hide(self, item: TrackAvailability) -> TrackAvailability:
        return self.hide_many((item,))[0]

    def _clear_hidden(self, item: TrackAvailability) -> None:
        self.conn.execute("DELETE FROM app_meta WHERE key=? AND value=?",
                          (_HIDE + str(item.track_id), item.path))

    def unhide(self, item: TrackAvailability) -> TrackAvailability:
        with self._transaction():
            fresh = self._check(item, restoring=True)
            self._clear_hidden(fresh)
        return replace(fresh, hidden=False)

    def _check_identity(self, item: TrackAvailability, target: Path, confirm_renamed: bool) -> None:
        kind, video_id = self.conn.execute(
            "SELECT source_kind,source_video_id FROM tracks WHERE id=?", (item.track_id,)
        ).fetchone()
        ids = {row[0] for row in self.conn.execute(
            "SELECT external_track_id FROM source_track_identities WHERE track_id=? AND source_kind='youtube' "
            "UNION SELECT video_id FROM sync_source_items WHERE track_id=?", (item.track_id, item.track_id),
        ) if row[0]}
        if video_id:
            ids.add(video_id)
        candidate = extract_source_video_id(target)
        if kind == "youtube" or ids:
            conflict = self.conn.execute(
                "SELECT 1 FROM source_identity_conflicts WHERE resolved_at IS NULL AND "
                "(canonical_track_id=? OR conflicting_track_id=?)", (item.track_id, item.track_id),
            ).fetchone()
            other_owner = self.conn.execute(
                "SELECT 1 FROM source_track_identities WHERE source_kind='youtube' "
                "AND external_track_id=? AND track_id<>? "
                "UNION ALL SELECT 1 FROM tracks WHERE source_video_id=? AND id<>? LIMIT 1",
                (candidate, item.track_id, candidate, item.track_id),
            ).fetchone()
            if conflict or other_owner or not candidate or ids != {candidate}:
                raise AvailabilityError("Choose the original download with the matching source ID.")
        elif candidate:
            raise AvailabilityError("A source download cannot replace an unrelated local track.")
        elif target.name.casefold() != Path(item.path).name.casefold() and not confirm_renamed:
            raise AvailabilityError("Confirm that this renamed file is the same recording before relinking.")

    def relink(self, item: TrackAvailability, local_path: str | Path, *,
               confirm_renamed: bool = False) -> TrackAvailability:
        """Point the same track at an explicitly selected, moved local audio file."""
        self._check(item)
        target = Path(local_path)
        extension = target.suffix.casefold()
        if extension not in SUPPORTED_STORED_AUDIO_EXTENSIONS or extension != Path(item.path).suffix.casefold():
            raise AvailabilityError("Choose a supported audio file in the original format.")
        if any(part.casefold().startswith(".mv-stage-") for part in target.parts):
            raise AvailabilityError("Choose a finished recording outside temporary download folders.")
        if _probe(target) != "available":
            raise AvailabilityError("Choose a readable local file without links or redirected folders.")
        try:
            if target.resolve(strict=True) != target:
                raise AvailabilityError("Choose a file without aliases or redirected folders.")
            original = target.lstat()
            if _linked(original) or original.st_nlink != 1:
                raise AvailabilityError("Choose a file without other hard links.")
            inspection = _inspect_candidate(target, self.ffprobe_path)
        except (OSError, RuntimeError) as exc:
            raise AvailabilityError("The selected audio file could not be verified.") from exc
        duration = inspection.duration_seconds
        if (not duration or not math.isfinite(duration) or duration <= 0
                or inspection.audio_stream_count != 1 or inspection.video_stream_count != 0
                or (extension != ".wav" and inspection.codec not in SUPPORTED_SOURCE_CODECS)):
            raise AvailabilityError("Choose one readable audio recording.")
        with self._transaction():
            fresh = self._check(item)
            self._check_identity(fresh, target, confirm_renamed)
            expected, size, codec = self.conn.execute(
                "SELECT t.duration_seconds,q.stored_filesize_bytes,q.stored_codec FROM tracks t "
                "LEFT JOIN track_media_quality q ON q.track_id=t.id WHERE t.id=?", (fresh.track_id,),
            ).fetchone()
            codec = normalize_codec(codec)
            if ((expected and expected > 0 and abs(expected - duration) > 2.0)
                    or (codec and codec != inspection.codec)
                    or (size and original.st_size != size)):
                raise AvailabilityError("The selected file differs from the original recording.")
            normalized = str(target).casefold()
            if any(str(row[0]).casefold() == normalized for row in self.conn.execute(
                    "SELECT path FROM tracks WHERE id<>?", (fresh.track_id,))):
                raise AvailabilityError("That file belongs to another track in the library.")
            if _probe(target) != "available":
                raise AvailabilityError("The selected file became unavailable. Review it again.")
            try:
                current = target.lstat()
            except OSError as exc:
                raise AvailabilityError("The selected file became unavailable. Review it again.") from exc
            if (not os.path.samestat(original, current) or current.st_nlink != 1
                    or original.st_size != current.st_size or original.st_mtime_ns != current.st_mtime_ns):
                raise AvailabilityError("The selected file changed. Review it again.")
            cursor = self.conn.execute("UPDATE tracks SET path=? WHERE id=? AND path=?",
                                       (str(target), fresh.track_id, fresh.path))
            if cursor.rowcount != 1:
                raise AvailabilityError("The track changed. Refresh the review.")
            self._clear_hidden(fresh)
        return replace(fresh, path=str(target), state="available", hidden=False)
