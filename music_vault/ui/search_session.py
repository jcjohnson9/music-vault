"""One local search cache per window; workers are owned by an open search only."""
from __future__ import annotations

from functools import partial
from queue import Empty, SimpleQueue
import sqlite3
from threading import Event

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer

from music_vault.core.search_catalog import SearchCatalog, library_stamp, load_search_catalog


class SearchCache:
    def __init__(self, db):
        self.db = db
        self.catalog: SearchCatalog | None = None
        self.stamp = None

    def revision(self):
        return library_stamp(self.db)

    def get_index(self):
        """Explicit synchronous access for non-interactive callers, not Ctrl+K."""
        stamp = self.revision()
        if self.catalog is None or stamp != self.stamp:
            snapshot = load_search_catalog(self.db.db_path, Event())
            if stamp != self.revision():
                raise sqlite3.OperationalError("Library changed during search")
            self.catalog, self.stamp = snapshot, stamp
        return self.catalog.index


class _SearchJob(QRunnable):
    """Workers receive plain inputs and a result queue, never widgets or the live connection."""

    def __init__(self, function, results, cancelled):
        super().__init__()
        self.function, self.results, self.cancelled = function, results, cancelled

    def run(self):
        if self.cancelled.is_set():
            return
        try:
            result = self.function()
        except Exception:
            result = None  # No exception text, metadata, paths or queries in diagnostics.
        self.results.put(result)


class SearchSession(QObject):
    """Coalesce to one job plus the newest query; never defer playback actions."""

    def __init__(self, dialog, cache: SearchCache):
        super().__init__(dialog)
        self.dialog, self.cache = dialog, cache
        self._cancelled = Event()
        self._results = SimpleQueue()
        self._timer = QTimer(self)
        self._timer.setInterval(15)
        self._timer.timeout.connect(self._poll)
        self._active = self._wanted = self._display_stamp = None
        self._retries = 0
        dialog.search_requested.connect(self.request)
        dialog.finished.connect(self.close)
        dialog.validate_selection = self.validate_selection

    def close(self):
        self._cancelled.set()
        self._timer.stop()
        self._active = self._wanted = self._display_stamp = None
        self.dialog.validate_selection = None

    def request(self, generation: int, query: str):
        self._wanted = generation, query
        self._retries = 0
        self._advance()

    def _fail(self):
        self._wanted = self._display_stamp = None
        self.dialog.set_pending("Local search is unavailable. Edit your search or reopen it to retry.")

    def _advance(self):
        if self._cancelled.is_set() or self._wanted is None:
            return
        generation, query = self._wanted
        if generation != self.dialog.generation:
            return  # A more recent edit is still debouncing.
        if self._active is not None:
            if self._active[0] == "build":
                self.dialog.set_pending("Preparing local search…")
            return
        try:
            stamp = self.cache.revision()
        except sqlite3.Error:
            self._fail()
            return
        if self.cache.catalog is None or self.cache.stamp != stamp:
            self.dialog.set_pending("Preparing local search…")
            build = partial(load_search_catalog, self.cache.db.db_path, self._cancelled)
            self._start("build", stamp, generation, build)
            return
        index = self.cache.catalog.index
        if not query.strip():
            # Bounded recent identities + actions only, no fuzzy ranking.
            self._display_stamp = stamp
            self.dialog.apply_results(generation, index.search("", limit=self.dialog.RESULT_LIMIT))
            return
        self.dialog.set_pending("Searching…")
        search = partial(index.query_snapshot().search, query, limit=self.dialog.RESULT_LIMIT)
        self._start("query", stamp, generation, search)

    def _start(self, operation, stamp, generation, function):
        self._active = operation, stamp, generation
        QThreadPool.globalInstance().start(_SearchJob(function, self._results, self._cancelled))
        self._timer.start()

    def _poll(self):
        if self._cancelled.is_set() or not self._active:
            return
        try:
            result = self._results.get_nowait()
        except Empty:
            return
        self._timer.stop()
        operation, stamp, generation = self._active
        self._active = None
        if operation == "query" and generation != self.dialog.generation:
            self._advance()
            return
        try:
            current = self.cache.revision()
        except sqlite3.Error:
            self._fail()
            return
        if current != stamp:
            self._retries += 1
            if self._retries > 2:
                self._fail()
                return
        elif result is None:
            self._fail()
            return
        elif operation == "build":
            self.cache.catalog, self.cache.stamp = result, stamp
        else:
            self._display_stamp = stamp
            self.dialog.apply_results(generation, result)
            return
        self._advance()

    def validate_selection(self):
        """Recheck immediately before acting, not on an idle polling loop."""
        try:
            if self._display_stamp == self.cache.stamp == self.cache.revision():
                return True
        except sqlite3.Error:
            self._fail()
            return False
        self.dialog.refresh_results()
        return False
