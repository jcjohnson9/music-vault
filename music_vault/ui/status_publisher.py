"""Coalesce UI updates; keep optional readiness and file I/O off first paint."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event
from types import SimpleNamespace

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Signal

from music_vault.core.acquisition_runtime import AcquisitionReadiness, acquisition_readiness
from music_vault.core.app_status import HealthSnapshot, _utc_now, library_counts, missing_count
from music_vault.core.search_catalog import library_stamp
from music_vault.core.ffmpeg import FFmpegDiscoveryResult, discover_ffmpeg
from music_vault.core.library_browser import (
    open_readonly_database,
    query_album_summaries,
    query_artist_summaries,
)
from music_vault.core.paths import app_status_path, portable_root


def _library(path: Path, cancelled: Event):
    # Capture a consistent revision, then release SQLite before touching any
    # media path. A disconnected drive must never hold a reader transaction.
    with open_readonly_database(path, timeout=.3) as conn:
        conn.execute("BEGIN")
        paths = tuple(row[0] for row in conn.execute("SELECT path FROM tracks"))
        albums = len(query_album_summaries(conn, include_covers=False))
        artists = len(query_artist_summaries(conn))
    if cancelled.is_set():
        return None
    count = missing_count(p for p in paths if not cancelled.is_set())
    return count, albums, artists


def _tools(location, portable, legacy):
    try:
        ffmpeg = discover_ffmpeg(
            configured_location=location, portable_tools_location=portable,
            legacy_root=legacy, probe=True, timeout=3.0,
        )
    except Exception:
        ffmpeg = FFmpegDiscoveryResult(False, "unavailable")
    try:
        return ffmpeg, acquisition_readiness()
    except Exception:
        return ffmpeg, AcquisitionReadiness(False, error_code="dependencies_incomplete")


class _Probe(QRunnable):
    """No QWidget, user-selected track, live SQLite connection or host reference."""

    def __init__(self, kind, revision, operation, args, results):
        super().__init__()
        self.kind, self.revision = kind, revision
        self.operation, self.args, self.results = operation, args, results

    def run(self):
        try:
            result = self.operation(*self.args)
        except Exception:
            result = None
        self.results.put((self.kind, self.revision, result))


class StatusPublisher(QObject):
    """Ordered aggregate writes, one in-flight job of each type, latest wins."""

    changed = Signal()

    def __init__(self, host, writer):
        super().__init__(host)
        self.host, self.writer = host, writer
        self.db_path = Path(host.db.db_path)
        self.destination = app_status_path()
        self.snapshot = HealthSnapshot()
        self.ffmpeg = None
        self.failed = False
        self.closed = False
        self.started = False
        self._revision = {"files": 0, "tools": 0}
        self._working = set()
        self._dirty = set(self._revision)
        self._results = SimpleQueue()
        self._cancel = Event()
        self._pending = {}
        self._last = {}
        self._count_stamp = None
        self._file_stamp = None
        self._counts = None
        self._launch_timer = QTimer(self)
        self._launch_timer.setSingleShot(True)
        self._launch_timer.timeout.connect(self._launch)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.flush)
        self._poll = QTimer(self)
        self._poll.setInterval(40)
        self._poll.timeout.connect(self._collect)
        self._refresh = QTimer(self)
        self._refresh.setInterval(15 * 60 * 1000)
        self._refresh.timeout.connect(self.invalidate_library)
        self._tools_refresh = QTimer(self)
        self._tools_refresh.setInterval(30 * 60 * 1000)
        self._tools_refresh.timeout.connect(self.invalidate_tools)

    def publish(self, values):
        if self.closed:
            return
        for key, value in values.items():
            if isinstance(value, dict):
                self._pending.setdefault(key, {}).update(value)
            else:
                self._pending[key] = value
        if not self._timer.isActive():
            self._timer.start(35 if self._last else 0)

    def flush(self):
        self._timer.stop()
        if self.closed:
            return
        if self._pending:
            for key, value in self._pending.items():
                if isinstance(value, dict):
                    self._last.setdefault(key, {}).update(value)
                else:
                    self._last[key] = value
            self._pending = {}
        if not self._last:
            return
        previous = self.failed
        try:
            # Runtime roots must never be re-resolved to a different profile
            # after a timer has been scheduled (including test teardown).
            if self.destination != app_status_path():
                raise RuntimeError("Status root changed")
            current = library_stamp(self.host.db)
            if self._file_stamp is not None and current != self._file_stamp:
                self.invalidate_library()
            with open_readonly_database(self.db_path, timeout=.015) as conn:
                conn.execute("BEGIN")
                # Abort instead of publishing fictitious zeros if a writer is busy.
                conn.execute("SELECT 1 FROM tracks LIMIT 1").fetchone()
                readonly = SimpleNamespace(
                    conn=conn, db_path=self.db_path,
                    migration_performed=self.host.db.migration_performed,
                )
                if current != self._count_stamp:
                    self._counts = library_counts(readonly)
                    self._count_stamp = current
                self.writer(
                    readonly, self.host.config, self._last,
                    snapshot=self.snapshot, counts=self._counts,
                )
            self.failed = False
        except Exception:
            self.failed = True
            if not previous:
                self._timer.start(750)
        if self.failed != previous:
            self.changed.emit()

    def start(self):
        if self.closed or self.started:
            return
        self.started = True
        self._refresh.start()
        self._tools_refresh.start()
        self._launch()

    def invalidate_library(self):
        self._file_stamp = self._count_stamp = None
        self.snapshot = replace(
            self.snapshot, files_pending=True, missing=None, files_checked_at=None,
            browser_artists=None, browser_albums=None,
        )
        self._invalidate("files")

    def invalidate_tools(self):
        self.ffmpeg = None
        self.snapshot = replace(
            self.snapshot, tools_pending=True, ffmpeg_ready=False,
            acquisition=AcquisitionReadiness(False),
        )
        self._invalidate("tools")

    def _invalidate(self, kind):
        if self.closed:
            return
        self._revision[kind] += 1
        self._dirty.add(kind)
        if self.started:
            self._launch_timer.start(125)
        self.publish({})
        self.changed.emit()

    def _launch(self):
        if not self.started or self.closed:
            return
        for kind in self._dirty - self._working:
            if kind == "tools":
                folder = portable_root()
                args = (
                    str(self.host.config.get("ffmpeg_location") or "").strip() or None,
                    folder / "tools" if folder else "",
                    Path.home() / "Documents" / "MusicVaultTools" / "ffmpeg",
                )
                operation = _tools
            else:
                try:
                    self._file_stamp = library_stamp(self.host.db)
                except Exception:
                    self._launch_timer.start(500)
                    continue
                args = (self.db_path, self._cancel)
                operation = _library
            self._dirty.remove(kind)
            self._working.add(kind)
            job = _Probe(kind, self._revision[kind], operation, args, self._results)
            QThreadPool.globalInstance().start(job)
        if self._working and not self._poll.isActive():
            self._poll.start()

    def _collect(self):
        if self.closed:
            return
        while True:
            try:
                kind, revision, result = self._results.get_nowait()
            except Empty:
                break
            self._working.discard(kind)
            if self._revision[kind] != revision:
                continue
            if kind == "tools":
                self.ffmpeg, capability = result or (
                    FFmpegDiscoveryResult(False, "unavailable"),
                    AcquisitionReadiness(False, error_code="dependencies_incomplete"),
                )
                self.snapshot = replace(
                    self.snapshot, tools_pending=False,
                    ffmpeg_ready=self.ffmpeg.ready, acquisition=capability,
                )
            else:
                try:
                    current = library_stamp(self.host.db)
                except Exception:
                    current = None
                if current is None or current != self._file_stamp:
                    self.invalidate_library()
                    continue
                missing, albums, artists = result or (None, None, None)
                self.snapshot = replace(
                    self.snapshot, files_pending=False, missing=missing,
                    files_checked_at=_utc_now() if missing is not None else None,
                    browser_albums=albums, browser_artists=artists,
                )
            self.changed.emit()
            self.publish({})
        if not self._launch_timer.isActive():
            self._launch()
        if not self._working:
            self._poll.stop()

    def close(self):
        if self.closed:
            return
        self._cancel.set()
        for timer in (self._poll, self._refresh, self._tools_refresh, self._launch_timer):
            timer.stop()
        self.publish({"playback": {"is_playing": False}, "party_mode_active": False})
        self.flush()
        self.closed = True
        self._timer.stop()
        self._launch_timer.stop()
