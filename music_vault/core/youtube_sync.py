from __future__ import annotations

import os
import re
import stat
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

import requests
import yt_dlp

from .acquisition_diagnostics import (
    AcquisitionCircuitBreaker,
    AcquisitionDiagnostic,
    AcquisitionError,
    AcquisitionReason,
    AcquisitionStage,
    classify_acquisition_error,
)

from .audio_inspection import (
    AudioInspectionError,
    DeterministicFinalPathTracker,
    inspect_audio_file,
    is_verified_reusable_audio,
    require_verified_final_audio,
)
from .audio_quality_config import (
    DEFAULT_COMPATIBILITY_MP3_BITRATE_KBPS,
    DEFAULT_DOWNLOAD_QUALITY_PROFILE,
    MP3_320_COMPATIBILITY_PROFILE,
    normalize_compatibility_mp3_bitrate_kbps,
    normalize_download_quality_profile,
)
from .ffmpeg import FFmpegDiscoveryResult, discover_ffmpeg
from .paths import youtube_api_key_path
from .runtime_policy import runtime_policy_for
from .safety import (
    extract_source_video_id,
    normalize_source_upload_date,
    playlist_output_directory,
    sanitize_error_text,
)
from .sync_result import (
    PlaylistSnapshot,
    PlaylistSnapshotItem,
    SyncFailure,
    SyncImportItem,
    SyncResult,
    utc_now,
)
from .youtube_audio_options import (
    SourceFormatSelectionError,
    build_audio_download_plan,
    build_yt_dlp_audio_options,
)


ProgressCallback = Callable[[str], None]
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_STAGING_PREFIX = ".mv-stage-"


def _output_template(staging: Path, destination: Path) -> str:
    """Reserve space for the source ID, partials and postprocessor suffixes."""
    title_spec = "180s"
    if os.name == "nt":
        # The title is the only expendable filename field. yt-dlp's B format
        # truncates at UTF-8 boundaries, conservatively bounding UTF-16 units
        # as well, including non-BMP titles on legacy Windows configurations.
        staged_units = len(str(staging).encode("utf-16-le")) // 2
        destination_units = len(str(destination).encode("utf-16-le")) // 2
        budget = min(180, 259 - staged_units - 40, 259 - destination_units - 20)
        if budget < 1:
            raise AudioQualityDownloadError("The download path is too long. Choose a shorter folder.")
        title_spec = f"{budget}B"
    parent = str(staging).replace("%", "%%").replace("$", "$$")
    return str(Path(parent) / f"%(title).{title_spec} [%(id)s].%(ext)s")


def _api_items(data: object) -> list:
    """An absent/malformed collection is not an authoritative empty playlist."""
    if not isinstance(data, Mapping) or "error" in data or not isinstance(data.get("items"), list):
        raise ValueError("Invalid playlist response.")
    items = data["items"]
    if not all(isinstance(item, Mapping) for item in items):
        raise ValueError("Invalid playlist item.")
    return items


def _opaque_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.%+/=-]{1,2048}", value):
        raise ValueError("Invalid playlist occurrence ID or pagination token.")
    return value


def validate_playlist_snapshot(snapshot: PlaylistSnapshot, playlist_id: str) -> None:
    """Require a complete, unambiguous set of occurrences before reconciliation."""
    if (
        not isinstance(snapshot, PlaylistSnapshot)
        or snapshot.complete is not True
        or snapshot.error is not None
        or snapshot.playlist_id != playlist_id
        or not isinstance(snapshot.items, tuple)
    ):
        raise ValueError("Invalid playlist snapshot.")
    seen: set[str] = set()
    positions: set[int] = set()
    for item in snapshot.items:
        if (
            not isinstance(item, PlaylistSnapshotItem)
            or _opaque_id(item.source_item_id) in seen
            or type(item.source_position) is not int
            or item.source_position < 0
            or item.source_position in positions
            or (item.video_id is not None and (
                not isinstance(item.video_id, str) or not _VIDEO_ID_RE.fullmatch(item.video_id)
            ))
        ):
            raise ValueError("Invalid playlist occurrence.")
        seen.add(item.source_item_id)
        positions.add(item.source_position)


def _plain_entry(path: Path, *, directory: bool = False) -> bool:
    """Reject symbolic links and Windows reparse aliases before traversal."""
    try:
        info = path.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
        return stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    except OSError:
        return False


def verified_download_identity(path: Path, root: Path, video_id: str) -> bool:
    """Reject an unowned path before a probe, import, or thumbnail read."""
    if not path.is_relative_to(root) or extract_source_video_id(path) != video_id:
        return False
    if any(part.casefold().startswith(_STAGING_PREFIX) for part in path.relative_to(root).parts[:-1]):
        return False
    try:
        return _plain_entry(path) and path.resolve(strict=True) == path
    except (OSError, RuntimeError):
        return False


def write_imported_archive(archive_file: Path, imported_video_ids: set[str]) -> None:
    """Compatibility history only, called with verified committed identities."""
    target = Path(archive_file)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{target.name}.tmp")
    body = "".join(
        f"youtube {video_id}\n" for video_id in sorted(imported_video_ids)
        if _VIDEO_ID_RE.fullmatch(video_id)
    )
    temporary.write_text(body, encoding="utf-8")
    os.replace(temporary, target)


