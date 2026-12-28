"""One cancellable local library operation. No widgets or startup work in run()."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from time import monotonic

from PySide6.QtCore import QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QProgressDialog

from music_vault.core.db import MusicVaultDB
from music_vault.core.ffmpeg import discover_ffmpeg
from music_vault.core.importer import ScanProgress, import_folder, refresh_covers_for_library
from music_vault.core.paths import portable_root


@dataclass(frozen=True)
class ScanResult:
    importing: bool
    checked: int
    changed: int
    skipped: int
    cancelled: bool
    failed: bool

    def summary(self) -> str:
        action = "Import" if self.importing else "Artwork refresh"
        state = "interrupted" if self.failed else "stopped" if self.cancelled else "complete"
        verb = "imported or refreshed" if self.importing else "covers updated"
        message = f"{action} {state}: {self.changed} {verb}, {self.skipped} skipped."
        return message + (" Check folder access and retry." if self.failed else "")


class _ScanWorker(QThread):
    progress = Signal(int, int, int)

    def __init__(self, parent, db_path, folder, configured_location, discovery):
        super().__init__(parent)
        self.db_path = Path(db_path)
        self.folder = Path(folder) if folder is not None else None
        self.location = configured_location
        self.discovery = discovery
        self.stop = Event()
        self.result = None

    def _resolve_probe(self):
        discovery = self.discovery
        if discovery is None:
            try:
                root = portable_root()
                discovery = discover_ffmpeg(
                    configured_location=self.location,
                    portable_tools_location=root / "tools" if root else None,
                    probe=True, timeout=3.0,
                )
            except (OSError, RuntimeError, ValueError):
                return None
        return discovery.ffprobe_path if discovery.ready else None

    def run(self):
        last_update = 0.0

        def progress(checked, changed, skipped):
            nonlocal last_update
            now = monotonic()
            if now - last_update >= 0.15:
                last_update = now
                self.progress.emit(checked, changed, skipped)

        scan = ScanProgress(cancelled=self.stop.is_set, report=progress)
        failed = False
        try:
            if not self.stop.is_set():
                with closing(MusicVaultDB.open_existing_for_import(self.db_path)) as db:
                    if self.folder is None:
                        refresh_covers_for_library(db, progress=scan)
                    else:
                        import_folder(db, self.folder, resolve_probe=self._resolve_probe, progress=scan)
        except Exception:
            # Do not send private paths, tags or exception details to the UI.
            failed = True
        self.result = ScanResult(
            self.folder is not None, scan.checked, scan.changed, scan.skipped,
            self.stop.is_set(), failed,
        )


class LibraryScan(QProgressDialog):
    """Modeless progress; only the finished thread releases the host's guard."""

    settled = Signal(object)

    def __init__(self, host, folder):
        super().__init__("Preparing…", "Stop", 0, 0, host)
        self.setWindowTitle("Import folder" if folder is not None else "Rescan embedded art")
        self.setMinimumWidth(400)
        self.setMinimumDuration(0)
        self.setAutoClose(False)
        self.setAutoReset(False)
        self.close_when_finished = False
        self._worker = _ScanWorker(
            self, host.db.db_path, folder, str(host.config.get("ffmpeg_location") or "").strip() or None,
            host._last_ffmpeg_discovery,
        )
        self._worker.progress.connect(self._progress)
        self._worker.finished.connect(self._finished)
        self.canceled.connect(self.request_stop)

    def start(self):
        self.show()
        self._start_when_ready()

    def _start_when_ready(self):
        # Initial setup can coincide with the previous startup queue draining.
        # Cancellation still completes through the same thread/cleanup path.
        if not self._worker.stop.is_set() and self.parent().metadata_intelligence_tasks.pending_count:
            self.setLabelText("Waiting for the current metadata task…")
            QTimer.singleShot(200, self, self._start_when_ready)
            return
        self.setLabelText("Checking local files…")
        self._worker.start()

    @Slot()
    def request_stop(self):
        self._worker.stop.set()
        self.setLabelText("Stopping after the current file…")

    @Slot(int, int, int)
    def _progress(self, checked, changed, skipped):
        if not self._worker.stop.is_set():
            self.setLabelText(f"{checked} checked · {changed} updated · {skipped} skipped")

    @Slot()
    def _finished(self):
        self.hide()
        self.settled.emit(self._worker.result)
        self.deleteLater()
