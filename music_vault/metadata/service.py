from __future__ import annotations

import sqlite3
import math
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from .schema import (
    EDITABLE_METADATA_FIELDS,
    MATERIALIZED_COLUMNS,
    OBSERVATION_FIELDS,
    normalize_release_date,
    normalize_version_type,
    observation_key,
    release_year,
    utc_now,
)


_DEFERRED_RECONCILIATION: ContextVar[tuple] = ContextVar(
    "metadata_deferred_reconciliation", default=()
)


PROVENANCE_PRIORITY = {
    "unknown": 0,
    "filename": 5,
    "youtube": 10,
    "youtube_thumbnail": 10,
    "youtube_title_parsed": 30,
    "embedded": 40,
    "musicbrainz": 60,
    "cover_art_archive": 60,
    "discogs": 75,
    "musicbrainz_high_confidence": 70,
    "cover_art_archive_high_confidence": 70,
    "discogs_high_confidence": 85,
    "provider_confirmed": 80,
    "discogs_confirmed": 95,
    "musicbrainz_confirmed": 90,
    "manual": 100,
}


@dataclass(frozen=True)
class MetadataFieldState:
    field_name: str
    value: str | None
    provenance: str
    provider_reference: str | None
    confidence: float | None
    is_manual: bool
    is_locked: bool
    updated_at: str


@dataclass(frozen=True)
class MetadataObservation:
    id: int
    track_id: int
    provider: str
    field_name: str
    value: str | None
    provider_reference: str | None
    confidence: float | None
    observed_at: str


@dataclass(frozen=True)
class EffectiveMetadataSnapshot:
    track_id: int
    path: str
    source_kind: str | None
    source_video_id: str | None
    source_upload_date: str | None
    musicbrainz_recording_id: str | None
    musicbrainz_release_id: str | None
    metadata_updated_at: str | None
    fields: Mapping[str, MetadataFieldState]

    def value(self, field_name: str) -> str | None:
        state = self.fields.get(field_name)
        return state.value if state is not None else None


@dataclass(frozen=True)
class ApprovedMetadataSnapshot:
    track_id: int
    path: str
    title: str
    artist: str | None
    album: str | None
    album_artist: str | None
    release_date: str | None
    original_release_date: str | None
    version_type: str | None
    version_label: str | None
    artwork: str | None
    provenance: Mapping[str, str]
    locked_fields: frozenset[str]


@dataclass(frozen=True)
class MetadataAction:
    action: str
    value: str | None = None

    @classmethod
    def set(cls, value: object) -> "MetadataAction":
        return cls("set", str(value).strip())

    @classmethod
    def clear(cls) -> "MetadataAction":
        return cls("clear", None)

    @classmethod
    def unlock(cls) -> "MetadataAction":
        return cls("unlock", None)

    @classmethod
    def lock(cls) -> "MetadataAction":
        return cls("lock", None)

    @classmethod
    def reset(cls) -> "MetadataAction":
        return cls("reset", None)


@dataclass(frozen=True)
class AutomaticMetadataField:
    value: object
    confidence: float | None
    provider: str | None = None
    provider_reference: str | None = None
    conflict: bool = False


@dataclass(frozen=True)
class MetadataChangeResult:
    track_id: int
    change_group_id: str | None
    changed_fields: frozenset[str]
    before: EffectiveMetadataSnapshot
    after: EffectiveMetadataSnapshot

    @property
    def changed(self) -> bool:
        return bool(self.changed_fields)


@dataclass(frozen=True)
class MetadataHistoryEntry:
    field_name: str
    old_value: str | None
    new_value: str | None
    old_provenance: str | None
    new_provenance: str | None
    old_provider_reference: str | None
    new_provider_reference: str | None
    old_confidence: float | None
    new_confidence: float | None
    old_is_manual: bool
    new_is_manual: bool
    old_is_locked: bool
    new_is_locked: bool


@dataclass(frozen=True)
class MetadataHistoryGroup:
    change_group_id: str
    actor: str
    reason: str
    changed_at: str
    entries: tuple[MetadataHistoryEntry, ...]


