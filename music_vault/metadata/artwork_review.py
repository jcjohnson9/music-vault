"""Explicit, track-scoped front cover review. No library scans or media writes."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re

from music_vault.core.library_availability import LibraryAvailability, _probe
from music_vault.core.runtime_policy import RuntimePolicy
from .artwork import (
    MAX_ARTWORK_BYTES, ArtworkError, CoverArtArchiveProvider, PreparedArtwork,
    prepare_artwork_bytes, store_prepared_artwork,
)
from .materializer import StaleMetadataProposal, _writer, capture_metadata_state, state_fingerprint
from .presentation_art import ArtworkAssetInfo
from .service import MetadataAction, MetadataChangeResult, MetadataService


def release_id(value) -> str | None:
    try:
        return CoverArtArchiveProvider._release_id(value)
    except ArtworkError:
        return None


@dataclass(frozen=True)
class ReviewedImage:
    image: PreparedArtwork = field(repr=False)
    edition: str | None = None  # None means an explicitly chosen local image.
    family: str | None = None


@dataclass(frozen=True)
class Target:
    track_id: int
    fingerprint: str
    reference: str | None
    protected: bool
    edition: str | None
    identifiers: tuple


@dataclass(frozen=True)
class ReviewScope:
    current: Target
    members: tuple[Target, ...]
    excluded: int
    undo_group: str | None


def _target(service: MetadataService, track_id: int) -> Target:
    graph = capture_metadata_state(service.conn, track_id)
    track = graph["track"]
    art = next((row for row in graph["track_metadata_fields"] if row["field_name"] == "artwork"), None)
    if not art or art["value"] != track["cover_path"]:
        raise StaleMetadataProposal("artwork_state_inconsistent")
    protected = bool(
        art["is_manual"] or art["is_locked"] or art["provenance"] == "manual"
        or str(art["provenance"]).endswith("_confirmed")
    )
    # A canonical album can contain many physical editions. Cross-check known
    # identities, but never select a peer from matching artist/album text.
    rows = [track, *graph["track_release_context"], *graph["track_album_memberships"],
            *graph["canonical_albums"]]
    fields = ("musicbrainz_release_group_id", "discogs_release_id", "discogs_master_id",
              "provider_release_family_id", "canonical_album_id")
    identities = tuple(
        frozenset(str(row[name]).strip().lower() for row in rows if row.get(name))
        for name in fields
    )
    edition = release_id(track["musicbrainz_release_id"])
    if not track["musicbrainz_release_id"] and re.fullmatch(r"[1-9]\d{0,15}", track["discogs_release_id"] or ""):
        edition = "discogs:" + track["discogs_release_id"]
    return Target(track_id, state_fingerprint(graph), art["value"], protected, edition, identities)


def review_scope(service: MetadataService, track_id: int) -> ReviewScope:
    """Capture the reviewed database scope on the connection's owning thread."""
    anchor = _target(service, track_id)
    group = service.preview_undo(track_id)
    undo = group.change_group_id if (
        group and len(group.entries) == 1 and group.entries[0].field_name == "artwork"
        and service.conn.execute(
            "SELECT 1 FROM metadata_materializations WHERE id=? AND track_id=? AND undone_at IS NULL",
            (group.change_group_id, track_id),
        ).fetchone()
    ) else None
    if not anchor.edition:
        return ReviewScope(anchor, (), 0, undo)
    if anchor.edition.startswith("discogs:"):
        query = "SELECT id FROM tracks WHERE discogs_release_id=? ORDER BY id"
        identity = anchor.edition.split(":")[1]
    else:
        query = "SELECT id FROM tracks WHERE musicbrainz_release_id=? COLLATE NOCASE ORDER BY id"
        identity = anchor.edition
    hidden = LibraryAvailability(service).hidden_track_ids()
    members = []
    excluded = 0
    for row in service.conn.execute(query, (identity,)).fetchall():
        try:
            member = anchor if row[0] == track_id else _target(service, row[0])
        except (StaleMetadataProposal, KeyError):
            excluded += 1
            continue
        if (member.track_id in hidden or member.protected or member.edition != anchor.edition
                or member.identifiers != anchor.identifiers
                or any(len(values) > 1 for values in member.identifiers)):
            excluded += 1
            continue
        members.append(member)
    return ReviewScope(anchor, tuple(members), excluded, undo)


