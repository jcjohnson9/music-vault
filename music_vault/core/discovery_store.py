"""Scoped discovery decisions, independent of the metadata and listening journals."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import sqlite3

from .discovery_terms import DiscoveryFilter, Origin, Term, display, key, labels, PROVIDERS


class StaleDiscovery(ValueError):
    """A different edit already superseded the preview or Undo target."""


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def fingerprint(value) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat()


# Each action owns exactly one bounded scope. Neither SQL identifiers nor
# updates are supplied by the journal. Composite keys allow independent Undo.
_TABLES = {
    "track": ("track_facet_overrides", ("track_id", "kind", "term_key"), ("label", "decision")),
    "map": ("facet_mapping_overrides",
            ("provider", "kind", "term_key", "target_kind", "target_key"), ("target_label", "enabled")),
    "save": ("discovery_collections", ("name_key",), ("name", "filter_json")),
    "observe": ("track_facet_observations", ("track_id", "provider"),
                ("observation_key", "subject_kind", "subject_id", "kind", "label", "term_key",
                 "witness_id", "evidence_key", "identity_hash", "observed_at")),
}


@dataclass(frozen=True, slots=True)
class Acceptance:
    provider: str
    subject_kind: str
    subject_id: str
    journal_id: str
    evidence_key: str
    identity_hash: str


@dataclass(frozen=True, slots=True)
class _Scope:
    action: str
    args: tuple

    @property
    def name(self):
        return _json([self.action, *self.args])

    @property
    def track_id(self):
        return self.args[0] if self.action in ("track", "observe") else None

    @property
    def where(self):
        return " AND ".join(f"{col}=?" for col in _TABLES[self.action][1])

    def read(self, conn):
        table, _, values = _TABLES[self.action]
        extra = " AND active=1 ORDER BY observation_key" if self.action == "observe" else ""
        rows = conn.execute(f"SELECT {','.join(values)} FROM {table} WHERE {self.where}{extra}", self.args)
        return [list(row) for row in rows]

    def write(self, conn, rows):
        table, keys, values = _TABLES[self.action]
        if self.action == "observe":
            # Never discard a raw source label. A fresh read can supersede it.
            conn.execute(f"UPDATE {table} SET active=0 WHERE {self.where} AND active=1", self.args)
            suffix = " ON CONFLICT(track_id,provider,observation_key) DO UPDATE SET active=1"
            values = (*values, "active")
            rows = [(*row, 1) for row in rows]
        else:
            conn.execute(f"DELETE FROM {table} WHERE {self.where}", self.args)
            suffix = ""
        columns = ",".join((*keys, *values))
        marks = ",".join("?" for _ in (*keys, *values))
        conn.executemany(f"INSERT INTO {table} ({columns}) VALUES ({marks}){suffix}",
                         [(*self.args, *row) for row in rows])


class DiscoveryStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def revision(self) -> tuple[int, int]:
        # The second part changes on Undo as well as ordinary edits.
        return tuple(self.conn.execute(
            "SELECT COALESCE(MAX(id),0), COUNT(undone_at) FROM discovery_changes"
        ).fetchone())

    def _head(self, scope):
        row = self.conn.execute(
            "SELECT id FROM discovery_changes WHERE scope=? AND undone_at IS NULL ORDER BY id DESC LIMIT 1",
            (scope.name,),
        ).fetchone()
        return row[0] if row else 0

    def _change(self, scope, desired, *, expected=None, actor="user", request_id=None):
        from music_vault.metadata.materializer import _writer

        with _writer(self.conn):
            before = scope.read(self.conn)
            proposed = desired(before) if callable(desired) else desired
            if request_id is not None:
                proposal = fingerprint([scope.name, display(request_id)])
                old = self.conn.execute(
                    "SELECT after_json,undone_at FROM discovery_changes WHERE proposal_key=?", (proposal,)
                ).fetchone()
                if old:
                    if old[1] is not None or old[0] != _json(proposed) or proposed != before:
                        raise StaleDiscovery("This change has been superseded.")
                    return None
            else:
                proposal = None
            if before == proposed:
                return None
            if expected is not None and expected != self.revision():
                raise StaleDiscovery("Discovery changed. Refresh before saving.")
            previous = self._head(scope)
            scope.write(self.conn, proposed)
            after = scope.read(self.conn)
            cursor = self.conn.execute(
                """INSERT INTO discovery_changes
                   (version,scope,track_id,action,actor,proposal_key,previous_revision,before_json,after_json,created_at)
                   VALUES(1,?,?,?,?,?,?,?,?,?)""",
                (scope.name, scope.track_id, scope.action, actor, proposal, previous,
                 _json(before), _json(after), _now()),
            )
            return cursor.lastrowid

    def decide(self, track_id: int, term: Term, decision: str | None, **options):
        if decision not in ("include", "exclude", None):
            raise ValueError("Include, exclude or reset to the source.")
        return self._change(_Scope("track", (int(track_id), *term.token)),
                            [[term.label, decision]] if decision else [], **options)

    def mapping(self, origin: Origin, target: Term, enabled: bool | None, **options):
        if enabled is not None and type(enabled) is not bool:
            raise ValueError("Enable, suppress or restore this mapping.")
        return self._change(_Scope("map", (*origin.token, *target.token)),
                            [[target.label, int(enabled)]] if enabled is not None else [], **options)

    def save(self, name: str, filters: DiscoveryFilter | None, **options):
        return self._change(_Scope("save", (key(name),)),
                            [[display(name), filters.encoded()]] if filters is not None else [], **options)

    def saved(self):
        for name, raw in self.conn.execute(
            "SELECT name, filter_json FROM discovery_collections ORDER BY name_key"
        ):
            try:
                yield display(name), DiscoveryFilter.decode(raw)
            except (ValueError, TypeError, RecursionError):
                continue  # A malformed filter cannot hide other collections.

    def observe(self, track_id: int, genres, styles, *, acceptance: Acceptance | None = None):
        """Part of the importer/accepted resolver transaction; never a new job."""
        if not self.conn.in_transaction:
            raise RuntimeError("Observation capture must join the accepting writer.")
        provider = acceptance.provider if acceptance else "embedded"
        if provider not in PROVIDERS or (acceptance is not None and provider == "embedded"):
            raise ValueError("Invalid source.")
        if acceptance:
            subject = (acceptance.subject_kind, acceptance.subject_id)
            authority = (acceptance.journal_id, acceptance.evidence_key, acceptance.identity_hash)
        else:
            subject, authority = ("file", str(track_id)), (None, None, None)
        facts = []
        for kind, values in (("genre", genres), ("style", styles)):
            for label in labels(values):
                data = [*subject, kind, label, key(label), *authority]
                facts.append([fingerprint([1, provider, *data]), *data])
        facts.sort()

        def update(before):
            if [item[:-1] for item in before] == facts:
                return before
            observed_at = _now()
            return [[*item, observed_at] for item in facts]

        return self._change(_Scope("observe", (int(track_id), provider)), update, actor=provider)

    def latest(self, track_id=None):
        row = self.conn.execute(
            "SELECT id FROM discovery_changes WHERE actor='user' AND track_id IS ? "
            "AND undone_at IS NULL ORDER BY id DESC LIMIT 1", (track_id,),
        ).fetchone()
        return row[0] if row else None

    def undo(self, change_id: int):
        from music_vault.metadata.materializer import _writer

        with _writer(self.conn):
            row = self.conn.execute(
                "SELECT scope, before_json, after_json, action, track_id FROM discovery_changes "
                "WHERE id=? AND undone_at IS NULL AND version=1", (int(change_id),),
            ).fetchone()
            if not row:
                raise StaleDiscovery("This change is no longer available.")
            action, *args = json.loads(row[0])
            scope = _Scope(action, tuple(args))
            if (action not in _TABLES or action != row[3] or scope.track_id != row[4]
                    or self._head(scope) != change_id or _json(scope.read(self.conn)) != row[2]):
                raise StaleDiscovery("A newer change must be undone first.")
            scope.write(self.conn, json.loads(row[1]))
            if _json(scope.read(self.conn)) != row[1]:
                raise StaleDiscovery("Could not safely restore this change.")
            self.conn.execute("UPDATE discovery_changes SET undone_at=? WHERE id=?", (_now(), change_id))
