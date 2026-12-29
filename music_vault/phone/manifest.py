"""Finite content-addressed snapshot. A phone can never request a file path."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from typing import BinaryIO

from music_vault.core.audio_quality import SUPPORTED_STORED_AUDIO_EXTENSIONS
from music_vault.core.library_availability import _probe
from music_vault.phone.selection import Selection, SelectionError

MAX_MANIFEST_BYTES = 8 * 1024**2
MAX_AUDIO = 2 * 1024**3
MAX_ART = 16 * 1024**2
CHUNK = 256 * 1024


class Cancelled(Exception):
    pass


def library_id(data_dir: Path) -> str:
    """A non-secret, random namespace local to this library, not a device ID."""
    path = data_dir / "android_library_id.txt"
    if _probe(path) == "missing":
        try:
            with path.open("x", encoding="ascii") as stream:
                stream.write(secrets.token_hex(16))
        except FileExistsError:
            pass
    if _probe(path) == "available" and path.stat().st_nlink == 1:
        with path.open("rb") as stream:
            raw = stream.read(33)
        if re.fullmatch(rb"[0-9a-f]{32}", raw):
            return raw.decode("ascii")
    raise SelectionError("Cannot safely identify this library. Check the data folder.")


def _identity(info: os.stat_result) -> tuple[int, ...]:
    # Handles are compared to paths before reading and after the last block.
    if info.st_nlink != 1 or not info.st_ino:
        raise OSError("Unverifiable file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@dataclass(frozen=True, repr=False)
class Blob:
    path: Path
    identity: tuple[int, ...]
    kind: str
    format: str
    digest: str

    @property
    def size(self) -> int:
        return self.identity[2]

    def public(self) -> dict:
        return {"kind": self.kind, "format": self.format, "size": self.size}

    @contextmanager
    def reader(self) -> Iterator[BinaryIO]:
        with _open(self.path, self.identity) as stream:
            yield stream


@contextmanager
def _open(path: Path, expected: tuple[int, ...]) -> Iterator[BinaryIO]:
    if _probe(path) != "available" or _identity(path.lstat()) != expected:
        raise OSError("File changed")
    with path.open("rb") as stream:
        if _identity(os.fstat(stream.fileno())) != expected:
            raise OSError("File changed")
        yield stream
        if (_identity(os.fstat(stream.fileno())) != expected
                or _probe(path) != "available" or _identity(path.lstat()) != expected):
            raise OSError("File changed")


def _matches(header: bytes, fmt: str) -> bool:
    if len(header) < 12:
        return False
    if fmt in ("mp3", "aac"):
        return header.startswith(b"ID3") or header[0] == 255 and header[1] & 224 == 224
    if fmt == "m4a":
        return header[4:8] == b"ftyp"
    if fmt == "wav":
        return header[:4] in (b"RIFF", b"RF64") and header[8:12] == b"WAVE"
    if fmt == "webp":
        return header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    magic = {
        "flac": b"fLaC", "ogg": b"OggS", "opus": b"OggS", "webm": b"\x1aE\xdf\xa3",
        "jpg": b"\xff\xd8\xff", "png": b"\x89PNG\r\n\x1a\n",
    }
    return fmt in magic and header.startswith(magic[fmt])


def _inspect(path: Path, kind: str, cancelled: Callable[[], bool]) -> Blob | None:
    extension = path.suffix.casefold()
    allowed = SUPPORTED_STORED_AUDIO_EXTENSIONS if kind == "audio" else {".jpg", ".jpeg", ".png", ".webp"}
    if extension not in allowed or _probe(path) != "available":
        return None
    fmt = "jpg" if extension == ".jpeg" else extension[1:]
    identity = _identity(path.lstat())
    if not 12 <= identity[2] <= (MAX_AUDIO if kind == "audio" else MAX_ART):
        return None
    digest = hashlib.sha256()
    with _open(path, identity) as stream:
        if not _matches(stream.read(32), fmt):
            return None
        stream.seek(0)
        remaining = identity[2]
        while remaining > 0:
            if cancelled():
                raise Cancelled
            block = stream.read(min(CHUNK, remaining))
            if not block:
                raise OSError("File shortened")
            remaining -= len(block)
            digest.update(block)
    return Blob(path, identity, kind, fmt, digest.hexdigest())


@dataclass(frozen=True, repr=False)
class Share:
    manifest: bytes
    blobs: dict[str, Blob]
    tracks: int
    skipped: int

    @property
    def total_bytes(self) -> int:
        return sum(b.size for b in self.blobs.values())


def prepare(selection: Selection, data_dir: Path, *,
            cancelled: Callable[[], bool] = lambda: False,
            progress: Callable[[int, int], None] = lambda n, total: None) -> Share:
    blobs: dict[str, Blob] = {}
    inspected: dict[tuple[str, Path], str | None] = {}

    def add(path: Path | None, kind: str) -> str | None:
        if not path or (kind == "art" and not path.is_relative_to(data_dir / "covers")):
            return None
        key = (kind, path)
        if key not in inspected:
            try:
                blob = _inspect(path, kind, cancelled)
            except (OSError, ValueError):
                blob = None
            if blob:
                blobs.setdefault(blob.digest, blob)
            inspected[key] = blob.digest if blob else None
        return inspected[key]

    tracks = {}
    for n, song in enumerate(selection.songs.values(), 1):
        if cancelled():
            raise Cancelled
        progress(n, len(selection.songs))
        audio = add(song.path, "audio")
        if audio:
            art = add(song.cover, "art")
            if song.cover and song.cover.is_relative_to(data_dir / "covers") and art is None:
                for alternate in song.alternates:
                    art = add(alternate, "art")
                    if art:
                        break
            tracks[str(song.number)] = {
                "title": song.title, "artist": song.artist, "album": song.album,
                "duration_ms": song.duration_ms, "audio": audio, "art": art,
            }
    playlists = []
    skipped = 0
    for playlist, order in selection.playlists:
        keys = [str(number) for number in order if str(number) in tracks]
        if not keys:
            raise SelectionError("A selected playlist has no available local songs. Check files or deselect it.")
        missing = playlist.count - len(keys)
        skipped += missing
        playlists.append({
            "id": playlist.key, "name": playlist.name, "tracks": keys, "skipped": missing,
        })
    if cancelled():
        raise Cancelled
    manifest = json.dumps({
        "version": 1, "library": library_id(data_dir), "playlists": playlists,
        "tracks": tracks, "blobs": {digest: blob.public() for digest, blob in blobs.items()},
    }, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(manifest) > MAX_MANIFEST_BYTES:
        raise SelectionError("This selection is too large. Send fewer playlists at once.")
    return Share(manifest, blobs, len(tracks), skipped)
