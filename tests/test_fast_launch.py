"""Local first-frame, status lifetime, privacy and stale-generation contracts."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject
from PySide6.QtTest import QTest

from music_vault.core import app_status, paths
from music_vault.core.acquisition_runtime import AcquisitionReadiness
from music_vault.core.db import MusicVaultDB
from music_vault.core.ffmpeg import FFmpegDiscoveryResult
from music_vault.ui import status_publisher as sp
from test_ui_system import isolated_ui_window


def test_syncer_and_review_are_not_first_paint_dependencies():
    startup = """
import sys
from music_vault import app
for name in ('yt_dlp', 'requests', 'music_vault.core.youtube_sync', 'music_vault.core.multi_source_sync', 'music_vault.ui.review'):
    assert name not in sys.modules, name
"""
    subprocess.run([sys.executable, "-B", "-c", startup], check=True, timeout=40,
                   env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})


def test_only_library_built_until_first_visit(isolated_ui_window, monkeypatch, qapp):
    w = isolated_ui_window.window
    assert w.sync_center_controller is None
    assert w.sync_page.layout() is None and w.settings_page.layout() is None
    assert w.audio_device_timer.interval() >= 10000
    assert not w.browser_summary_loader._completion_timer.isActive()
    monkeypatch.setattr(w, "read_saved_api_key", lambda: pytest.fail("must not read secret"))
    w.pages.setCurrentIndex(2)
    editor = w.settings_api_key
    assert not editor.text()
    w.settings_download_folder.setText("unsaved")
    w.status_publisher.changed.emit()
    assert w.settings_download_folder.text() == "unsaved"
    w.pages.setCurrentIndex(1)
    controller = w.sync_center_controller
    assert controller is not None
    w.pages.setCurrentIndex(2)
    assert w.settings_api_key is editor
    w.pages.setCurrentIndex(1)
    assert w.sync_center_controller is controller


def test_api_check_only_needs_stored_file_metadata(tmp_path, monkeypatch):
    key = tmp_path / "fixture"
    monkeypatch.setattr(app_status, "youtube_api_key_path", lambda: key)
    monkeypatch.delenv("MUSIC_VAULT_ACCEPTANCE_NO_SECRETS", raising=False)
    monkeypatch.delenv("MUSIC_VAULT_ACCEPTANCE_NO_NETWORK", raising=False)
    assert not app_status._api_ready()
    key.touch()
    assert not app_status._api_ready()
    key.write_text("placeholder", encoding="utf-8")
    monkeypatch.setattr(Path, "open", lambda *_a, **_k: pytest.fail("no secret reads"))
    assert app_status._api_ready()
    assert not app_status._api_ready(SimpleNamespace(migration_performed=True))


def test_uncertain_storage_is_not_counted_as_missing(tmp_path):
    example = tmp_path / "fixture.wav"
    assert app_status.missing_count([example]) == 1
    example.touch()
    assert app_status.missing_count([example]) == 0
    assert app_status.missing_count([tmp_path / "unmounted" / "a.wav"]) is None
    assert app_status.missing_count([r"\\server\share\example.wav"]) is None


@pytest.fixture
def publisher(tmp_path, monkeypatch, qapp):
    root = tmp_path / "offline"
    root.mkdir()
    monkeypatch.setattr(paths, "_configured_data_directory", root)
    monkeypatch.setenv("MUSIC_VAULT_ACCEPTANCE_NO_SECRETS", "1")
    monkeypatch.setenv("MUSIC_VAULT_ACCEPTANCE_NO_NETWORK", "1")
    host = QObject()
    host.db = MusicVaultDB(root / "test.sqlite3", legacy_failure_file=root / "no-failures.txt")
    host.config = {}
    host.db.conn.execute("INSERT INTO tracks(path,title) VALUES (?,?)", (str(root / "missing.wav"), "private"))
    host.db.conn.commit()
    monkeypatch.setattr(sp, "_tools", lambda *_args: (FFmpegDiscoveryResult(False, "not_found"), AcquisitionReadiness(False)))
    publisher = sp.StatusPublisher(host, app_status.write_app_status)
    try:
        yield publisher
    finally:
        publisher.close()
        host.db.close()


def _wait(predicate):
    for _ in range(350):
        if predicate():
            return
        QTest.qWait(15)
    assert predicate()


def _payload(p):
    return json.loads(p.destination.read_text(encoding="utf-8"))


def test_coalescing_health_cache_and_final_flush(publisher, monkeypatch):
    p = publisher
    calls = []
    original = sp.library_counts
    monkeypatch.setattr(sp, "library_counts", lambda db: calls.append(1) or original(db))
    monkeypatch.setattr(app_status, "_missing_track_count", lambda *_: pytest.fail("GUI stat walk"))
    monkeypatch.setattr(app_status, "acquisition_readiness", lambda: pytest.fail("sync on GUI"))
    p.publish({"sync": {"last_sync_status": "failed", "last_sync_error": "redacted"}})
    for i in range(20):
        p.publish({"playback": {"queue_count": i, "is_playing": True, "repeat_mode": "all"}})
    assert not p.destination.exists()
    p.flush()
    doc = _payload(p)
    assert doc["health"]["checking"] and doc["health"]["local_library_ready"]
    assert not doc["health"]["sync_ready"]
    assert doc["library"]["missing_track_count"] is None
    assert "private" not in json.dumps(doc) and "redacted" not in json.dumps(doc)
    p.start()
    _wait(lambda: not p.snapshot.files_pending and not p.snapshot.tools_pending)
    p.flush()
    assert _payload(p)["library"]["missing_track_count"] == 1
    assert _payload(p)["library"]["album_card_count"] == 1
    assert _payload(p)["library"]["availability_checked_at"]
    assert not p._poll.isActive()
    assert len(calls) == 1
    p.publish({"playback": {"is_playing": False}})
    p.close()
    doc = _payload(p)
    assert doc["playback"]["queue_count"] == 19
    assert doc["playback"]["repeat_mode"] == "all"
    assert doc["sync"]["last_sync_status"] == "failed"
    assert not doc["playback"]["is_playing"]
    assert not p._timer.isActive()
    p.publish({"playback": {"is_playing": True}})
    assert _payload(p) == doc


def test_ignored_stale_file_scan_and_tool_generation(publisher, monkeypatch):
    p = publisher
    release = Event()
    calls, locations = [], []

    def scan(path, _cancel):
        calls.append(path)
        if len(calls) == 1:
            release.wait(3)
            return 999, 999, 999
        return 1, 2, 3

    def tools(location, *_args):
        locations.append(location)
        release.wait(3)
        return FFmpegDiscoveryResult(bool(location), "fixture"), AcquisitionReadiness(False)

    monkeypatch.setattr(sp, "_library", scan)
    monkeypatch.setattr(sp, "_tools", tools)
    p.start()
    p.host.config["ffmpeg_location"] = "updated"
    p.invalidate_tools()
    with sqlite3.connect(p.db_path) as other:
        other.execute("INSERT INTO playlists(name) VALUES ('test')")
    release.set()
    _wait(lambda: not p.snapshot.files_pending and not p.snapshot.tools_pending)
    assert p.snapshot.missing == 1 and p.snapshot.browser_artists == 3
    assert len(calls) == 2 and locations == [None, "updated"]
    assert p.snapshot.ffmpeg_ready


def test_status_failure_is_nonfatal_redacted_and_recoverable(publisher, monkeypatch):
    p = publisher
    p.publish({"playback": {"queue_count": 3}})
    with monkeypatch.context() as patch:
        patch.setattr(app_status.os, "replace", lambda *_args: (_ for _ in ()).throw(OSError("private")))
        p.flush()
        assert p.failed and not p.destination.exists()
        assert not list(p.destination.parent.glob("*.tmp"))
    p.flush()
    assert not p.failed
    assert _payload(p)["playback"]["queue_count"] == 3
    assert "private" not in p.destination.read_text(encoding="utf-8")
    p.snapshot = replace(p.snapshot, files_pending=False, missing=3)
    p.invalidate_library()
    assert p.snapshot.missing is None


def test_late_timer_cannot_publish_into_another_profile(publisher, monkeypatch, tmp_path):
    other = tmp_path / "other" / "test.json"
    monkeypatch.setattr(sp, "app_status_path", lambda: other)
    publisher.publish({"playback": {"queue_count": 42}})
    publisher.flush()
    assert publisher.failed and not publisher.destination.exists() and not other.exists()