def _public_diagnostic_destination(destination: str | Path) -> Path:
    root = Path(destination).expanduser().resolve()
    temporary = Path(tempfile.gettempdir()).resolve()
    if not root.is_relative_to(temporary) or root == temporary:
        raise ValueError("Anonymous diagnostics require a disposable temporary root.")
    if not any(
        part.casefold().startswith("musicvault_acquisition_")
        for part in root.relative_to(temporary).parts
    ):
        raise ValueError("Anonymous diagnostics require a MusicVault_Acquisition_ temporary root.")
    return root


def acquire_public_audio(
    video_id: str,
    destination: str | Path,
    *,
    ffmpeg_location: str | Path | None = None,
    max_download_bytes: int = 16 * 1024 * 1024,
    timeout_seconds: float = 120,
    progress: ProgressCallback | None = None,
) -> SyncImportItem:
    """Bounded no-secret acceptance of the real single-item media pipeline.

    No playlist enumeration, archive, database, import, artwork or account
    access is performed. The caller owns cleanup and an outer wall-clock
    watchdog; socket/progress limits cannot interrupt an arbitrary OS stall.
    """
    if not _VIDEO_ID_RE.fullmatch(str(video_id)):
        raise ValueError("A valid public video identity is required.")
    if not 1 <= max_download_bytes <= 64 * 1024 * 1024 or not 1 <= timeout_seconds <= 300:
        raise ValueError("Anonymous acquisition requires bounded byte/time limits.")
    root = _public_diagnostic_destination(destination)
    syncer = AuthorizedYouTubePlaylistSyncer(
        YouTubeSyncConfig(
            "", root, root / "unused-archive.txt",
            ffmpeg_location=ffmpeg_location,
            source_destination_dir=root,
        ),
        progress,
        anonymous_media_only=True,
    )
    syncer._diagnostic_limits = (max_download_bytes, timeout_seconds)
    return syncer._download_one(video_id, "anonymous", "Anonymous diagnostic")


class AudioQualityDownloadError(RuntimeError):
    """A sanitized acquisition failure that must not be archived as success."""

    def __init__(self, message: str, diagnostic: AcquisitionDiagnostic | None = None):
        self.diagnostic = diagnostic or AcquisitionDiagnostic(
            AcquisitionStage.VERIFICATION, AcquisitionReason.VERIFICATION
        )
        super().__init__(message)


class _SanitizedYDLLogger:
    def __init__(self, report: ProgressCallback) -> None:
        self.report = report

    def debug(self, message: str) -> None:
        # Raw backend output can include signed CDN URLs, private paths and
        # titles. Our own progress hooks supply the useful transfer updates.
        pass

    def warning(self, message: str) -> None:
        diagnostic = classify_acquisition_error(message, AcquisitionStage.METADATA)
        if diagnostic.reason != AcquisitionReason.UNKNOWN:
            self.report(f"Warning: {diagnostic.message}")

    def error(self, message: str) -> None:
        self.report(classify_acquisition_error(message, AcquisitionStage.METADATA).message)


@dataclass(frozen=True)
class YouTubeSyncConfig:
    playlist_url: str
    output_dir: Path
    archive_file: Path
    audio_format: str = "mp3"
    audio_quality: str = "320"
    existing_video_ids: frozenset[str] = field(default_factory=frozenset)
    ffmpeg_location: str | Path | None = None
    source_destination_dir: Path | None = None
    saved_source_id: int | None = None
    source_label: str | None = None
    # None preserves the legacy self-scan. An explicitly supplied tuple,
    # including an empty tuple, is an already-built batch-wide index.
    known_downloads: tuple[tuple[str, str], ...] | None = None
    # A multi-source batch supplies one prevalidated, read-only view over its
    # mutable media index. The view is borrowed rather than copied: the
    # sequential orchestrator may add a completed download between sources,
    # while an individual provider only performs keyed reads.
    shared_download_index: Mapping[str, Path] | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    download_quality_profile: str = DEFAULT_DOWNLOAD_QUALITY_PROFILE
    compatibility_mp3_bitrate_kbps: int = DEFAULT_COMPATIBILITY_MP3_BITRATE_KBPS
    acquisition_circuit: AcquisitionCircuitBreaker | None = field(
        default=None, repr=False, compare=False
    )
    source_destination_resolver: Callable[[str, str], Path] | None = field(
        default=None, repr=False, compare=False
    )


def scan_existing_downloads(
    output_root: str | Path,
    *,
    ffmpeg_location: str | Path | None = None,
    exclude_video_ids: set[str] | frozenset[str] | None = None,
) -> dict[str, Path]:
    """Build one bounded source-ID index for a complete configured download tree."""

    root = Path(output_root).expanduser().resolve()
    found: dict[str, Path] = {}
    excluded = exclude_video_ids or frozenset()
    ffprobe_path: Path | None = None
    probe_discovery_complete = False
    if not root.exists():
        return found
    for directory, children, filenames in os.walk(root):
        folder = Path(directory)
        # Prune abandoned stages and reparse directories before descent.
        children[:] = [
            child for child in children
            if not child.casefold().startswith(_STAGING_PREFIX) and _plain_entry(folder / child, directory=True)
        ]
        for filename in filenames:
            path = folder / filename
            if path.suffix.lower() not in AuthorizedYouTubePlaylistSyncer.AUDIO_SUFFIXES:
                continue
            video_id = extract_source_video_id(path)
            if not video_id or video_id in excluded or not verified_download_identity(path, root, video_id):
                continue
            if not probe_discovery_complete:
                try:
                    discovery = discover_ffmpeg(ffmpeg_location)
                except (OSError, RuntimeError, ValueError):
                    discovery = None
                ffprobe_path = (
                    discovery.ffprobe_path
                    if discovery is not None and discovery.ready
                    else None
                )
                probe_discovery_complete = True
            if not is_verified_reusable_audio(
                path,
                ffprobe_path=ffprobe_path,
            ):
                continue
            found.setdefault(video_id, path)
    return found


