"""Private settings and credential persistence. No provider or UI dependencies."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .playback_state import config_for_persistence
from .runtime_policy import RuntimePolicy


def _replace_text(path: Path, text: str) -> None:
    """Finish and close our own sibling file before replacing the destination."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".mv-", suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _clean(value):
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in config_for_persistence(value).items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Settings must use finite JSON numbers.")
    return value


def _read_one(path: Path) -> tuple[dict | None, str]:
    try:
        if path.is_symlink():
            return None, "damaged"
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(value, dict):
            return _clean(value), "primary"
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError, RecursionError):
        pass
    return None, "damaged"


def read_config(path: Path) -> tuple[dict | None, str]:
    """Never repair on read or revive an earlier grant of provider/write access."""
    values, state = _read_one(path)
    if values is not None:
        return values, state
    backup, backup_state = _read_one(path.with_name(path.name + ".bak"))
    if backup is None:
        return None, "damaged" if backup_state == "damaged" else state
    for name in (
        "authorized_use_acknowledged", "artist_image_fetch_enabled",
        "lyrics_online_lookup_enabled", "metadata_intelligence_enabled",
        "metadata_discogs_enabled", "metadata_musicbrainz_secondary_enabled",
        "metadata_writeback_enabled", "metadata_fill_missing_artwork_enabled",
        "metadata_upgrade_source_thumbnails_enabled",
        "metadata_scan_existing_after_setup",
    ):
        backup[name] = False
    for name in (
        "lyrics_lookup_consent_version", "metadata_intelligence_consent_version",
        "metadata_discogs_consent_version",
    ):
        backup[name] = 0
    return backup, "recovered"


def write_config(path: Path, values: dict, *, repair: bool = False) -> None:
    """Rotate only a valid, sanitized primary; keep the last good copy on failure."""
    if not isinstance(values, dict):
        raise ValueError("A settings object is required.")
    payload = json.dumps(_clean(values), indent=2, allow_nan=False)
    previous, state = read_config(path)
    if state == "damaged" or (state == "recovered" and not repair):
        raise ValueError("Repair the configuration before saving settings.")
    if state == "primary":
        _replace_text(
            path.with_name(path.name + ".bak"),
            json.dumps(previous, indent=2, allow_nan=False),
        )
    _replace_text(path, payload)


def validate_youtube_key(value: str, policy: RuntimePolicy) -> str:
    if policy.startup_provider_work_deferred:
        raise ValueError("Credential changes are disabled for this launch.")
    value = value.strip()
    if not value or len(value) > 512 or not all("!" <= char <= "~" for char in value):
        raise ValueError("Enter a non-empty YouTube API key without spaces.")
    return value


def write_credential(path: Path, value: str, policy: RuntimePolicy) -> None:
    """Store an explicitly supplied, validated value. Never copy an old credential."""
    if policy.startup_provider_work_deferred:
        raise ValueError("Credential changes are disabled for this launch.")
    if not value.strip():
        raise ValueError("An empty credential cannot replace a stored one.")
    try:
        _replace_text(path, value)
    except OSError:
        raise OSError("The credential could not be saved.") from None


def remove_credential(path: Path, policy: RuntimePolicy) -> bool:
    if policy.startup_provider_work_deferred:
        raise ValueError("Credential changes are disabled for this launch.")
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        raise OSError("The credential could not be removed.") from None
    return True
