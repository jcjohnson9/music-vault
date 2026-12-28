"""Durable, edition-scoped follow-up to an accepted metadata transaction.

The completed intelligence item doubles as the outbox: only a pending intent
written with the accepted journal can be resumed. It carries neither a media
path nor an image URL. A restart can ask for that exact release, never rematch
the song, write tags, or turn historical candidate rows into new work.
"""
from __future__ import annotations

import json

from .discogs_artwork import (
    MINIMUM_ACCEPTED_SCORE, DiscogsArtworkCache, DiscogsArtworkError,
    validate_discogs_image_url, validate_discogs_release_url,
)
from .evidence import normalize_candidate
from .intelligence_schema import MetadataIntelligenceJobStore
from .materializer import StaleMetadataProposal, _writer, capture_metadata_state, state_fingerprint
from .presentation_art import (
    accepted_release_witness, apply_artwork_upgrade, current_asset_info,
    declined_front, prepare_artwork_upgrade, validate_staged_artwork,
)
from .providers.discogs import DiscogsProviderError, accepted_release_front
from .schema import utc_now


PENDING = "pending_front"
_RESUME_LIMIT = 8
_MAX_ATTEMPTS = 3
_HISTORY = "_review_previous_applied_history_groups"
_ACCEPTED = ("applied", "applied_with_gaps")


def _enabled(settings, kind=None):
    return (
        settings["metadata_intelligence_enabled"]
        and settings["metadata_discogs_enabled"]
        and settings["metadata_fill_missing_artwork_enabled"]
        and (kind != "source_thumbnail" or settings["metadata_upgrade_source_thumbnails_enabled"])
    )


def _qualified(score):
    return type(score) in (int, float) and MINIMUM_ACCEPTED_SCORE <= score <= 100


def _intent(decision, score):
    witness = decision.witness
    return {
        "version": 1, "edition": witness.release_id, "master": witness.master_id,
        "journal": witness.journal_id, "evidence": witness.evidence_key,
        "revision": decision.expected_fingerprint,
        "asset": state_fingerprint(vars(decision.current_asset)),
        "kind": decision.replacement_class, "score": score,
    }


def prepare_front_intent(conn, track_id, candidate, proposal, review, settings, asset):
    """Inside the acceptance writer: verify authority, never acquire an image."""
    if not _enabled(settings):
        return {"result": "not_requested"}
    if not candidate or not candidate.artwork or not candidate.release_id:
        return {"result": "not_available"}
    if (not proposal.allows_provider("discogs") or review.outcome.value not in _ACCEPTED
            or review.critical_conflicts or not candidate.is_official
            or not _qualified(candidate.provider_score)
            or not _qualified(candidate.field_scores.get("discogs_release_id", candidate.provider_score))
            or "release_ambiguous" in candidate.reasons
            or candidate.artwork.release_id != candidate.release_id
            or not candidate.artwork.catalogue_image or not candidate.artwork.is_front):
        return {"result": "artwork_identity_unconfirmed"}
    witness = accepted_release_witness(conn, track_id, candidate.release_id)
    if (witness is None or witness.master_id != candidate.master_id
            or witness.evidence_key != normalize_candidate(candidate).evidence_key):
        return {"result": "accepted_release_witness_unavailable"}
    if declined_front(conn, witness):
        return {"result": "preserved_undo"}
    state = capture_metadata_state(conn, track_id)
    for field in state["track_metadata_fields"]:
        name = field["field_name"]
        if (name in {"title", "artist", "album", "album_artist", "version_type", "version_label"}
                and (field["is_manual"] or field["is_locked"])
                and field["value"] != getattr(candidate, name)):
            return {"result": "artwork_identity_unconfirmed"}
    if any(row["is_manual"] or row["is_locked"] for row in state["track_artist_credits"]):
        return {"result": "artwork_identity_unconfirmed"}
    decision = prepare_artwork_upgrade(state, witness, asset)
    if not decision.allowed:
        return {"result": "preserved_existing" if decision.reason == "preserved_existing_artwork" else decision.reason}
    if not _enabled(settings, decision.replacement_class):
        return {"result": "preserved_existing"}
    return {"result": PENDING, "intent": _intent(decision, candidate.provider_score)}


def _pending(conn, item_id):
    return conn.execute(
        """SELECT item.*, job.job_kind FROM metadata_intelligence_items item
           JOIN metadata_intelligence_jobs job ON job.id=item.job_id
           WHERE item.id=? AND item.artwork_result=? AND item.state IN ('applied','applied_with_gaps')
             AND job.cancel_requested=0 AND job.status NOT IN ('paused','cancelled','failed')""",
        (item_id, PENDING),
    ).fetchone()


