from __future__ import annotations

import math
import os
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from PySide6.QtCore import QEvent, QObject, QRunnable, QThreadPool, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QImage, QPixmap

from music_vault.ui.artwork_display import compose_sleeve, normalized_dpr, read_artwork, sleeve_pixmap


@dataclass(frozen=True, slots=True)
class ThumbnailKey:
    source: str
    logical_size: int
    dpr: float
    crop: str = "square"
    alternatives: tuple[str, ...] = ()

    @property
    def physical_size(self) -> int:
        return max(1, int(math.ceil(self.logical_size * self.dpr)))


@dataclass(frozen=True, slots=True)
class ThumbnailCacheStats:
    requests: int
    hits: int
    misses: int
    coalesced: int
    decodes: int
    failures: int
    evictions: int
    entries: int
    bytes_used: int
    pending: int


def _source_name(source: str | Path) -> str:
    # Lexical only: resolving a path on the GUI thread performs disk I/O
    # and can hide redirected paths from the worker's local-file checks.
    return os.path.normcase(str(Path(source).absolute()))


def _sources(source, alternatives) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_source_name(item) for item in (source, *alternatives) if item))


def make_thumbnail_key(
    source: str | Path,
    logical_size: int,
    dpr: float,
    crop: str = "square",
    *,
    alternatives: Iterable[str | Path] = (),
) -> ThumbnailKey:
    size = int(logical_size)
    if size <= 0:
        raise ValueError("Thumbnail size must be positive.")
    crop_mode = str(crop).strip().lower()
    if crop_mode not in {"square", "portrait"}:
        raise ValueError("Thumbnail crop must be 'square' or 'portrait'.")
    paths = _sources(source, alternatives if crop_mode == "square" else ())
    if not paths:
        raise ValueError("Thumbnail source required.")
    return ThumbnailKey(paths[0], size, normalized_dpr(dpr), crop_mode, paths[1:])


def _decode_thumbnail(key: ThumbnailKey) -> tuple[QImage, str | None]:
    portrait = key.crop == "portrait"
    reason = "missing"
    for source in (key.source, *key.alternatives):
        try:
            image = read_artwork(source, key.physical_size, portrait=portrait, report_missing=True)
        except FileNotFoundError:
            continue
        if image.isNull():
            reason = "decode_failed"
            continue
        if key.crop != "master":
            image = compose_sleeve(image, key.physical_size, portrait=portrait)
        return image, None
    return QImage(), reason


class _DecodeSignals(QObject):
    finished = Signal(object, int, object, object)


class _DecodeTask(QRunnable):
    def __init__(self, key: ThumbnailKey, request_id: int, signals: _DecodeSignals) -> None:
        super().__init__()
        self.key = key
        self.request_id = int(request_id)
        self.signals = signals
        self.setAutoDelete(True)

    def run(self) -> None:
        try:
            image, error = _decode_thumbnail(self.key)
        except Exception:
            image, error = QImage(), "decode_failed"
        try:
            self.signals.finished.emit(self.key, self.request_id, image, error)
        except RuntimeError:
            # The owning window may have been destroyed while this bounded
            # local-file decode was completing. The result is safe to abandon.
            pass