def read_current_image(reference: str | None) -> bytes | None:
    if not reference:
        return None
    path = Path(reference)
    if path.suffix.casefold() not in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}:
        raise StaleMetadataProposal("artwork_file_type")
    state = _probe(path)
    if state == "missing":
        return None
    if state != "available":
        raise StaleMetadataProposal("artwork_unavailable")
    with path.open("rb") as stream:
        data = stream.read(MAX_ARTWORK_BYTES + 1)
    if len(data) > MAX_ARTWORK_BYTES:
        raise StaleMetadataProposal("artwork_over_limit")
    return data


def _asset_digest(reference: str | None) -> str | None:
    data = read_current_image(reference)
    return hashlib.sha256(data).hexdigest() if data is not None else None


def assert_current_image(reference: str | None, expected: str | None, *, undo=False) -> None:
    try:
        if _asset_digest(reference) != expected:
            raise StaleMetadataProposal("artwork_bytes_changed")
    except OSError as exc:
        raise StaleMetadataProposal("artwork_unavailable") from exc
    if reference and undo:
        stem = Path(reference).stem
        if re.fullmatch(r"[0-9a-f]{64}", stem) and stem != expected:
            raise StaleMetadataProposal("artwork_undo_tampered")


@dataclass(frozen=True)
class ReviewedAssets:
    current: ArtworkAssetInfo
    members: tuple[tuple[int, str | None], ...]
    preview: bytes | None = field(repr=False)


def inspect_assets(scope: ReviewScope, cancelled=None) -> ReviewedAssets:
    """File work only. Read each shared sleeve once, never decode every album member."""
    reference = scope.current.reference
    preview = None
    try:
        payload = read_current_image(reference)
        current = ArtworkAssetInfo(reference, None)
        if payload is not None:
            try:
                image = prepare_artwork_bytes(payload)
                current = ArtworkAssetInfo(reference, image.sha256, image.width, image.height, "valid")
                preview = payload
            except ArtworkError:
                current = ArtworkAssetInfo(reference, hashlib.sha256(payload).hexdigest(), status="invalid")
                # Display supported legacy BMP/GIF files without authorizing
                # those formats for newly imported covers.
                if payload.startswith((b"BM", b"GIF87a", b"GIF89a")):
                    from PySide6.QtCore import QBuffer, QIODevice
                    from PySide6.QtGui import QImageReader
                    from .display_decoder import read_artwork

                    if not read_artwork(payload, 32).isNull():
                        device = QBuffer()
                        device.setData(payload)
                        device.open(QIODevice.OpenModeFlag.ReadOnly)
                        size = QImageReader(device).size()
                        if size.isValid():
                            current = ArtworkAssetInfo(reference, current.sha256, size.width(), size.height(), "valid")
                            preview = payload
    except (OSError, StaleMetadataProposal):
        current = ArtworkAssetInfo(reference, None, status="unavailable")
    digests = {}
    if current.status in {"valid", "invalid", "missing"}:
        digests[scope.current.reference] = current.sha256
    members = []
    for member in scope.members:
        if cancelled is not None and cancelled.is_set():
            break
        try:
            if member.reference not in digests:
                digests[member.reference] = _asset_digest(member.reference)
            members.append((member.track_id, digests[member.reference]))
        except (OSError, StaleMetadataProposal):
            continue
    return ReviewedAssets(current, tuple(members), preview)


