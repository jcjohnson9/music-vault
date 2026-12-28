"""Project already accepted, identity-bound music facts into local discovery.

No inference from artist, playlist, title or file names. No URI is followed.
Schema-1 metadata hashes and the shape of both sides of Undo stay untouched.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3

from music_vault.metadata.evidence import MetadataEvidence, normalize_candidate
from music_vault.metadata.schema import normalize_release_date
from .discovery_store import Acceptance, DiscoveryStore, fingerprint
from .discovery_terms import labels

_TRACK = (
    "title", "artist", "album", "album_artist", "version_type", "version_label",
    "musicbrainz_recording_id", "musicbrainz_release_id", "discogs_release_id",
    "discogs_master_id", "discogs_track_position", "recording_group_key",
)
_CONTEXT = ("discogs_release_id", "discogs_master_id", "musicbrainz_release_group_id",
            "provider_release_family_id")
_CATALOGUES = ("discogs", "musicbrainz")


def rows(conn, query, params=()):
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(query, params)


def _identity(track, context):
    return [track.get(name) for name in _TRACK] + [context.get(name) for name in _CONTEXT]


def _graph_identity(graph):
    context = graph["track_release_context"]
    return _identity(graph["track"], context[0] if context else {})


def _matches(graph, evidence):
    track = graph["track"]
    family = evidence.release_family.entity_id if evidence.release_family else None
    if evidence.provider == "discogs":
        if (not evidence.edition or track["discogs_release_id"] != evidence.edition.entity_id
                or track["discogs_master_id"] != family):
            return False
        return all(r.get("discogs_release_id") in (None, "", evidence.edition.entity_id)
                   and r.get("discogs_master_id") in (None, "", family)
                   for r in graph["track_release_context"])
    return (evidence.provider == "musicbrainz" and evidence.recording is not None
            and track["musicbrainz_recording_id"] == evidence.recording.entity_id)


def capture_catalogue(conn, track_id, journal_id, candidate, *, confirmed=False):
    """Only inside the writer of an accepted, non-conflicting identity.

    An accepted edition is useful context, not a genre for every artist or a
    compilation. MusicBrainz labels come from the exact recording, not its artist.
    """
    genres = labels(getattr(candidate, "genres", ()))
    styles = labels(getattr(candidate, "styles", ()))
    if not (genres or styles) or not journal_id or not conn.in_transaction:
        return
    if (getattr(candidate, "is_compilation", False) or not getattr(candidate, "is_official", True)
            or "release_ambiguous" in getattr(candidate, "reasons", ())):
        return
    if not confirmed and not 85 <= float(getattr(candidate, "score", 0) or 0) <= 100:
        return
    evidence = normalize_candidate(candidate)
    if evidence.provider not in _CATALOGUES:
        return
    row = conn.execute(
        "SELECT before_json,after_json,evidence_keys_json FROM metadata_materializations "
        "WHERE id=? AND track_id=? AND undone_at IS NULL", (journal_id, track_id)
    ).fetchone()
    if not row or evidence.evidence_key not in json.loads(row[2]):
        return
    before, after = json.loads(row[0]), json.loads(row[1])
    if not _matches(after, evidence) or _matches(before, evidence):
        return  # A previously present ID plus unrelated fresh evidence isn't acceptance.
    for state in after["track_metadata_fields"]:
        name = state["field_name"]
        if name in ("artist", "album", "title", "version_type", "version_label"):
            if ((state["is_locked"] or state["is_manual"])
                    and state["value"] != getattr(candidate, name, None)):
                return
    version = after["track"].get("version_type")
    if version not in (None, "studio", "unknown") and version != getattr(candidate, "version_type", None):
        return
    discogs = evidence.provider == "discogs"
    subject = evidence.edition if discogs else evidence.recording
    acceptance = Acceptance(
        evidence.provider, subject.entity_kind, subject.entity_id, journal_id,
        evidence.evidence_key, fingerprint(_graph_identity(after)),
    )
    DiscoveryStore(conn).observe(track_id, genres, styles if discogs else (), acceptance=acceptance)


@dataclass(frozen=True, slots=True)
class MusicalDate:
    value: str
    reason: str
    original: bool

    @property
    def decade(self):
        return f"{int(self.value[:4]) // 10 * 10:04d}s"


def identities(conn):
    """One bounded projection for tracks that actually have discovery evidence."""
    query = (f"SELECT t.id,{','.join('t.' + name for name in _TRACK)},"
             f"{','.join('c.' + name for name in _CONTEXT)} "
             "FROM tracks t LEFT JOIN track_release_context c ON t.id=c.track_id "
             "WHERE t.original_release_date IS NOT NULL OR t.release_date IS NOT NULL "
             "OR EXISTS (SELECT 1 FROM track_facet_observations o "
             "WHERE o.track_id=t.id AND o.active=1 AND o.witness_id IS NOT NULL)")
    return {row[0]: list(row)[1:] for row in conn.execute(query)}


def accepted_facts(conn, current):
    """Stream the small identity-bearing subset, not arbitrary history blobs."""
    query = """
        SELECT j.track_id,j.id,j.after_json,e.payload_json,e.evidence_key
        FROM metadata_materializations j
        JOIN tracks t ON t.id=j.track_id
        CROSS JOIN json_each(CASE WHEN json_valid(j.evidence_keys_json)
            THEN CASE WHEN json_type(j.evidence_keys_json)='array'
                THEN j.evidence_keys_json END END) AS k
        JOIN metadata_evidence_bundles e ON e.track_id=j.track_id AND e.evidence_key=k.value
        WHERE j.undone_at IS NULL AND j.evidence_keys_json != '[]'
          AND (t.original_release_date IS NOT NULL OR t.release_date IS NOT NULL
               OR EXISTS (SELECT 1 FROM track_facet_observations o
                          WHERE o.track_id=t.id AND o.witness_id=j.id AND o.active=1))
    """
    accepted = {}
    for ident, journal, raw, payload, evidence_key in conn.execute(query):
        try:
            graph = json.loads(raw)
            if _graph_identity(graph) != current.get(ident):
                continue
            evidence = MetadataEvidence.from_dict(json.loads(payload))
            if evidence.evidence_key != evidence_key or not _matches(graph, evidence):
                continue
            accepted[ident, journal, evidence_key] = evidence
        except (AttributeError, KeyError, IndexError, RecursionError, TypeError, ValueError):
            continue  # Invalid evidence cannot lend authority.
    return accepted


def eligible(row, current, accepted):
    if row["provider"] == "embedded":
        return (row["subject_kind"] == "file" and row["witness_id"] is None
                and row["subject_id"] == str(row["track_id"])
                and (row["source_kind"] or "").strip().casefold() != "youtube")
    ident = row["track_id"]
    evidence = accepted.get((ident, row["witness_id"], row["evidence_key"]))
    if not evidence or evidence.provider != row["provider"]:
        return False
    subject = evidence.edition if evidence.provider == "discogs" else evidence.recording
    return (subject and row["subject_id"] == subject.entity_id and row["subject_kind"] == subject.entity_kind
            and row["identity_hash"] == fingerprint(current[ident]))


def _authority(row, original, accepted, journals):
    provider = row["provenance"]
    if provider == "manual" and row["is_manual"]:
        return "Your original date" if original else "Your edition date"
    if provider == "embedded" and (row["source_kind"] or "").strip().casefold() != "youtube" and not original:
        return "Embedded edition date"
    if not provider or provider.removesuffix("_high_confidence").removesuffix("_confirmed") not in _CATALOGUES:
        return None
    source = provider.split("_")[0]
    if not provider.endswith("_confirmed") and (row["confidence"] or 0) < 85:
        return None
    # An edition year never proves a recording's first release. Family dates
    # cannot place a live/remixed/re-recorded version in the studio decade.
    studio = row["version_type"] in (None, "studio", "unknown") and not row["version_label"]
    if original and not studio:
        return None
    history = row["change_group_id"]
    if history in journals:
        for evidence in accepted.get((row["id"], history), ()):
            if evidence.provider != source:
                continue
            for fact in evidence.dates:
                if not fact.subject or fact.value != row["value"]:
                    continue
                if not original and fact.meaning == "edition_release":
                    if fact.subject.entity_id == row[source + "_release_id"]:
                        return "Accepted edition date"
                if original and fact.meaning == "recording_first_release":
                    return "Accepted recording date"
                if original and fact.meaning == "family_first_release":
                    if fact.subject.entity_id == row["discogs_master_id" if source == "discogs"
                                                    else "musicbrainz_release_group_id"]:
                        return "Accepted release family"
        return None  # Never fall back to an older proof for an undone or stale journal.
    if not studio:
        return None
    # Pre-journal installations: require the *effective* field, exact old
    # non-undone acceptance and a matching edition/family context. A provider
    # observation, raw year, upload date or an ID on its own isn't sufficient.
    if not history or row["has_journal"] or row["later_identity"] or row["reverted"]:
        return None
    ref = row["provider_reference"]
    if source == "discogs":
        edition = row["discogs_release_id"]
        if (not edition or edition != row["context_edition"] or ref != row["context_reference"]
                or ref != f"https://www.discogs.com/release/{edition}"):
            return None
        if original:
            if (row["discogs_master_id"] and row["discogs_master_id"] == row["context_master"]
                    and row["value"] == row["family_date"]):
                return "Matched Discogs release family"
        elif row["value"] == row["edition_date"]:
            return "Matched Discogs edition"
    elif not original and ref and ref == row["musicbrainz_release_id"]:
        return "Matched MusicBrainz edition"
    return None


_DATE_QUERY = """
    SELECT t.id,t.original_release_date,t.release_date,t.version_type,t.version_label,t.source_kind,
           t.discogs_release_id,t.discogs_master_id,t.musicbrainz_release_id,
           f.field_name,f.value,f.provenance,f.confidence,f.is_manual,f.provider_reference,
           c.discogs_release_id AS context_edition,c.discogs_master_id AS context_master,
           c.provider_reference AS context_reference,c.musicbrainz_release_group_id,
           c.original_release_date AS family_date,c.release_date AS edition_date,
           h.change_group_id,
           EXISTS(SELECT 1 FROM metadata_materializations j WHERE j.track_id=t.id) AS has_journal,
           EXISTS(SELECT 1 FROM track_metadata_history u WHERE u.track_id=t.id
                  AND u.reason='undo:'||h.change_group_id) AS reverted,
           EXISTS(SELECT 1 FROM track_metadata_history n WHERE n.track_id=t.id AND n.id>h.id
                  AND n.change_group_id<>h.change_group_id
                  AND n.field_name IN ('version_type','version_label','title','artist','album')
                  AND n.new_value IS NOT n.old_value) AS later_identity
    FROM tracks t
    JOIN track_metadata_fields f ON t.id=f.track_id
    LEFT JOIN track_release_context c ON c.track_id=t.id
    LEFT JOIN track_metadata_history h ON h.id=(
        SELECT MAX(old.id) FROM track_metadata_history old
        WHERE old.track_id=f.track_id AND old.field_name=f.field_name AND old.new_value=f.value
          AND old.new_provenance=f.provenance AND old.new_provider_reference IS f.provider_reference
          AND old.new_confidence IS f.confidence AND old.new_is_manual=f.is_manual
          AND old.actor NOT LIKE '%undo%' AND old.actor NOT LIKE '%rollback%'
          AND old.reason NOT LIKE 'undo:%' AND old.reason NOT LIKE 'rollback:%'
    )
    WHERE f.field_name IN ('release_date','original_release_date') AND f.value IS NOT NULL
"""


def date_receipts(conn, accepted):
    by_journal = {}
    for (ident, journal, _), evidence in accepted.items():
        by_journal.setdefault((ident, journal), []).append(evidence)
    journals = {row[0] for row in conn.execute("SELECT id FROM metadata_materializations")}
    dates = {}
    for row in rows(conn, _DATE_QUERY):
        if row["value"] != row[row["field_name"]]:
            continue
        try:
            valid = normalize_release_date(row["value"])
        except ValueError:
            continue
        if not valid:
            continue
        original = row["field_name"] == "original_release_date"
        reason = _authority(row, original, by_journal, journals)
        if reason:
            dates.setdefault(row["id"], {})[original] = MusicalDate(valid, reason, original)
    return dates