def _clean_optional(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _provider_provenance(provider: str, field_name: str) -> str:
    normalized = str(provider or "unknown").strip().casefold()
    if normalized == "confirmed_provider":
        return "provider_confirmed"
    if field_name == "artwork" and normalized == "youtube":
        return "youtube_thumbnail"
    if normalized in PROVENANCE_PRIORITY:
        return normalized
    return "unknown"


def _priority(state: MetadataFieldState) -> int:
    if state.is_manual and not state.is_locked:
        return 0
    return PROVENANCE_PRIORITY.get(state.provenance, 0)


class MetadataService:
    """Transactional authority for effective metadata, observations, and history."""

    def __init__(self, database: Any) -> None:
        self.conn: sqlite3.Connection = getattr(database, "conn", database)
        if not isinstance(self.conn, sqlite3.Connection):
            raise TypeError("MetadataService requires a SQLite connection or MusicVaultDB.")
        self.conn.row_factory = sqlite3.Row

    @contextmanager
    def _transaction(self, *, commit: bool = True):
        """Own a transaction without committing an existing caller transaction."""

        if not commit:
            yield
            return
        if not self.conn.in_transaction:
            with self.conn:
                yield
            return

        savepoint = f"metadata_{uuid.uuid4().hex}"
        self.conn.execute(f"SAVEPOINT {savepoint}")
        try:
            yield
        except Exception:
            self.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            raise
        else:
            self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")

    @staticmethod
    def _validate_field(field_name: str) -> str:
        name = str(field_name).strip()
        if name not in EDITABLE_METADATA_FIELDS:
            raise ValueError(f"Unsupported metadata field: {name}")
        return name

    @staticmethod
    def _normalized_value(field_name: str, value: object) -> str | None:
        if field_name in {"release_date", "original_release_date"}:
            return normalize_release_date(value)
        if field_name == "version_type":
            return normalize_version_type(value)
        return _clean_optional(value)

    def _track(self, track_id: int) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM tracks WHERE id=?", (int(track_id),)).fetchone()
        if row is None:
            raise KeyError(f"Track {track_id} does not exist.")
        return row

    @staticmethod
    def _state_from_row(row: sqlite3.Row) -> MetadataFieldState:
        return MetadataFieldState(
            field_name=str(row["field_name"]),
            value=row["value"],
            provenance=str(row["provenance"] or "unknown"),
            provider_reference=row["provider_reference"],
            confidence=(float(row["confidence"]) if row["confidence"] is not None else None),
            is_manual=bool(row["is_manual"]),
            is_locked=bool(row["is_locked"]),
            updated_at=str(row["updated_at"]),
        )

    def _state(self, track_id: int, field_name: str, track: sqlite3.Row) -> MetadataFieldState:
        row = self.conn.execute(
            "SELECT * FROM track_metadata_fields WHERE track_id=? AND field_name=?",
            (int(track_id), field_name),
        ).fetchone()
        if row is not None:
            return self._state_from_row(row)
        column = MATERIALIZED_COLUMNS[field_name]
        return MetadataFieldState(
            field_name=field_name,
            value=track[column],
            provenance="unknown",
            provider_reference=None,
            confidence=None,
            is_manual=False,
            is_locked=False,
            updated_at=str(track["updated_at"] or utc_now()),
        )

    def snapshot(self, track_id: int) -> EffectiveMetadataSnapshot:
        track = self._track(track_id)
        rows = self.conn.execute(
            "SELECT * FROM track_metadata_fields WHERE track_id=?",
            (int(track_id),),
        ).fetchall()
        states = {str(row["field_name"]): self._state_from_row(row) for row in rows}
        for field_name in EDITABLE_METADATA_FIELDS:
            if field_name not in states:
                states[field_name] = self._state(track_id, field_name, track)
        return EffectiveMetadataSnapshot(
            track_id=int(track["id"]),
            path=str(track["path"]),
            source_kind=track["source_kind"],
            source_video_id=track["source_video_id"],
            source_upload_date=track["source_upload_date"],
            musicbrainz_recording_id=track["musicbrainz_recording_id"],
            musicbrainz_release_id=track["musicbrainz_release_id"],
            metadata_updated_at=track["metadata_updated_at"],
            fields=MappingProxyType(states),
        )

    @staticmethod
    def _matches_remediation_snapshot(
        current: EffectiveMetadataSnapshot,
        expected: Mapping[str, object],
    ) -> bool:
        """Compare the complete effective metadata state used by remediation."""

        required_keys = {
            "track_id",
            "path",
            "source_kind",
            "source_video_id",
            "source_upload_date",
            "musicbrainz_recording_id",
            "musicbrainz_release_id",
            "metadata_updated_at",
            "fields",
        }
        if not required_keys.issubset(expected):
            return False
        try:
            expected_track_id = int(expected["track_id"])
        except (TypeError, ValueError):
            return False
        if (
            current.track_id != expected_track_id
            or current.path != expected.get("path")
            or current.source_kind != expected.get("source_kind")
            or current.source_video_id != expected.get("source_video_id")
            or current.source_upload_date != expected.get("source_upload_date")
            or current.musicbrainz_recording_id
            != expected.get("musicbrainz_recording_id")
            or current.musicbrainz_release_id != expected.get("musicbrainz_release_id")
            or current.metadata_updated_at != expected.get("metadata_updated_at")
        ):
            return False

        raw_fields = expected.get("fields")
        if not isinstance(raw_fields, Mapping) or set(raw_fields) != set(current.fields):
            return False
        required_field_keys = {
            "value",
            "provenance",
            "provider_reference",
            "confidence",
            "is_manual",
            "is_locked",
        }
        for field_name, state in current.fields.items():
            raw_state = raw_fields.get(field_name)
            if (
                not isinstance(raw_state, Mapping)
                or not required_field_keys.issubset(raw_state)
                or state.value != raw_state.get("value")
                or state.provenance != raw_state.get("provenance")
                or state.provider_reference != raw_state.get("provider_reference")
                or state.confidence != raw_state.get("confidence")
                or state.is_manual != raw_state.get("is_manual")
                or state.is_locked != raw_state.get("is_locked")
            ):
                return False
        return True

    def ensure_field_states(self, track_id: int, *, commit: bool = True) -> None:
        """Persist one effective-state row for every editable metadata field."""

        track = self._track(track_id)
        timestamp = str(
            track["metadata_updated_at"] or track["updated_at"] or utc_now()
        )
        with self._transaction(commit=commit):
            for field_name in EDITABLE_METADATA_FIELDS:
                self.conn.execute(
                    """
                    INSERT OR IGNORE INTO track_metadata_fields (
                        track_id, field_name, value, provenance, provider_reference,
                        confidence, is_manual, is_locked, updated_at
                    ) VALUES (?, ?, ?, 'unknown', NULL, NULL, 0, 0, ?)
                    """,
                    (
                        int(track_id),
                        field_name,
                        track[MATERIALIZED_COLUMNS[field_name]],
                        timestamp,
                    ),
                )

    def observations(
        self,
        track_id: int,
        field_name: str | None = None,
    ) -> tuple[MetadataObservation, ...]:
        parameters: list[object] = [int(track_id)]
        where = "track_id=?"
        if field_name is not None:
            if field_name not in OBSERVATION_FIELDS:
                raise ValueError(f"Unsupported observation field: {field_name}")
            where += " AND field_name=?"
            parameters.append(field_name)
        rows = self.conn.execute(
            f"""
            SELECT * FROM track_metadata_observations
            WHERE {where}
            ORDER BY observed_at DESC, id DESC
            """,
            parameters,
        ).fetchall()
        return tuple(
            MetadataObservation(
                id=int(row["id"]),
                track_id=int(row["track_id"]),
                provider=str(row["provider"]),
                field_name=str(row["field_name"]),
                value=row["value"],
                provider_reference=row["provider_reference"],
                confidence=(float(row["confidence"]) if row["confidence"] is not None else None),
                observed_at=str(row["observed_at"]),
            )
            for row in rows
        )

    def _best_automatic_row(self, track_id: int, field_name: str, *, local_only: bool = False) -> sqlite3.Row | None:
        from .reset_policy import is_local_reset_provider, observation_is_reset_eligible

        rows = self.conn.execute(
            """
            SELECT * FROM track_metadata_observations
            WHERE track_id=? AND field_name=? AND value IS NOT NULL AND TRIM(value) != ''
              AND provider NOT IN ('manual', 'musicbrainz_candidate')
            ORDER BY observed_at DESC, id DESC
            """,
            (int(track_id), field_name),
        ).fetchall()
        rows = [row for row in rows if (not local_only or is_local_reset_provider(row["provider"])) and observation_is_reset_eligible(
            self.conn, track_id, row, provenance=_provider_provenance(row["provider"], field_name),
        )]
        if field_name in {"release_date", "original_release_date"}:
            valid_rows: list[sqlite3.Row] = []
            for row in rows:
                try:
                    normalize_release_date(row["value"])
                except ValueError:
                    continue
                valid_rows.append(row)
            rows = valid_rows
        if not rows:
            return None
        return max(
            rows,
            key=lambda row: (
                PROVENANCE_PRIORITY.get(_provider_provenance(row["provider"], field_name), 0),
                str(row["observed_at"]),
                int(row["id"]),
            ),
        )

    def best_automatic_value(
        self,
        track_id: int,
        field_name: str,
    ) -> MetadataObservation | None:
        name = self._validate_field(field_name)
        row = self._best_automatic_row(track_id, name)
        if row is None:
            return None
        return MetadataObservation(
            id=int(row["id"]),
            track_id=int(row["track_id"]),
            provider=str(row["provider"]),
            field_name=str(row["field_name"]),
            value=row["value"],
            provider_reference=row["provider_reference"],
            confidence=(float(row["confidence"]) if row["confidence"] is not None else None),
            observed_at=str(row["observed_at"]),
        )

    @staticmethod
    def _same_state(left: MetadataFieldState, right: MetadataFieldState) -> bool:
        return (
            left.value,
            left.provenance,
            left.provider_reference,
            left.confidence,
            left.is_manual,
            left.is_locked,
        ) == (
            right.value,
            right.provenance,
            right.provider_reference,
            right.confidence,
            right.is_manual,
            right.is_locked,
        )

    def _write_observation(
        self,
        *,
        track_id: int,
        provider: str,
        field_name: str,
        value: str | None,
        provider_reference: str | None,
        confidence: float | None,
        observed_at: str,
    ) -> None:
        key = observation_key(track_id, provider, field_name, value, provider_reference)
        self.conn.execute(
            """
            INSERT INTO track_metadata_observations (
                observation_key, track_id, provider, field_name, value,
                provider_reference, confidence, observed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(observation_key) DO UPDATE SET
                confidence=CASE
                    WHEN track_metadata_observations.confidence IS NULL
                        THEN excluded.confidence
                    WHEN excluded.confidence IS NULL
                        THEN track_metadata_observations.confidence
                    ELSE MAX(
                        track_metadata_observations.confidence,
                        excluded.confidence
                    )
                END,
                observed_at=excluded.observed_at
            """,
            (
                key,
                int(track_id),
                provider,
                field_name,
                value,
                provider_reference,
                confidence,
                observed_at,
            ),
        )

    def _write_state(self, track_id: int, state: MetadataFieldState) -> None:
        self.conn.execute(
            """
            INSERT INTO track_metadata_fields (
                track_id, field_name, value, provenance, provider_reference,
                confidence, is_manual, is_locked, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(track_id, field_name) DO UPDATE SET
                value=excluded.value,
                provenance=excluded.provenance,
                provider_reference=excluded.provider_reference,
                confidence=excluded.confidence,
                is_manual=excluded.is_manual,
                is_locked=excluded.is_locked,
                updated_at=excluded.updated_at
            """,
            (
                int(track_id),
                state.field_name,
                state.value,
                state.provenance,
                state.provider_reference,
                state.confidence,
                int(state.is_manual),
                int(state.is_locked),
                state.updated_at,
            ),
        )

    def _write_history(
        self,
        *,
        track_id: int,
        group_id: str,
        old: MetadataFieldState,
        new: MetadataFieldState,
        actor: str,
        reason: str,
        changed_at: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO track_metadata_history (
                change_group_id, track_id, field_name, old_value, new_value,
                old_provenance, new_provenance,
                old_provider_reference, new_provider_reference,
                old_confidence, new_confidence,
                old_is_manual, new_is_manual, old_is_locked, new_is_locked,
                actor, reason, changed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                group_id,
                int(track_id),
                old.field_name,
                old.value,
                new.value,
                old.provenance,
                new.provenance,
                old.provider_reference,
                new.provider_reference,
                old.confidence,
                new.confidence,
                int(old.is_manual),
                int(new.is_manual),
                int(old.is_locked),
                int(new.is_locked),
                actor,
                reason,
                changed_at,
            ),
        )

    def _materialize(
        self,
        track_id: int,
        states: Mapping[str, MetadataFieldState],
        changed_at: str,
    ) -> None:
        assignments: dict[str, object] = {}
        for field_name, state in states.items():
            assignments[MATERIALIZED_COLUMNS[field_name]] = state.value
            if field_name == "release_date":
                assignments["year"] = release_year(state.value)
        assignments["metadata_updated_at"] = changed_at
        assignments["updated_at"] = changed_at
        set_clause = ", ".join(f"{column}=?" for column in assignments)
        self.conn.execute(
            f"UPDATE tracks SET {set_clause} WHERE id=?",
            [*assignments.values(), int(track_id)],
        )

    def _reconcile_artist_credits(
        self,
        track_id: int,
        state: MetadataFieldState,
        changed_at: str,
    ) -> None:
        """Keep the structured artist fallback aligned with flat-field edits.

        ``ArtistCreditService`` installs its structured rows before it
        materializes the matching display string, so an exact formatted match
        is retained.  Legacy/manual flat-field edits instead receive one
        conservative unsplit credit, preserving the Batch 10.1 migration rule
        and preventing the Artist browser from showing stale identities.
        """

        exists = self.conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='track_artist_credits'"
        ).fetchone()
        if exists is None:
            return

        from .artist_credits import ArtistCreditService, seed_existing_artist_credits

        credits = ArtistCreditService(self.conn).track_credits(track_id)
        formatted = ArtistCreditService.formatted_credit(credits) if credits else None
        target = _clean_optional(state.value)
        if formatted == target and credits:
            self.conn.execute(
                """
                UPDATE track_artist_credits
                SET is_manual=?, is_locked=?, updated_at=?
                WHERE track_id=?
                """,
                (
                    int(state.is_manual),
                    int(state.is_locked),
                    changed_at,
                    int(track_id),
                ),
            )
            return

        self.conn.execute(
            "DELETE FROM track_artist_credits WHERE track_id=?",
            (int(track_id),),
        )
        if target is not None:
            seed_existing_artist_credits(self.conn, (int(track_id),))

    def _commit_changes(
        self,
        *,
        track_id: int,
        changes: Mapping[str, tuple[MetadataFieldState, MetadataFieldState]],
        actor: str,
        reason: str,
        group_id: str | None = None,
    ) -> str | None:
        if not changes:
            return None
        changed_at = utc_now()
        deferred = next((entry for entry in reversed(_DEFERRED_RECONCILIATION.get())
                         if entry[:2] == (id(self.conn), int(track_id))), None)
        identifier = deferred[2] if deferred else group_id or str(uuid.uuid4())
        new_states: dict[str, MetadataFieldState] = {}
        for field_name, (old, new) in changes.items():
            stamped = MetadataFieldState(
                field_name=new.field_name,
                value=new.value,
                provenance=new.provenance,
                provider_reference=new.provider_reference,
                confidence=new.confidence,
                is_manual=new.is_manual,
                is_locked=new.is_locked,
                updated_at=changed_at,
            )
            self._write_state(track_id, stamped)
            self._write_history(
                track_id=track_id,
                group_id=identifier,
                old=old,
                new=stamped,
                actor=actor,
                reason=reason,
                changed_at=changed_at,
            )
            new_states[field_name] = stamped
        self._materialize(track_id, new_states, changed_at)
        if "artist" in new_states and deferred is None:
            self._reconcile_artist_credits(
                track_id,
                new_states["artist"],
                changed_at,
            )
        if deferred is None and set(new_states) & {
            "artist",
            "album",
            "album_artist",
            "release_date",
            "original_release_date",
        }:
            has_album_schema = self.conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                "AND name IN ('canonical_albums','track_album_memberships')"
            ).fetchone()[0]
            if int(has_album_schema) == 2:
                from .canonical_albums import upsert_track_canonical_album

                upsert_track_canonical_album(self.conn, int(track_id))
        return identifier

    @contextmanager
    def defer_reconciliation(self, track_id: int, group_id: str):
        """Materialize scalar fields before one final identity reconciliation.

        The context follows nested service instances on this connection only.
        It never disables manual locks or opens/commits a transaction itself.
        """
        entries = _DEFERRED_RECONCILIATION.get()
        token = _DEFERRED_RECONCILIATION.set((*entries, (id(self.conn), int(track_id), group_id)))
        try:
            yield
        finally:
            _DEFERRED_RECONCILIATION.reset(token)

    def finalize_identity(self, track_id: int, *, reconcile_artist: bool) -> None:
        """Finish a caller-owned atomic metadata proposal exactly once."""
        if not self.conn.in_transaction:
            raise RuntimeError("metadata_finalization_requires_transaction")
        if reconcile_artist:
            state = self.snapshot(track_id).fields["artist"]
            self._reconcile_artist_credits(track_id, state, state.updated_at)
        from .canonical_albums import upsert_track_canonical_album

        upsert_track_canonical_album(self.conn, int(track_id))

    def record_source_observations(
        self,
        track_id: int,
        *,
        provider: str,
        values: Mapping[str, object],
        provider_reference: str | Mapping[str, str | None] | None = None,
        confidence: float | Mapping[str, float | None] | None = None,
        apply_effective: bool = True,
        actor: str = "importer",
        reason: str = "source_observation",
        change_group_id: str | None = None,
        commit: bool = True,
    ) -> MetadataChangeResult:
        before = self.snapshot(track_id)
        track = self._track(track_id)
        provider_name = str(provider or "unknown").strip().casefold() or "unknown"
        observed_at = utc_now()
        pending: dict[str, tuple[MetadataFieldState, MetadataFieldState]] = {}
        with self._transaction(commit=commit):
            for raw_name, raw_value in values.items():
                field_name = str(raw_name).strip()
                if field_name not in OBSERVATION_FIELDS:
                    raise ValueError(f"Unsupported observation field: {field_name}")
                if (
                    field_name in {"release_date", "original_release_date"}
                    and provider_name.startswith("youtube")
                ):
                    continue

                observation_value = _clean_optional(raw_value)
                effective_value = observation_value
                if (
                    field_name in {"release_date", "original_release_date"}
                    and observation_value is not None
                ):
                    try:
                        effective_value = normalize_release_date(observation_value)
                    except ValueError:
                        effective_value = None
                    else:
                        observation_value = effective_value
                elif field_name in EDITABLE_METADATA_FIELDS:
                    effective_value = self._normalized_value(field_name, raw_value)
                    observation_value = effective_value
                if observation_value is None:
                    continue

                reference = _clean_optional(
                    provider_reference.get(field_name)
                    if isinstance(provider_reference, Mapping)
                    else provider_reference
                )
                raw_score = (
                    confidence.get(field_name)
                    if isinstance(confidence, Mapping)
                    else confidence
                )
                score = float(raw_score) if raw_score is not None else None
                old = (
                    self._state(track_id, field_name, track)
                    if field_name in EDITABLE_METADATA_FIELDS
                    else None
                )
                provenance = _provider_provenance(provider_name, field_name)
                if (
                    old is not None
                    and old.value == effective_value
                    and old.provenance == provenance
                ):
                    if reference is None:
                        reference = old.provider_reference
                    if score is None:
                        score = old.confidence
                self._write_observation(
                    track_id=track_id,
                    provider=provider_name,
                    field_name=field_name,
                    value=observation_value,
                    provider_reference=reference,
                    confidence=score,
                    observed_at=observed_at,
                )
                if (
                    not apply_effective
                    or old is None
                    or effective_value is None
                ):
                    continue
                if old.is_locked or old.is_manual:
                    continue
                incoming_priority = PROVENANCE_PRIORITY.get(provenance, 0)
                if old.value is not None:
                    current_priority = _priority(old)
                    if incoming_priority < current_priority:
                        continue
                    if (
                        incoming_priority == current_priority
                        and old.confidence is not None
                        and score is not None
                        and score < old.confidence
                    ):
                        # A later observation from the same authority is useful
                        # evidence, but it must not silently downgrade a
                        # stronger effective field winner.
                        continue
                new = MetadataFieldState(
                    field_name=field_name,
                    value=effective_value,
                    provenance=provenance,
                    provider_reference=reference,
                    confidence=score,
                    is_manual=False,
                    is_locked=False,
                    updated_at=old.updated_at,
                )
                if not self._same_state(old, new):
                    pending[field_name] = (old, new)
            group_id = self._commit_changes(
                track_id=track_id,
                changes=pending,
                actor=actor,
                reason=reason,
                group_id=change_group_id,
            )
        after = self.snapshot(track_id)
        return MetadataChangeResult(
            track_id=int(track_id),
            change_group_id=group_id,
            changed_fields=frozenset(pending),
            before=before,
            after=after,
        )

    def apply_automatic_fields(
        self,
        track_id: int,
        fields: Mapping[
            str,
            AutomaticMetadataField | Mapping[str, object] | object,
        ],
        *,
        provider: str = "discogs",
        provider_reference: str | Mapping[str, str | None] | None = None,
        confidence: float | Mapping[str, float | None] | None = None,
        minimum_confidence: float = 85.0,
        actor: str = "metadata_intelligence",
        reason: str = "high_confidence_automatic_metadata",
        commit: bool = True,
    ) -> MetadataChangeResult:
        """Record every normalized candidate but apply only safe field-level winners."""

        threshold = float(minimum_confidence)
        if not 0 <= threshold <= 100:
            raise ValueError("Automatic metadata threshold must be between 0 and 100.")
        before = self.snapshot(track_id)
        changed: set[str] = set()
        group_id = str(uuid.uuid4())
        used_group = False
        with self._transaction(commit=commit):
            for raw_name, raw_candidate in fields.items():
                field_name = self._validate_field(raw_name)
                candidate_provider = str(provider or "unknown")
                candidate_reference = (
                    provider_reference.get(field_name)
                    if isinstance(provider_reference, Mapping)
                    else provider_reference
                )
                candidate_confidence = (
                    confidence.get(field_name)
                    if isinstance(confidence, Mapping)
                    else confidence
                )
                conflict = False
                if isinstance(raw_candidate, AutomaticMetadataField):
                    value = raw_candidate.value
                    candidate_confidence = raw_candidate.confidence
                    candidate_provider = raw_candidate.provider or candidate_provider
                    candidate_reference = (
                        raw_candidate.provider_reference
                        if raw_candidate.provider_reference is not None
                        else candidate_reference
                    )
                    conflict = raw_candidate.conflict
                elif isinstance(raw_candidate, Mapping):
                    value = raw_candidate.get("value")
                    candidate_confidence = raw_candidate.get(
                        "confidence", candidate_confidence
                    )
                    candidate_provider = str(
                        raw_candidate.get("provider") or candidate_provider
                    )
                    candidate_reference = raw_candidate.get(
                        "provider_reference", candidate_reference
                    )
                    conflict = bool(raw_candidate.get("conflict"))
                else:
                    value = raw_candidate
                score = (
                    float(candidate_confidence)
                    if candidate_confidence is not None
                    else None
                )
                if score is not None and not 0 <= score <= 100:
                    raise ValueError("Field confidence must be between 0 and 100.")
                apply_effective = score is not None and score >= threshold and not conflict
                result = self.record_source_observations(
                    track_id,
                    provider=candidate_provider,
                    values={field_name: value},
                    provider_reference=_clean_optional(candidate_reference),
                    confidence=score,
                    apply_effective=apply_effective,
                    actor=actor,
                    reason=reason,
                    change_group_id=group_id,
                    commit=False,
                )
                if result.changed:
                    used_group = True
                    changed.update(result.changed_fields)
        after = self.snapshot(track_id)
        return MetadataChangeResult(
            track_id=int(track_id),
            change_group_id=group_id if used_group else None,
            changed_fields=frozenset(changed),
            before=before,
            after=after,
        )

    def apply_actions(
        self,
        track_id: int,
        actions: Mapping[str, MetadataAction],
        *,
        actor: str = "user",
        reason: str = "manual_edit",
        commit: bool = True,
    ) -> MetadataChangeResult:
        # A standalone reset is a structured user write on modern schemas.
        # The wrapper calls back here under its deferred reconciliation scope;
        # that inner call must remain scalar (not recurse into another journal).
        if (any(isinstance(command, MetadataAction) and command.action == "reset" for command in actions.values())
                and self._has_materialization_journal()
                and not any(entry[:2] == (id(self.conn), int(track_id)) for entry in _DEFERRED_RECONCILIATION.get())):
            return self.apply_manual_actions(track_id, actions, actor=actor, reason=reason, commit=commit)
        before = self.snapshot(track_id)
        track = self._track(track_id)
        pending: dict[str, tuple[MetadataFieldState, MetadataFieldState]] = {}
        with self._transaction(commit=commit):
            for raw_name, command in actions.items():
                field_name = self._validate_field(raw_name)
                if not isinstance(command, MetadataAction):
                    raise TypeError("Metadata actions must use MetadataAction values.")
                old = self._state(track_id, field_name, track)
                if command.action == "set":
                    value = self._normalized_value(field_name, command.value)
                    if field_name == "title" and value is None:
                        raise ValueError("Title cannot be empty.")
                    new = MetadataFieldState(
                        field_name, value, "manual", None, None, True, True, old.updated_at
                    )
                elif command.action == "clear":
                    if field_name == "title":
                        raise ValueError("Title cannot be cleared.")
                    new = MetadataFieldState(
                        field_name, None, "manual", None, None, True, True, old.updated_at
                    )
                elif command.action == "unlock":
                    new = MetadataFieldState(
                        field_name,
                        old.value,
                        old.provenance,
                        old.provider_reference,
                        old.confidence,
                        old.is_manual,
                        False,
                        old.updated_at,
                    )
                elif command.action == "lock":
                    new = MetadataFieldState(
                        field_name,
                        old.value,
                        old.provenance,
                        old.provider_reference,
                        old.confidence,
                        old.is_manual,
                        True,
                        old.updated_at,
                    )
                elif command.action == "reset":
                    # This transaction may also change the version identity.
                    # Do not use the old version to authorize a catalogue fact
                    # that would immediately become incompatible at commit.
                    row = self._best_automatic_row(
                        track_id, field_name,
                        local_only=bool({"version_type", "version_label"}.intersection(actions)),
                    )
                    if row is None:
                        reset_value = old.value if field_name == "title" else None
                        new = MetadataFieldState(
                            field_name,
                            reset_value,
                            "unknown",
                            None,
                            None,
                            False,
                            False,
                            old.updated_at,
                        )
                    else:
                        new = MetadataFieldState(
                            field_name,
                            self._normalized_value(field_name, row["value"]),
                            _provider_provenance(row["provider"], field_name),
                            row["provider_reference"],
                            (float(row["confidence"]) if row["confidence"] is not None else None),
                            False,
                            False,
                            old.updated_at,
                        )
                else:
                    raise ValueError(f"Unsupported metadata action: {command.action}")
                if not self._same_state(old, new):
                    pending[field_name] = (old, new)
            group_id = self._commit_changes(
                track_id=track_id,
                changes=pending,
                actor=actor,
                reason=reason,
            )
        after = self.snapshot(track_id)
        return MetadataChangeResult(
            int(track_id), group_id, frozenset(pending), before, after
        )

    def apply_manual_patch(
        self,
        track_id: int,
        values: Mapping[str, object],
        *,
        actor: str = "user",
        reason: str = "manual_edit",
        commit: bool = True,
    ) -> MetadataChangeResult:
        actions = {
            name: MetadataAction.clear() if value is None else MetadataAction.set(value)
            for name, value in values.items()
        }
        return self.apply_actions(
            track_id,
            actions,
            actor=actor,
            reason=reason,
            commit=commit,
        )

    def apply_approved_metadata_patch(
        self,
        track_id: int,
        values: Mapping[str, object],
        *,
        provenance: str = "provider_confirmed",
        provider_reference: str | Mapping[str, str | None] | None = None,
        confidence: float | None = None,
        actor: str = "user",
        reason: str = "approved_provider",
        commit: bool = True,
    ) -> MetadataChangeResult:
        if provenance not in {
            "provider_confirmed",
            "musicbrainz_confirmed",
            "discogs_confirmed",
        }:
            raise ValueError("Approved metadata requires a confirmed provenance.")
        before = self.snapshot(track_id)
        track = self._track(track_id)
        observed_at = utc_now()
        pending: dict[str, tuple[MetadataFieldState, MetadataFieldState]] = {}
        with self._transaction(commit=commit):
            for raw_name, raw_value in values.items():
                field_name = self._validate_field(raw_name)
                value = self._normalized_value(field_name, raw_value)
                if value is None:
                    continue
                reference = (
                    provider_reference.get(field_name)
                    if isinstance(provider_reference, Mapping)
                    else provider_reference
                )
                provider = (
                    "musicbrainz"
                    if provenance == "musicbrainz_confirmed"
                    else "discogs"
                    if provenance == "discogs_confirmed"
                    else "confirmed_provider"
                )
                self._write_observation(
                    track_id=track_id,
                    provider=provider,
                    field_name=field_name,
                    value=value,
                    provider_reference=_clean_optional(reference),
                    confidence=confidence,
                    observed_at=observed_at,
                )
                old = self._state(track_id, field_name, track)
                new = MetadataFieldState(
                    field_name,
                    value,
                    provenance,
                    _clean_optional(reference),
                    confidence,
                    False,
                    True,
                    old.updated_at,
                )
                if not self._same_state(old, new):
                    pending[field_name] = (old, new)
            group_id = self._commit_changes(
                track_id=track_id,
                changes=pending,
                actor=actor,
                reason=reason,
            )
        after = self.snapshot(track_id)
        return MetadataChangeResult(
            int(track_id), group_id, frozenset(pending), before, after
        )

    def unlock_fields(
        self,
        track_id: int,
        fields: Iterable[str],
        *,
        commit: bool = True,
    ) -> MetadataChangeResult:
        return self.apply_actions(
            track_id,
            {field: MetadataAction.unlock() for field in fields},
            reason="unlock",
            commit=commit,
        )

    def lock_fields(
        self,
        track_id: int,
        fields: Iterable[str],
        *,
        commit: bool = True,
    ) -> MetadataChangeResult:
        return self.apply_actions(
            track_id,
            {field: MetadataAction.lock() for field in fields},
            reason="lock",
            commit=commit,
        )

    def reset_fields(
        self,
        track_id: int,
        fields: Iterable[str],
        *,
        commit: bool = True,
    ) -> MetadataChangeResult:
        return self.apply_actions(
            track_id,
            {field: MetadataAction.reset() for field in fields},
            reason="reset_to_automatic",
            commit=commit,
        )

    def _has_materialization_journal(self) -> bool:
        return self.conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN "
            "('metadata_evidence_bundles','metadata_materializations')"
        ).fetchone()[0] == 2

    def metadata_state_fingerprint(self, track_id: int) -> str:
        """Read the complete current graph revision for a delayed UI decision."""
        from .materializer import capture_metadata_state, state_fingerprint

        return state_fingerprint(capture_metadata_state(self.conn, track_id))

    def _user_undo_revision(self, track_id: int) -> tuple:
        # A fresh deliberate edit after Undo is new authority, not an automatic
        # replay of the undone proposal. Ordinary retries retain the same key.
        return tuple(tuple(row) for row in self.conn.execute(
            "SELECT id,undone_at FROM metadata_materializations WHERE track_id=? "
            "AND undone_at IS NOT NULL ORDER BY id", (int(track_id),),
        ))

    def _user_write_result(self, track_id, before, transaction):
        from .materializer import capture_metadata_state, structural_change_fields

        after = self.snapshot(track_id)
        changed = frozenset(name for name in before.fields
                            if not self._same_state(before.fields[name], after.fields[name]))
        changed |= structural_change_fields(transaction.before, capture_metadata_state(self.conn, track_id))
        return MetadataChangeResult(track_id, transaction.identifier if transaction.changed else None,
                                    changed, before, after)

    def _validate_track_scoped_credits(self, track_id: int, inputs) -> None:
        """A track edit cannot rename/enrich a catalogue identity used elsewhere."""
        from .artist_credits import _display_name, _provider_id, _repair_alias_candidate, normalize_artist_name

        for value in inputs:
            display = _display_name(value.display_name)
            normalized = normalize_artist_name(display)
            rows = []
            for column, identity in (("musicbrainz_artist_id", value.musicbrainz_artist_id),
                                     ("discogs_artist_id", value.discogs_artist_id)):
                identity = _provider_id(identity)
                if identity:
                    row = self.conn.execute(f"SELECT * FROM artists WHERE {column}=?", (identity,)).fetchone()
                    if row is not None:
                        rows.append(row)
            alias = None
            if not rows and not (value.musicbrainz_artist_id or value.discogs_artist_id):
                alias, ambiguous = _repair_alias_candidate(self.conn, normalized)
                if ambiguous:
                    raise ValueError("Artist alias requires separate identity review.")
                row = alias or self.conn.execute(
                    "SELECT * FROM artists WHERE normalized_name=? AND "
                    "NULLIF(TRIM(musicbrainz_artist_id),'') IS NULL AND "
                    "NULLIF(TRIM(discogs_artist_id),'') IS NULL ORDER BY id LIMIT 1", (normalized,),
                ).fetchone()
                if row is not None:
                    rows.append(row)
            for row in rows:
                if self.conn.execute("SELECT 1 FROM track_artist_credits WHERE artist_id=? AND track_id<>? LIMIT 1", (row["id"], track_id)).fetchone() is None:
                    continue
                alias_for_provider, _ambiguous = _repair_alias_candidate(self.conn, normalized)
                from_alias = alias is not None or (alias_for_provider is not None and alias_for_provider["id"] == row["id"])
                changes_name = not from_alias and normalized != row["normalized_name"]
                changes_spelling = not from_alias and display != row["display_name"]
                changes_kind = row["entity_type"] == "unknown" and value.entity_type.strip().casefold() != "unknown"
                adds_identity = any(_provider_id(identifier) and row[column] != _provider_id(identifier) for column, identifier in (
                    ("musicbrainz_artist_id", value.musicbrainz_artist_id), ("discogs_artist_id", value.discogs_artist_id),
                ))
                if changes_name or changes_spelling or changes_kind or adds_identity:
                    raise ValueError("Shared artist facts require a separate catalogue-wide edit; only this track's credited name can change here.")

    def apply_manual_actions(
        self, track_id: int, actions: Mapping[str, MetadataAction], *,
        credit_inputs=None, expected_fingerprint: str | None = None, commit: bool = True,
        actor: str = "user", reason: str = "manual_edit",
    ) -> MetadataChangeResult:
        """Journal one explicit manual field/credit edit without provider authority."""
        from .artist_credits import ArtistCreditService
        from .materializer import materialize_proposal, user_write_intent

        if not commit and not self.conn.in_transaction:
            raise RuntimeError("metadata_edit_requires_caller_transaction")
        prepared = None if credit_inputs is None else tuple(
            ArtistCreditService._coerce_credit(value) for value in credit_inputs
        )
        if not self._has_materialization_journal():
            if expected_fingerprint is not None or prepared is not None:
                raise RuntimeError("structured_metadata_edit_requires_schema10")
            return self.apply_actions(track_id, actions, actor=actor, reason=reason, commit=commit)
        before = self.snapshot(track_id)
        fingerprint = expected_fingerprint if expected_fingerprint is not None else self.metadata_state_fingerprint(track_id)
        intent = user_write_intent(track_id, fingerprint, mode="manual", undo_revision=self._user_undo_revision(track_id), selection={
            "actions": {name: asdict(action) for name, action in actions.items()},
            "credits": None if prepared is None else [asdict(value) for value in prepared],
        })
        intent = replace(intent, actor=actor, reason=reason)
        with materialize_proposal(self.conn, intent) as transaction:
            if transaction.already_applied:
                return MetadataChangeResult(track_id, None, frozenset(), before, before)
            if prepared is not None:
                self._validate_track_scoped_credits(track_id, prepared)
            result = self.apply_actions(track_id, actions, actor=actor, reason=reason, commit=False)
            if prepared is not None:
                ArtistCreditService(self.conn).replace_track_credits(
                    track_id, prepared, provenance="manual", is_manual=True, is_locked=True,
                    actor="user", reason="manual_artist_credit_edit", commit=False,
                )
            from .materializer import capture_metadata_state, structural_change_fields

            if result.changed_fields - {"artwork"} or structural_change_fields(transaction.before, capture_metadata_state(self.conn, track_id)):
                self.finalize_identity(track_id, reconcile_artist="artist" in result.changed_fields and prepared is None)
        return self._user_write_result(track_id, before, transaction)

    def apply_confirmed_candidate(
        self, track_id: int, values: Mapping[str, object], *,
        recording_id: str | None, release_id: str | None, confidence: float | None,
        release_group_id: str | None = None, artwork_path: str | None = None,
        commit: bool = True, candidate=None, expected_fingerprint: str | None = None,
    ) -> MetadataChangeResult:
        """Apply explicit selected MusicBrainz facts, not unrelated identity scope.

        Title/artist/version selection permits recording linkage. Album/date
        selection permits release/family linkage. Artwork alone never changes
        catalogue IDs. Explicit confirmation can override selected manual locks;
        it still rejects a stale complete graph before writing anything.
        """
        from .artist_credits import ArtistCreditInput, ArtistCreditService
        from .evidence import normalize_candidate
        from .materializer import (
            capture_metadata_state, materialize_proposal, structural_change_fields,
            user_write_intent,
        )

        if not self._has_materialization_journal():
            if candidate is not None or expected_fingerprint is not None:
                raise RuntimeError("structured_metadata_confirmation_requires_schema10")
            return self._apply_confirmed_candidate_legacy(
                track_id, values, recording_id=recording_id, release_id=release_id,
                confidence=confidence, release_group_id=release_group_id,
                artwork_path=artwork_path, commit=commit,
            )
        if not commit and not self.conn.in_transaction:
            raise RuntimeError("metadata_confirmation_requires_caller_transaction")
        before = self.snapshot(track_id)
        selected = {self._validate_field(name): self._normalized_value(name, value) for name, value in values.items()}
        if artwork_path is not None:
            selected["artwork"] = self._normalized_value("artwork", artwork_path)
        selected = {name: value for name, value in selected.items() if value is not None}
        recording_scope = bool(set(selected) & {"title", "artist", "version_type", "version_label"})
        release_scope = bool(set(selected) & {"album", "album_artist", "release_date", "original_release_date"})
        recording = _clean_optional(recording_id) if recording_scope else None
        release = _clean_optional(release_id) if release_scope else None
        family = _clean_optional(release_group_id) if release_scope else None
        evidence = (normalize_candidate(candidate),) if candidate is not None else ()
        if evidence and evidence[0].provider != "musicbrainz":
            raise ValueError("Confirmed MusicBrainz metadata requires MusicBrainz evidence.")
        if evidence:
            if "artwork" in selected and (
                evidence[0].edition is None
                or evidence[0].edition.entity_id != _clean_optional(release_id)
            ):
                raise ValueError("Selected cover differs from the reviewed edition.")
            for supplied, identity in ((recording, evidence[0].recording), (release, evidence[0].edition), (family, evidence[0].release_family)):
                if supplied and (identity is None or supplied != identity.entity_id):
                    raise ValueError("Confirmed identity differs from selected candidate evidence.")
        credits = ()
        if "artist" in selected and evidence:
            credits = tuple(ArtistCreditInput(
                display_name=value.canonical_name or value.credited_as, credited_as=value.credited_as,
                role=value.role, join_phrase=value.prefix_join, entity_type=value.entity_type,
                musicbrainz_artist_id=next((identity.entity_id for identity in value.identities
                                            if identity.provider == "musicbrainz"), None),
            ) for value in evidence[0].recording_credits)
        fingerprint = expected_fingerprint if expected_fingerprint is not None else self.metadata_state_fingerprint(track_id)
        intent = user_write_intent(track_id, fingerprint, mode="confirmed", evidence=evidence, undo_revision=self._user_undo_revision(track_id), selection={
            "values": selected, "recording_id": recording, "release_id": release,
            "release_group_id": family, "confidence": confidence,
        })
        with materialize_proposal(
            self.conn, intent, confirmed_recording=candidate if recording else None,
        ) as transaction:
            if transaction.already_applied:
                return MetadataChangeResult(track_id, None, frozenset(), before, before)
            if credits:
                self._validate_track_scoped_credits(track_id, credits)
            prior_context = transaction.before["track_release_context"]
            prior_family = prior_context[0].get("musicbrainz_release_group_id") if prior_context else None
            new_release_identity = release_scope and (
                (release is not None and release != transaction.before["track"]["musicbrainz_release_id"])
                or (family is not None and family != prior_family)
            )
            other_catalogue_facts = any(
                row.get(name) not in (None, "")
                for row in (transaction.before["track"], *prior_context, *transaction.before["canonical_albums"])
                for name in ("discogs_release_id", "discogs_master_id", "provider_release_family_id")
            )
            if new_release_identity and other_catalogue_facts:
                raise ValueError("This release already has another catalogue identity. Review its cross-catalogue relationship before selecting a different release.")
            # Reuse existing confirmed provenance semantics, but suppress its
            # legacy identity/reconciliation phase inside this complete unit.
            result = self._apply_confirmed_candidate_legacy(
                track_id, selected, recording_id=None, release_id=None,
                confidence=confidence, commit=False, _references=(recording_id, release_id),
                _skip_identity=True,
            )
            updates = {name: value for name, value in (
                ("musicbrainz_recording_id", recording), ("musicbrainz_release_id", release),
            ) if value is not None}
            current = self._track(track_id)
            updates = {name: value for name, value in updates.items() if current[name] != value}
            old_context = self.conn.execute("SELECT musicbrainz_release_group_id FROM track_release_context WHERE track_id=?", (track_id,)).fetchone()
            explicit_release_reselection = release_scope and (
                "musicbrainz_release_id" in updates or (family is not None and (old_context is None or old_context[0] != family))
            )
            if updates:
                self.conn.execute(
                    "UPDATE tracks SET " + ",".join(name + "=?" for name in updates) + " WHERE id=?",
                    (*updates.values(), int(track_id)),
                )
            if family is not None:
                existing = self.conn.execute("SELECT musicbrainz_release_group_id FROM track_release_context WHERE track_id=?", (track_id,)).fetchone()
                if existing is None or existing[0] != family:
                    self.conn.execute(
                        "INSERT INTO track_release_context(track_id,musicbrainz_release_group_id,release_title,provider_reference,confidence,updated_at) "
                        "VALUES(?,?,?,?,?,?) ON CONFLICT(track_id) DO UPDATE SET "
                        "musicbrainz_release_group_id=excluded.musicbrainz_release_group_id,updated_at=excluded.updated_at",
                        (track_id, family, selected.get("album"), release, confidence, utc_now()),
                    )
            elif "musicbrainz_release_id" in updates and old_context is not None and old_context[0] is not None:
                # A new edition with unknown family is not evidence that the
                # previously selected edition's family still applies.
                self.conn.execute(
                    "UPDATE track_release_context SET musicbrainz_release_group_id=NULL,updated_at=? WHERE track_id=?",
                    (utc_now(), track_id),
                )
            if credits:
                ArtistCreditService(self.conn).replace_track_credits(
                    track_id, credits, provenance="musicbrainz_confirmed", provider_reference=recording,
                    confidence=confidence, is_locked=True, confirmed_override=True,
                    update_display=False, commit=False,
                )
            if explicit_release_reselection:
                # Explicitly selecting another catalogue release authorizes
                # only this track's membership change. The old album remains.
                self.conn.execute("DELETE FROM track_album_memberships WHERE track_id=?", (track_id,))
            if result.changed_fields - {"artwork"} or structural_change_fields(transaction.before, capture_metadata_state(self.conn, track_id)):
                self.finalize_identity(track_id, reconcile_artist="artist" in result.changed_fields and not credits)
        return self._user_write_result(track_id, before, transaction)

    def _apply_confirmed_candidate_legacy(
        self,
        track_id: int,
        values: Mapping[str, object],
        *,
        recording_id: str | None,
        release_id: str | None,
        confidence: float | None,
        release_group_id: str | None = None,
        artwork_path: str | None = None,
        commit: bool = True,
        _references: tuple | None = None,
        _skip_identity: bool = False,
    ) -> MetadataChangeResult:
        before = self.snapshot(track_id)
        track = self._track(track_id)
        observed_at = utc_now()
        pending: dict[str, tuple[MetadataFieldState, MetadataFieldState]] = {}
        selected = dict(values)
        if artwork_path is not None:
            selected["artwork"] = artwork_path
        with self._transaction(commit=commit):
            for raw_name, raw_value in selected.items():
                field_name = self._validate_field(raw_name)
                value = self._normalized_value(field_name, raw_value)
                if value is None:
                    continue
                reference = (
                    (_references[1] if _references else release_id)
                    if field_name in {
                        "album", "album_artist", "release_date",
                        "original_release_date", "version_type", "version_label", "artwork",
                    }
                    else (_references[0] if _references else recording_id)
                )
                provider = "cover_art_archive" if field_name == "artwork" else "musicbrainz"
                self._write_observation(
                    track_id=track_id,
                    provider=provider,
                    field_name=field_name,
                    value=value,
                    provider_reference=_clean_optional(reference),
                    confidence=confidence,
                    observed_at=observed_at,
                )
                old = self._state(track_id, field_name, track)
                new = MetadataFieldState(
                    field_name=field_name,
                    value=value,
                    provenance=(
                        "cover_art_archive" if field_name == "artwork" else "musicbrainz_confirmed"
                    ),
                    provider_reference=_clean_optional(reference),
                    confidence=confidence,
                    is_manual=False,
                    is_locked=True,
                    updated_at=old.updated_at,
                )
                if not self._same_state(old, new):
                    pending[field_name] = (old, new)
            group_id = self._commit_changes(
                track_id=track_id,
                changes=pending,
                actor="user",
                reason="musicbrainz_confirmed",
            )
            if not _skip_identity and any(
                key != "artwork" and value not in (None, "") for key, value in selected.items()
            ):
                self.conn.execute(
                    """
                    UPDATE tracks SET
                        musicbrainz_recording_id=COALESCE(?, musicbrainz_recording_id),
                        musicbrainz_release_id=COALESCE(?, musicbrainz_release_id)
                    WHERE id=?
                    """,
                    (_clean_optional(recording_id), _clean_optional(release_id), int(track_id)),
                )
                normalized_release_group_id = _clean_optional(release_group_id)
                if normalized_release_group_id is not None:
                    self.conn.execute(
                        """
                        INSERT INTO track_release_context (
                            track_id,musicbrainz_release_group_id,release_title,
                            provider_reference,confidence,updated_at
                        ) VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)
                        ON CONFLICT(track_id) DO UPDATE SET
                            musicbrainz_release_group_id=excluded.musicbrainz_release_group_id,
                            updated_at=excluded.updated_at
                        """,
                        (
                            int(track_id),
                            normalized_release_group_id,
                            selected.get("album"),
                            _clean_optional(release_id),
                            confidence,
                        ),
                    )
                    from .canonical_albums import upsert_track_canonical_album

                    upsert_track_canonical_album(self.conn, int(track_id))
        after = self.snapshot(track_id)
        return MetadataChangeResult(
            int(track_id), group_id, frozenset(pending), before, after
        )

    def prepare_high_confidence_candidate(
        self, track_id: int, values: Mapping[str, object], *,
        recording_id: str | None, release_id: str | None, confidence: float | None,
        release_group_id: str | None = None, artwork_path: str | None = None,
        expected_fingerprint: str | None = None, proposal_revision: str | None = None,
    ):
        """Read-only, restrictive authority check before artwork or media work.

        This accepts an already strictly assessed patch, not a raw match score.
        Returned values exclude every protected field; callers must not write
        tags for a broader original patch. Missing structured facts stay absent.
        """
        from .automatic_remediation import automatic_remediation_proposal
        from .materializer import StaleMetadataProposal, capture_metadata_state, state_fingerprint

        if not self._has_materialization_journal():
            raise RuntimeError("automatic_metadata_proposal_requires_schema10")
        if confidence is not None and (not math.isfinite(float(confidence)) or not 0 <= float(confidence) <= 100):
            raise ValueError("Invalid automatic metadata confidence.")
        if proposal_revision is not None and (not isinstance(proposal_revision, str) or not proposal_revision.strip()):
            raise ValueError("Invalid automatic metadata proposal revision.")
        graph = capture_metadata_state(self.conn, track_id)
        fingerprint = state_fingerprint(graph)
        if expected_fingerprint is not None and fingerprint != expected_fingerprint:
            raise StaleMetadataProposal("metadata_changed_since_analysis")
        before = self.snapshot(track_id)
        selected = dict(values)
        if artwork_path is not None:
            selected["artwork"] = artwork_path
        protected_credit = any(
            row["is_manual"] or row["is_locked"] or str(row["provenance"]).endswith("_confirmed")
            for row in graph["track_artist_credits"]
        )
        structured_artist = any(row.get("musicbrainz_artist_id") or row.get("discogs_artist_id") for row in graph["artists"])
        eligible = {}
        for raw_name, raw_value in selected.items():
            name = self._validate_field(raw_name)
            value = self._normalized_value(name, raw_value)
            old = before.fields[name]
            if (value is None or old.is_locked or old.is_manual or old.provenance == "manual"
                    or old.provenance.endswith("_confirmed")):
                continue
            # Scalar-only remediation cannot faithfully replace structured
            # catalogue credits, even when their displayed text is identical.
            if name == "artist" and (protected_credit or structured_artist):
                continue
            eligible[name] = value
        recording_reference, release_reference = _clean_optional(recording_id), _clean_optional(release_id)
        recording = recording_reference if {"title", "artist", "version_type", "version_label"} & eligible.keys() else None
        release_scope = bool({"album", "album_artist", "release_date", "original_release_date"} & eligible.keys())
        release = release_reference if release_scope else None
        family = _clean_optional(release_group_id) if release_scope else None
        track = graph["track"]
        for column, supplied in (("musicbrainz_recording_id", recording), ("musicbrainz_release_id", release)):
            if supplied and track.get(column) and track[column] != supplied:
                raise ValueError("Automatic metadata conflicts with the current catalogue identity; review is required.")
        known_families = {row.get("musicbrainz_release_group_id") for row in (*graph["track_release_context"], *graph["canonical_albums"])} - {None, ""}
        if family and known_families and known_families != {family}:
            raise ValueError("Automatic metadata conflicts with the current release family; review is required.")
        new_release = bool(release and release != track.get("musicbrainz_release_id"))
        if new_release and known_families and not family:
            raise ValueError("The new edition's release family is unproven; review is required.")
        other_catalogue = any(row.get(name) for row in (track, *graph["track_release_context"], *graph["canonical_albums"])
                              for name in ("discogs_release_id", "discogs_master_id", "provider_release_family_id"))
        if other_catalogue and (new_release or (family and family not in known_families)):
            raise ValueError("The release's cross-catalogue relationship is unproven; review is required.")
        context_family = next((row.get("musicbrainz_release_group_id") for row in graph["track_release_context"]), None)
        changed = any(track.get(column) != supplied for column, supplied in (
            ("musicbrainz_recording_id", recording), ("musicbrainz_release_id", release),
        ) if supplied is not None) or bool(family and family != context_family)
        for name, value in eligible.items():
            old = before.fields[name]
            reference = release_reference if name in {"album", "album_artist", "release_date", "original_release_date", "version_type", "version_label", "artwork"} else recording_reference
            new = MetadataFieldState(name, value, "cover_art_archive_high_confidence" if name == "artwork" else "musicbrainz_high_confidence",
                                     reference, confidence, False, False, old.updated_at)
            changed = changed or not self._same_state(old, new)
        # Preparation is pure and can run outside a writer. A concurrent change
        # while assembling the read model must fail before callers touch media.
        if state_fingerprint(capture_metadata_state(self.conn, track_id)) != fingerprint:
            raise StaleMetadataProposal("metadata_changed_since_analysis")
        return automatic_remediation_proposal(
            track_id=int(track_id), fingerprint=fingerprint, values=eligible,
            recording_id=recording, release_id=release, release_group_id=family,
            recording_reference=recording_reference, release_reference=release_reference,
            confidence=confidence, effective_change=changed, proposal_revision=proposal_revision,
        )

    def apply_high_confidence_candidate(
        self, track_id: int, values: Mapping[str, object], *,
        recording_id: str | None, release_id: str | None, confidence: float | None,
        release_group_id: str | None = None, artwork_path: str | None = None,
        commit: bool = True, expected_fingerprint: str | None = None,
        proposal_revision: str | None = None,
    ) -> MetadataChangeResult:
        """Journal a strict automatic candidate without user-override authority."""
        from .materializer import capture_metadata_state, materialize_proposal, structural_change_fields

        if not commit and not self.conn.in_transaction:
            raise RuntimeError("automatic_metadata_requires_caller_transaction")
        if not self._has_materialization_journal():
            if expected_fingerprint is not None or proposal_revision is not None:
                raise RuntimeError("automatic_metadata_proposal_requires_schema10")
            # Historical scalar-only schemas cannot accept richer catalogue
            # transitions. Existing locked/manual protections still apply.
            current = self.snapshot(track_id)
            if any(old and new and old != new for old, new in (
                (current.musicbrainz_recording_id, recording_id), (current.musicbrainz_release_id, release_id),
            )) or release_group_id:
                raise ValueError("Catalogue identity review requires the current metadata schema.")
            return self._apply_high_confidence_candidate_legacy(
                track_id, values, recording_id=recording_id, release_id=release_id,
                confidence=confidence, artwork_path=artwork_path, commit=commit,
            )
        before = self.snapshot(track_id)
        proposal = self.prepare_high_confidence_candidate(
            track_id, values, recording_id=recording_id, release_id=release_id, confidence=confidence,
            release_group_id=release_group_id, artwork_path=artwork_path,
            proposal_revision=proposal_revision,
        )
        if expected_fingerprint is not None and proposal.expected_fingerprint != expected_fingerprint:
            # Reconstruct only the key of an exact previous acceptance. The
            # materializer permits a retry solely when its saved after-state
            # is still current; otherwise it rejects before any write.
            from .automatic_remediation import automatic_remediation_proposal

            proposal = automatic_remediation_proposal(
                track_id=int(track_id), fingerprint=expected_fingerprint, values=dict(proposal.values),
                recording_id=proposal.recording_id, release_id=proposal.release_id,
                release_group_id=proposal.release_group_id, recording_reference=proposal.recording_reference,
                release_reference=proposal.release_reference, confidence=confidence,
                effective_change=proposal.effective_change, proposal_revision=proposal_revision,
            )
        with materialize_proposal(self.conn, proposal) as transaction:
            if transaction.already_applied:
                return MetadataChangeResult(track_id, None, frozenset(), before, before)
            result = self._apply_high_confidence_candidate_legacy(
                track_id, proposal.values, recording_id=proposal.recording_reference,
                release_id=proposal.release_reference, confidence=confidence, commit=False, _skip_identity=True,
            )
            for column, supplied in (("musicbrainz_recording_id", proposal.recording_id), ("musicbrainz_release_id", proposal.release_id)):
                if supplied is not None and transaction.before["track"].get(column) != supplied:
                    self.conn.execute(f"UPDATE tracks SET {column}=? WHERE id=?", (supplied, int(track_id)))
            family = proposal.release_group_id
            if family is not None:
                existing = self.conn.execute("SELECT musicbrainz_release_group_id FROM track_release_context WHERE track_id=?", (track_id,)).fetchone()
                if existing is None or existing[0] != family:
                    self.conn.execute(
                        "INSERT INTO track_release_context(track_id,musicbrainz_release_group_id,release_title,provider_reference,confidence,updated_at) "
                        "VALUES(?,?,?,?,?,?) ON CONFLICT(track_id) DO UPDATE SET musicbrainz_release_group_id=excluded.musicbrainz_release_group_id,updated_at=excluded.updated_at",
                        (track_id, family, proposal.values.get("album"), proposal.release_reference, confidence, utc_now()),
                    )
            if result.changed or structural_change_fields(transaction.before, capture_metadata_state(self.conn, track_id)):
                self.finalize_identity(track_id, reconcile_artist="artist" in result.changed_fields)
        return self._user_write_result(track_id, before, transaction)

    def _apply_high_confidence_candidate_legacy(
        self,
        track_id: int,
        values: Mapping[str, object],
        *,
        recording_id: str | None,
        release_id: str | None,
        confidence: float | None,
        release_group_id: str | None = None,
        artwork_path: str | None = None,
        commit: bool = True,
        _skip_identity: bool = False,
    ) -> MetadataChangeResult:
        """Apply only unlocked fields from a strict remediation assessment.

        Unlike explicit user confirmation, these changes remain editable and
        unlocked. Manual and confirmed states are never replaced here.
        """

        before = self.snapshot(track_id)
        track = self._track(track_id)
        observed_at = utc_now()
        pending: dict[str, tuple[MetadataFieldState, MetadataFieldState]] = {}
        selected = dict(values)
        if artwork_path is not None:
            selected["artwork"] = artwork_path
        protected_provenance = {
            "manual",
            "musicbrainz_confirmed",
            "provider_confirmed",
            "discogs_confirmed",
        }
        with self._transaction(commit=commit):
            for raw_name, raw_value in selected.items():
                field_name = self._validate_field(raw_name)
                value = self._normalized_value(field_name, raw_value)
                if value is None:
                    continue
                old = self._state(track_id, field_name, track)
                if old.is_locked or old.is_manual or old.provenance in protected_provenance or old.provenance.endswith("_confirmed"):
                    continue
                reference = (
                    release_id
                    if field_name in {
                        "album", "album_artist", "release_date",
                        "original_release_date", "version_type", "version_label", "artwork",
                    }
                    else recording_id
                )
                provenance = (
                    "cover_art_archive_high_confidence"
                    if field_name == "artwork"
                    else "musicbrainz_high_confidence"
                )
                provider = provenance
                self._write_observation(
                    track_id=track_id,
                    provider=provider,
                    field_name=field_name,
                    value=value,
                    provider_reference=_clean_optional(reference),
                    confidence=confidence,
                    observed_at=observed_at,
                )
                new = MetadataFieldState(
                    field_name=field_name,
                    value=value,
                    provenance=provenance,
                    provider_reference=_clean_optional(reference),
                    confidence=confidence,
                    is_manual=False,
                    is_locked=False,
                    updated_at=old.updated_at,
                )
                if not self._same_state(old, new):
                    pending[field_name] = (old, new)
            group_id = self._commit_changes(
                track_id=track_id,
                changes=pending,
                actor="remediation",
                reason="musicbrainz_high_confidence",
            )
            if pending and not _skip_identity:
                recording_id = recording_id if {"title", "artist", "version_type", "version_label"} & pending.keys() else None
                release_scope = bool({"album", "album_artist", "release_date", "original_release_date"} & pending.keys())
                release_id = release_id if release_scope else None
                self.conn.execute(
                    """
                    UPDATE tracks SET
                        musicbrainz_recording_id=COALESCE(?, musicbrainz_recording_id),
                        musicbrainz_release_id=COALESCE(?, musicbrainz_release_id)
                    WHERE id=?
                    """,
                    (_clean_optional(recording_id), _clean_optional(release_id), int(track_id)),
                )
                normalized_release_group_id = _clean_optional(release_group_id) if release_scope else None
                if normalized_release_group_id is not None:
                    self.conn.execute(
                        """
                        INSERT INTO track_release_context (
                            track_id,musicbrainz_release_group_id,release_title,
                            provider_reference,confidence,updated_at
                        ) VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)
                        ON CONFLICT(track_id) DO UPDATE SET
                            musicbrainz_release_group_id=excluded.musicbrainz_release_group_id,
                            updated_at=excluded.updated_at
                        """,
                        (
                            int(track_id),
                            normalized_release_group_id,
                            selected.get("album"),
                            _clean_optional(release_id),
                            confidence,
                        ),
                    )
                    from .canonical_albums import upsert_track_canonical_album

                    upsert_track_canonical_album(self.conn, int(track_id))
        after = self.snapshot(track_id)
        return MetadataChangeResult(
            int(track_id), group_id, frozenset(pending), before, after
        )

    def restore_remediation_snapshot(
        self,
        track_id: int,
        snapshot: Mapping[str, object],
        *,
        expected_current_snapshot: Mapping[str, object] | None = None,
        actor: str = "remediation_rollback",
        reason: str = "remediation_rollback",
        commit: bool = True,
    ) -> MetadataChangeResult:
        """Restore a private pre-remediation snapshot while preserving history."""

        raw_fields = snapshot.get("fields")
        if not isinstance(raw_fields, Mapping):
            raise ValueError("A remediation snapshot requires field state.")
        pending: dict[str, tuple[MetadataFieldState, MetadataFieldState]] = {}
        with self._transaction(commit=commit):
            before = self.snapshot(track_id)
            if expected_current_snapshot is not None and not self._matches_remediation_snapshot(
                before,
                expected_current_snapshot,
            ):
                raise RuntimeError("metadata_changed_after_remediation")
            track = self._track(track_id)
            for raw_name, raw_state in raw_fields.items():
                field_name = self._validate_field(str(raw_name))
                if not isinstance(raw_state, Mapping):
                    raise ValueError("A remediation field snapshot is invalid.")
                old = self._state(track_id, field_name, track)
                new = MetadataFieldState(
                    field_name=field_name,
                    value=self._normalized_value(field_name, raw_state.get("value")),
                    provenance=_clean_optional(raw_state.get("provenance")) or "unknown",
                    provider_reference=_clean_optional(raw_state.get("provider_reference")),
                    confidence=(
                        float(raw_state["confidence"])
                        if raw_state.get("confidence") is not None
                        else None
                    ),
                    is_manual=bool(raw_state.get("is_manual")),
                    is_locked=bool(raw_state.get("is_locked")),
                    updated_at=old.updated_at,
                )
                if not self._same_state(old, new):
                    pending[field_name] = (old, new)
            group_id = self._commit_changes(
                track_id=track_id,
                changes=pending,
                actor=actor,
                reason=reason,
            )
            self.conn.execute(
                """
                UPDATE tracks SET
                    musicbrainz_recording_id=?,
                    musicbrainz_release_id=?
                WHERE id=?
                """,
                (
                    _clean_optional(snapshot.get("musicbrainz_recording_id")),
                    _clean_optional(snapshot.get("musicbrainz_release_id")),
                    int(track_id),
                ),
            )
            after = self.snapshot(track_id)
        return MetadataChangeResult(
            int(track_id), group_id, frozenset(pending), before, after
        )

    def history_groups(self, track_id: int) -> tuple[MetadataHistoryGroup, ...]:
        rows = self.conn.execute(
            """
            SELECT * FROM track_metadata_history
            WHERE track_id=?
            ORDER BY id DESC
            """,
            (int(track_id),),
        ).fetchall()
        grouped: dict[str, list[sqlite3.Row]] = {}
        order: list[str] = []
        for row in rows:
            group_id = str(row["change_group_id"])
            if group_id not in grouped:
                grouped[group_id] = []
                order.append(group_id)
            grouped[group_id].append(row)
        groups: list[MetadataHistoryGroup] = []
        for group_id in order:
            entries = grouped[group_id]
            first = entries[0]
            groups.append(
                MetadataHistoryGroup(
                    change_group_id=group_id,
                    actor=str(first["actor"]),
                    reason=str(first["reason"]),
                    changed_at=str(first["changed_at"]),
                    entries=tuple(
                        MetadataHistoryEntry(
                            field_name=str(row["field_name"]),
                            old_value=row["old_value"],
                            new_value=row["new_value"],
                            old_provenance=row["old_provenance"],
                            new_provenance=row["new_provenance"],
                            old_provider_reference=row["old_provider_reference"],
                            new_provider_reference=row["new_provider_reference"],
                            old_confidence=row["old_confidence"],
                            new_confidence=row["new_confidence"],
                            old_is_manual=bool(row["old_is_manual"]),
                            new_is_manual=bool(row["new_is_manual"]),
                            old_is_locked=bool(row["old_is_locked"]),
                            new_is_locked=bool(row["new_is_locked"]),
                        )
                        for row in reversed(entries)
                    ),
                )
            )
        return tuple(groups)

    def preview_undo(self, track_id: int) -> MetadataHistoryGroup | None:
        groups = self.history_groups(track_id)
        has_journal = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata_materializations'"
        ).fetchone() is not None
        undone = set()
        if has_journal:
            undone = {str(row[0]) for row in self.conn.execute(
                "SELECT id FROM metadata_materializations WHERE track_id=? AND undone_at IS NOT NULL",
                (int(track_id),),
            )}
        for index, group in enumerate(groups):
            if group.change_group_id in undone:
                continue
            is_oldest_group = index == len(groups) - 1
            is_initial_import = (
                is_oldest_group
                and group.actor == "importer"
                and group.reason
                in {
                    "initial_track_upsert",
                    "initial_embedded_import",
                    "initial_youtube_import",
                }
                and all(
                    entry.old_value is None
                    and entry.old_provenance in {None, "unknown"}
                    and not entry.old_is_manual
                    and not entry.old_is_locked
                    for entry in group.entries
                )
            )
            if not is_initial_import:
                return group
        return None

    def undo_last_change(
        self,
        track_id: int,
        *,
        commit: bool = True,
        expected_group_id: str | None = None,
    ) -> MetadataChangeResult:
        if expected_group_id is not None:
            from .materializer import StaleMetadataProposal, _writer

            if not commit and not self.conn.in_transaction:
                raise RuntimeError("metadata_undo_requires_caller_transaction")
            with _writer(self.conn):
                group = self.preview_undo(track_id)
                if group is None or group.change_group_id != expected_group_id:
                    raise StaleMetadataProposal("metadata_undo_selection_changed")
                return self._undo_current_change(track_id, group, commit=False)
        return self._undo_current_change(track_id, self.preview_undo(track_id), commit=commit)

    def _undo_current_change(
        self, track_id: int, group: MetadataHistoryGroup | None, *, commit: bool,
    ) -> MetadataChangeResult:
        before = self.snapshot(track_id)
        if group is None:
            return MetadataChangeResult(int(track_id), None, frozenset(), before, before)
        has_journal = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata_materializations'"
        ).fetchone() is not None
        if has_journal and self.conn.execute(
            "SELECT 1 FROM metadata_materializations WHERE id=? AND track_id=?",
            (group.change_group_id, int(track_id)),
        ).fetchone() is not None:
            from .materializer import (
                capture_metadata_state, structural_change_fields, undo_materialization,
            )

            # The journal checks the complete graph revision, not just fields.
            # Do not fall through to a scalar-only undo if it refuses a conflict.
            if not commit and not self.conn.in_transaction:
                raise RuntimeError("metadata_undo_requires_caller_transaction")
            graph_before = capture_metadata_state(self.conn, track_id)
            undo_materialization(self.conn, group.change_group_id)
            after = self.snapshot(track_id)
            changed = frozenset(name for name in before.fields
                                if not self._same_state(before.fields[name], after.fields[name]))
            changed |= structural_change_fields(graph_before, capture_metadata_state(self.conn, track_id))
            return MetadataChangeResult(int(track_id), group.change_group_id, changed, before, after)
        track = self._track(track_id)
        pending: dict[str, tuple[MetadataFieldState, MetadataFieldState]] = {}
        with self._transaction(commit=commit):
            for entry in group.entries:
                old = self._state(track_id, entry.field_name, track)
                restored = MetadataFieldState(
                    field_name=entry.field_name,
                    value=entry.old_value,
                    provenance=entry.old_provenance or "unknown",
                    provider_reference=entry.old_provider_reference,
                    confidence=entry.old_confidence,
                    is_manual=entry.old_is_manual,
                    is_locked=entry.old_is_locked,
                    updated_at=old.updated_at,
                )
                if not self._same_state(old, restored):
                    pending[entry.field_name] = (old, restored)
            group_id = self._commit_changes(
                track_id=track_id,
                changes=pending,
                actor="user",
                reason=f"undo:{group.change_group_id}",
            )
        after = self.snapshot(track_id)
        return MetadataChangeResult(
            int(track_id), group_id, frozenset(pending), before, after
        )

    def approved_snapshot(self, track_id: int) -> ApprovedMetadataSnapshot:
        snapshot = self.snapshot(track_id)
        title = snapshot.value("title")
        if not title:
            title = Path(snapshot.path).stem
        return ApprovedMetadataSnapshot(
            track_id=snapshot.track_id,
            path=snapshot.path,
            title=title,
            artist=snapshot.value("artist"),
            album=snapshot.value("album"),
            album_artist=snapshot.value("album_artist"),
            release_date=snapshot.value("release_date"),
            original_release_date=snapshot.value("original_release_date"),
            version_type=snapshot.value("version_type"),
            version_label=snapshot.value("version_label"),
            artwork=snapshot.value("artwork"),
            provenance=MappingProxyType(
                {name: state.provenance for name, state in snapshot.fields.items()}
            ),
            locked_fields=frozenset(
                name for name, state in snapshot.fields.items() if state.is_locked
            ),
        )

    def field_needs_review(self, track_id: int, field_name: str) -> bool:
        name = self._validate_field(field_name)
        state = self.snapshot(track_id).fields[name]
        if name == "title" and not state.value:
            return True
        return state.provenance in {"unknown", "filename", "youtube", "youtube_thumbnail"}
