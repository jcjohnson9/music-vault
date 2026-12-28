"""Schema 10→11: old state and old Undo remain independent of discovery."""
from __future__ import annotations

import hashlib
import sqlite3

import pytest

from music_vault.core import db as database_module
from music_vault.core.db import MusicVaultDB, UpgradeDeclined
from music_vault.core.discovery_schema import DISCOVERY_TABLES, required_discovery_indexes
from music_vault.core.discovery_store import DiscoveryStore
from music_vault.core.discovery_terms import Term
from music_vault.metadata.materializer import StaleMetadataProposal, capture_metadata_state
from music_vault.metadata.service import MetadataAction, MetadataService
from test_resolution_schema import established_database, forbid_seeds, snapshot


def _ten(tmp_path):
    path, _ = established_database(tmp_path, 9)
    db = MusicVaultDB(path)
    try:
        with db.conn:
            for name in DISCOVERY_TABLES:
                db.conn.execute(f'DROP TABLE "{name}"')
            db.conn.execute("PRAGMA user_version=10")
        track = db.list_tracks()[0]["id"]
        before = capture_metadata_state(db.conn, track)
        edit = MetadataService(db).apply_manual_actions(track, {"title": MetadataAction.set("Review")})
        assert edit.changed
        return path, track, edit.change_group_id, before, snapshot(db.conn)
    finally:
        db.close()


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_decline_stops_before_any_upgrade(tmp_path):
    path, _, _, _, _ = _ten(tmp_path)
    backups = tmp_path / "new"
    original = _digest(path)
    with pytest.raises(UpgradeDeclined):
        MusicVaultDB(path, backup_dir=backups, confirm_upgrade=lambda: False)
    assert _digest(path) == original and not backups.exists()


def test_schema10_exact_backup_preservation_reopen_and_old_undo(tmp_path, monkeypatch):
    path, track, group, original, old = _ten(tmp_path)
    forbid_seeds(monkeypatch)
    monkeypatch.setattr(MusicVaultDB, "import_legacy_failures", lambda *_: pytest.fail("import"))
    for name in ("create_listening_schema", "create_resolution_schema"):
        monkeypatch.setattr(database_module, name, lambda *_: pytest.fail("old DDL"))
    backups = tmp_path / "approved"
    decisions = []
    db = MusicVaultDB(path, backup_dir=backups, legacy_failure_file="unused",
                      confirm_upgrade=lambda: decisions.append("update") or True)
    try:
        assert decisions == ["update"] and db.migrated_from_version == 10
        assert db.migrated_to_version == db.conn.execute("PRAGMA user_version").fetchone()[0] == 11
        after = snapshot(db.conn)
        assert "sqlite_sequence" in old and "metadata_materializations" in old
        assert {name: after[name] for name in old} == old
        assert set(after) - old.keys() == set(DISCOVERY_TABLES)
        assert not any(after[name]["rows"] for name in DISCOVERY_TABLES)
        assert db.conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        indexes = {r[0] for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert set(required_discovery_indexes()) <= indexes
        backup = db.migration_backup_path
        digest = _digest(backup)
        with sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True) as copy:
            assert snapshot(copy) == old
            assert copy.execute("PRAGMA user_version").fetchone()[0] == 10
            assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert copy.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        db.close()
    monkeypatch.undo()
    db = MusicVaultDB(path, backup_dir=backups, confirm_upgrade=lambda: pytest.fail("prompt"))
    try:
        assert not db.migration_performed and snapshot(db.conn) == after
        assert list(backups.iterdir()) == [backup] and _digest(backup) == digest
        changes = DiscoveryStore(db.conn)
        edit = changes.decide(track, Term("genre", "Jazz"), "include")
        service = MetadataService(db)
        assert service.undo_last_change(track, expected_group_id=group).changed
        assert capture_metadata_state(db.conn, track) == original
        assert changes.latest(track) == edit
        first = service.apply_manual_actions(track, {"album": MetadataAction.set("Before")})
        service.apply_manual_actions(track, {"album": MetadataAction.set("After")})
        with pytest.raises(StaleMetadataProposal):
            service.undo_last_change(track, expected_group_id=first.change_group_id)
        assert db.get_track(track)["album"] == "After"
    finally:
        db.close()


@pytest.mark.parametrize("failure", ["write", "index", "old_index", "schema", "seed", "extra"])
def test_failed_upgrade_is_atomic(tmp_path, monkeypatch, failure):
    path, _, _, _, old = _ten(tmp_path)
    build = database_module.create_discovery_schema
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE INDEX original_lookup ON tracks(title)")

    def faulty(conn):
        build(conn)
        if failure == "write":
            conn.execute("UPDATE tracks SET title='bad'")
        elif failure == "schema":
            conn.execute("ALTER TABLE tracks ADD COLUMN unexpected TEXT")
        elif failure == "index":
            conn.execute(f'DROP INDEX "{required_discovery_indexes()[0]}"')
        elif failure == "old_index":
            conn.execute("DROP INDEX original_lookup")
        elif failure == "extra":
            conn.execute("CREATE TABLE unrelated(id INTEGER)")
        else:
            conn.execute("INSERT INTO discovery_collections VALUES('example','Example','{}')")

    monkeypatch.setattr(database_module, "create_discovery_schema", faulty)
    with pytest.raises(RuntimeError):
        MusicVaultDB(path, backup_dir=tmp_path / "blocked")
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        assert snapshot(db) == old
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='original_lookup'").fetchone()
    assert len(list((tmp_path / "blocked").iterdir())) == 1


def test_update_prompt_defaults_to_decline(qapp, monkeypatch):
    from music_vault import app
    from PySide6.QtWidgets import QMessageBox

    def decline(dialog):
        assert dialog.defaultButton() is dialog.escapeButton()
        assert dialog.defaultButton().text() == "Not now"
        return 0

    monkeypatch.setattr(QMessageBox, "exec", decline)
    assert not app.confirm_discovery_upgrade()


def test_declining_window_leaves_legacy_settings_untouched(tmp_path, qapp, monkeypatch):
    from music_vault import app
    from music_vault.core import paths

    home = tmp_path / "profile"
    data = home / "data"
    data.mkdir(parents=True)
    (home / "music_vault").mkdir()
    (home / "run.py").touch()
    monkeypatch.setenv("MUSIC_VAULT_PROJECT_ROOT", str(home))
    monkeypatch.setenv("MUSIC_VAULT_ACCEPTANCE_NO_SECRETS", "1")
    monkeypatch.setenv("MUSIC_VAULT_ACCEPTANCE_NO_NETWORK", "1")
    monkeypatch.setattr(paths, "_configured_data_directory", None)
    paths._resolved_project_root.cache_clear()
    try:
        assert paths.data_dir() == data
        path, *_ = _ten(data)
        path.rename(data / "music_vault.sqlite3")
        paths.config_path().write_text('{"audio_quality":"256"}', encoding="utf-8")
        before = {p.name: _digest(p) for p in data.iterdir() if p.is_file()}
        monkeypatch.setattr(app, "confirm_discovery_upgrade", lambda: False)
        with pytest.raises(UpgradeDeclined):
            app.MusicVaultWindow()
        assert {p.name: _digest(p) for p in data.iterdir() if p.is_file()} == before
    finally:
        paths._resolved_project_root.cache_clear()
