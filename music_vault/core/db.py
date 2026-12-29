from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .paths import database_path
from .discovery_schema import DISCOVERY_TABLES, create_discovery_schema, required_discovery_indexes
from .listening_schema import create_listening_schema, required_listening_indexes
from .listening_store import ListeningStore
from .media_quality_schema import (
    create_media_quality_schema,
    get_track_media_quality as get_track_media_quality_row,
    seed_existing_track_media_quality,
    track_media_quality_summary as aggregate_track_media_quality,
    upsert_track_media_quality as upsert_track_media_quality_row,
)
from .playlist_membership import PlaylistMembershipService, PlaylistRemovalResult
from .safety import extract_source_video_id, normalize_source_upload_date, sanitize_error_text
from .sync_schema import (
    SOURCE_IDENTITY_CONFLICTS_TABLE,
    SOURCE_TRACK_IDENTITIES_TABLE,
    backfill_source_track_identities,
    create_sync_schema,
    seed_existing_playlist_origins,
    utc_now as sync_utc_now,
)
from music_vault.metadata.schema import (
    create_metadata_schema,
    normalize_release_date,
    seed_existing_metadata,
)
from music_vault.metadata.remediation_schema import create_remediation_schema
from music_vault.metadata.resolution_schema import create_resolution_schema, required_resolution_indexes
from music_vault.metadata.artist_credits import seed_existing_artist_credits
from music_vault.metadata.intelligence_schema import (
    create_metadata_intelligence_schema,
    seed_existing_metadata_field_extensions,
)
from music_vault.metadata.canonical_albums import (
    create_canonical_media_schema,
    seed_existing_canonical_albums,
    upsert_track_canonical_album,
)


CURRENT_SCHEMA_VERSION = 11
_LEGACY_FAILURE_IMPORT_KEY = "legacy_failure_file_imported_v2"
_VALID_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class UpgradeDeclined(Exception):
    """The desktop user chose to leave an older library untouched."""