def _decision(conn, row, proposal, intent):
    track_id = row["track_id"]
    release = row["discogs_release_id"]
    witness = accepted_release_witness(conn, track_id, release)
    candidate = proposal["_discogs"]
    score = candidate.get("score")
    if (not witness or declined_front(conn, witness) or not _qualified(score)
            or proposal.get("_presentation_art_release_witness") != witness.journal_id
            or row["provider_agreement"] == "conflict"
            or str(candidate.get("provider", "")).casefold() != "discogs"
            or not _qualified(json.loads(row["field_confidence"]).get("discogs_release_id"))
            or witness.master_id != row["discogs_master_id"]
            or candidate.get("release_id") != release or candidate.get("master_id") != witness.master_id
            or proposal["_review_policy"]["critical_conflicts"]
            or "discogs" in proposal["_resolution"]["blocked_providers"]):
        return None
    state = capture_metadata_state(conn, track_id)
    if state_fingerprint(state) != intent.get("revision"):
        return None
    decision = prepare_artwork_upgrade(state, witness, current_asset_info(state["track"]["cover_path"]))
    if not decision.allowed or intent != _intent(decision, score):
        return None
    return decision


def _request(conn, row):
    """Reject damaged requests before consulting credentials or a provider."""
    try:
        proposal = json.loads(row["field_proposal"])
        art = proposal["_artwork"]
        intent = art["intent"]
        attempts = art.get("attempts", 0)
        if (art["result"] == PENDING and art["candidate_available"] is True
                and type(attempts) is int and 0 <= attempts < _MAX_ATTEMPTS
                and type(intent["version"]) is int and intent["version"] == 1
                and intent["kind"] in {"gap", "source_thumbnail"}
                and proposal["_review_policy"]["outcome"] == row["state"]):
            return proposal, _decision(conn, row, proposal, intent)
    except (AttributeError, LookupError, TypeError, ValueError, RecursionError):
        pass
    # Do not attempt to reconstruct or overwrite a damaged summary. Retire
    # only this work marker so it cannot occupy every future wake's budget.
    with _writer(conn):
        if _pending(conn, row["id"]) == row:
            conn.execute(
                "UPDATE metadata_intelligence_items SET artwork_result='artwork_rejected', updated_at=? WHERE id=?",
                (utc_now(), row["id"]),
            )
    return None, None


def _stage(service, token, decision, front, score):
    witness = decision.witness
    if (front.release_id != witness.release_id or not front.is_front
            or not front.catalogue_image):
        raise ValueError("artwork_release_mismatch")
    source = validate_discogs_image_url(front.source_url, resolve_dns=False)
    page = validate_discogs_release_url(front.provider_page_url, witness.release_id)
    store = service.artwork_store_factory(token) if service.artwork_store_factory else DiscogsArtworkCache()
    if decision.replacement_class == "gap" and not hasattr(store, "stage_accepted_front"):
        record = store.fetch_for_gap(
            front, accepted_release_id=witness.release_id, provider_score=score,
            current_cover_path=decision.current_asset.reference, manual=False, locked=False,
        )
    else:
        record = store.stage_accepted_front(front, accepted_release_id=witness.release_id, provider_score=score)
    validate_staged_artwork(record, decision)
    if record.source_url != source or record.provider_page_url != page:
        raise ValueError("artwork_source_mismatch")
    return record


def _save(conn, row, proposal, outcome, change=None):
    """Update only the art follow-up. mark_item() would clear unrelated fields."""
    art = proposal["_artwork"]
    art["result"] = outcome
    if outcome != PENDING:
        art.pop("intent")
    group = row["applied_history_group"]
    if change is not None and change.changed:
        witness = proposal["_presentation_art_release_witness"]
        previous = [*proposal.get(_HISTORY, []), group, witness]
        group = change.change_group_id
        proposal[_HISTORY] = list(dict.fromkeys(value for value in previous if value and value != group))
        proposal["_presentation_art_history_group"] = group
    updated = conn.execute(
        """UPDATE metadata_intelligence_items
           SET field_proposal=?, artwork_result=?, applied_history_group=?, updated_at=?
           WHERE id=? AND artwork_result=? AND field_proposal=?""",
        (MetadataIntelligenceJobStore._json_summary(proposal), outcome, group, utc_now(),
         row["id"], PENDING, row["field_proposal"]),
    )
    if updated.rowcount != 1:
        raise StaleMetadataProposal("artwork_item_changed")


