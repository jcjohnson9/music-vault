from __future__ import annotations

from threading import Event
import time
import wave

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog

from music_vault.core.db import MusicVaultDB
from music_vault.core.library_availability import LibraryAvailability
from music_vault.ui.availability import LibraryAvailabilityDialog


def wait_for(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "Timed out waiting for file review"
        QApplication.processEvents()
        time.sleep(0.005)  # Release the GIL for Python workers on every platform.


def finished(dialog):
    wait_for(lambda: dialog._operation is None)


@pytest.fixture
def review(qapp, tmp_path):
    db = MusicVaultDB(tmp_path / "fixture #1.sqlite3")
    db.upsert_track(tmp_path / "absent.wav", title="<b>Plain text</b>")
    service = LibraryAvailability(db)
    dialog = LibraryAvailabilityDialog(service)
    yield db, service, dialog
    dialog.reject()
    finished(dialog)
    dialog.deleteLater()
    db.close()


def test_plain_selection_offline_and_rescan_are_read_only(review, tmp_path):
    db, service, dialog = review
    db.upsert_track(tmp_path / "offline" / "fixture.wav")
    before = list(db.conn.iterdump())
    dialog.show()
    finished(dialog)
    assert dialog.model.rowCount() == 2
    assert dialog.model.index(0, 0).data() == "<b>Plain text</b>"
    assert dialog.status.textFormat() == Qt.TextFormat.PlainText
    assert dialog.path_field.isReadOnly()
    assert dialog.path_field.text() == str(tmp_path / "absent.wav")
    assert dialog.visibility_button.isEnabled() and dialog.relink_button.isEnabled()
    dialog.table.selectRow(1)
    assert dialog.model.index(1, 1).data() == "Folder offline"
    assert not dialog.visibility_button.isEnabled() and not dialog.relink_button.isEnabled()
    (tmp_path / "offline").mkdir()
    dialog.rescan_button.click()
    finished(dialog)
    assert dialog.table.currentIndex().row() == 1
    assert dialog.model.index(1, 1).data() == "File missing"
    assert dialog.visibility_button.isEnabled() and dialog.relink_button.isEnabled()
    assert list(db.conn.iterdump()) == before and not dialog.changed
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    assert not dialog.isVisible()


def test_cancel_hide_recover_and_unhide(review, tmp_path, monkeypatch):
    db, service, dialog = review
    before = list(db.conn.iterdump())
    dialog.show()
    finished(dialog)
    monkeypatch.setattr(dialog, "_confirm", lambda text: False)
    dialog.visibility_button.click()
    assert dialog._operation is None and not dialog.changed
    monkeypatch.setattr(dialog, "_confirm", lambda text: True)
    dialog.visibility_button.click()
    finished(dialog)
    assert dialog.changed and dialog.model.index(0, 2).data() == "Hidden"
    assert service.hidden_track_ids() == {dialog.model.rows[0].track_id}
    (tmp_path / "absent.wav").touch()
    dialog.rescan_button.click()
    finished(dialog)
    assert dialog.model.index(0, 1).data() == "File found"
    assert dialog.visibility_button.text() == "Unhide track"
    assert not dialog.relink_button.isEnabled()
    dialog.visibility_button.click()
    finished(dialog)
    assert not dialog.model.rows and not service.hidden_track_ids()
    assert list(db.conn.iterdump()) == before
    dialog.close_button.click()
    assert not dialog.isVisible() and dialog.changed


def test_relink_requires_explicit_confirmation_and_only_changes_path(review, tmp_path, monkeypatch):
    db, service, dialog = review
    target = tmp_path / "renamed.wav"
    with wave.open(str(target), "wb") as stream:
        stream.setparams((1, 2, 8000, 0, "NONE", "none"))
        stream.writeframes(b"\0\0" * 8000)
    before = target.read_bytes()
    dialog.show()
    finished(dialog)
    original = dialog.model.rows[0]
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **kw: ("", ""))
    dialog.relink_button.click()
    assert not dialog.changed and dialog._operation is None
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **kw: (str(target), ""))
    confirmations = []
    monkeypatch.setattr(dialog, "_confirm", confirmations.append)
    dialog.relink_button.click()
    assert str(target) in confirmations[0] and original.path in confirmations[0]
    assert service.snapshot(original.track_id) == original and not dialog.changed
    monkeypatch.setattr(dialog, "_confirm", lambda text: True)
    dialog.relink_button.click()
    finished(dialog)
    assert dialog.changed and not dialog.model.rows
    assert service.snapshot(original.track_id).path == str(target)
    assert target.read_bytes() == before


def test_error_is_safe_and_stale_selection_cannot_hide_recovered_file(review, tmp_path, monkeypatch):
    db, service, dialog = review

    def fail(service):
        raise OSError("private/path")

    with monkeypatch.context() as patch:
        patch.setattr(LibraryAvailability, "scan", fail)
        dialog.show()
        finished(dialog)
        assert "private" not in dialog.status.text() and "Rescan" in dialog.status.text()
    dialog.rescan_button.click()
    finished(dialog)
    (tmp_path / "absent.wav").touch()
    monkeypatch.setattr(dialog, "_confirm", lambda text: True)
    dialog.visibility_button.click()
    finished(dialog)
    assert not service.hidden_track_ids() and not dialog.changed
    assert not dialog.visibility_button.isEnabled()
    dialog.rescan_button.click()
    finished(dialog)
    assert not dialog.model.rows and "available" in dialog.status.text()


@pytest.mark.parametrize("operation,escape", [("scan", True), ("hide", True), ("hide", False)])
def test_closing_abandons_scan_but_finishes_confirmed_write(review, monkeypatch, operation, escape):
    db, service, dialog = review
    started, unblock, completed = Event(), Event(), Event()
    original = getattr(LibraryAvailability, operation)

    def delayed(*args):
        started.set()
        try:
            assert unblock.wait(5)
            return original(*args)
        finally:
            completed.set()

    monkeypatch.setattr(LibraryAvailability, operation, delayed)
    monkeypatch.setattr(dialog, "_confirm", lambda text: True)
    dialog.show()
    try:
        if operation == "hide":
            finished(dialog)
            dialog.visibility_button.click()
        wait_for(started.is_set)
        assert not dialog.rescan_button.isEnabled() and not dialog.visibility_button.isEnabled()
        if escape:
            QTest.keyClick(dialog, Qt.Key.Key_Escape)
        else:
            dialog.close()
        assert dialog.isVisible() == (operation == "hide")
    finally:
        unblock.set()
    wait_for(completed.is_set)
    finished(dialog)
    assert not dialog.isVisible()
    assert dialog.changed == bool(service.hidden_track_ids()) == (operation == "hide")