class MusicVaultDB:
    @classmethod
    def open_existing_for_import(cls, db_path: str | Path) -> MusicVaultDB:
        """Worker-owned connection; never initialize, migrate or seed at open."""
        return cls(db_path, _existing_only=True)

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        backup_dir: str | Path | None = None,
        youtube_download_root: str | Path | None = None,
        legacy_failure_file: str | Path | None = None,
        _existing_only: bool = False,
        confirm_upgrade=None,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else database_path()
        self.backup_dir = (
            Path(backup_dir) if backup_dir is not None else self.db_path.parent / "backups"
        )
        self.youtube_download_root = (
            Path(youtube_download_root).expanduser().resolve()
            if youtube_download_root is not None
            else None
        )
        # These facts describe only this database object's startup.  They are
        # deliberately process-local: an old backup on disk must never make a
        # later, already-current launch look like it just performed a
        # migration.
        self.migration_performed = False
        self.migrated_from_version: int | None = None
        self.migrated_to_version: int | None = None
        self.migration_backup_path: Path | None = None
        self.initialized_new_database = False
        self.last_migration_backup: Path | None = None

        if _existing_only:
            self.conn = sqlite3.connect(self.db_path.absolute().as_uri() + "?mode=rw", uri=True)
            if self.conn.execute("PRAGMA user_version").fetchone()[0] != CURRENT_SCHEMA_VERSION:
                self.conn.close()
                raise RuntimeError("Import requires an existing current library.")
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        if not _existing_only:
            try:
                if (confirm_upgrade is not None
                        and self.conn.execute("PRAGMA user_version").fetchone()[0] == 10
                        and not confirm_upgrade()):
                    raise UpgradeDeclined
                self.migrate()
            except BaseException:
                self.conn.close()
                raise
        self.listening = ListeningStore(self.conn)

        if legacy_failure_file is not None and self.migrated_from_version != 10:
            self.import_legacy_failures(legacy_failure_file)

    def close(self) -> None:
        self.conn.close()

    def _table_names(self) -> set[str]:
        return {
            str(row[0])
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }

    def _column_names(self, table: str) -> set[str]:
        return {str(row[1]) for row in self.conn.execute(f"PRAGMA table_info({table})")}

    @staticmethod
    def _quoted_identifier(value: str) -> str:
        return '"' + str(value).replace('"', '""') + '"'

    def _has_user_data(self) -> bool:
        for table in self._table_names():
            identifier = self._quoted_identifier(table)
            row = self.conn.execute(f"SELECT 1 FROM {identifier} LIMIT 1").fetchone()
            if row is not None:
                return True
        return False

    def _create_pre_migration_backup(self, target_version: int) -> Path:
        expected_counts = self._aggregate_counts(self.conn)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        candidate = self.backup_dir / (
            f"music_vault_pre_schema_v{target_version}_{timestamp}.sqlite3"
        )
        counter = 1
        while candidate.exists():
            candidate = self.backup_dir / (
                f"music_vault_pre_schema_v{target_version}_{timestamp}_{counter}.sqlite3"
            )
            counter += 1

        destination = sqlite3.connect(candidate)
        try:
            self.conn.backup(destination)
        finally:
            destination.close()

        self._verify_backup(candidate, expected_counts=expected_counts)

        self.last_migration_backup = candidate
        self.migration_backup_path = candidate
        return candidate

    @staticmethod
    def _aggregate_counts(connection: sqlite3.Connection) -> dict[str, int]:
        tables = sorted(
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        )
        return {
            table: int(
                connection.execute(
                    f"SELECT COUNT(*) FROM {MusicVaultDB._quoted_identifier(table)}"
                ).fetchone()[0]
            )
            for table in tables
        }

    @classmethod
    def _verify_backup(
        cls,
        path: str | Path,
        *,
        expected_counts: dict[str, int] | None = None,
    ) -> None:
        backup_path = Path(path)
        if not backup_path.is_file() or backup_path.stat().st_size <= 0:
            raise RuntimeError("The pre-migration database backup was not created correctly.")
        connection = sqlite3.connect(f"file:{backup_path.as_posix()}?mode=ro", uri=True)
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or str(integrity[0]).casefold() != "ok":
                raise RuntimeError("The pre-migration database backup failed integrity verification.")
            if expected_counts is not None and cls._aggregate_counts(connection) != expected_counts:
                raise RuntimeError("The pre-migration database backup failed count verification.")
        finally:
            connection.close()

    def _create_base_tables(self) -> None:
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                title TEXT,
                artist TEXT,
                album TEXT,
                album_artist TEXT,
                year TEXT,
                duration_seconds REAL,
                cover_path TEXT,
                source_url TEXT,
                musicbrainz_recording_id TEXT,
                musicbrainz_release_id TEXT,
                source_kind TEXT,
                source_video_id TEXT,
                source_upload_date TEXT,
                release_date TEXT,
                metadata_updated_at TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS playlists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS playlist_tracks (
                playlist_id INTEGER NOT NULL,
                track_id INTEGER NOT NULL,
                position INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (playlist_id, track_id),
                FOREIGN KEY (playlist_id) REFERENCES playlists(id),
                FOREIGN KEY (track_id) REFERENCES tracks(id)
            )
        """)

    def _add_track_source_columns(self) -> None:
        columns = self._column_names("tracks")
        for column, definition in (
            ("source_kind", "TEXT"),
            ("source_video_id", "TEXT"),
            ("source_upload_date", "TEXT"),
        ):
            if column not in columns:
                self.conn.execute(f"ALTER TABLE tracks ADD COLUMN {column} {definition}")

    def _create_support_tables_and_indexes(self) -> None:
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_failures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                playlist_id TEXT NOT NULL,
                playlist_title TEXT,
                video_id TEXT NOT NULL,
                title TEXT,
                reason TEXT NOT NULL,
                error_category TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 1,
                first_attempt_at TEXT NOT NULL,
                last_attempt_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'unresolved',
                resolved_at TEXT,
                UNIQUE (playlist_id, video_id)
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracks_source_video_id ON tracks(source_video_id)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracks_source_kind ON tracks(source_kind)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sync_failures_status ON sync_failures(status)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sync_failures_video_id ON sync_failures(video_id)"
        )

    def _path_is_in_youtube_root(self, value: str) -> bool:
        if self.youtube_download_root is None:
            return False
        try:
            return Path(value).expanduser().resolve().is_relative_to(self.youtube_download_root)
        except Exception:
            return False

    def _backfill_youtube_source_fields(self) -> None:
        rows = self.conn.execute("""
            SELECT id, path, year, musicbrainz_recording_id, musicbrainz_release_id,
                   source_kind, source_video_id, source_upload_date
            FROM tracks
        """).fetchall()

        for row in rows:
            video_id = row["source_video_id"] or extract_source_video_id(row["path"])
            source_kind = str(row["source_kind"] or "").strip().casefold()
            is_youtube = (
                source_kind == "youtube"
                or bool(video_id)
                or self._path_is_in_youtube_root(row["path"])
            )
            if not is_youtube:
                continue

            updates: dict[str, object] = {}
            if row["source_kind"] != "youtube":
                updates["source_kind"] = "youtube"
            if video_id and not row["source_video_id"]:
                updates["source_video_id"] = video_id

            credible_canonical = bool(
                str(row["musicbrainz_recording_id"] or "").strip()
                or str(row["musicbrainz_release_id"] or "").strip()
            )
            if not credible_canonical and row["year"]:
                if not row["source_upload_date"]:
                    source_date = normalize_source_upload_date(row["year"])
                    if source_date:
                        updates["source_upload_date"] = source_date
                updates["year"] = None

            if updates:
                assignments = ", ".join(f"{column}=?" for column in updates)
                self.conn.execute(
                    f"UPDATE tracks SET {assignments}, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    [*updates.values(), row["id"]],
                )

    def _verify_database_integrity(self) -> None:
        if int(self.conn.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
            raise RuntimeError("SQLite foreign-key enforcement is not enabled.")
        foreign_key_issues = self.conn.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_issues:
            raise RuntimeError("The database migration produced a foreign-key violation.")
        integrity = self.conn.execute("PRAGMA integrity_check").fetchone()
        if integrity is None or str(integrity[0]).casefold() != "ok":
            raise RuntimeError("The database failed its post-migration integrity check.")

    def _verify_existing_table_counts_preserved(
        self,
        baseline: dict[str, int],
        *,
        allowed_reductions: dict[str, int] | None = None,
    ) -> None:
        """Reject unexplained row loss from any pre-existing table.

        Schema 7 may intentionally remove an unreferenced duplicate artist
        after its credits, aliases, provider identity, and relationships have
        been preserved on the canonical row.  Callers must bound that one
        intentional reduction from the consolidation report; every other
        pre-existing table remains strictly count-preserving.
        """

        current = self._aggregate_counts(self.conn)
        reductions = allowed_reductions or {}
        missing_tables = sorted(set(baseline) - set(current))
        reduced = sorted(
            table
            for table, count in baseline.items()
            if table in current
            and count - current[table] > max(0, int(reductions.get(table, 0)))
        )
        if missing_tables or reduced:
            details: list[str] = []
            if missing_tables:
                details.append("missing tables: " + ", ".join(missing_tables))
            if reduced:
                details.append("reduced row counts: " + ", ".join(reduced))
            raise RuntimeError(
                "The database migration did not preserve prior state ("
                + "; ".join(details)
                + ")."
            )

    @classmethod
    def _table_fingerprints(
        cls, connection: sqlite3.Connection, tables=None, *, preserved_columns=None,
    ) -> dict[str, str]:
        """Private full-row/schema comparison; values never enter diagnostics.

        Sorting row digests handles tables without rowid and duplicate rows,
        without retaining large private text/blob values in a second copy.
        SQLite's sequence state is included, but internal index data is not.
        """
        definitions = dict(connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='table' "
            "AND (name NOT LIKE 'sqlite_%' OR name='sqlite_sequence')"
        ))
        result = {}
        for table in sorted(definitions if tables is None else tables):
            if table not in definitions:
                raise RuntimeError("An existing table disappeared during listening migration.")
            definition = str(definitions[table])
            projection = "*"
            if preserved_columns is not None:
                expected = preserved_columns[table]
                actual = tuple(tuple(row) for row in connection.execute(
                    f"PRAGMA table_info({cls._quoted_identifier(table)})"
                ))
                if actual != expected:
                    addition = ((len(expected), "credited_as", "TEXT", 0, None, 0),)
                    if (table != "track_artist_credits" or actual != expected + addition
                            or any(column[1] == "credited_as" for column in expected)):
                        raise RuntimeError("The additive migration changed existing column definitions.")
                    if connection.execute(
                        "SELECT 1 FROM track_artist_credits WHERE credited_as IS NOT NULL LIMIT 1"
                    ).fetchone() is not None:
                        raise RuntimeError("The additive migration backfilled artist credits.")
                    # SQLite appends columns before trailing table constraints
                    # (or the closing parenthesis). Compare the original SQL and
                    # complete old-column projection, not just aggregate counts.
                    definition, removed = re.subn(
                        r",\s*credited_as\s+TEXT(?=\s*[,\)])", "", definition,
                        flags=re.IGNORECASE,
                    )
                    if removed != 1:
                        raise RuntimeError("Could not verify the additive artist-credit definition.")
                projection = ",".join(cls._quoted_identifier(column[1]) for column in expected)
            digest = hashlib.sha256(definition.encode("utf-8"))
            rows = sorted(
                hashlib.sha256(repr(tuple(row)).encode("utf-8")).digest()
                for row in connection.execute(f"SELECT {projection} FROM {cls._quoted_identifier(table)}")
            )
            for row in rows:
                digest.update(row)
            result[table] = digest.hexdigest()
        return result

    def _migrate_additive_only(self, version: int) -> None:
        baseline = self._table_fingerprints(self.conn)

        def objects(conn):
            return set(tuple(row) for row in conn.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE type <> 'table'"
            ))

        original_objects = objects(self.conn)
        columns = {
            table: tuple(tuple(row) for row in self.conn.execute(
                f"PRAGMA table_info({self._quoted_identifier(table)})"
            )) for table in baseline
        }
        counts = self._aggregate_counts(self.conn)
        if version == 10 or self._has_user_data():
            backup = self._create_pre_migration_backup(CURRENT_SCHEMA_VERSION)
            connection = sqlite3.connect(backup.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                if (connection.execute("PRAGMA user_version").fetchone()[0] != version
                        or objects(connection) != original_objects
                        or self._table_fingerprints(connection) != baseline):
                    raise RuntimeError("The additive migration backup failed full-row preservation verification.")
            finally:
                connection.close()
        self.conn.execute("BEGIN IMMEDIATE")
        with self.conn:
            if (self.conn.execute("PRAGMA user_version").fetchone()[0] != version
                    or objects(self.conn) != original_objects
                    or self._table_fingerprints(self.conn) != baseline):
                raise RuntimeError("The database changed while preparing its additive migration.")
            if version < 10:
                create_listening_schema(self.conn)
                create_resolution_schema(self.conn)
            create_discovery_schema(self.conn)
            # v10 needs no edits to any old table, including credit columns.
            if self._table_fingerprints(
                self.conn, baseline, preserved_columns=columns if version < 10 else None,
            ) != baseline:
                raise RuntimeError("The additive migration changed existing table values or structure.")
            self._verify_existing_table_counts_preserved(counts)
            if not original_objects <= objects(self.conn):
                raise RuntimeError("The additive migration altered an existing index, trigger or view.")
            if version == 10:
                expected = (set(baseline) - {"sqlite_sequence"}) | set(DISCOVERY_TABLES)
                if self._table_names() != expected or any(
                    kind != "index" or table not in DISCOVERY_TABLES
                    for kind, _, table, _ in objects(self.conn) - original_objects
                ):
                    raise RuntimeError("Unexpected objects in the discovery migration.")
            for table in self._table_names() - set(baseline):
                if self.conn.execute(f"SELECT 1 FROM {self._quoted_identifier(table)} LIMIT 1").fetchone():
                    raise RuntimeError("The additive migration unexpectedly populated a new table.")
            indexes = {row[0] for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            required = required_resolution_indexes() + required_listening_indexes() + required_discovery_indexes()
            if not set(required) <= indexes:
                raise RuntimeError("The additive migration is missing a required evidence index or browse index.")
            self._verify_database_integrity()
            self.conn.execute(f"PRAGMA user_version={CURRENT_SCHEMA_VERSION}")
        self.migration_performed = True
        self.migrated_from_version = version
        self.migrated_to_version = CURRENT_SCHEMA_VERSION

    def migrate(self) -> None:
        version = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        if version > CURRENT_SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {version} is newer than supported version "
                f"{CURRENT_SCHEMA_VERSION}."
            )

        tables = self._table_names()
        is_new_database = not tables.intersection({"tracks", "playlists", "playlist_tracks"})

        if is_new_database:
            # A sqlite3 context alone does not begin a transaction for DDL.
            # Commit the entire blank library once, after the integrity check.
            self.conn.execute("BEGIN IMMEDIATE")
            with self.conn:
                if (self.conn.execute("PRAGMA user_version").fetchone()[0] != version
                        or self._table_names() != tables):
                    raise RuntimeError("The library changed during setup. Reopen Music Vault.")
                self._create_base_tables()
                self._create_support_tables_and_indexes()
                create_metadata_schema(self.conn)
                create_remediation_schema(self.conn)
                create_sync_schema(self.conn)
                create_metadata_intelligence_schema(self.conn)
                create_resolution_schema(self.conn)
                seed_existing_metadata_field_extensions(self.conn)
                seed_existing_artist_credits(self.conn)
                create_canonical_media_schema(self.conn)
                seed_existing_canonical_albums(self.conn)
                create_media_quality_schema(self.conn)
                seed_existing_track_media_quality(self.conn)
                create_listening_schema(self.conn)
                create_discovery_schema(self.conn)
                self.conn.execute(f"PRAGMA user_version={CURRENT_SCHEMA_VERSION}")
                self._verify_database_integrity()
            self.initialized_new_database = True
            return

        # 10 gets empty discovery tables only. 8/9 also get the missing
        # listening/evidence schema and nullable credit, never metadata repair.
        if version in {8, 9, 10}:
            self._migrate_additive_only(version)
            return

        if version < CURRENT_SCHEMA_VERSION:
            baseline_counts = self._aggregate_counts(self.conn)
            if self._has_user_data():
                self._create_pre_migration_backup(CURRENT_SCHEMA_VERSION)

            # Own one explicit transaction from the first schema mutation
            # through the Batch 10.5 repair marker and final integrity gate.
            # This prevents an empty/near-empty legacy database from letting
            # a nested repair context commit before migration verification.
            self.conn.execute("BEGIN IMMEDIATE")
            with self.conn:
                self._create_base_tables()
                self._add_track_source_columns()
                self._create_support_tables_and_indexes()
                create_metadata_schema(self.conn)
                # Schema-v4 databases already carry the trustworthy metadata
                # state. Avoid rewriting its observation timestamps merely to
                # install the additive Batch 10 structures.
                if version < 4:
                    self._backfill_youtube_source_fields()
                    seed_existing_metadata(self.conn)
                create_remediation_schema(self.conn)
                create_sync_schema(self.conn)
                seed_existing_playlist_origins(self.conn)
                backfill_source_track_identities(self.conn)
                create_metadata_intelligence_schema(self.conn)
                create_resolution_schema(self.conn)
                seed_existing_metadata_field_extensions(self.conn)
                seed_existing_artist_credits(self.conn)
                create_canonical_media_schema(self.conn)
                # Future pre-v7 databases receive the corrected Batch 10.5
                # stored-evidence pass in this migration transaction.  The
                # orchestrator constructs no provider client and never reads
                # or writes media, tags, secrets, or portrait files.  Current
                # schema-7 startup deliberately does not invoke this repair.
                allowed_artist_reductions = 0
                allowed_credit_reductions = 0
                if version < 7:
                    from music_vault.metadata.acceptance_repair import (
                        apply_metadata_acceptance_repair,
                    )

                    consolidation = apply_metadata_acceptance_repair(self)
                    allowed_artist_reductions = max(
                        0, int(consolidation.deleted_artist_count)
                    )
                    allowed_credit_reductions = max(
                        0, int(consolidation.deleted_credit_count)
                    )
                create_media_quality_schema(self.conn)
                seed_existing_track_media_quality(self.conn)
                create_listening_schema(self.conn)
                create_discovery_schema(self.conn)
                self.conn.execute(f"PRAGMA user_version={CURRENT_SCHEMA_VERSION}")
                self._verify_existing_table_counts_preserved(
                    baseline_counts,
                    allowed_reductions={
                        "artists": allowed_artist_reductions,
                        "track_artist_credits": allowed_credit_reductions,
                    },
                )
                self._verify_database_integrity()
            self.migration_performed = True
            self.migrated_from_version = version
            self.migrated_to_version = CURRENT_SCHEMA_VERSION
            return

        # Current startup never reseeds or repairs existing metadata. The
        # listening DDL is idempotent and cannot transform prior library rows.
        if version == CURRENT_SCHEMA_VERSION:
            self.conn.execute("BEGIN IMMEDIATE")
            with self.conn:
                create_listening_schema(self.conn)
                create_discovery_schema(self.conn)
                create_resolution_schema(self.conn)
                self._verify_database_integrity()

    def upsert_track(
        self,
        path: str | Path,
        title: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        album_artist: str | None = None,
        release_date: str | None = None,
        year: str | None = None,
        cover_path: str | None = None,
        duration_seconds: float | None = None,
        source_kind: str | None = None,
        source_video_id: str | None = None,
        source_upload_date: str | None = None,
        commit: bool = True,
    ) -> int:
        resolved_path = str(Path(path).resolve())
        normalized_source_kind = str(source_kind or "").strip().casefold() or None
        raw_release_date = release_date if release_date not in (None, "") else year
        canonical_release_date = (
            normalize_release_date(raw_release_date)
            if raw_release_date not in (None, "")
            else None
        )
        metadata_values = {
            "title": title,
            "artist": artist,
            "album": album,
            "album_artist": album_artist,
            "release_date": canonical_release_date,
            "artwork": cover_path,
        }
        source_values = {
            "source_video_id": source_video_id,
            "source_upload_date": source_upload_date,
        }
        values = {**metadata_values, **source_values}
        present = {key: value for key, value in values.items() if value not in (None, "")}

        def perform_upsert() -> int:
            track_was_present = self.conn.execute(
                "SELECT 1 FROM tracks WHERE path=?",
                (resolved_path,),
            ).fetchone() is not None
            self.conn.execute("""
                INSERT INTO tracks (
                    path, duration_seconds, source_kind, source_video_id, source_upload_date
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    duration_seconds=COALESCE(excluded.duration_seconds, tracks.duration_seconds),
                    source_kind=COALESCE(excluded.source_kind, tracks.source_kind),
                    source_video_id=COALESCE(excluded.source_video_id, tracks.source_video_id),
                    source_upload_date=COALESCE(excluded.source_upload_date, tracks.source_upload_date),
                    updated_at=CURRENT_TIMESTAMP
            """, (
                resolved_path,
                duration_seconds,
                normalized_source_kind,
                source_video_id,
                source_upload_date,
            ))
            row = self.conn.execute(
                "SELECT id, source_kind, source_video_id FROM tracks WHERE path=?",
                (resolved_path,),
            ).fetchone()
            if row is None:
                raise RuntimeError("The track could not be created or refreshed.")
            track_id = int(row["id"])
            from music_vault.metadata.service import MetadataService

            service = MetadataService(self)
            service.ensure_field_states(track_id, commit=False)
            if present:
                effective_source = str(
                    normalized_source_kind or row["source_kind"] or "embedded"
                ).strip().casefold()
                service.record_source_observations(
                    track_id,
                    provider="youtube" if effective_source == "youtube" else "embedded",
                    values=present,
                    provider_reference=source_video_id or row["source_video_id"],
                    apply_effective=True,
                    reason=(
                        "track_upsert" if track_was_present else "initial_track_upsert"
                    ),
                    commit=False,
                )
            effective_kind = str(normalized_source_kind or row["source_kind"] or "").strip()
            effective_external_id = str(
                source_video_id or row["source_video_id"] or ""
            ).strip()
            if effective_kind.casefold() == "youtube" and effective_external_id:
                self.register_source_identity(
                    "youtube", effective_external_id, track_id, commit=False
                )
            seed_existing_artist_credits(self.conn, (track_id,))
            upsert_track_canonical_album(self.conn, track_id)
            create_media_quality_schema(self.conn)
            seed_existing_track_media_quality(self.conn, (track_id,))
            return track_id

        if commit:
            with self.conn:
                return perform_upsert()
        return perform_upsert()

    def update_track_metadata(self, track_id: int, **fields) -> None:
        if "metadata_updated_at" in fields:
            raise ValueError("metadata_updated_at is owned by MetadataService.")

        effective: dict[str, object] = {
            name: fields[name]
            for name in (
                "title",
                "artist",
                "album",
                "album_artist",
                "release_date",
                "original_release_date",
                "version_type",
                "version_label",
            )
            if name in fields
        }
        if "release_date" not in effective and "year" in fields:
            effective["release_date"] = fields["year"]
        if "cover_path" in fields:
            effective["artwork"] = fields["cover_path"]

        direct_allowed = {
            "duration_seconds",
            "source_url",
            "musicbrainz_recording_id",
            "musicbrainz_release_id",
            "source_kind",
            "source_video_id",
            "source_upload_date",
            "discogs_release_id",
            "discogs_master_id",
            "discogs_track_position",
            "recording_group_key",
        }
        updates = {key: fields[key] for key in direct_allowed if key in fields}
        if "source_kind" in updates:
            updates["source_kind"] = (
                str(updates["source_kind"] or "").strip().casefold() or None
            )
        if not updates and not effective:
            return

        with self.conn:
            if updates:
                set_clause = ", ".join(f"{key}=?" for key in updates)
                cursor = self.conn.execute(
                    f"UPDATE tracks SET {set_clause}, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    [*updates.values(), int(track_id)],
                )
                if cursor.rowcount == 0:
                    raise KeyError(f"Track {track_id} does not exist.")
            if effective:
                from music_vault.metadata.service import MetadataService

                MetadataService(self).record_source_observations(
                    int(track_id),
                    provider="embedded",
                    values=effective,
                    apply_effective=True,
                    actor="system",
                    reason="legacy_metadata_update",
                    commit=False,
                )
            upsert_track_canonical_album(self.conn, int(track_id))

    @staticmethod
    def _track_select() -> str:
        return (
            "id, title, artist, album, album_artist, release_date, year, path, "
            "cover_path, duration_seconds, created_at, source_kind, source_video_id, "
            "source_upload_date, musicbrainz_recording_id, musicbrainz_release_id, "
            "metadata_updated_at, original_release_date, version_type, version_label, "
            "discogs_release_id, discogs_master_id, discogs_track_position, "
            "recording_group_key"
        )

    def list_tracks(self) -> list[sqlite3.Row]:
        return list(self.conn.execute(f"""
            SELECT {self._track_select()}
            FROM tracks
            ORDER BY artist COLLATE NOCASE, album COLLATE NOCASE, title COLLATE NOCASE
        """))

    def list_recent_tracks(self, limit: int = 150) -> list[sqlite3.Row]:
        return list(self.conn.execute(f"""
            SELECT {self._track_select()}
            FROM tracks
            ORDER BY created_at DESC, id DESC
            LIMIT ?
        """, (limit,)))

    def list_downloaded_tracks(self) -> list[sqlite3.Row]:
        return list(self.conn.execute(f"""
            SELECT {self._track_select()}
            FROM tracks
            WHERE source_kind='youtube'
            ORDER BY created_at DESC, artist COLLATE NOCASE, title COLLATE NOCASE
        """))

    def get_track(self, track_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()

    def get_track_media_quality(self, track_id: int) -> Optional[sqlite3.Row]:
        return get_track_media_quality_row(self.conn, int(track_id))

    def upsert_track_media_quality(
        self,
        track_id: int,
        *,
        commit: bool = True,
        **quality_facts: object,
    ) -> sqlite3.Row:
        def persist() -> sqlite3.Row:
            if self.get_track(int(track_id)) is None:
                raise KeyError(f"Track {int(track_id)} does not exist.")
            return upsert_track_media_quality_row(
                self.conn,
                int(track_id),
                **quality_facts,
            )

        if commit:
            with self.conn:
                return persist()
        return persist()

    def track_media_quality_summary(self) -> dict[str, int]:
        return aggregate_track_media_quality(self.conn)

    def canonical_track_id(
        self,
        source_kind: str,
        external_track_id: str,
        *,
        require_existing_file: bool = False,
    ) -> int | None:
        normalized_kind = str(source_kind or "").strip().casefold()
        normalized_external_id = str(external_track_id or "").strip()
        if not normalized_kind or not normalized_external_id:
            return None
        row = self.conn.execute(
            f"""
            SELECT identities.track_id, tracks.path
            FROM {SOURCE_TRACK_IDENTITIES_TABLE} AS identities
            JOIN tracks ON tracks.id=identities.track_id
            WHERE identities.source_kind=? AND identities.external_track_id=?
            """,
            (normalized_kind, normalized_external_id),
        ).fetchone()
        if row is None:
            return None
        if require_existing_file and not Path(str(row["path"])).is_file():
            return None
        return int(row["track_id"])

    @staticmethod
    def _identity_claim_key(row: sqlite3.Row) -> tuple[int, int]:
        try:
            exists_rank = 0 if Path(str(row["path"])).is_file() else 1
        except (OSError, TypeError, ValueError):
            exists_rank = 1
        return exists_rank, int(row["id"])

    def register_source_identity(
        self,
        source_kind: str,
        external_track_id: str,
        track_id: int,
        *,
        commit: bool = True,
    ) -> int:
        normalized_kind = str(source_kind or "").strip().casefold()
        normalized_external_id = str(external_track_id or "").strip()
        if not normalized_kind or not normalized_external_id:
            raise ValueError("A source kind and external track ID are required.")

        def perform() -> int:
            candidate = self.conn.execute(
                "SELECT id, path FROM tracks WHERE id=?", (int(track_id),)
            ).fetchone()
            if candidate is None:
                raise KeyError(f"Track {int(track_id)} does not exist.")
            existing = self.conn.execute(
                f"""
                SELECT identities.track_id, tracks.id, tracks.path
                FROM {SOURCE_TRACK_IDENTITIES_TABLE} AS identities
                JOIN tracks ON tracks.id=identities.track_id
                WHERE identities.source_kind=? AND identities.external_track_id=?
                """,
                (normalized_kind, normalized_external_id),
            ).fetchone()
            timestamp = sync_utc_now()
            if existing is None:
                self.conn.execute(
                    f"""
                    INSERT INTO {SOURCE_TRACK_IDENTITIES_TABLE} (
                        source_kind, external_track_id, track_id,
                        first_seen_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        normalized_kind,
                        normalized_external_id,
                        int(track_id),
                        timestamp,
                        timestamp,
                    ),
                )
                return int(track_id)

            existing_id = int(existing["track_id"])
            if existing_id == int(track_id):
                return existing_id

            winner = min((existing, candidate), key=self._identity_claim_key)
            canonical_id = int(winner["id"])
            conflicting_id = int(track_id) if canonical_id == existing_id else existing_id
            if canonical_id != existing_id:
                self.conn.execute(
                    f"""
                    UPDATE {SOURCE_TRACK_IDENTITIES_TABLE}
                    SET track_id=?, updated_at=?
                    WHERE source_kind=? AND external_track_id=?
                    """,
                    (
                        canonical_id,
                        timestamp,
                        normalized_kind,
                        normalized_external_id,
                    ),
                )
            self.conn.execute(
                f"""
                UPDATE {SOURCE_IDENTITY_CONFLICTS_TABLE}
                SET resolved_at=?
                WHERE source_kind=? AND external_track_id=?
                  AND conflicting_track_id=? AND resolved_at IS NULL
                """,
                (
                    timestamp,
                    normalized_kind,
                    normalized_external_id,
                    canonical_id,
                ),
            )
            self.conn.execute(
                f"""
                INSERT INTO {SOURCE_IDENTITY_CONFLICTS_TABLE} (
                    source_kind, external_track_id, canonical_track_id,
                    conflicting_track_id, reason, created_at, resolved_at
                ) VALUES (?, ?, ?, ?, 'duplicate_source_identity', ?, NULL)
                ON CONFLICT(source_kind, external_track_id, conflicting_track_id)
                DO UPDATE SET
                    canonical_track_id=excluded.canonical_track_id,
                    reason=excluded.reason,
                    resolved_at=NULL
                """,
                (
                    normalized_kind,
                    normalized_external_id,
                    canonical_id,
                    conflicting_id,
                    timestamp,
                ),
            )
            return canonical_id

        if commit:
            with self.conn:
                return perform()
        return perform()

    def source_identity_conflict_count(self) -> int:
        row = self.conn.execute(
            f"SELECT COUNT(*) FROM {SOURCE_IDENTITY_CONFLICTS_TABLE} "
            "WHERE resolved_at IS NULL"
        ).fetchone()
        return int(row[0]) if row else 0

    def get_track_by_source_video_id(self, video_id: str) -> Optional[sqlite3.Row]:
        track_id = self.canonical_track_id("youtube", video_id)
        if track_id is not None:
            return self.get_track(track_id)
        rows = self.conn.execute(
            """
            SELECT * FROM tracks
            WHERE source_kind='youtube' AND source_video_id=?
            ORDER BY id
            """,
            (video_id,),
        ).fetchall()
        return min(rows, key=self._identity_claim_key) if rows else None

    def existing_youtube_video_ids(self) -> set[str]:
        rows = self.conn.execute("""
            SELECT identities.external_track_id AS source_video_id, tracks.path
            FROM source_track_identities AS identities
            JOIN tracks ON tracks.id=identities.track_id
            WHERE identities.source_kind='youtube'
        """).fetchall()
        return {
            row["source_video_id"]
            for row in rows
            if row["source_video_id"] and Path(row["path"]).is_file()
        }

    def create_playlist(self, name: str) -> int:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Playlist name cannot be empty.")
        self.conn.execute("INSERT OR IGNORE INTO playlists(name) VALUES (?)", (clean_name,))
        self.conn.commit()
        row = self.conn.execute("SELECT id FROM playlists WHERE name=?", (clean_name,)).fetchone()
        return int(row["id"])

    def list_playlists(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("""
            SELECT playlists.id, playlists.name,
                   sync_sources.id AS managing_source_id,
                   CASE WHEN sync_sources.id IS NULL THEN 0 ELSE 1 END AS source_managed
            FROM playlists
            LEFT JOIN sync_sources
              ON sync_sources.destination_playlist_id=playlists.id
             AND sync_sources.destination_kind='playlist'
             AND sync_sources.archived_at IS NULL
            ORDER BY playlists.name COLLATE NOCASE
        """))

    def rename_playlist(self, playlist_id: int, name: str) -> None:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("Playlist name cannot be empty.")
        with self.conn:
            cursor = self.conn.execute(
                "UPDATE playlists SET name=? WHERE id=?",
                (clean_name, int(playlist_id)),
            )
            if cursor.rowcount == 0:
                raise KeyError(f"Playlist {int(playlist_id)} does not exist.")

    def get_playlist_tracks(self, playlist_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute("""
            SELECT t.id, t.title, t.artist, t.album, t.year, t.path, t.cover_path,
                   t.duration_seconds, t.created_at, t.source_kind, t.source_video_id,
                   t.source_upload_date, pt.position,
                   EXISTS(
                       SELECT 1
                       FROM playlist_track_origins origins
                       JOIN sync_sources sources ON sources.id=origins.sync_source_id
                       WHERE origins.playlist_id=pt.playlist_id
                         AND origins.track_id=pt.track_id
                         AND origins.origin_kind='sync_source'
                         AND sources.archived_at IS NULL
                         AND sources.destination_playlist_id=pt.playlist_id
                   ) AS source_managed,
                   EXISTS(
                       SELECT 1
                       FROM playlist_track_origins origins
                       WHERE origins.playlist_id=pt.playlist_id
                         AND origins.track_id=pt.track_id
                         AND origins.origin_kind='manual'
                   ) AS manual_origin,
                   (
                       SELECT sources.id
                       FROM sync_sources sources
                       WHERE sources.destination_playlist_id=pt.playlist_id
                         AND sources.destination_kind='playlist'
                         AND sources.archived_at IS NULL
                       ORDER BY sources.id
                       LIMIT 1
                   ) AS managing_source_id
            FROM playlist_tracks pt
            JOIN tracks t ON t.id = pt.track_id
            WHERE pt.playlist_id=?
            ORDER BY pt.position ASC, t.artist COLLATE NOCASE, t.title COLLATE NOCASE
        """, (playlist_id,)))

    def add_track_to_playlist(self, playlist_id: int, track_id: int) -> bool:
        return PlaylistMembershipService(self).add_manual_origin(playlist_id, track_id)

    def remove_track_from_playlist(
        self, playlist_id: int, track_id: int
    ) -> PlaylistRemovalResult:
        return PlaylistMembershipService(self).remove_manual_origin(
            playlist_id, track_id
        )

    def delete_playlist(self, playlist_id: int) -> None:
        memberships = PlaylistMembershipService(self)
        memberships.assert_playlist_deletable(playlist_id)
        with self.conn:
            self.conn.execute(
                "DELETE FROM playlist_tracks WHERE playlist_id=?", (int(playlist_id),)
            )
            cursor = self.conn.execute(
                "DELETE FROM playlists WHERE id=?", (int(playlist_id),)
            )
            if cursor.rowcount == 0:
                raise KeyError(f"Playlist {int(playlist_id)} does not exist.")

    def record_sync_failure(
        self,
        *,
        playlist_id: str,
        playlist_title: str | None,
        video_id: str,
        title: str | None,
        reason: str,
        error_category: str,
        attempted_at: str | None = None,
        sync_source_id: int | None = None,
        source_item_id: str | None = None,
    ) -> None:
        timestamp = attempted_at or _utc_now()
        reason = sanitize_error_text(reason)
        self.conn.execute("""
            INSERT INTO sync_failures (
                playlist_id, playlist_title, video_id, title, reason, error_category,
                attempt_count, first_attempt_at, last_attempt_at, status, resolved_at,
                sync_source_id, source_item_id
            )
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, 'unresolved', NULL, ?, ?)
            ON CONFLICT(playlist_id, video_id) DO UPDATE SET
                playlist_title=excluded.playlist_title,
                title=COALESCE(excluded.title, sync_failures.title),
                reason=excluded.reason,
                error_category=excluded.error_category,
                attempt_count=sync_failures.attempt_count + 1,
                last_attempt_at=excluded.last_attempt_at,
                status='unresolved',
                resolved_at=NULL,
                sync_source_id=COALESCE(excluded.sync_source_id, sync_failures.sync_source_id),
                source_item_id=COALESCE(excluded.source_item_id, sync_failures.source_item_id)
        """, (
            playlist_id,
            playlist_title,
            video_id,
            title,
            reason,
            error_category,
            timestamp,
            timestamp,
            sync_source_id,
            str(source_item_id or "").strip() or None,
        ))
        self.conn.commit()

    def resolve_sync_failure(
        self,
        video_id: str,
        resolved_at: str | None = None,
        *,
        playlist_id: str | None = None,
        sync_source_id: int | None = None,
        source_item_id: str | None = None,
    ) -> None:
        clauses = ["video_id=?", "status='unresolved'"]
        parameters: list[object] = [resolved_at or _utc_now(), video_id]
        if playlist_id is not None:
            clauses.append("playlist_id=?")
            parameters.append(str(playlist_id))
        if sync_source_id is not None:
            clauses.append("sync_source_id=?")
            parameters.append(int(sync_source_id))
        if source_item_id is not None:
            clauses.append("source_item_id=?")
            parameters.append(str(source_item_id))
        self.conn.execute(
            "UPDATE sync_failures SET status='resolved', resolved_at=? WHERE "
            + " AND ".join(clauses),
            parameters,
        )
        self.conn.commit()

    def unresolved_failure_count(self, sync_source_id: int | None = None) -> int:
        query = "SELECT COUNT(*) FROM sync_failures WHERE status='unresolved'"
        parameters: tuple[object, ...] = ()
        if sync_source_id is not None:
            query += " AND sync_source_id=?"
            parameters = (int(sync_source_id),)
        row = self.conn.execute(query, parameters).fetchone()
        structured_count = int(row[0]) if row else 0

        item_query = """
            SELECT COUNT(*)
            FROM sync_source_items AS item
            WHERE item.removed_at IS NULL
              AND NULLIF(TRIM(item.last_error), '') IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1
                  FROM sync_failures AS failure
                  WHERE failure.status='unresolved'
                    AND failure.sync_source_id=item.source_id
                    AND (
                        (
                            NULLIF(TRIM(failure.source_item_id), '') IS NOT NULL
                            AND failure.source_item_id=item.source_item_id
                        )
                        OR (
                            NULLIF(TRIM(failure.source_item_id), '') IS NULL
                            AND NULLIF(TRIM(failure.video_id), '') IS NOT NULL
                            AND NULLIF(TRIM(item.video_id), '') IS NOT NULL
                            AND failure.video_id=item.video_id
                        )
                    )
              )
        """
        item_parameters: tuple[object, ...] = ()
        if sync_source_id is not None:
            item_query += " AND item.source_id=?"
            item_parameters = (int(sync_source_id),)
        item_row = self.conn.execute(item_query, item_parameters).fetchone()
        item_count = int(item_row[0]) if item_row else 0
        return structured_count + item_count

    def list_sync_failures(
        self,
        status: str | None = None,
        *,
        sync_source_id: int | None = None,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        parameters: list[object] = []
        if status is not None:
            clauses.append("status=?")
            parameters.append(status)
        if sync_source_id is not None:
            clauses.append("sync_source_id=?")
            parameters.append(int(sync_source_id))
        query = "SELECT * FROM sync_failures"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY last_attempt_at DESC, id DESC"
        return list(self.conn.execute(query, parameters))

    def clear_failure_history(self, sync_source_id: int | None = None) -> None:
        with self.conn:
            if sync_source_id is None:
                self.conn.execute("DELETE FROM sync_failures")
                self.conn.execute(
                    "UPDATE sync_source_items SET last_error=NULL "
                    "WHERE removed_at IS NULL AND last_error IS NOT NULL"
                )
            else:
                source_id = int(sync_source_id)
                self.conn.execute(
                    "DELETE FROM sync_failures WHERE sync_source_id=?",
                    (source_id,),
                )
                self.conn.execute(
                    "UPDATE sync_source_items SET last_error=NULL "
                    "WHERE source_id=? AND removed_at IS NULL "
                    "AND last_error IS NOT NULL",
                    (source_id,),
                )

    def import_legacy_failures(self, failed_file: str | Path) -> int:
        marker = self.conn.execute(
            "SELECT value FROM app_meta WHERE key=?",
            (_LEGACY_FAILURE_IMPORT_KEY,),
        ).fetchone()
        if marker is not None:
            return 0

        path = Path(failed_file)
        valid_ids: set[str] = set()
        if path.is_file():
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                video_id = line.strip()
                if _VALID_VIDEO_ID_RE.fullmatch(video_id):
                    valid_ids.add(video_id)

        timestamp = _utc_now()
        with self.conn:
            for video_id in sorted(valid_ids):
                self.conn.execute("""
                    INSERT OR IGNORE INTO sync_failures (
                        playlist_id, playlist_title, video_id, title, reason,
                        error_category, attempt_count, first_attempt_at,
                        last_attempt_at, status, resolved_at
                    )
                    VALUES ('legacy', 'Legacy failure history', ?, NULL,
                            'Imported from legacy failure history.', 'legacy',
                            1, ?, ?, 'unresolved', NULL)
                """, (video_id, timestamp, timestamp))
            self.conn.execute(
                "INSERT OR REPLACE INTO app_meta(key, value) VALUES (?, ?)",
                (_LEGACY_FAILURE_IMPORT_KEY, timestamp),
            )
        return len(valid_ids)
