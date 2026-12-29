"""Additive, local browse state. No changes to the metadata journal's shape."""
from __future__ import annotations

import sqlite3

DISCOVERY_TABLES = (
    "track_facet_observations", "facet_mapping_overrides", "track_facet_overrides",
    "discovery_changes", "discovery_collections",
)

_INDEXES = {
    "idx_facet_subject": "track_facet_observations(provider,subject_id,track_id)",
    "idx_facet_terms": "track_facet_observations(kind,term_key,track_id)",
    "idx_facet_targets": "facet_mapping_overrides(target_kind,target_key)",
    "idx_facet_decisions": "track_facet_overrides(kind,term_key,track_id)",
    "idx_discovery_scope": "discovery_changes(scope,id DESC)",
    "idx_discovery_history": "discovery_changes(track_id,id DESC)",
}


def required_discovery_indexes() -> tuple[str, ...]:
    return tuple(_INDEXES)


def create_discovery_schema(conn: sqlite3.Connection) -> None:
    """Transactional DDL only. No executescript (implicit commit), seed or scan."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS track_facet_observations (
            track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
            observation_key TEXT NOT NULL,
            provider TEXT NOT NULL CHECK(provider IN ('embedded','discogs','musicbrainz')),
            subject_kind TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('genre','style')),
            label TEXT NOT NULL,
            term_key TEXT NOT NULL,
            witness_id TEXT,
            evidence_key TEXT,
            identity_hash TEXT,
            observed_at TEXT NOT NULL,
            active INTEGER NOT NULL CHECK(active IN (0,1)),
            PRIMARY KEY(track_id,provider,observation_key)
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS facet_mapping_overrides (
            provider TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('genre','style')),
            term_key TEXT NOT NULL,
            target_kind TEXT NOT NULL CHECK(target_kind IN ('genre','style')),
            target_key TEXT NOT NULL,
            target_label TEXT NOT NULL,
            enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
            PRIMARY KEY(provider,kind,term_key,target_kind,target_key)
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS track_facet_overrides (
            track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK(kind IN ('genre','style')),
            term_key TEXT NOT NULL,
            label TEXT NOT NULL,
            decision TEXT NOT NULL CHECK(decision IN ('include','exclude')),
            PRIMARY KEY(track_id,kind,term_key)
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS discovery_changes (
            id INTEGER PRIMARY KEY,
            version INTEGER NOT NULL,
            scope TEXT NOT NULL,
            track_id INTEGER REFERENCES tracks(id) ON DELETE CASCADE,
            action TEXT NOT NULL,
            actor TEXT NOT NULL,
            proposal_key TEXT UNIQUE,
            previous_revision INTEGER NOT NULL,
            before_json TEXT NOT NULL,
            after_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            undone_at TEXT
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS discovery_collections (
            name_key TEXT PRIMARY KEY NOT NULL,
            name TEXT NOT NULL,
            filter_json TEXT NOT NULL
        )""")
    for name, clause in _INDEXES.items():
        conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {clause}")