def edition_targets(scope: ReviewScope, assets: ReviewedAssets, choice: ReviewedImage) -> tuple[Target, ...]:
    anchor = scope.current
    if not anchor.edition or (choice.edition and choice.edition != anchor.edition):
        return ()
    family = anchor.identifiers[0]
    if choice.family and family and choice.family.lower() not in family:
        return ()
    digests = dict(assets.members)
    targets = tuple(member for member in scope.members if member.track_id in digests)
    return targets if anchor in targets else ()


def apply_artwork(
    service: MetadataService, scope: ReviewScope, assets: ReviewedAssets, choice: ReviewedImage,
    *, policy: RuntimePolicy, edition: bool = False, override_protected: bool = False,
) -> tuple[MetadataChangeResult, ...]:
    """One transaction with one independent artwork journal per reviewed member."""
    if policy.migration_performed or (choice.edition is not None and policy.startup_provider_work_deferred):
        raise ValueError("artwork_changes_deferred")
    if choice.edition is not None and (not choice.edition or release_id(choice.edition) != choice.edition):
        raise ValueError("invalid_artwork_edition")
    if scope.current.protected and (edition or not override_protected):
        raise ValueError("protected_artwork")
    if assets.current.reference != scope.current.reference or assets.current.status not in {"valid", "invalid", "missing"}:
        raise ValueError("artwork_unavailable")
    targets = edition_targets(scope, assets, choice) if edition else (scope.current,)
    if not targets or (edition and len(targets) < 2):
        raise ValueError("no_shared_edition")
    expected = dict(assets.members)
    expected[scope.current.track_id] = assets.current.sha256
    changes = []
    with _writer(service.conn):
        fresh = review_scope(service, scope.current.track_id)
        if fresh.current != scope.current or (edition and fresh != scope):
            raise StaleMetadataProposal("artwork_review_changed")
        verified = set()
        for target in targets:
            key = (target.reference, expected[target.track_id])
            if key not in verified:
                assert_current_image(*key)
            verified.add(key)
        # Revalidates the decoded dimensions, type and digest before publishing
        # the previewed bytes under a private content-addressed filename.
        stored = store_prepared_artwork(
            choice.image, provider="cover_art_archive" if choice.edition else "manual",
        )
        for target in targets:
            if choice.edition:
                # Evidence is release-only, never the searched song's recording
                # facts or credits misattributed to every other song on a disc.
                change = service.apply_confirmed_candidate(
                    target.track_id, {}, recording_id=None, release_id=choice.edition,
                    confidence=None, artwork_path=str(stored), commit=False,
                    candidate={"provider": "musicbrainz", "release_id": choice.edition},
                    expected_fingerprint=target.fingerprint,
                )
            else:
                change = service.apply_manual_actions(
                    target.track_id, {"artwork": MetadataAction.set(str(stored))},
                    expected_fingerprint=target.fingerprint, commit=False, reason="local_artwork",
                )
            if change.changed:
                if change.changed_fields != {"artwork"}:
                    raise StaleMetadataProposal("artwork_scope_exceeded")
                changes.append(change)
        if _asset_digest(str(stored)) != choice.image.sha256:
            raise StaleMetadataProposal("artwork_storage_changed")
        for reference, digest in verified:
            if reference != str(stored):
                assert_current_image(reference, digest)
    return tuple(changes)


def undo_artwork(
    service: MetadataService, scope: ReviewScope, assets: ReviewedAssets, *, policy: RuntimePolicy,
) -> MetadataChangeResult:
    """Undo this track only, never any later edit or another edition member."""
    if policy.migration_performed or not scope.undo_group or assets.current.status != "valid":
        raise ValueError("artwork_undo_unavailable")
    with _writer(service.conn):
        fresh = review_scope(service, scope.current.track_id)
        if (fresh.current != scope.current or fresh.undo_group != scope.undo_group
                or assets.current.reference != scope.current.reference):
            raise StaleMetadataProposal("artwork_undo_changed")
        assert_current_image(scope.current.reference, assets.current.sha256, undo=True)
        return service.undo_last_change(
            scope.current.track_id, expected_group_id=scope.undo_group, commit=False,
        )
