from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from music_vault.core.db import CURRENT_SCHEMA_VERSION, MusicVaultDB


def test_empty_database_is_created_at_latest_schema(tmp_path: Path):
    db = MusicVaultDB(tmp_path / "new.sqlite3", backup_dir=tmp_path / "backups")
    assert db.conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
    assert db.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert {"source_kind", "source_video_id", "source_upload_date"} <= {
        row[1] for row in db.conn.execute("PRAGMA table_info(tracks)")
    }
    assert db.last_migration_backup is None
    db.close()


def test_first_run_schema_is_atomic_through_final_verification(tmp_path, monkeypatch):
    path = tmp_path / "blank.sqlite3"

    def reject_setup(db):
        assert db.conn.in_transaction
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert "tracks" in db._table_names()
        # A separate reader must not see even the first table yet.
        with closing(sqlite3.connect(path)) as reader:
            assert not reader.execute("SELECT name FROM sqlite_master").fetchall()
        raise RuntimeError("simulated verification failure")

    with monkeypatch.context() as patch:
        patch.setattr(MusicVaultDB, "_verify_database_integrity", reject_setup)
        with pytest.raises(RuntimeError, match="simulated verification failure"):
            MusicVaultDB(path)
    with closing(sqlite3.connect(path)) as reader:
        assert not reader.execute("SELECT name FROM sqlite_master").fetchall()
        assert reader.execute("PRAGMA user_version").fetchone()[0] == 0
    with closing(MusicVaultDB(path)) as db:
        assert db.initialized_new_database and not db.conn.in_transaction
        assert db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    with closing(MusicVaultDB(path)) as reopened:
        assert not reopened.initialized_new_database and not reopened.migration_performed


def test_first_run_does_not_seed_over_another_writer(tmp_path, monkeypatch):
    path = tmp_path / "raced.sqlite3"
    inspect = MusicVaultDB._table_names

    def concurrent_setup(db):
        tables = inspect(db)
        if not db.conn.in_transaction:
            with closing(sqlite3.connect(path)) as other:
                other.execute("CREATE TABLE tracks (id INTEGER PRIMARY KEY)")
        return tables

    monkeypatch.setattr(MusicVaultDB, "_table_names", concurrent_setup)
    with pytest.raises(RuntimeError, match="library changed during setup"):
        MusicVaultDB(path)
    with closing(sqlite3.connect(path)) as reader:
        assert reader.execute("SELECT name FROM sqlite_master").fetchall() == [("tracks",)]
        assert reader.execute("PRAGMA user_version").fetchone()[0] == 0


def test_v0_migration_preserves_tracks_playlists_and_relationships(v0_database, tmp_path):
    path = v0_database()
    db = MusicVaultDB(path, backup_dir=tmp_path / "backups")
    assert db.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 3
    assert db.conn.execute("SELECT name FROM playlists").fetchone()[0] == "Mix"
    assert db.conn.execute("SELECT COUNT(*) FROM playlist_tracks").fetchone()[0] == 1
    db.close()


def test_v0_migration_backfills_youtube_and_clears_false_year(v0_database, tmp_path):
    db = MusicVaultDB(v0_database(), backup_dir=tmp_path / "backups")
    row = db.conn.execute("SELECT * FROM tracks WHERE title='Source date'").fetchone()
    assert row["source_kind"] == "youtube"
    assert row["source_video_id"] == "abcdefghijk"
    assert row["source_upload_date"] == "2021"
    assert row["year"] is None
    db.close()


def test_v0_migration_preserves_credible_canonical_year(v0_database, tmp_path):
    db = MusicVaultDB(v0_database(), backup_dir=tmp_path / "backups")
    canonical = db.conn.execute("SELECT * FROM tracks WHERE title='Canonical'").fetchone()
    local = db.conn.execute("SELECT * FROM tracks WHERE title='Local'").fetchone()
    assert canonical["year"] == "1984"
    assert canonical["source_kind"] == "youtube"
    assert local["year"] == "1999"
    assert local["source_kind"] is None
    db.close()


def test_migration_creates_sqlite_backup_before_nonempty_change(v0_database, tmp_path):
    db = MusicVaultDB(v0_database(), backup_dir=tmp_path / "backups")
    backup = db.last_migration_backup
    assert backup and backup.is_file()
    with sqlite3.connect(backup) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 3
    db.close()


def test_migration_is_idempotent(v0_database, tmp_path):
    path = v0_database()
    first = MusicVaultDB(path, backup_dir=tmp_path / "backups")
    first.close()
    backup_count = len(list((tmp_path / "backups").glob("*.sqlite3")))
    second = MusicVaultDB(path, backup_dir=tmp_path / "backups")
    assert second.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 3
    assert len(list((tmp_path / "backups").glob("*.sqlite3"))) == backup_count
    assert second.last_migration_backup is None
    second.close()