class ThumbnailCache(QObject):
    """Bounded GUI-owned pixmap LRU with coalesced worker-thread QImage decoding."""

    thumbnail_ready = Signal(object, object, int)
    thumbnail_failed = Signal(object, str, int)
    master_ready = Signal(object, object)
    master_invalidated = Signal(object)

    def __init__(
        self,
        max_bytes: int = 64 * 1024 * 1024,
        max_workers: int = 3,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if int(max_bytes) <= 0:
            raise ValueError("Thumbnail cache memory bound must be positive.")
        self.max_bytes = int(max_bytes)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(1, int(max_workers)))
        self._signals = _DecodeSignals(self)
        self._signals.finished.connect(
            self._on_decoded,
            Qt.ConnectionType.QueuedConnection,
        )
        self._cache: OrderedDict[ThumbnailKey, tuple[QPixmap, int]] = OrderedDict()
        self._bytes_used = 0
        self._pending: dict[ThumbnailKey, tuple[int, set[int]]] = {}
        self._next_request_id = 0
        self._generation = 0
        self._closed = False
        self._requests = 0
        self._hits = 0
        self._misses = 0
        self._coalesced = 0
        self._decodes = 0
        self._failures = 0
        self._evictions = 0

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def cache_bytes(self) -> int:
        return self._bytes_used

    @property
    def cache_count(self) -> int:
        return len(self._cache)

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def stats(self) -> ThumbnailCacheStats:
        return ThumbnailCacheStats(
            requests=self._requests,
            hits=self._hits,
            misses=self._misses,
            coalesced=self._coalesced,
            decodes=self._decodes,
            failures=self._failures,
            evictions=self._evictions,
            entries=len(self._cache),
            bytes_used=self._bytes_used,
            pending=len(self._pending),
        )

    def advance_generation(self) -> int:
        self._generation += 1
        return self._generation

    def peek(self, key: ThumbnailKey) -> QPixmap | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        self._cache.move_to_end(key)
        return entry[0]

    def request(
        self,
        source: str | Path,
        logical_size: int,
        dpr: float = 1.0,
        *,
        crop: str = "square",
        generation: int | None = None,
        alternatives: Iterable[str | Path] = (),
    ) -> ThumbnailKey:
        key = make_thumbnail_key(source, logical_size, dpr, crop, alternatives=alternatives)
        return self.request_key(key, generation=generation)

    def request_key(self, key: ThumbnailKey, *, generation: int | None = None) -> ThumbnailKey:
        if self._closed:
            return key
        token = self._generation if generation is None else int(generation)
        self._requests += 1
        cached = self.peek(key)
        if cached is not None:
            self._hits += 1
            if key.crop == "master":
                self.master_ready.emit(key, cached)
            elif token == self._generation:
                self.thumbnail_ready.emit(key, cached, token)
            return key
        pending = self._pending.get(key)
        if pending is not None:
            self._coalesced += 1
            pending[1].add(token)
            return key
        self._misses += 1
        self._next_request_id += 1
        request_id = self._next_request_id
        self._pending[key] = (request_id, {token})
        # Active playback should not queue behind a long scroll through albums.
        self._pool.start(_DecodeTask(key, request_id, self._signals), 1 if key.crop == "master" else 0)
        return key

    def request_visible(
        self,
        sources: Iterable[str | Path],
        logical_size: int,
        dpr: float = 1.0,
        *,
        crop: str = "square",
        generation: int | None = None,
    ) -> tuple[ThumbnailKey, ...]:
        return tuple(
            self.request(
                source,
                logical_size,
                dpr,
                crop=crop,
                generation=generation,
            )
            for source in sources
        )

    @Slot(object, int, object, object)
    def _on_decoded(
        self,
        key: ThumbnailKey,
        request_id: int,
        image: QImage,
        error: str | None,
    ) -> None:
        pending = self._pending.get(key)
        if pending is None or pending[0] != int(request_id):
            return
        _active_id, observers = self._pending.pop(key)
        if self._closed:
            return
        self._decodes += 1
        if error or image.isNull():
            self._failures += 1
            if key.crop == "master":
                self.master_ready.emit(key, QPixmap())
                return
            for token in observers:
                if token == self._generation:
                    self.thumbnail_failed.emit(key, error or "decode_failed", token)
            return

        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(key.dpr)
        byte_count = pixmap.width() * pixmap.height() * max(4, (pixmap.depth() + 7) // 8)
        if byte_count <= self.max_bytes:
            self._insert(key, pixmap, byte_count)
        if key.crop == "master":
            self.master_ready.emit(key, pixmap)
            return
        for token in observers:
            if token == self._generation:
                self.thumbnail_ready.emit(key, pixmap, token)

    def _insert(self, key: ThumbnailKey, pixmap: QPixmap, byte_count: int) -> None:
        previous = self._cache.pop(key, None)
        if previous is not None:
            self._bytes_used -= previous[1]
        self._cache[key] = (pixmap, byte_count)
        self._bytes_used += byte_count
        while self._bytes_used > self.max_bytes and self._cache:
            _evicted_key, (_pixmap, evicted_bytes) = self._cache.popitem(last=False)
            self._bytes_used -= evicted_bytes
            self._evictions += 1

    def invalidate_source(self, source: str | Path) -> int:
        return self.invalidate_sources((source,))

    def invalidate_sources(self, sources: Iterable[str | Path]) -> int:
        """Visit the bounded cache once even for a library-wide rescan."""
        paths = {_source_name(source) for source in sources if source}
        if not paths:
            return 0
        removed = 0
        for key in set(self._cache).union(self._pending):
            if key.source not in paths and paths.isdisjoint(key.alternatives):
                continue
            self._pending.pop(key, None)
            existing = self._cache.pop(key, None)
            if existing is not None:
                self._bytes_used -= existing[1]
                removed += 1
        # An evicted master can still be on screen.
        self.master_invalidated.emit(paths)
        return removed

    def clear(self) -> None:
        self._cache.clear()
        self._bytes_used = 0

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._generation += 1
        self._pool.clear()
        self._pending.clear()
        self.clear()


class MasterBinding(QObject):
    """Share one bounded raw master between now playing, Party and Windows.

    Match on the full ordered reference set rather than a browser generation:
    navigating away from the grid must not cancel active player artwork.
    """

    changed = Signal(object)

    def __init__(self, cache: ThumbnailCache, parent):
        super().__init__(parent)
        self.cache = cache
        self.key: ThumbnailKey | None = None
        self._refresh = QTimer(self)
        self._refresh.setSingleShot(True)
        self._refresh.timeout.connect(self.refresh)
        cache.master_ready.connect(self._ready)
        cache.master_invalidated.connect(self._invalidate)

    def set_sources(self, paths, *, edge: int = 1536):
        sources = _sources(None, paths)
        key = ThumbnailKey(sources[0], min(2048, max(1536, edge)), 1.0, "master", sources[1:]) if sources else None
        self._refresh.stop()
        self.key = key
        if key is None or self.cache.peek(key) is None:
            self.changed.emit(QPixmap())
        self.refresh()

    def refresh(self):
        if self.key is not None:
            current = self.cache.peek(self.key)
            if current is not None:
                self.changed.emit(current)
            else:
                self.cache.request_key(self.key)

    def _ready(self, key, pixmap):
        if key == self.key:
            self.changed.emit(pixmap)

    def _invalidate(self, sources):
        if self.key and (self.key.source in sources or not sources.isdisjoint(self.key.alternatives)):
            self.changed.emit(QPixmap())
            # One re-request after this GUI turn. A new track or close can
            # supersede this invalidation before we touch the disk again.
            self._refresh.start(0)

    def clear(self):
        self._refresh.stop()
        self.key = None


class SleeveBinding(QObject):
    """DPR-aware label that never displays the last track during a new request."""

    def __init__(self, cache, label, size, *, radius=0.0, placeholder):
        super().__init__(label)
        self.label, self.size = label, size
        self.radius, self.placeholder = radius, placeholder
        self.master = MasterBinding(cache, self)
        self.master.changed.connect(self._render)
        label.installEventFilter(self)
        label.setPixmap(placeholder)

    def show_source(self, path, *, alternatives=()):
        self.master.set_sources((path, *alternatives))

    def _render(self, pixmap):
        self.label.setPixmap(self.placeholder if pixmap.isNull() else sleeve_pixmap(
            pixmap, self.size, dpr=self.label.devicePixelRatioF(), radius=self.radius,
        ))

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.DevicePixelRatioChange:
            self.master.refresh()
        return False