class AuthorizedYouTubePlaylistSyncer:
    """Synchronize an authorized public/unlisted playlist without browser cookies."""

    AUDIO_SUFFIXES = {".mp3", ".m4a", ".webm", ".opus", ".flac", ".wav", ".ogg", ".aac"}
    _ATTEMPT_MEDIA_SUFFIXES = AUDIO_SUFFIXES | {".mp4", ".mkv", ".mka"}

    def __init__(
        self,
        config: YouTubeSyncConfig,
        progress: Optional[ProgressCallback] = None,
        *,
        anonymous_media_only: bool = False,
    ) -> None:
        policy = runtime_policy_for()
        if not policy.network_allowed:
            raise RuntimeError("youtube_sync_deferred_acceptance_no_network")
        if not policy.secrets_allowed and not anonymous_media_only:
            raise RuntimeError("youtube_sync_deferred_acceptance_no_secrets")
        if anonymous_media_only:
            root = _public_diagnostic_destination(config.output_dir)
            if (config.source_destination_dir is None
                    or Path(config.source_destination_dir).resolve() != root
                    or config.archive_file.parent.resolve() != root):
                raise ValueError("Anonymous media writes must stay in their disposable root.")
        self.config = config
        self.progress = progress or (lambda message: None)
        self._anonymous_media_only = anonymous_media_only
        self._diagnostic_limits: tuple[int, float] | None = None
        self._ffmpeg_discovery: FFmpegDiscoveryResult | None = None
        self.config.output_dir.mkdir(parents=True, exist_ok=True)
        self.config.archive_file.parent.mkdir(parents=True, exist_ok=True)

    def _report(self, message: object) -> None:
        self.progress(sanitize_error_text(message))

    def _playlist_id(self) -> str:
        parsed = urlparse(self.config.playlist_url)
        playlist_id = (parse_qs(parsed.query).get("list") or [""])[0].strip()
        if not playlist_id:
            raise RuntimeError(
                "Could not find playlist ID in URL. Use a YouTube playlist URL containing list=."
            )
        return playlist_id

    def _api_key(self) -> str:
        if not runtime_policy_for().secrets_allowed:
            raise RuntimeError("YouTube synchronization is unavailable in no-secret mode.")
        key_path = youtube_api_key_path()
        if not key_path.exists():
            raise RuntimeError("The YouTube Data API key file is missing.")
        key = key_path.read_text(encoding="utf-8", errors="ignore").strip()
        if not key:
            raise RuntimeError("The YouTube Data API key file is empty.")
        return key

    def _resolve_ffmpeg_once(self) -> FFmpegDiscoveryResult:
        if self._ffmpeg_discovery is None:
            self._ffmpeg_discovery = discover_ffmpeg(self.config.ffmpeg_location)
        result = self._ffmpeg_discovery
        configured = self.config.ffmpeg_location
        if configured is not None and str(configured).strip() and not result.ready:
            detail = result.error or "Both ffmpeg.exe and ffprobe.exe are required."
            raise RuntimeError(f"Configured FFmpeg is not ready: {detail}")
        return result

    def _ffmpeg_location(self) -> str | None:
        result = self._resolve_ffmpeg_once()
        return result.yt_dlp_location

    def _archive_ids(self) -> set[str]:
        if not self.config.archive_file.is_file():
            return set()
        ids: set[str] = set()
        for line in self.config.archive_file.read_text(
            encoding="utf-8", errors="ignore"
        ).splitlines():
            candidate = line.strip().split()[-1] if line.strip() else ""
            if _VIDEO_ID_RE.fullmatch(candidate):
                ids.add(candidate)
        return ids

    def _write_archive_ids_atomic(self, ids: set[str]) -> None:
        write_imported_archive(self.config.archive_file, ids)

    def _existing_downloads(self) -> Mapping[str, Path]:
        if self.config.shared_download_index is not None:
            # The orchestrator built and validated this index once for the
            # whole batch. Do not reconstruct it or repeat filesystem stats
            # for every source.
            return self.config.shared_download_index
        found = {
            video_id: Path(path).expanduser().resolve()
            for video_id, path in (self.config.known_downloads or ())
            if _VIDEO_ID_RE.fullmatch(str(video_id)) and Path(path).is_file()
        }
        if self.config.known_downloads is not None:
            return found
        found.update(
            scan_existing_downloads(
                self.config.output_dir,
                ffmpeg_location=self.config.ffmpeg_location,
                exclude_video_ids=set(self.config.existing_video_ids),
            )
        )
        return found

    def _download_destination(self, playlist_title: str, playlist_id: str) -> Path:
        configured = (
            self.config.source_destination_resolver(playlist_title, playlist_id)
            if self.config.source_destination_resolver is not None
            else self.config.source_destination_dir
        )
        if configured is None:
            return playlist_output_directory(
                self.config.output_dir, playlist_title, playlist_id
            )
        root = self.config.output_dir.expanduser().resolve()
        destination = Path(configured).expanduser().resolve()
        if not destination.is_relative_to(root):
            raise RuntimeError(
                "The saved source download folder must remain inside the configured download root."
            )
        return destination

    def _api_json(self, endpoint: str, params: dict) -> dict:
        try:
            response = requests.get(endpoint, params=params, timeout=30)
        except Exception as exc:
            raise AcquisitionError(classify_acquisition_error(exc, AcquisitionStage.ENUMERATION)) from None
        if response.status_code != 200:
            # Retain only the reason class, never API response text or URLs.
            raise AcquisitionError(classify_acquisition_error(
                f"HTTP {response.status_code}: {response.text[:800]}",
                AcquisitionStage.ENUMERATION,
            )) from None
        try:
            return response.json()
        except Exception as exc:
            raise AcquisitionError(classify_acquisition_error(exc, AcquisitionStage.ENUMERATION)) from None

    def _get_playlist_identity(self, playlist_id: str, api_key: str) -> tuple[str, int | None]:
        data = self._api_json(
            "https://www.googleapis.com/youtube/v3/playlists",
            {"part": "snippet,contentDetails", "id": playlist_id, "key": api_key},
        )
        items = _api_items(data)
        if len(items) != 1 or items[0].get("id") != playlist_id or "nextPageToken" in data:
            raise RuntimeError("The playlist is unavailable through the public/unlisted API workflow.")
        snippet = items[0].get("snippet")
        title = snippet.get("title") if isinstance(snippet, Mapping) else None
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Invalid playlist title.")
        details = items[0].get("contentDetails", {})
        if not isinstance(details, Mapping):
            raise ValueError("Invalid playlist details.")
        count = details.get("itemCount")
        if "itemCount" in details and (type(count) is not int or count < 0):
            raise ValueError("Invalid playlist item count.")
        return title, count

    def _extract_playlist_entries_via_api(self) -> tuple[str, str, list[dict]]:
        api_key = self._api_key()
        playlist_id = self._playlist_id()
        self._report("Reading playlist using the YouTube Data API (public/unlisted mode).")
        playlist_title, playlist_count = self._get_playlist_identity(playlist_id, api_key)
        entries: list[dict] = []
        page_token = None
        seen_tokens: set[str] = set()
        occurrence_ids: set[str] = set()
        expected_total = None

        while True:
            params = {
                "part": "snippet,contentDetails,status",
                "playlistId": playlist_id,
                "maxResults": 50,
                "key": api_key,
            }
            if page_token:
                params["pageToken"] = page_token
            data = self._api_json(
                "https://www.googleapis.com/youtube/v3/playlistItems", params
            )
            items = _api_items(data)
            page_info = data.get("pageInfo")
            total = page_info.get("totalResults") if isinstance(page_info, Mapping) else None
            if (
                type(total) is not int or total < 0
                or (expected_total is not None and total != expected_total)
                or len(items) > params["maxResults"]
                or len(entries) + len(items) > total
                or (not items and total != 0)
            ):
                raise ValueError("Incomplete or inconsistent playlist page.")
            page_size = page_info.get("resultsPerPage", params["maxResults"])
            if type(page_size) is not int or not len(items) <= page_size <= params["maxResults"]:
                raise ValueError("Inconsistent playlist page size.")
            expected_total = total
            for item in items:
                source_item_id = _opaque_id(item.get("id"))
                if source_item_id in occurrence_ids:
                    raise ValueError("Repeated playlist occurrence ID.")
                occurrence_ids.add(source_item_id)
                snippet = item.get("snippet")
                content = item.get("contentDetails", {})
                if (
                    not isinstance(snippet, Mapping)
                    or snippet.get("playlistId") != playlist_id
                    or not isinstance(content, Mapping)
                    or not isinstance(item.get("status", {}), Mapping)
                ):
                    raise ValueError("Invalid playlist item identity.")
                position = snippet.get("position")
                if type(position) is not int or position < 0:
                    raise ValueError("Invalid playlist position.")
                video_id = content.get("videoId")
                if video_id is not None and not isinstance(video_id, str):
                    raise ValueError("Invalid playlist video identity.")
                resource = snippet.get("resourceId", {})
                if not isinstance(resource, Mapping) or resource.get("kind", "youtube#video") != "youtube#video":
                    raise ValueError("Invalid playlist resource.")
                resource_id = resource.get("videoId")
                if resource_id is not None and not isinstance(resource_id, str):
                    raise ValueError("Invalid playlist resource identity.")
                if (_VIDEO_ID_RE.fullmatch(video_id or "")
                        and _VIDEO_ID_RE.fullmatch(resource_id or "") and resource_id != video_id):
                    raise ValueError("Conflicting playlist video identities.")
                title = snippet.get("title")
                if title is not None and not isinstance(title, str):
                    raise ValueError("Invalid playlist item title.")
                unavailable_reason = None
                if not video_id or not _VIDEO_ID_RE.fullmatch(video_id):
                    video_id = None
                    unavailable_reason = "Playlist item has no usable video ID."
                elif title in {"Deleted video", "Private video"}:
                    unavailable_reason = (
                        f"{title} is unavailable through the supported public/unlisted workflow."
                    )
                entries.append(
                    {
                        "id": video_id or None,
                        "source_item_id": source_item_id,
                        "position": position,
                        "title": title or video_id or "Unavailable item",
                        "unavailable_reason": unavailable_reason,
                    }
                )
            if "nextPageToken" not in data:
                if len(entries) != expected_total:
                    raise ValueError("Playlist enumeration ended early.")
                # An empty list removes every managed origin. Require an
                # independent zero from playlists.list, never absence of data.
                if (not entries or playlist_count is not None) and playlist_count != len(entries):
                    raise ValueError("Playlist size could not be confirmed.")
                break
            page_token = _opaque_id(data["nextPageToken"])
            if page_token in seen_tokens or len(entries) >= expected_total:
                raise ValueError("Invalid playlist pagination.")
            seen_tokens.add(page_token)

        self._report(f"Playlist items visible to Music Vault: {len(entries)}")
        return playlist_id, playlist_title, entries

    def _download_one(
        self, video_id: str, playlist_id: str, playlist_title: str
    ) -> SyncImportItem:
        destination = self._download_destination(playlist_title, playlist_id)
        destination.mkdir(parents=True, exist_ok=True)
        if any(
            path.suffix.casefold() in self._ATTEMPT_MEDIA_SUFFIXES
            for path in self._attempt_path_baseline(destination, video_id)
        ):
            raise AudioQualityDownloadError(
                "An existing same-source media file could not be safely reused; "
                "Music Vault left it unchanged."
            )
        # The extractor and all its postprocessors write only to this attempt's
        # private directory. Never infer ownership from a playlist folder diff.
        try:
            # A sibling of the playlist folders avoids stacking a staging
            # component on an already long playlist title.
            with tempfile.TemporaryDirectory(
                dir=self.config.output_dir, prefix=_STAGING_PREFIX, ignore_cleanup_errors=True
            ) as temporary:
                staging = Path(temporary).resolve()
                item = self._download_staged(video_id, staging, destination)
                media = self._publish_staged_file(Path(item.path), staging, destination)
                cover = None
                if item.private_cover_path:
                    try:
                        cover = self._publish_staged_file(
                            Path(item.private_cover_path), staging, destination
                        )
                    except (OSError, ValueError):
                        # Artwork is optional. Never attach a colliding
                        # thumbnail or fail already verified audio.
                        pass
                return replace(item, path=str(media), private_cover_path=str(cover) if cover else None)
        except (OSError, ValueError):
            raise AudioQualityDownloadError(
                "Music Vault could not safely publish the verified download. "
                "No existing file was replaced."
            ) from None

    @staticmethod
    def _publish_staged_file(path: Path, staging: Path, destination: Path) -> Path:
        """Publish a complete file on the same volume, atomically and without replacement."""
        if (path.parent != staging or not _plain_entry(path) or path.resolve(strict=True) != path
                or destination.resolve(strict=True) != destination):
            raise ValueError("Invalid staged output.")
        target = destination / path.name
        if os.name == "nt":
            # Windows rename refuses an existing destination; POSIX rename
            # would replace it. On POSIX the staging link is cleaned on exit.
            os.rename(path, target)
        else:
            os.link(path, target)
        return target

    def _download_staged(self, video_id: str, staging: Path, destination: Path) -> SyncImportItem:
        profile = normalize_download_quality_profile(
            self.config.download_quality_profile
        )
        compatibility_bitrate = normalize_compatibility_mp3_bitrate_kbps(
            self.config.compatibility_mp3_bitrate_kbps
        )
        # Capability discovery is lazy: browsing/snapshot reuse does not need
        # an extractor runtime and never reads credentials.
        from .acquisition_runtime import acquisition_ydl_options

        try:
            runtime_options = acquisition_ydl_options()
        except Exception as exc:
            raise AcquisitionError(classify_acquisition_error(exc, AcquisitionStage.READINESS)) from None
        common_opts = {
            "ignoreerrors": False,
            "noplaylist": True,
            "retries": 2,
            "fragment_retries": 2,
            "extractor_retries": 1,
            "socket_timeout": 20,
            "continuedl": True,
            "overwrites": False,
            "outtmpl": _output_template(staging, destination),
            "logger": _SanitizedYDLLogger(self._report),
            "quiet": True,
            "no_warnings": False,
            "restrictfilenames": False,
            "cachedir": False,
            **runtime_options,
        }
        started = time.monotonic()
        stage = AcquisitionStage.METADATA

        def transfer_hook(status: dict) -> None:
            nonlocal stage
            stage = AcquisitionStage.TRANSFER
            if self._diagnostic_limits is not None:
                byte_limit, seconds_limit = self._diagnostic_limits
                if (int(status.get("downloaded_bytes") or 0) > byte_limit
                        or time.monotonic() - started > seconds_limit):
                    raise AcquisitionError(AcquisitionDiagnostic(stage, AcquisitionReason.LIMIT))
            self._hook(status)

        def transform_hook(status: dict) -> None:
            nonlocal stage
            stage = AcquisitionStage.TRANSFORM

        if self._diagnostic_limits is not None:
            common_opts["max_filesize"] = self._diagnostic_limits[0]
            common_opts["retries"] = 0
            common_opts["fragment_retries"] = 0
            common_opts["extractor_retries"] = 0
            common_opts["socket_timeout"] = min(15, self._diagnostic_limits[1])
        try:
            ffmpeg_location = self._ffmpeg_location()
        except Exception as exc:
            raise AcquisitionError(classify_acquisition_error(exc, AcquisitionStage.READINESS)) from None
        if ffmpeg_location:
            common_opts["ffmpeg_location"] = ffmpeg_location

        try:
            metadata_opts = {
                **common_opts,
                "skip_download": True,
                "writethumbnail": False,
                "write_all_thumbnails": False,
            }
            with yt_dlp.YoutubeDL(metadata_opts) as ydl:
                metadata = ydl.extract_info(
                    f"https://www.youtube.com/watch?v={video_id}", download=False
                )
            if not isinstance(metadata, Mapping) or metadata.get("id") != video_id:
                raise AudioQualityDownloadError(
                    "The source did not provide usable audio format information.",
                    AcquisitionDiagnostic(AcquisitionStage.METADATA, AcquisitionReason.NO_AUDIO),
                )
            raw_formats = metadata.get("formats")
            formats = list(raw_formats) if isinstance(raw_formats, list) else [metadata]
            duration = metadata.get("duration")
            formats_with_duration = []
            for item in formats:
                if not isinstance(item, Mapping):
                    continue
                values = dict(item)
                if values.get("duration") is None:
                    values["duration"] = duration
                formats_with_duration.append(values)
            plan = build_audio_download_plan(
                formats_with_duration,
                profile,
                compatibility_mp3_bitrate_kbps=compatibility_bitrate,
            )
            # Thumbnail embedding is intentionally limited to compatibility
            # MP3. A valid source-preserved file must not fail merely because
            # its native container cannot accept the thumbnail safely.
            plan_opts = build_yt_dlp_audio_options(
                plan,
                embed_thumbnail=profile == MP3_320_COMPATIBILITY_PROFILE and not self._anonymous_media_only,
                retain_thumbnail=profile != MP3_320_COMPATIBILITY_PROFILE and not self._anonymous_media_only,
            )
            tracker = DeterministicFinalPathTracker(staging, video_id)
            opts = {
                **common_opts,
                **plan_opts,
                "progress_hooks": [transfer_hook, tracker.progress_hook],
                "postprocessor_hooks": [transform_hook, tracker.postprocessor_hook],
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(
                    f"https://www.youtube.com/watch?v={video_id}", download=True
                )
            if not isinstance(info, Mapping) or info.get("id") != video_id:
                raise AudioQualityDownloadError(
                    "The item is unavailable through the supported public/unlisted workflow."
                )
            tracker.record_result(info)
            stage = AcquisitionStage.VERIFICATION
            final_path = tracker.resolve_final_path(
                expected_extension=plan.output_extension
            )
            ffmpeg = self._resolve_ffmpeg_once()
            inspection = inspect_audio_file(
                final_path,
                ffprobe_path=ffmpeg.ffprobe_path,
            )
            require_verified_final_audio(
                inspection,
                expected_codec=plan.expected_final_codec,
                expected_duration_seconds=plan.source.duration_seconds,
            )
            private_cover_path = self._private_cover_path(
                tracker,
                staging,
                video_id,
            )
        except (SourceFormatSelectionError, AudioInspectionError) as exc:
            diagnostic = (
                AcquisitionDiagnostic(AcquisitionStage.METADATA, AcquisitionReason.NO_AUDIO)
                if isinstance(exc, SourceFormatSelectionError)
                else classify_acquisition_error(exc, AcquisitionStage.VERIFICATION)
            )
            raise AudioQualityDownloadError(diagnostic.message, diagnostic) from None
        except AudioQualityDownloadError:
            raise
        except Exception as exc:
            raise AcquisitionError(classify_acquisition_error(exc, stage)) from None
        quality_facts = {
            "acquisition_profile": plan.profile,
            "source_format_id": plan.source.format_id,
            "source_extension": plan.source.extension,
            "source_container": plan.source.container,
            "source_codec": plan.source.codec,
            "source_bitrate_kbps": plan.source.bitrate_kbps,
            "source_sample_rate_hz": plan.source.sample_rate_hz,
            "source_channels": plan.source.channels,
            "source_filesize_bytes": plan.source.filesize_bytes,
            "stored_extension": inspection.extension,
            "stored_container": inspection.container,
            "stored_codec": inspection.codec,
            "stored_bitrate_kbps": inspection.bitrate_kbps,
            "stored_sample_rate_hz": inspection.sample_rate_hz,
            "stored_channels": inspection.channels,
            "stored_filesize_bytes": inspection.filesize_bytes,
            "transformation_kind": plan.transformation_kind,
            "inspection_state": "inspected",
            "provenance": "youtube_download_verified",
            "inspected_at": utc_now(),
        }
        return SyncImportItem(
            path=str(final_path),
            video_id=video_id,
            source_upload_date=normalize_source_upload_date(info.get("upload_date")),
            quality_facts=quality_facts,
            private_cover_path=(
                str(private_cover_path) if private_cover_path is not None else None
            ),
        )

    @staticmethod
    def _private_cover_path(
        tracker: DeterministicFinalPathTracker,
        destination: Path,
        video_id: str,
    ) -> Path | None:
        root = destination.resolve()
        candidates: list[Path] = []
        for path in tracker.evidence_paths:
            try:
                resolved = path.resolve()
                if (
                    resolved.is_file()
                    and resolved.is_relative_to(root)
                    and extract_source_video_id(resolved) == video_id
                    and resolved.suffix.casefold()
                    in {".jpg", ".jpeg", ".png", ".webp"}
                    and resolved not in candidates
                ):
                    candidates.append(resolved)
            except OSError:
                continue
        # Artwork is optional. Ambiguous evidence must never fail or weaken an
        # otherwise verified audio acquisition.
        return candidates[0] if len(candidates) == 1 else None

    @staticmethod
    def _existing_private_cover_path(
        media_path: str | Path,
        video_id: str,
    ) -> Path | None:
        """Recover one unambiguous same-source thumbnail after a restart."""

        try:
            # Shared indexes are already validated. Converting through ``str``
            # avoids calling any path-like object's validation methods again.
            media = Path(str(media_path)).expanduser().resolve()
            candidates = [
                path
                for path in media.parent.iterdir()
                if (
                    path.suffix.casefold() in {".jpg", ".jpeg", ".png", ".webp"}
                    and verified_download_identity(path, media.parent, video_id)
                )
            ]
        except (OSError, RuntimeError, ValueError):
            return None
        unique = list(dict.fromkeys(candidates))
        return unique[0] if len(unique) == 1 else None

    @staticmethod
    def _attempt_path_baseline(
        destination: Path,
        video_id: str,
    ) -> frozenset[Path]:
        """Reject existing same-source media before starting an acquisition."""

        try:
            return frozenset(
                path.resolve()
                for path in destination.iterdir()
                if path.is_file() and extract_source_video_id(path) == video_id
            )
        except OSError as exc:
            raise AudioQualityDownloadError(
                "Music Vault could not establish a safe download cleanup boundary."
            ) from exc

    def _hook(self, status: dict) -> None:
        state = status.get("status")
        if state == "downloading":
            filename = "audio" if self._anonymous_media_only else Path(status.get("filename", "")).name
            percent = status.get("_percent_str", "").strip()
            self._report(f"Downloading {filename} {percent}".strip())
        elif state == "finished":
            self._report("Download finished. Verifying and preparing audio.")
        elif state == "error":
            self._report("Download error. The item will be recorded for retry.")

    @staticmethod
    def _snapshot_from_entries(
        playlist_id: str,
        playlist_title: str,
        entries: list[dict],
    ) -> PlaylistSnapshot:
        items: list[PlaylistSnapshotItem] = []
        for index, entry in enumerate(entries):
            # The fallback keeps old test/provider subclasses compatible. The
            # production API path rejects missing top-level playlist-item IDs.
            source_item_id = str(entry.get("source_item_id") or "").strip()
            if not source_item_id:
                source_item_id = f"legacy-occurrence-{index}"
            raw_position = entry.get("position", index)
            try:
                position = int(raw_position)
                if position < 0:
                    raise ValueError
            except (TypeError, ValueError):
                position = index
            video_id = str(entry.get("id") or "").strip() or None
            items.append(
                PlaylistSnapshotItem(
                    source_item_id=source_item_id,
                    video_id=video_id,
                    source_position=position,
                    title=str(entry.get("title") or "").strip() or None,
                    availability_reason=(
                        str(entry.get("unavailable_reason") or "").strip() or None
                    ),
                )
            )
        return PlaylistSnapshot.completed(playlist_id, playlist_title, items)

    def sync(self) -> SyncResult:
        if self._anonymous_media_only:
            raise RuntimeError("Anonymous media diagnostics cannot enumerate or synchronize playlists.")
        started_at = utc_now()
        playlist_id: str | None = None
        stage = AcquisitionStage.READINESS
        try:
            # Resolve once for the whole worker. In particular, a configured
            # but invalid location must fail before yt-dlp can search elsewhere.
            self._resolve_ffmpeg_once()
            stage = AcquisitionStage.ENUMERATION
            playlist_id = self._playlist_id()
            returned_id, playlist_title, entries = self._extract_playlist_entries_via_api()
            if returned_id != playlist_id:
                raise ValueError("The provider returned a different playlist identity.")
            snapshot = self._snapshot_from_entries(playlist_id, playlist_title, entries)
            validate_playlist_snapshot(snapshot, playlist_id)
            if self.config.source_destination_resolver is not None:
                self._download_destination(playlist_title, playlist_id)
        except Exception as exc:
            diagnostic = classify_acquisition_error(exc, stage)
            failed_snapshot = PlaylistSnapshot.failed(diagnostic.message, playlist_id=playlist_id)
            failed = SyncResult.failed_result(
                diagnostic.message,
                playlist_id=playlist_id,
                started_at=started_at,
                saved_source_id=self.config.saved_source_id,
                source_label=self.config.source_label,
                snapshot=failed_snapshot,
            )
            failed.acquisition_diagnostic = diagnostic
            failed.failures[0].acquisition = diagnostic
            return failed

        result = SyncResult(
            status="complete",
            playlist_id=playlist_id,
            playlist_title=playlist_title,
            visible_item_count=len(entries),
            started_at=started_at,
            saved_source_id=self.config.saved_source_id,
            source_label=self.config.source_label,
            snapshot=snapshot,
            duplicate_occurrence_count=snapshot.duplicate_occurrence_count,
        )
        local_files = self._existing_downloads()
        database_ids = set(self.config.existing_video_ids)
        archive_ids = self._archive_ids()
        stale_archive_ids = {
            video_id
            for video_id in archive_ids
            if video_id not in database_ids and local_files.get(video_id) is None
        }
        if stale_archive_ids:
            self._report(
                f"Archive reconciliation found {len(stale_archive_ids)} stale entr"
                f"{'y' if len(stale_archive_ids) == 1 else 'ies'}; they will not suppress downloads."
            )

        processed_video_ids: set[str] = set()
        circuit = self.config.acquisition_circuit or AcquisitionCircuitBreaker()
        occurrence_ids: dict[str, list[str]] = {}
        for item in snapshot.items:
            if item.video_id:
                occurrence_ids.setdefault(item.video_id, []).append(item.source_item_id)

        for item in snapshot.items:
            video_id = item.video_id
            title = item.title
            if item.availability_reason:
                reused = video_id in result.successful_video_ids
                result.add_failure(
                    SyncFailure(
                        video_id,
                        title,
                        item.availability_reason,
                        "unavailable",
                        item.source_item_id,
                    )
                )
                if reused:
                    # A redacted duplicate is an occurrence issue, not a
                    # failed acquisition of the available copy.
                    result.successful_video_ids.add(video_id)
                continue
            if not video_id:
                result.add_failure(
                    SyncFailure(
                        None,
                        title,
                        "Playlist item has no usable video ID.",
                        "unavailable",
                        item.source_item_id,
                    )
                )
                continue
            if video_id in processed_video_ids:
                continue
            processed_video_ids.add(video_id)
            local_path = local_files.get(video_id)
            if video_id in database_ids or local_path is not None:
                result.existing_count += 1
                result.successful_video_ids.add(video_id)
                if local_path is not None and video_id not in database_ids:
                    private_cover_path = self._existing_private_cover_path(
                        local_path,
                        video_id,
                    )
                    result.import_items.append(
                        SyncImportItem(
                            str(local_path),
                            video_id,
                            source_item_ids=tuple(occurrence_ids[video_id]),
                            private_cover_path=(
                                str(private_cover_path)
                                if private_cover_path is not None
                                else None
                            ),
                        )
                    )
                continue

            result.new_item_count += 1
            if circuit.open:
                result.acquisition_circuit_open = True
                result.acquisition_diagnostic = circuit.last_diagnostic
                result.acquisition_deferred_count += 1
                continue
            self._report(f"Downloading: {title}")
            try:
                import_item = self._download_one(video_id, playlist_id, playlist_title)
            except AudioQualityDownloadError as exc:
                diagnostic = classify_acquisition_error(exc, AcquisitionStage.VERIFICATION)
                circuit.failure(video_id, diagnostic)
                result.add_failure(
                    SyncFailure(
                        video_id,
                        title,
                        sanitize_error_text(exc),
                        "quality",
                        item.source_item_id,
                        diagnostic,
                    )
                )
                continue
            except Exception as exc:
                diagnostic = classify_acquisition_error(exc, AcquisitionStage.METADATA)
                if circuit.failure(video_id, diagnostic):
                    result.acquisition_circuit_open = True
                    self._report(
                        "Acquisition paused after repeated systemic failures. Remaining new items "
                        "are deferred, not marked unavailable. Check acquisition health before retrying."
                    )
                result.add_failure(
                    SyncFailure(
                        video_id,
                        title,
                        diagnostic.message,
                        "download",
                        item.source_item_id,
                        diagnostic,
                    )
                )
                continue
            circuit.success()
            import_item = SyncImportItem(
                import_item.path,
                import_item.video_id,
                import_item.source_upload_date,
                tuple(occurrence_ids[video_id]),
                import_item.quality_facts,
                import_item.private_cover_path,
            )
            result.downloaded_count += 1
            result.downloaded_paths.append(import_item.path)
            result.import_items.append(import_item)
            result.successful_video_ids.add(video_id)

        # A verified file is reusable evidence, not an imported success. The
        # importer/orchestrator updates history only after the DB and source
        # membership commit. Failed imports cannot leave false archive entries.
        try:
            self._write_archive_ids_atomic(database_ids)
        except OSError:
            self._report(
                "Compatibility history could not be updated. Verified files remain "
                "available for import; history does not control item availability."
            )
        result.finished_at = utc_now()
        result.refresh_status()
        self._report(
            f"Sync {result.status}: {result.downloaded_count} downloaded, "
            f"{result.existing_count} existing, {result.failed_count} failed, "
            f"{result.acquisition_deferred_count} deferred."
        )
        return result
