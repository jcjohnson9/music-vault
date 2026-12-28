from __future__ import annotations

import json
import os
from dataclasses import dataclass
from tempfile import NamedTemporaryFile
from datetime import datetime, timezone
from pathlib import Path

from music_vault.version import APP_VERSION, RELEASE_CHANNEL

from .ffmpeg import discover_ffmpeg
from .library_availability import _probe
from .acquisition_runtime import AcquisitionReadiness, acquisition_readiness
from .acquisition_diagnostics import AcquisitionDiagnostic, AcquisitionReason, AcquisitionStage
from .paths import (
    app_status_path,
    config_path,
    data_dir,
    database_path as default_database_path,
    default_downloads_dir,
    discogs_token_path,
    path_resolution_source,
    project_root,
    youtube_api_key_path,
)
from .safety import sanitize_error_text
from .runtime_policy import runtime_policy_for


SCHEMA_VERSION = 1
LEGACY_SYNC_FIELDS = (
    "last_sync_at",
    "last_sync_status",
    "last_sync_playlist_title",
    "last_sync_new_items",
    "last_sync_imported_count",
    "last_sync_error",
)
OPTIONAL_SYNC_FIELDS = (
    "last_sync_playlist_id",
    "last_sync_visible_item_count",
    "last_sync_downloaded_count",
    "last_sync_existing_count",
    "last_sync_failed_count",
    "last_sync_failures",
)
MULTI_SOURCE_SYNC_FIELDS = (
    "sync_source_count",
    "enabled_sync_source_count",
    "active_sync_batch",
    "active_sync_source_index",
    "last_sync_batch_status",
    "last_sync_batch_source_count",
    "last_sync_batch_complete_count",
    "last_sync_batch_issue_count",
    "last_sync_batch_failed_count",
    "last_sync_batch_downloaded_count",
    "last_sync_batch_imported_count",
    "last_sync_batch_item_failure_count",
)
QUALITY_SYNC_FIELDS = (
    "last_sync_source_preserved_count",
    "last_sync_source_preserved_remux_count",
    "last_sync_mp3_compatibility_transcode_count",
    "last_sync_quality_failure_count",
    "last_sync_total_stored_bytes",
)
ACQUISITION_SYNC_FIELDS = (
    "last_sync_acquisition_circuit_open",
    "last_sync_acquisition_deferred_count",
    "last_sync_acquisition_diagnostic",
)
SYNC_FIELDS = (
    LEGACY_SYNC_FIELDS
    + OPTIONAL_SYNC_FIELDS
    + MULTI_SOURCE_SYNC_FIELDS
    + QUALITY_SYNC_FIELDS
    + ACQUISITION_SYNC_FIELDS
)
PLAYBACK_FIELDS = (
    "currently_playing",
    "current_title",
    "current_artist",
    "current_album",
    "is_playing",
    "shuffle_enabled",
    "autoplay_enabled",
    "repeat_mode",
    "queue_count",
)
PLAYBACK_IDENTITY_FIELDS = (
    "currently_playing",
    "current_title",
    "current_artist",
    "current_album",
)
PRIVATE_PATH_FIELDS = (
    "project_root",
    "data_dir",
    "database",
    "downloads",
    "config",
    "status_file",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _count(db, query: str) -> int | None:
    try:
        row = db.conn.execute(query).fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return None


def missing_count(paths) -> int | None:
    """A transient access error is not evidence that files are missing."""
    count = 0
    directories = {}
    try:
        for path in paths:
            state = _probe(Path(path), directories)
            if state == "missing":
                count += 1
            elif state != "available":
                return None
    except (OSError, TypeError, ValueError):
        return None
    return count


def _missing_track_count(db) -> int | None:
    try:
        return missing_count(row[0] for row in db.conn.execute("SELECT path FROM tracks"))
    except Exception:
        return None


@dataclass(frozen=True)
class HealthSnapshot:
    """Only diagnostics, never inputs to an actual download decision."""

    ffmpeg_ready: bool = False
    acquisition: AcquisitionReadiness = AcquisitionReadiness(False)
    tools_pending: bool = True
    files_pending: bool = True
    missing: int | None = None
    files_checked_at: str | None = None
    browser_albums: int | None = None
    browser_artists: int | None = None


def _media_quality_summary(db) -> dict[str, int]:
    """Return aggregate-only library quality counts.

    This deliberately exports no track IDs, media paths, provider format IDs,
    or per-track observations. Older databases that do not yet have the
    additive inventory safely report zero until their controlled migration.
    """

    counts = {
        "best_original": 0,
        "mp3_320_compatibility": 0,
        "legacy_youtube_mp3": 0,
        "local_import": 0,
        "unknown": 0,
    }
    try:
        rows = db.conn.execute(
            "SELECT acquisition_profile, COUNT(*) FROM track_media_quality "
            "GROUP BY acquisition_profile"
        ).fetchall()
        for row in rows:
            profile = str(row[0] or "").strip().casefold()
            if profile in counts:
                counts[profile] = max(0, int(row[1] or 0))
    except Exception:
        pass
    return {
        "quality_best_original_count": counts["best_original"],
        "quality_mp3_compatibility_count": counts["mp3_320_compatibility"],
        "quality_legacy_youtube_mp3_count": counts["legacy_youtube_mp3"],
        "quality_local_original_count": counts["local_import"],
        "quality_unknown_count": counts["unknown"],
    }


def _api_ready(db=None) -> bool:
    if runtime_policy_for(db).startup_provider_work_deferred:
        return False
    try:
        path = youtube_api_key_path()
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _discogs_ready(db=None) -> bool:
    policy = runtime_policy_for(db)
    if policy.startup_provider_work_deferred:
        return False
    try:
        path = discogs_token_path()
        # Readiness/status must never open the credential.  A non-empty stored
        # file is sufficient; actual provider dispatch reads and validates the
        # value under the runtime policy.
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _metadata_intelligence_summary(db, config) -> dict:
    try:
        consent_version = int(config.get("metadata_intelligence_consent_version") or 0)
    except (AttributeError, TypeError, ValueError, OverflowError):
        consent_version = 0
    enabled = bool(
        isinstance(config, dict)
        and config.get("metadata_intelligence_enabled") is True
        and consent_version >= 1
    )
    summary = {
        "metadata_intelligence_enabled": enabled,
        "metadata_intelligence_job_status": None,
        "metadata_intelligence_total": 0,
        "metadata_intelligence_analyzed": 0,
        "metadata_intelligence_applied": 0,
        "metadata_intelligence_review_count": 0,
        "discogs_ready": _discogs_ready(db),
    }
    try:
        job = db.conn.execute(
            "SELECT status FROM metadata_intelligence_jobs "
            "ORDER BY created_at DESC, id DESC LIMIT 1"
        ).fetchone()
        if job is not None:
            summary["metadata_intelligence_job_status"] = str(job[0])
        counts = db.conn.execute(
            """
            SELECT
                COUNT(*),
                SUM(CASE WHEN state NOT IN ('created', 'queued') THEN 1 ELSE 0 END),
                SUM(CASE WHEN state IN ('applied', 'complete') THEN 1 ELSE 0 END),
                SUM(CASE WHEN state IN ('needs_review', 'review') THEN 1 ELSE 0 END)
            FROM metadata_intelligence_items
            """
        ).fetchone()
        if counts is not None:
            summary["metadata_intelligence_total"] = int(counts[0] or 0)
            summary["metadata_intelligence_analyzed"] = int(counts[1] or 0)
            summary["metadata_intelligence_applied"] = int(counts[2] or 0)
            summary["metadata_intelligence_review_count"] = int(counts[3] or 0)
    except Exception:
        pass
    return summary


def _ffmpeg_ready(config=None) -> bool:
    configured = config.get("ffmpeg_location") if isinstance(config, dict) else None
    portable_tools = (
        config.get("portable_ffmpeg_location") if isinstance(config, dict) else None
    )
    return discover_ffmpeg(
        configured_location=configured,
        portable_tools_location=portable_tools,
        probe=False,
    ).ready


def _previous_sync(status_file: Path) -> dict:
    empty = {field: None for field in SYNC_FIELDS}
    try:
        payload = json.loads(status_file.read_text(encoding="utf-8"))
        sync = payload.get("sync") if isinstance(payload, dict) else None
        if isinstance(sync, dict):
            return _sanitize_sync_values(
                {field: sync.get(field) for field in SYNC_FIELDS}
            )
    except Exception:
        pass
    return empty


def _merge_section(payload: dict, section: str, values) -> None:
    if isinstance(values, dict) and isinstance(payload.get(section), dict):
        if section == "sync":
            values = _sanitize_sync_values(values)
        elif section == "playback":
            values = _sanitize_playback_values(values)
        elif section == "health":
            values = {
                key: value for key, value in values.items()
                if key in {"api_ready", "ffmpeg_ready", "ok"} and type(value) is bool
            }
        payload[section].update(values)


def _sanitize_playback_values(values: dict) -> dict:
    """Retain aggregate playback state while suppressing track identity."""
    sanitized = {key: value for key, value in values.items() if key in PLAYBACK_FIELDS}
    for field in PLAYBACK_IDENTITY_FIELDS:
        sanitized[field] = None
    return sanitized


def _sanitize_sync_values(values: dict) -> dict:
    # App Status accepts only stable aggregate/legacy keys. This prevents a
    # future source view model from accidentally exporting a URL, label,
    # playlist identity, membership snapshot, folder, or per-item detail.
    sanitized = {key: value for key, value in values.items() if key in SYNC_FIELDS}
    if sanitized.get("last_sync_error") is not None:
        sanitized["last_sync_error"] = sanitize_error_text(sanitized["last_sync_error"])
    failures = sanitized.get("last_sync_failures")
    if isinstance(failures, list):
        cleaned = []
        for failure in failures[:25]:
            if isinstance(failure, dict):
                failure = dict(failure)
                failure["reason"] = sanitize_error_text(failure.get("reason"))
            cleaned.append(failure)
        sanitized["last_sync_failures"] = cleaned
    # Batch 10 keeps these legacy keys for schema compatibility but no longer
    # exports source identities or item-level failure detail.
    sanitized["last_sync_playlist_title"] = None
    sanitized["last_sync_playlist_id"] = None
    sanitized["last_sync_error"] = None
    sanitized["last_sync_failures"] = []
    if "last_sync_acquisition_circuit_open" in sanitized:
        sanitized["last_sync_acquisition_circuit_open"] = sanitized["last_sync_acquisition_circuit_open"] is True
    if "last_sync_acquisition_deferred_count" in sanitized:
        try:
            sanitized["last_sync_acquisition_deferred_count"] = max(0, int(sanitized["last_sync_acquisition_deferred_count"]))
        except (TypeError, ValueError, OverflowError):
            sanitized["last_sync_acquisition_deferred_count"] = 0
    if "last_sync_acquisition_diagnostic" in sanitized:
        diagnostic = sanitized["last_sync_acquisition_diagnostic"]
        try:
            status = diagnostic.get("http_status")
            if type(status) is not int or not 400 <= status <= 599:
                status = None
            sanitized["last_sync_acquisition_diagnostic"] = AcquisitionDiagnostic(
                AcquisitionStage(diagnostic["stage"]), AcquisitionReason(diagnostic["reason"]), status,
            ).to_dict()
        except (AttributeError, KeyError, TypeError, ValueError):
            sanitized["last_sync_acquisition_diagnostic"] = None
    for field in QUALITY_SYNC_FIELDS:
        if field not in sanitized or sanitized[field] is None:
            continue
        try:
            sanitized[field] = max(0, int(sanitized[field]))
        except (TypeError, ValueError, OverflowError):
            sanitized[field] = None
    return sanitized


def library_counts(db) -> dict:
    return {
        "track_count": _count(db, "SELECT COUNT(*) FROM tracks"),
        "playlist_count": _count(db, "SELECT COUNT(*) FROM playlists"),
        "album_count": _count(
            db, "SELECT COUNT(DISTINCT NULLIF(TRIM(album), '')) FROM tracks"
        ),
        "artist_count": _count(
            db, "SELECT COUNT(DISTINCT NULLIF(TRIM(artist), '')) FROM tracks"
        ),
        **_media_quality_summary(db),
    }


def write_app_status(
    db, config, extra=None, *, snapshot: HealthSnapshot | None = None,
    counts: dict | None = None,
) -> Path:
    """Write aggregate status. Standalone callers still get synchronous checks."""
    status_file = app_status_path()
    runtime_policy = runtime_policy_for(db)
    api_ready = not runtime_policy.startup_provider_work_deferred and _api_ready()
    if snapshot is None:
        missing = _missing_track_count(db)
        snapshot = HealthSnapshot(
            ffmpeg_ready=_ffmpeg_ready(config),
            acquisition=acquisition_readiness(),
            tools_pending=False, files_pending=False,
            missing=missing, files_checked_at=_utc_now() if missing is not None else None,
        )
    acquisition = snapshot.acquisition
    ffmpeg_ready = snapshot.ffmpeg_ready
    sync_ready = api_ready and ffmpeg_ready and acquisition.ready and not snapshot.tools_pending
    if counts is None:
        counts = library_counts(db)
    library_ready = counts.get("track_count") is not None

    payload = {
        "schema_version": SCHEMA_VERSION,
        "app": "Music Vault",
        "app_version": APP_VERSION,
        "release_channel": RELEASE_CHANNEL,
        "updated_at": _utc_now(),
        "health": {
            # Preserve the original combined readiness field for existing readers.
            "ok": sync_ready,
            "sync_ready": sync_ready,
            "local_library_ready": library_ready,
            "checking": snapshot.tools_pending or snapshot.files_pending,
            "tools_pending": snapshot.tools_pending,
            "api_ready": api_ready,
            "ffmpeg_ready": ffmpeg_ready,
            "acquisition_components_ready": acquisition.ready,
            "local_playback_requires_network": False,
        },
        "acquisition": acquisition.public_summary(),
        "library": {
            **{key: counts.get(key) for key in (
                "track_count", "playlist_count", "album_count", "artist_count",
                "quality_best_original_count", "quality_mp3_compatibility_count",
                "quality_legacy_youtube_mp3_count", "quality_local_original_count",
                "quality_unknown_count",
            ) if type(counts.get(key)) in (int, type(None))},
            "missing_track_count": snapshot.missing,
            "availability_pending": snapshot.files_pending,
            "availability_checked_at": snapshot.files_checked_at,
            "album_card_count": snapshot.browser_albums,
            "artist_card_count": snapshot.browser_artists,
        },
        "playback": {
            "currently_playing": None,
            "current_title": None,
            "current_artist": None,
            "current_album": None,
            "is_playing": False,
            "shuffle_enabled": False,
            "autoplay_enabled": True,
            "repeat_mode": "off",
            "queue_count": 0,
        },
        "sync": _previous_sync(status_file),
        "party_mode_active": False,
        "party_mode_preset": "static",
        "audio_reactivity_available": False,
        "party_mode_lyrics_enabled": bool(
            isinstance(config, dict)
            and config.get("party_mode_lyrics_enabled") is True
        ),
        "lyrics_available": False,
        "lyrics_synchronized": False,
        **runtime_policy.status_fields(),
        **_metadata_intelligence_summary(db, config),
        "paths": {
            **dict.fromkeys(PRIVATE_PATH_FIELDS),
            "path_resolution_source": path_resolution_source(),
        },
    }
    if isinstance(extra, dict):
        for section in ("health", "playback", "sync"):
            _merge_section(payload, section, extra.get(section))
        for field in (
            "party_mode_active",
            "party_mode_preset",
            "audio_reactivity_available",
            "party_mode_lyrics_enabled",
            "lyrics_available",
            "lyrics_synchronized",
            "metadata_intelligence_enabled",
            "metadata_intelligence_job_status",
            "metadata_intelligence_total",
            "metadata_intelligence_analyzed",
            "metadata_intelligence_applied",
            "metadata_intelligence_review_count",
            "discogs_ready",
            "provider_work_deferred",
            "provider_work_defer_reason",
        ):
            if field in extra:
                payload[field] = extra[field]

    # Keep writers independent. A shared .tmp filename can corrupt status when
    # two windows close together or an earlier process was interrupted.
    status_file.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=status_file.parent,
            prefix=f".{status_file.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            json.dump(payload, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        os.replace(temp_path, status_file)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return status_file


# A neutral short alias is convenient for future callers.
write_status = write_app_status