def _resolve(service, db, item_id, cancel_event, front, token):
    conn = db.conn
    row = _pending(conn, item_id)
    if row is None:
        return False
    resuming = front is None
    if ((cancel_event is not None and cancel_event.is_set())
            or not service.runtime_policy.background_provider_work_allowed):
        return False
    proposal, decision = _request(conn, row)
    if proposal is None:
        return False
    art = proposal["_artwork"]
    intent = art["intent"]

    def allowed():
        if ((cancel_event is not None and cancel_event.is_set())
                or not service.runtime_policy.background_provider_work_allowed):
            return False
        settings = service._settings()
        return (_enabled(settings, intent["kind"])
                and (not resuming or row["job_kind"] == "new_import"
                     or settings["metadata_scan_existing_after_setup"]))

    if not allowed():
        return False
    record = None
    outcome = "preserved_newer_artwork"
    if decision is not None:
        try:
            if resuming:
                if not allowed() or _pending(conn, item_id) != row:
                    return False
                token = service.token_store.read()
                if not token or not allowed():
                    return False
                provider = service._discogs_provider(token)
                payload = provider.get_release(intent["edition"], cancel_event=cancel_event)
                front = accepted_release_front(
                    payload, release_id=intent["edition"], master_id=intent["master"],
                )
            if front is None:
                outcome = "not_available"
            elif (allowed() and _pending(conn, item_id) == row
                  and (not resuming or _decision(conn, row, proposal, intent) == decision)):
                record = _stage(service, token, decision, front, intent["score"])
        except (ValueError, DiscogsArtworkError) as exc:
            outcome = PENDING if str(exc) in {
                "discogs_artwork_unavailable", "discogs_artwork_dns_unavailable",
                "discogs_artwork_request_failed", "discogs_artwork_cache_unavailable",
                "discogs_artwork_index_busy",
            } else "artwork_rejected"
        except DiscogsProviderError as exc:
            outcome = "artwork_rejected" if str(exc) == "discogs_artwork_release_mismatch" else PENDING
        except Exception:
            # Never persist an exception string, provider body or image URL.
            outcome = PENDING
        if outcome == PENDING:
            art["attempts"] = int(art.get("attempts", 0)) + 1
            if art["attempts"] >= _MAX_ATTEMPTS:
                outcome = "artwork_unavailable"
    if not allowed():
        return False
    with _writer(conn):
        if _pending(conn, item_id) != row or not allowed():
            return False
        change = None
        if record is not None:
            # Rechecks the complete graph, witness and both asset hashes inside
            # this same transaction. A stale response cannot change metadata.
            try:
                change = apply_artwork_upgrade(db, decision, record, confidence=intent["score"])
            except StaleMetadataProposal:
                outcome = "preserved_newer_artwork"
            if change is not None and change.changed:
                outcome = "filled" if decision.replacement_class == "gap" else "upgraded_source_thumbnail"
            elif change is not None:
                outcome = "preserved_existing"
        _save(conn, row, proposal, outcome, change)
        if change and change.changed:
            visible = conn.execute(
                """SELECT 1 FROM tracks t JOIN track_metadata_fields f ON f.track_id=t.id
                   WHERE t.id=? AND f.field_name='artwork' AND t.cover_path=f.value
                     AND f.value=? AND f.provider_reference=? AND f.is_manual=0 AND f.is_locked=0""",
                (row["track_id"], str(record.path), record.provider_page_url),
            ).fetchone()
            if not visible:
                raise StaleMetadataProposal("artwork_not_materialized")
        if not allowed():
            raise ValueError("artwork_cancelled")
    return bool(change and change.changed)


def resolve_front(service, db, item_id, cancel_event, *, front=None, token=None):
    """The accepted item is already committed. Never fail or replay its work."""
    if db.conn.in_transaction:
        return False
    try:
        return _resolve(service, db, item_id, cancel_event, front, token)
    except Exception:
        # Includes COMMIT failure. Keep the durable request for the next wake.
        if db.conn.in_transaction:
            db.conn.rollback()
        return False


def resume_fronts(service, db, cancel_event):
    settings = service._settings()
    if not _enabled(settings):
        return 0
    rows = db.conn.execute(
        """SELECT item.id FROM metadata_intelligence_items item
           JOIN metadata_intelligence_jobs job ON job.id=item.job_id
           WHERE item.artwork_result=? AND item.state IN ('applied','applied_with_gaps')
             AND job.cancel_requested=0 AND job.status NOT IN ('paused','cancelled','failed')
             AND (job.job_kind='new_import' OR ?)
             AND CASE WHEN json_valid(item.field_proposal)
                 THEN json_extract(item.field_proposal,'$._artwork.intent.kind') IN ('gap',?) END
           ORDER BY item.updated_at, item.id LIMIT ?""",
        (PENDING, settings["metadata_scan_existing_after_setup"],
         "source_thumbnail" if settings["metadata_upgrade_source_thumbnails_enabled"] else None,
         _RESUME_LIMIT),
    ).fetchall()
    return sum(resolve_front(service, db, row[0], cancel_event) for row in rows)
