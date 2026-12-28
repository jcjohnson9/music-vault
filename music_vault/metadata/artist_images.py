from __future__ import annotations

import hashlib
import copy
import ipaddress
import json
import os
import re
import socket
import threading
import time
import unicodedata
import uuid
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Protocol, Sequence
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

if TYPE_CHECKING:
    import requests

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QLockFile, QObject, Signal, Slot
from PySide6.QtGui import QColor, QImage, QImageReader, QLinearGradient, QPainter

from music_vault.core.paths import artist_images_dir
from music_vault.core.library_availability import _probe
from .artwork import ArtworkError, private_art_directory, store_art_bytes
from music_vault.core.acceptance_network import (
    record_provider_factory_invocation,
    record_provider_task_dispatch,
)
from music_vault.core.runtime_policy import RuntimePolicy, runtime_policy_for
from music_vault.version import user_agent


ARTIST_IMAGE_CACHE_SCHEMA_VERSION = 1
ARTIST_IMAGE_USER_AGENT = user_agent()
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
MIN_NEW_PORTRAIT_DIMENSION = 320
MIN_PORTRAIT_ASPECT_RATIO = 0.45
MAX_PORTRAIT_ASPECT_RATIO = 2.2
MAX_PORTRAIT_INDEX_BYTES = 16 * 1024 * 1024
MAX_CACHE_REPAIR_GROUPS = 10_000
MAX_CACHE_IDENTITIES_PER_GROUP = 256
CONNECT_TIMEOUT_SECONDS = 5.0
READ_TIMEOUT_SECONDS = 15.0
MAX_REDIRECTS = 3
NEGATIVE_CACHE_TTL = timedelta(days=30)
TEMPORARY_CACHE_TTL = timedelta(hours=6)

PUBLIC_API_HOSTS = frozenset(
    {
        "musicbrainz.org",
        "www.wikidata.org",
        "en.wikipedia.org",
        "commons.wikimedia.org",
        "upload.wikimedia.org",
    }
)
DISCOGS_IMAGE_HOSTS = frozenset({"i.discogs.com", "api-img.discogs.com"})
DISCOGS_SOURCE_HOSTS = frozenset({"discogs.com", "www.discogs.com"})
PUBLIC_SOURCE_HOSTS = frozenset(
    {
        "musicbrainz.org",
        "www.wikidata.org",
        "en.wikipedia.org",
        "commons.wikimedia.org",
        *DISCOGS_SOURCE_HOSTS,
    }
)
PUBLIC_IMAGE_HOSTS = frozenset({"upload.wikimedia.org", *DISCOGS_IMAGE_HOSTS})
IMAGE_CONTENT_TYPES = {
    "image/jpeg": ("jpg", frozenset({"jpg", "jpeg"})),
    "image/png": ("png", frozenset({"png"})),
    "image/webp": ("webp", frozenset({"webp"})),
}
_MUSICBRAINZ_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_WIKIDATA_ID_RE = re.compile(r"^Q[1-9][0-9]*$")
_SAFE_ERROR_CODE_RE = re.compile(r"[^a-z0-9_.-]+")


class ArtistImageStatus(str, Enum):
    RESOLVED = "resolved"
    NO_MATCH = "no_match"
    AMBIGUOUS = "ambiguous"
    UNAVAILABLE = "unavailable"
    TEMPORARY_ERROR = "temporary_error"
    DISABLED = "disabled"


@dataclass(frozen=True)
class ArtistIdentity:
    display_name: str
    normalized_key: str
    discogs_artist_id: str | None = None
    musicbrainz_artist_id: str | None = None
    canonical_artist_id: int | None = None
    historical_aliases: tuple[str, ...] = ()
    allow_normalized_name_cache: bool = False
    allow_historical_alias_cache: bool = False

    @classmethod
    def from_display_name(
        cls,
        value: object,
        *,
        discogs_artist_id: object = None,
        musicbrainz_artist_id: object = None,
        canonical_artist_id: object = None,
        historical_aliases: Sequence[object] = (),
        allow_normalized_name_cache: bool = False,
        allow_historical_alias_cache: bool = False,
    ) -> "ArtistIdentity":
        display_name = _display_artist_name(value)
        discogs_id = str(discogs_artist_id or "").strip() or None
        if discogs_id is not None and not re.fullmatch(r"[1-9]\d{0,17}", discogs_id):
            discogs_id = None
        musicbrainz_id = str(musicbrainz_artist_id or "").strip() or None
        if musicbrainz_id is not None and not _MUSICBRAINZ_ID_RE.fullmatch(musicbrainz_id):
            musicbrainz_id = None
        try:
            canonical_id = int(canonical_artist_id) if canonical_artist_id is not None else None
        except (TypeError, ValueError, OverflowError):
            canonical_id = None
        if canonical_id is not None and canonical_id <= 0:
            canonical_id = None
        aliases = tuple(
            dict.fromkeys(
                normalized
                for normalized in (
                    normalize_artist_identity(alias) for alias in historical_aliases
                )
                if normalized and normalized != normalize_artist_identity(display_name)
            )
        )
        return cls(
            display_name,
            normalize_artist_identity(display_name),
            discogs_id,
            musicbrainz_id,
            canonical_id,
            aliases,
            bool(allow_normalized_name_cache),
            bool(allow_historical_alias_cache),
        )

    @property
    def cache_identity(self) -> str:
        if self.canonical_artist_id is not None:
            return f"artist:{self.canonical_artist_id}"
        if self.discogs_artist_id:
            return f"discogs:{self.discogs_artist_id}"
        if self.musicbrainz_artist_id:
            return f"musicbrainz:{self.musicbrainz_artist_id.casefold()}"
        return f"name:{self.normalized_key}"

    @property
    def cache_identities(self) -> tuple[str, ...]:
        """Return every bounded cache identity known for this canonical artist.

        Provider-backed same-name entities remain isolated unless the caller
        has proved that the normalized presentation is unambiguous in current
        database context. Canonical/provider IDs alone cannot safely claim a
        legacy name-only portrait because distinct artists can share a name.
        """

        values: list[str] = []
        if self.canonical_artist_id is not None:
            values.append(f"artist:{self.canonical_artist_id}")
        if self.musicbrainz_artist_id:
            values.append(f"musicbrainz:{self.musicbrainz_artist_id.casefold()}")
        if self.discogs_artist_id:
            values.append(f"discogs:{self.discogs_artist_id}")
        if (
            (
                not self.musicbrainz_artist_id
                and not self.discogs_artist_id
                or self.allow_normalized_name_cache
            )
            and self.normalized_key
        ):
            values.append(f"name:{self.normalized_key}")
        if (
            not self.musicbrainz_artist_id
            and not self.discogs_artist_id
            or self.allow_historical_alias_cache
        ):
            values.extend(f"name:{alias}" for alias in self.historical_aliases)
        return tuple(dict.fromkeys(values))


@dataclass(frozen=True)
class ArtistImageResult:
    status: ArtistImageStatus
    identity: ArtistIdentity
    matched_artist_name: str | None = None
    musicbrainz_artist_id: str | None = None
    discogs_artist_id: str | None = None
    match_score: int | None = None
    image_provider: str | None = None
    attribution_text: str | None = None
    source_page_url: str | None = None
    image_url: str | None = None
    cache_file: Path | None = None
    fetched_at: str | None = None
    retry_after: str | None = None
    error_code: str | None = None
    content_type: str | None = None
    image_bytes: bytes | None = field(default=None, repr=False, compare=False)
    from_cache: bool = False
    width: int | None = None
    height: int | None = None
    portrait_kind: str | None = None
    pinned: bool = False
    refresh_error: str | None = None

    @property
    def resolved(self) -> bool:
        return self.status is ArtistImageStatus.RESOLVED and self.cache_file is not None


@dataclass(frozen=True)
class PortraitSelection:
    identity: ArtistIdentity
    revision: str
    pinned: bool
    can_restore: bool
    result: ArtistImageResult | None


class StalePortraitSelection(ValueError):
    """The portrait selection changed while a request or UI action was pending."""


class ArtistImageProvider(Protocol):
    def resolve(
        self,
        identity: ArtistIdentity,
        cancel_event: threading.Event | None = None,
    ) -> ArtistImageResult:
        """Resolve an artist image without touching the Music Vault database."""


class DisabledArtistImageProvider:
    """Inert provider used when process-local policy forbids external work."""

    def resolve(
        self,
        identity: ArtistIdentity,
        cancel_event: threading.Event | None = None,
    ) -> ArtistImageResult:
        del cancel_event
        return ArtistImageResult(ArtistImageStatus.DISABLED, identity)


class ArtistImageError(RuntimeError):
    """Base class for sanitized artist-image failures."""


class UnsafeArtistImageUrlError(ArtistImageError):
    pass


class ArtistImageTemporaryError(ArtistImageError):
    pass


class ArtistImageUnavailableError(ArtistImageError):
    pass


class ArtistImageContentError(ArtistImageError):
    pass


@dataclass(frozen=True)
class ValidatedImage:
    payload: bytes
    content_type: str
    extension: str
    width: int
    height: int


@dataclass(frozen=True)
class MusicBrainzMatch:
    artist_id: str
    name: str
    score: int


def _display_artist_name(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return " ".join(text.split())


def normalize_artist_identity(value: object) -> str:
    """Normalize conservatively without splitting or reinterpreting credits."""
    return _display_artist_name(value).casefold()


def choose_musicbrainz_artist(
    candidates: Sequence[Mapping[str, Any]],
    identity: ArtistIdentity,
    *,
    minimum_score: int = 95,
) -> tuple[ArtistImageStatus, MusicBrainzMatch | None]:
    """Choose only one unique, high-confidence, exact normalized-name match."""
    matches: dict[str, MusicBrainzMatch] = {}
    for candidate in candidates:
        name = _display_artist_name(candidate.get("name"))
        artist_id = str(candidate.get("id") or "").strip()
        try:
            score = int(candidate.get("score", candidate.get("ext:score", 0)))
        except (TypeError, ValueError, OverflowError):
            score = 0
        if (
            artist_id
            and _MUSICBRAINZ_ID_RE.fullmatch(artist_id)
            and score >= minimum_score
            and normalize_artist_identity(name) == identity.normalized_key
        ):
            existing = matches.get(artist_id.casefold())
            if existing is None or score > existing.score:
                matches[artist_id.casefold()] = MusicBrainzMatch(artist_id, name, score)

    if not matches:
        return ArtistImageStatus.NO_MATCH, None
    if len(matches) != 1:
        return ArtistImageStatus.AMBIGUOUS, None
    return ArtistImageStatus.RESOLVED, next(iter(matches.values()))


def _safe_error_code(value: object, fallback: str = "provider_error") -> str:
    text = str(value or "").strip().casefold()
    if not text or len(text) > 64 or _SAFE_ERROR_CODE_RE.search(text):
        return fallback
    return text


def _is_global_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
        return bool(
            address.is_global
            and not address.is_multicast
            and not address.is_unspecified
            and not address.is_reserved
        )
    except ValueError:
        return False


def _validate_url_syntax(url: object, allowed_hosts: frozenset[str]) -> str:
    text = str(url or "").strip()
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError as exc:
        raise UnsafeArtistImageUrlError("invalid_url") from exc

    hostname = (parsed.hostname or "").rstrip(".").casefold()
    if parsed.scheme.casefold() != "https":
        raise UnsafeArtistImageUrlError("https_required")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeArtistImageUrlError("userinfo_rejected")
    if port not in (None, 443):
        raise UnsafeArtistImageUrlError("port_rejected")
    if hostname not in allowed_hosts:
        raise UnsafeArtistImageUrlError("domain_rejected")
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        raise UnsafeArtistImageUrlError("ip_literal_rejected")

    return urlunsplit(("https", parsed.netloc, parsed.path or "/", parsed.query, ""))


def validate_public_url(
    url: object,
    *,
    allowed_hosts: frozenset[str] = PUBLIC_API_HOSTS,
    resolver: Callable[..., Sequence[Any]] = socket.getaddrinfo,
    resolve_dns: bool = True,
) -> str:
    """Validate an HTTPS provider URL and reject non-public destinations."""
    validated = _validate_url_syntax(url, allowed_hosts)
    if not resolve_dns:
        return validated

    hostname = (urlsplit(validated).hostname or "").rstrip(".").casefold()
    try:
        answers = resolver(hostname, 443, 0, socket.SOCK_STREAM)
    except OSError as exc:
        raise ArtistImageTemporaryError("dns_unavailable") from exc
    if not answers:
        raise ArtistImageTemporaryError("dns_unavailable")

    addresses: list[str] = []
    for answer in answers:
        try:
            addresses.append(str(answer[4][0]).split("%", 1)[0])
        except (IndexError, TypeError):
            raise UnsafeArtistImageUrlError("invalid_dns_answer")
    if not addresses or any(not _is_global_address(address) for address in addresses):
        raise UnsafeArtistImageUrlError("private_address_rejected")
    return validated


def is_safe_artist_source_url(url: object) -> bool:
    """Return whether a provenance page is safe to open after a user action."""
    try:
        validated = _validate_url_syntax(url, PUBLIC_SOURCE_HOSTS)
    except UnsafeArtistImageUrlError:
        return False
    parsed = urlsplit(validated)
    host = (parsed.hostname or "").casefold()
    path = parsed.path
    if host == "musicbrainz.org":
        return bool(re.fullmatch(r"/artist/[0-9a-fA-F-]{36}", path))
    if host == "www.wikidata.org":
        return bool(re.fullmatch(r"/wiki/Q[1-9][0-9]*", path))
    if host == "en.wikipedia.org":
        return path.startswith("/wiki/") and len(path) > len("/wiki/")
    if host == "commons.wikimedia.org":
        return path.startswith("/wiki/File:") and len(path) > len("/wiki/File:")
    if host in DISCOGS_SOURCE_HOSTS:
        return bool(re.fullmatch(r"/artist/[1-9]\d{0,17}(?:-[^/?#]+)?/?", path))
    return False


def _safe_image_provenance_url(url: object) -> str | None:
    try:
        return _validate_url_syntax(url, PUBLIC_IMAGE_HOSTS)
    except UnsafeArtistImageUrlError:
        return None


def validate_image_payload(
    payload: bytes,
    content_type: str,
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
    max_pixels: int = MAX_IMAGE_PIXELS,
) -> ValidatedImage:
    """Validate encoded size, MIME, actual format, dimensions, and decodability."""
    mime = str(content_type or "").split(";", 1)[0].strip().casefold()
    format_info = IMAGE_CONTENT_TYPES.get(mime)
    if format_info is None:
        raise ArtistImageContentError("unsupported_image_type")
    if not payload or len(payload) > max_bytes:
        raise ArtistImageContentError("image_size_rejected")

    byte_array = QByteArray(payload)
    buffer = QBuffer()
    buffer.setData(byte_array)
    if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
        raise ArtistImageContentError("image_decode_failed")
    reader = QImageReader(buffer)
    reader.setDecideFormatFromContent(True)
    size = reader.size()
    if not size.isValid() or size.width() <= 0 or size.height() <= 0:
        raise ArtistImageContentError("image_dimensions_invalid")
    if size.width() * size.height() > max_pixels:
        raise ArtistImageContentError("image_dimensions_rejected")
    detected = bytes(reader.format()).decode("ascii", errors="ignore").casefold()
    extension, accepted_formats = format_info
    if detected not in accepted_formats:
        raise ArtistImageContentError("image_type_mismatch")
    image = reader.read()
    buffer.close()
    if image.isNull():
        raise ArtistImageContentError("image_decode_failed")
    return ValidatedImage(payload, mime, extension, image.width(), image.height())


def validate_new_portrait_quality(image: ValidatedImage) -> ValidatedImage:
    """Reject newly fetched thumbnail-scale or unusably shaped portraits."""

    if (
        image.width < MIN_NEW_PORTRAIT_DIMENSION
        or image.height < MIN_NEW_PORTRAIT_DIMENSION
    ):
        raise ArtistImageContentError("portrait_dimensions_too_small")
    aspect_ratio = image.width / image.height
    if not MIN_PORTRAIT_ASPECT_RATIO <= aspect_ratio <= MAX_PORTRAIT_ASPECT_RATIO:
        raise ArtistImageContentError("portrait_aspect_ratio_rejected")
    return image


class SafeArtistImageTransport:
    """Small requests transport with strict public-destination and body limits."""

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        resolver: Callable[..., Sequence[Any]] = socket.getaddrinfo,
        allowed_hosts: frozenset[str] = PUBLIC_API_HOSTS,
    ) -> None:
        self.session = session
        if self.session is not None:
            self.session.trust_env = False
        self.resolver = resolver
        self.allowed_hosts = allowed_hosts

    def _network_session(self) -> requests.Session:
        if not runtime_policy_for().allows_provider_construction(token_backed=False):
            raise ArtistImageUnavailableError("provider_work_deferred")
        if self.session is None:
            import requests

            self.session = requests.Session()
            self.session.trust_env = False
        return self.session

    def _read_limited(self, response: Any, maximum: int) -> bytes:
        length = response.headers.get("Content-Length")
        if length:
            try:
                parsed_length = int(length)
                if parsed_length < 0:
                    raise ArtistImageContentError("invalid_content_length")
                if parsed_length > maximum:
                    raise ArtistImageContentError("response_too_large")
            except ValueError as exc:
                raise ArtistImageContentError("invalid_content_length") from exc
        body = bytearray()
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if chunk:
                body.extend(chunk)
                if len(body) > maximum:
                    raise ArtistImageContentError("response_too_large")
        return bytes(body)

    def _request(self, url: str, *, params: Mapping[str, Any] | None = None) -> Any:
        # Policy must be checked before request preparation or URL validation
        # can construct a transport or reach DNS.
        session = self._network_session()
        import requests

        request = requests.Request(
            "GET",
            url,
            params=params,
            headers={
                "User-Agent": ARTIST_IMAGE_USER_AGENT,
                "Accept": "application/json, image/jpeg, image/png, image/webp",
            },
        )
        prepared = session.prepare_request(request)
        current_url = str(prepared.url)

        for redirect_count in range(MAX_REDIRECTS + 1):
            current_url = validate_public_url(
                current_url,
                allowed_hosts=self.allowed_hosts,
                resolver=self.resolver,
            )
            prepared.url = current_url
            try:
                response = session.send(
                    prepared,
                    allow_redirects=False,
                    stream=True,
                    timeout=(CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS),
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                raise ArtistImageTemporaryError("network_unavailable") from exc
            except requests.RequestException as exc:
                raise ArtistImageUnavailableError("request_failed") from exc

            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location", "")
                response.close()
                if redirect_count >= MAX_REDIRECTS or not location:
                    raise ArtistImageUnavailableError("redirect_rejected")
                current_url = urljoin(current_url, location)
                prepared = session.prepare_request(
                    requests.Request(
                        "GET",
                        current_url,
                        headers=dict(request.headers or {}),
                    )
                )
                continue

            if response.status_code == 429 or 500 <= response.status_code <= 599:
                response.close()
                raise ArtistImageTemporaryError(f"http_{response.status_code}")
            if not 200 <= response.status_code <= 299:
                response.close()
                raise ArtistImageUnavailableError(f"http_{response.status_code}")
            return response

        raise ArtistImageUnavailableError("redirect_rejected")

    def get_json(self, url: str, *, params: Mapping[str, Any] | None = None) -> Any:
        response = self._request(url, params=params)
        try:
            mime = response.headers.get("Content-Type", "").split(";", 1)[0].casefold()
            if mime != "application/json" and not mime.endswith("+json"):
                raise ArtistImageContentError("json_content_type_rejected")
            body = self._read_limited(response, MAX_JSON_BYTES)
            try:
                return json.loads(body.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise ArtistImageContentError("invalid_json") from exc
        finally:
            response.close()

    def get_image(self, url: str) -> ValidatedImage:
        response = self._request(url)
        try:
            content_type = response.headers.get("Content-Type", "")
            body = self._read_limited(response, MAX_IMAGE_BYTES)
            return validate_image_payload(body, content_type)
        finally:
            response.close()


class _RateLimiter:
    def __init__(self, minimum_interval_seconds: float) -> None:
        self.minimum_interval_seconds = max(0.0, minimum_interval_seconds)
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self, cancel_event: threading.Event | None = None) -> None:
        with self._lock:
            now = time.monotonic()
            delay = max(0.0, self._next_allowed - now)
            self._next_allowed = max(now, self._next_allowed) + self.minimum_interval_seconds
        if delay:
            if cancel_event is not None and cancel_event.wait(delay):
                raise CancelledError()
            time.sleep(0 if cancel_event is not None else delay)


class MusicBrainzWikimediaProvider:
    """No-key provider using MusicBrainz identity and Wikimedia APIs."""

    def __init__(
        self,
        transport: SafeArtistImageTransport | None = None,
        *,
        allow_direct_fallback: bool = True,
    ) -> None:
        self.transport = transport or SafeArtistImageTransport()
        self._musicbrainz_rate = _RateLimiter(1.05)
        self.allow_direct_fallback = bool(allow_direct_fallback)

    @staticmethod
    def _cancelled(cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()

    def _musicbrainz_json(
        self,
        url: str,
        params: Mapping[str, Any],
        cancel_event: threading.Event | None,
    ) -> Any:
        self._cancelled(cancel_event)
        self._musicbrainz_rate.wait(cancel_event)
        return self.transport.get_json(url, params=params)

    @staticmethod
    def _relation_targets(payload: Mapping[str, Any]) -> tuple[str | None, str | None]:
        wikidata_ids: set[str] = set()
        wikipedia_titles: set[str] = set()
        for relation in payload.get("relations", []) or []:
            if not isinstance(relation, Mapping):
                continue
            resource = str((relation.get("url") or {}).get("resource") or "")
            relation_type = str(relation.get("type") or "").casefold()
            try:
                parsed = urlsplit(resource)
            except ValueError:
                continue
            host = (parsed.hostname or "").rstrip(".").casefold()
            if relation_type == "wikidata" and host == "www.wikidata.org":
                candidate = parsed.path.rsplit("/", 1)[-1]
                if _WIKIDATA_ID_RE.fullmatch(candidate):
                    wikidata_ids.add(candidate)
            elif relation_type == "wikipedia" and host == "en.wikipedia.org":
                prefix = "/wiki/"
                if parsed.path.startswith(prefix) and len(parsed.path) > len(prefix):
                    wikipedia_titles.add(parsed.path[len(prefix) :])
        wikidata_id = next(iter(wikidata_ids)) if len(wikidata_ids) == 1 else None
        wikipedia_title = (
            next(iter(wikipedia_titles)) if len(wikipedia_titles) == 1 else None
        )
        return wikidata_id, wikipedia_title

    @staticmethod
    def _wikidata_claim_values(
        entity: Mapping[str, Any], property_id: str
    ) -> set[str]:
        values: set[str] = set()
        claim_groups = entity.get("claims") or {}
        if not isinstance(claim_groups, Mapping):
            return values
        claims = claim_groups.get(property_id) or []
        for claim in claims:
            if not isinstance(claim, Mapping):
                continue
            mainsnak = claim.get("mainsnak") or {}
            if not isinstance(mainsnak, Mapping):
                continue
            datavalue = mainsnak.get("datavalue") or {}
            if not isinstance(datavalue, Mapping):
                continue
            value = datavalue.get("value")
            if isinstance(value, (str, int)):
                text = str(value).strip()
                if text:
                    values.add(text)
        return values

    @classmethod
    def _wikidata_entity_matches_provider(
        cls,
        entity: Mapping[str, Any],
        *,
        musicbrainz_artist_id: str | None,
        discogs_artist_id: str | None,
    ) -> bool:
        # MusicBrainz is authoritative in this provider. Discogs remains a
        # useful strict disambiguator when no MusicBrainz identity is known.
        if musicbrainz_artist_id:
            expected = musicbrainz_artist_id.casefold()
            return expected in {
                value.casefold()
                for value in cls._wikidata_claim_values(entity, "P434")
            }
        if discogs_artist_id:
            return discogs_artist_id in cls._wikidata_claim_values(entity, "P1953")
        return True

    @staticmethod
    def _wikidata_image_filename(entity: Mapping[str, Any]) -> str | None:
        claim_groups = entity.get("claims") or {}
        if not isinstance(claim_groups, Mapping):
            return None
        claims = claim_groups.get("P18") or []
        for claim in claims:
            if not isinstance(claim, Mapping):
                continue
            mainsnak = claim.get("mainsnak") or {}
            if not isinstance(mainsnak, Mapping):
                continue
            datavalue = mainsnak.get("datavalue") or {}
            if not isinstance(datavalue, Mapping):
                continue
            filename = str(datavalue.get("value") or "").strip()
            if filename:
                return filename
        return None

    def _commons_image(
        self,
        filename: str,
        cancel_event: threading.Event | None,
    ) -> tuple[ValidatedImage, str, str] | None:
        self._cancelled(cancel_event)
        payload = self.transport.get_json(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "prop": "imageinfo",
                "iiprop": "url|mime",
                "iiurlwidth": "640",
                "titles": f"File:{filename}",
            },
        )
        pages = ((payload or {}).get("query") or {}).get("pages") or []
        if not pages or not isinstance(pages[0], Mapping):
            return None
        image_info = pages[0].get("imageinfo") or []
        if not image_info or not isinstance(image_info[0], Mapping):
            return None
        info = image_info[0]
        image_url = str(info.get("thumburl") or info.get("url") or "")
        if not image_url:
            return None
        validated = validate_new_portrait_quality(self.transport.get_image(image_url))
        source = str(info.get("descriptionurl") or "")
        if not is_safe_artist_source_url(source):
            source = "https://commons.wikimedia.org/wiki/File:" + quote(filename, safe="_()-.~")
        return validated, source, image_url

    def _wikidata_image(
        self,
        wikidata_id: str,
        cancel_event: threading.Event | None,
    ) -> tuple[ValidatedImage, str, str] | None:
        self._cancelled(cancel_event)
        payload = self.transport.get_json(
            "https://www.wikidata.org/w/api.php",
            params={
                "action": "wbgetentities",
                "format": "json",
                "ids": wikidata_id,
                "props": "claims",
            },
        )
        entity = ((payload or {}).get("entities") or {}).get(wikidata_id) or {}
        if not isinstance(entity, Mapping):
            return None
        filename = self._wikidata_image_filename(entity)
        if filename:
            return self._commons_image(filename, cancel_event)
        return None

    def _wikipedia_image(
        self,
        page_title: str,
        cancel_event: threading.Event | None,
        *,
        expected_identity: ArtistIdentity | None = None,
        expected_wikidata_id: str | None = None,
        musicbrainz_artist_id: str | None = None,
        discogs_artist_id: str | None = None,
    ) -> tuple[ValidatedImage, str, str] | None:
        self._cancelled(cancel_event)
        payload = self.transport.get_json(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "prop": "pageimages|info|pageprops",
                "piprop": "thumbnail|original",
                "pithumbsize": "640",
                "inprop": "url",
                "titles": page_title.replace("_", " "),
            },
        )
        pages = ((payload or {}).get("query") or {}).get("pages") or []
        if not pages or not isinstance(pages[0], Mapping):
            return None
        page = pages[0]
        if expected_identity is not None:
            pageprops = page.get("pageprops") or {}
            if not isinstance(pageprops, Mapping):
                return None
            if (
                "missing" in page
                or "invalid" in page
                or normalize_artist_identity(page.get("title"))
                != expected_identity.normalized_key
                or "disambiguation" in pageprops
            ):
                return None
            wikidata_id = str(pageprops.get("wikibase_item") or "").strip()
            if expected_wikidata_id:
                if wikidata_id != expected_wikidata_id:
                    return None
            elif musicbrainz_artist_id or discogs_artist_id:
                if not _WIKIDATA_ID_RE.fullmatch(wikidata_id):
                    return None
                entity_payload = self.transport.get_json(
                    "https://www.wikidata.org/w/api.php",
                    params={
                        "action": "wbgetentities",
                        "format": "json",
                        "ids": wikidata_id,
                        "props": "claims",
                    },
                )
                entity = (
                    ((entity_payload or {}).get("entities") or {}).get(wikidata_id)
                    or {}
                )
                if not isinstance(entity, Mapping) or not self._wikidata_entity_matches_provider(
                    entity,
                    musicbrainz_artist_id=musicbrainz_artist_id,
                    discogs_artist_id=discogs_artist_id,
                ):
                    return None
        image_url = str(
            (page.get("thumbnail") or {}).get("source")
            or (page.get("original") or {}).get("source")
            or ""
        )
        if not image_url:
            return None
        validated = validate_new_portrait_quality(self.transport.get_image(image_url))
        source = str(page.get("fullurl") or "")
        if not is_safe_artist_source_url(source):
            source = "https://en.wikipedia.org/wiki/" + quote(page_title, safe="_()-.~")
        return validated, source, image_url

    def _direct_wikimedia_image(
        self,
        identity: ArtistIdentity,
        cancel_event: threading.Event | None,
        *,
        musicbrainz_artist_id: str | None,
    ) -> tuple[ValidatedImage, str, str] | None:
        """Resolve only an exact canonical label with provider-ID confirmation."""

        self._cancelled(cancel_event)
        search = self.transport.get_json(
            "https://www.wikidata.org/w/api.php",
            params={
                "action": "wbsearchentities",
                "format": "json",
                "language": "en",
                "uselang": "en",
                "type": "item",
                "limit": "5",
                "search": identity.display_name,
            },
        )
        exact_ids: set[str] = set()
        search_results = (
            (search or {}).get("search") if isinstance(search, Mapping) else ()
        ) or ()
        for candidate in search_results:
            if not isinstance(candidate, Mapping):
                continue
            wikidata_id = str(candidate.get("id") or "").strip()
            label = _display_artist_name(candidate.get("label"))
            if (
                _WIKIDATA_ID_RE.fullmatch(wikidata_id)
                and normalize_artist_identity(label) == identity.normalized_key
            ):
                exact_ids.add(wikidata_id)

        chosen_id: str | None = None
        chosen_entity: Mapping[str, Any] | None = None
        if exact_ids:
            entities_payload = self.transport.get_json(
                "https://www.wikidata.org/w/api.php",
                params={
                    "action": "wbgetentities",
                    "format": "json",
                    "ids": "|".join(sorted(exact_ids)),
                    "props": "claims|sitelinks",
                },
            )
            entities = (
                (entities_payload or {}).get("entities")
                if isinstance(entities_payload, Mapping)
                else {}
            ) or {}
            if not isinstance(entities, Mapping):
                return None
            matches: list[tuple[str, Mapping[str, Any]]] = []
            for wikidata_id in sorted(exact_ids):
                entity = entities.get(wikidata_id) or {}
                if isinstance(entity, Mapping) and self._wikidata_entity_matches_provider(
                    entity,
                    musicbrainz_artist_id=musicbrainz_artist_id,
                    discogs_artist_id=identity.discogs_artist_id,
                ):
                    matches.append((wikidata_id, entity))
            # A provider-free lookup is safe only when the exact label itself
            # has one result. Provider-backed identities may disambiguate an
            # otherwise duplicated label, but still require one unique match.
            if len(matches) != 1 or (
                not musicbrainz_artist_id
                and not identity.discogs_artist_id
                and len(exact_ids) != 1
            ):
                return None
            chosen_id, chosen_entity = matches[0]

            filename = self._wikidata_image_filename(chosen_entity)
            if filename:
                resolved = self._commons_image(filename, cancel_event)
                if resolved is not None:
                    return resolved

            enwiki = (chosen_entity.get("sitelinks") or {}).get("enwiki") or {}
            title = _display_artist_name(enwiki.get("title"))
            if title and normalize_artist_identity(title) == identity.normalized_key:
                resolved = self._wikipedia_image(
                    title,
                    cancel_event,
                    expected_identity=identity,
                    expected_wikidata_id=chosen_id,
                )
                if resolved is not None:
                    return resolved

        # If Wikidata returned an exact but conflicting identity, do not let a
        # name-only Wikipedia query bypass that conflict.
        if exact_ids and chosen_entity is None:
            return None
        return self._wikipedia_image(
            identity.display_name,
            cancel_event,
            expected_identity=identity,
            musicbrainz_artist_id=musicbrainz_artist_id,
            discogs_artist_id=identity.discogs_artist_id,
        )

    def resolve(
        self,
        identity: ArtistIdentity,
        cancel_event: threading.Event | None = None,
    ) -> ArtistImageResult:
        if not identity.normalized_key:
            return ArtistImageResult(ArtistImageStatus.NO_MATCH, identity)
        try:
            validated_musicbrainz_id = (
                identity.musicbrainz_artist_id
                if identity.musicbrainz_artist_id
                and _MUSICBRAINZ_ID_RE.fullmatch(identity.musicbrainz_artist_id)
                else None
            )
            if validated_musicbrainz_id:
                match = MusicBrainzMatch(
                    validated_musicbrainz_id,
                    identity.display_name,
                    100,
                )
            else:
                escaped_name = identity.display_name.replace("\\", "\\\\").replace('"', '\\"')
                search = self._musicbrainz_json(
                    "https://musicbrainz.org/ws/2/artist/",
                    {"query": f'artist:"{escaped_name}"', "limit": "5", "fmt": "json"},
                    cancel_event,
                )
                candidates = (search or {}).get("artists") or []
                status, match = choose_musicbrainz_artist(candidates, identity)
                if match is None:
                    return ArtistImageResult(status, identity)

            details = self._musicbrainz_json(
                f"https://musicbrainz.org/ws/2/artist/{match.artist_id}",
                {"inc": "url-rels", "fmt": "json"},
                cancel_event,
            )
            wikidata_id, wikipedia_title = self._relation_targets(details or {})
            resolved: tuple[ValidatedImage, str, str] | None = None
            if wikidata_id:
                resolved = self._wikidata_image(wikidata_id, cancel_event)
            if resolved is None and wikipedia_title:
                resolved = self._wikipedia_image(wikipedia_title, cancel_event)
            if resolved is None and self.allow_direct_fallback:
                resolved = self._direct_wikimedia_image(
                    identity,
                    cancel_event,
                    musicbrainz_artist_id=match.artist_id,
                )
            if resolved is None:
                return ArtistImageResult(
                    ArtistImageStatus.NO_MATCH,
                    identity,
                    matched_artist_name=match.name,
                    musicbrainz_artist_id=match.artist_id,
                    match_score=match.score,
                )

            image, source_page, image_url = resolved
            return ArtistImageResult(
                ArtistImageStatus.RESOLVED,
                identity,
                matched_artist_name=match.name,
                musicbrainz_artist_id=match.artist_id,
                match_score=match.score,
                image_provider="Wikimedia Commons",
                source_page_url=source_page,
                image_url=image_url,
                content_type=image.content_type,
                width=image.width,
                height=image.height,
                portrait_kind="musicbrainz_wikimedia",
                image_bytes=image.payload,
            )
        except CancelledError:
            raise
        except ArtistImageTemporaryError as exc:
            return ArtistImageResult(
                ArtistImageStatus.TEMPORARY_ERROR,
                identity,
                error_code=_safe_error_code(exc),
            )
        except (ArtistImageUnavailableError, ArtistImageContentError, UnsafeArtistImageUrlError) as exc:
            return ArtistImageResult(
                ArtistImageStatus.UNAVAILABLE,
                identity,
                error_code=_safe_error_code(exc),
            )
        except Exception:
            return ArtistImageResult(
                ArtistImageStatus.TEMPORARY_ERROR,
                identity,
                error_code="provider_error",
            )


class StrictDirectWikimediaProvider(MusicBrainzWikimediaProvider):
    """Exact-name Wikimedia fallback that performs no MusicBrainz search."""

    def __init__(self, transport: SafeArtistImageTransport | None = None) -> None:
        super().__init__(transport, allow_direct_fallback=True)

    def resolve(
        self,
        identity: ArtistIdentity,
        cancel_event: threading.Event | None = None,
    ) -> ArtistImageResult:
        if not identity.normalized_key:
            return ArtistImageResult(ArtistImageStatus.NO_MATCH, identity)
        try:
            resolved = self._direct_wikimedia_image(
                identity,
                cancel_event,
                musicbrainz_artist_id=identity.musicbrainz_artist_id,
            )
            if resolved is None:
                return ArtistImageResult(ArtistImageStatus.NO_MATCH, identity)
            image, source_page, image_url = resolved
            return ArtistImageResult(
                ArtistImageStatus.RESOLVED,
                identity,
                matched_artist_name=identity.display_name,
                musicbrainz_artist_id=identity.musicbrainz_artist_id,
                discogs_artist_id=identity.discogs_artist_id,
                match_score=100,
                image_provider="Wikimedia Commons",
                source_page_url=source_page,
                image_url=image_url,
                content_type=image.content_type,
                width=image.width,
                height=image.height,
                portrait_kind="direct_wikimedia",
                image_bytes=image.payload,
            )
        except CancelledError:
            raise
        except ArtistImageTemporaryError as exc:
            return ArtistImageResult(
                ArtistImageStatus.TEMPORARY_ERROR,
                identity,
                error_code=_safe_error_code(exc),
            )
        except (
            ArtistImageUnavailableError,
            ArtistImageContentError,
            UnsafeArtistImageUrlError,
        ) as exc:
            return ArtistImageResult(
                ArtistImageStatus.UNAVAILABLE,
                identity,
                error_code=_safe_error_code(exc),
            )
        except Exception:
            return ArtistImageResult(
                ArtistImageStatus.TEMPORARY_ERROR,
                identity,
                error_code="provider_error",
            )


class DiscogsArtistImageProvider:
    """Private-token Discogs artist portrait provider.

    Catalogue responses remain in the existing provider's bounded in-memory
    cache. Only a validated artist image is returned to ``ArtistImageCache``;
    release artwork and raw JSON are never persisted here.
    """

    def __init__(
        self,
        token: object = None,
        *,
        catalogue_provider: object | None = None,
        transport: SafeArtistImageTransport | None = None,
    ) -> None:
        if catalogue_provider is None:
            from .providers.discogs import DiscogsProvider

            catalogue_provider = DiscogsProvider(token=token)
        self.catalogue_provider = catalogue_provider
        self.transport = transport or SafeArtistImageTransport(
            allowed_hosts=DISCOGS_IMAGE_HOSTS
        )

    @staticmethod
    def _clean_discogs_name(value: object) -> str:
        name = _display_artist_name(value)
        return re.sub(r"\s+\([1-9]\d*\)\s*$", "", name).strip()

    def _resolve_artist_id(
        self,
        identity: ArtistIdentity,
        cancel_event: threading.Event | None,
    ) -> str | None:
        if identity.discogs_artist_id:
            return identity.discogs_artist_id
        from .providers import ProviderQuery

        results = self.catalogue_provider.search_artists(
            ProviderQuery(title=identity.display_name, artist=identity.display_name),
            max_pages=1,
            max_results=10,
            cancel_event=cancel_event,
        )
        candidates: set[str] = set()
        for result in results:
            if not isinstance(result, Mapping):
                continue
            candidate_id = str(result.get("id") or "").strip()
            candidate_name = self._clean_discogs_name(
                result.get("title") or result.get("name")
            )
            if (
                re.fullmatch(r"[1-9]\d{0,17}", candidate_id)
                and normalize_artist_identity(candidate_name) == identity.normalized_key
            ):
                candidates.add(candidate_id)
        return next(iter(candidates)) if len(candidates) == 1 else None

    @staticmethod
    def _looks_like_placeholder(url: str) -> bool:
        lowered = url.casefold()
        return any(
            marker in lowered
            for marker in (
                "placeholder",
                "noimage",
                "no-image",
                "default-avatar",
                "spacer.gif",
                "discogs-logo",
            )
        )

    @classmethod
    def _artist_image_candidates(cls, payload: Mapping[str, Any]) -> tuple[str, ...]:
        values = payload.get("images") or ()
        if not isinstance(values, Sequence) or isinstance(
            values, (str, bytes, bytearray)
        ):
            return ()
        ranked: list[tuple[int, int, int, int, int, str]] = []
        seen: set[str] = set()
        for order, value in enumerate(values):
            if not isinstance(value, Mapping):
                continue
            image_type = str(value.get("type") or "").strip().casefold()
            if image_type not in {"primary", "secondary"}:
                continue
            try:
                width = int(value.get("width") or 0)
                height = int(value.get("height") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if width < 0 or height < 0 or (
                width and height and width * height > MAX_IMAGE_PIXELS
            ):
                continue
            if width and height:
                aspect_ratio = width / height
                if (
                    width < MIN_NEW_PORTRAIT_DIMENSION
                    or height < MIN_NEW_PORTRAIT_DIMENSION
                    or not MIN_PORTRAIT_ASPECT_RATIO
                    <= aspect_ratio
                    <= MAX_PORTRAIT_ASPECT_RATIO
                ):
                    # In particular, never promote a declared 150-pixel
                    # thumbnail to a resolved portrait.
                    continue
            for source_rank, field_name in enumerate(
                ("uri", "resource_url", "original", "image_url", "url")
            ):
                image_url = str(value.get(field_name) or "").strip()
                if (
                    not image_url
                    or image_url in seen
                    or cls._looks_like_placeholder(image_url)
                ):
                    continue
                seen.add(image_url)
                ranked.append(
                    (
                        0 if image_type == "primary" else 1,
                        source_rank,
                        -min(width, height),
                        -(width * height),
                        order,
                        image_url,
                    )
                )
            # ``uri150`` is intentionally diagnostic-only and is never
            # returned as an automatically accepted candidate.
        return tuple(candidate[-1] for candidate in sorted(ranked))

    @classmethod
    def _artist_image(cls, payload: Mapping[str, Any]) -> str | None:
        candidates = cls._artist_image_candidates(payload)
        return candidates[0] if candidates else None

    def resolve(
        self,
        identity: ArtistIdentity,
        cancel_event: threading.Event | None = None,
    ) -> ArtistImageResult:
        if not identity.normalized_key:
            return ArtistImageResult(ArtistImageStatus.NO_MATCH, identity)
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError()
            artist_id = self._resolve_artist_id(identity, cancel_event)
            if not artist_id:
                return ArtistImageResult(ArtistImageStatus.NO_MATCH, identity)
            payload = self.catalogue_provider.get_artist(
                artist_id, cancel_event=cancel_event
            )
            if not isinstance(payload, Mapping):
                return ArtistImageResult(ArtistImageStatus.UNAVAILABLE, identity)
            matched_name = self._clean_discogs_name(payload.get("name"))
            if normalize_artist_identity(matched_name) != identity.normalized_key:
                return ArtistImageResult(ArtistImageStatus.AMBIGUOUS, identity)
            image_candidates = self._artist_image_candidates(payload)
            if not image_candidates:
                return ArtistImageResult(
                    ArtistImageStatus.NO_MATCH,
                    identity,
                    matched_artist_name=matched_name,
                    discogs_artist_id=artist_id,
                    match_score=100,
                )
            validated: ValidatedImage | None = None
            image_url: str | None = None
            for candidate_url in image_candidates:
                try:
                    candidate = validate_new_portrait_quality(
                        self.transport.get_image(candidate_url)
                    )
                except (
                    ArtistImageContentError,
                    ArtistImageUnavailableError,
                    UnsafeArtistImageUrlError,
                ):
                    continue
                validated = candidate
                image_url = candidate_url
                break
            if validated is None or image_url is None:
                return ArtistImageResult(
                    ArtistImageStatus.NO_MATCH,
                    identity,
                    matched_artist_name=matched_name,
                    discogs_artist_id=artist_id,
                    match_score=100,
                    error_code="discogs_portrait_quality_rejected",
                )
            source_page = f"https://www.discogs.com/artist/{artist_id}"
            return ArtistImageResult(
                ArtistImageStatus.RESOLVED,
                identity,
                matched_artist_name=matched_name,
                discogs_artist_id=artist_id,
                match_score=100,
                image_provider="Discogs",
                attribution_text="Data provided by Discogs",
                source_page_url=source_page,
                image_url=image_url,
                content_type=validated.content_type,
                width=validated.width,
                height=validated.height,
                portrait_kind="discogs",
                image_bytes=validated.payload,
            )
        except CancelledError:
            raise
        except ArtistImageTemporaryError as exc:
            return ArtistImageResult(
                ArtistImageStatus.TEMPORARY_ERROR,
                identity,
                error_code=_safe_error_code(exc),
            )
        except (ArtistImageUnavailableError, ArtistImageContentError, UnsafeArtistImageUrlError) as exc:
            return ArtistImageResult(
                ArtistImageStatus.UNAVAILABLE,
                identity,
                error_code=_safe_error_code(exc),
            )
        except Exception as exc:
            # Discogs provider exceptions are deliberately sanitized at their
            # boundary. Never reflect tokens, URLs, or response content here.
            code = str(exc).strip().casefold()
            status = (
                ArtistImageStatus.TEMPORARY_ERROR
                if any(value in code for value in ("unavailable", "rate_limited", "cancelled"))
                else ArtistImageStatus.UNAVAILABLE
            )
            return ArtistImageResult(status, identity, error_code="discogs_artist_image_failed")


class ChainedArtistImageProvider:
    """Try ordered portrait providers until one resolves a validated image."""

    def __init__(self, providers: Sequence[ArtistImageProvider]) -> None:
        self.providers = tuple(providers)

    def resolve(
        self,
        identity: ArtistIdentity,
        cancel_event: threading.Event | None = None,
    ) -> ArtistImageResult:
        last = ArtistImageResult(ArtistImageStatus.NO_MATCH, identity)
        retryable: ArtistImageResult | None = None
        for provider in self.providers:
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError()
            result = provider.resolve(identity, cancel_event)
            if result.status is ArtistImageStatus.RESOLVED:
                return result
            if result.status is ArtistImageStatus.TEMPORARY_ERROR:
                retryable = result
            last = result
        # A later definitive no-match must not turn a transient upstream
        # failure into a long-lived negative cache entry.
        return retryable or last


class SyntheticArtistImageProvider:
    """Deterministic no-network provider for explicitly isolated tests/review."""

    def __init__(self, delay_seconds: float = 0.0) -> None:
        self.delay_seconds = max(0.0, delay_seconds)
        self.calls: list[str] = []

    @staticmethod
    def _portrait(identity: ArtistIdentity) -> bytes:
        digest = hashlib.sha256(identity.normalized_key.encode("utf-8")).digest()
        image = QImage(512, 512, QImage.Format.Format_ARGB32)
        image.fill(QColor(16 + digest[0] % 20, 25 + digest[1] % 22, 30 + digest[2] % 25))
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        gradient = QLinearGradient(0, 0, 512, 512)
        gradient.setColorAt(0, QColor(32, 203, 118, 220))
        gradient.setColorAt(1, QColor(36 + digest[3] % 60, 74, 98 + digest[4] % 60, 220))
        painter.setBrush(gradient)
        painter.setPen(QColor(255, 255, 255, 45))
        painter.drawEllipse(142, 72, 228, 228)
        painter.drawRoundedRect(82, 298, 348, 250, 120, 120)
        painter.setBrush(QColor(255, 255, 255, 34))
        painter.setPen(QColor(255, 255, 255, 28))
        painter.drawEllipse(40 + digest[5] % 80, 36 + digest[6] % 70, 72, 72)
        painter.end()
        payload = QByteArray()
        buffer = QBuffer(payload)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(buffer, "PNG"):
            raise ArtistImageContentError("synthetic_image_failed")
        buffer.close()
        return bytes(payload)

    def resolve(
        self,
        identity: ArtistIdentity,
        cancel_event: threading.Event | None = None,
    ) -> ArtistImageResult:
        self.calls.append(identity.normalized_key)
        if self.delay_seconds and cancel_event is not None:
            if cancel_event.wait(self.delay_seconds):
                raise CancelledError()
        elif self.delay_seconds:
            time.sleep(self.delay_seconds)
        key = identity.normalized_key
        if "ambiguous" in key:
            return ArtistImageResult(ArtistImageStatus.AMBIGUOUS, identity)
        if "no match" in key or "unknown" in key:
            return ArtistImageResult(ArtistImageStatus.NO_MATCH, identity)
        if "temporary" in key:
            return ArtistImageResult(
                ArtistImageStatus.TEMPORARY_ERROR,
                identity,
                error_code="synthetic_temporary",
            )
        if "corrupt" in key:
            return ArtistImageResult(
                ArtistImageStatus.RESOLVED,
                identity,
                matched_artist_name=identity.display_name,
                match_score=100,
                image_provider="Synthetic review provider",
                content_type="image/png",
                image_bytes=b"not-an-image",
            )
        return ArtistImageResult(
            ArtistImageStatus.RESOLVED,
            identity,
            matched_artist_name=identity.display_name,
            musicbrainz_artist_id=None,
            match_score=100,
            image_provider="Synthetic review provider",
            content_type="image/png",
            image_bytes=self._portrait(identity),
        )


def create_artist_image_provider(
    *,
    runtime_policy: RuntimePolicy | None = None,
) -> ArtistImageProvider:
    """Create production provider unless an explicit isolated review requests fake data."""
    record_provider_factory_invocation()
    policy = runtime_policy or RuntimePolicy.from_environment()
    if not policy.provider_construction_allowed:
        # Check policy before interpreting a requested mode, constructing a
        # transport, or reading the private Discogs token.
        return DisabledArtistImageProvider()
    requested = os.environ.get("MUSIC_VAULT_ARTIST_IMAGE_PROVIDER", "").strip().casefold()
    if requested in {"synthetic", "fake"}:
        if not (
            os.environ.get("MUSIC_VAULT_UI_REVIEW", "").strip()
            and os.environ.get("MUSIC_VAULT_PROJECT_ROOT", "").strip()
        ):
            raise RuntimeError("Synthetic artist provider requires isolated UI review mode.")
        return SyntheticArtistImageProvider()
    if requested not in {"", "production", "public"}:
        raise RuntimeError("Unknown artist-image provider mode.")
    public_transport = SafeArtistImageTransport()
    linked_wikimedia = MusicBrainzWikimediaProvider(
        public_transport,
        allow_direct_fallback=False,
    )
    direct_wikimedia = StrictDirectWikimediaProvider(public_transport)
    from .intelligence_settings import DiscogsTokenStore

    token = DiscogsTokenStore().read()
    if not token:
        return ChainedArtistImageProvider((linked_wikimedia, direct_wikimedia))
    return ChainedArtistImageProvider(
        (
            linked_wikimedia,
            DiscogsArtistImageProvider(token=token),
            direct_wikimedia,
        )
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class ArtistImageCache:
    """Versioned runtime cache with atomic metadata and content-addressed files."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.root = Path(root) if root is not None else artist_images_dir()
        # Resolving before checking for redirects would erase the boundary.
        self.root = self.root.expanduser().absolute()
        self.files_dir = self.root / "files"
        self.index_path = self.root / "index.json"
        self._index_digest: bytes | None = None
        self._index_unreadable = False
        self.clock = clock
        self._lock = threading.RLock()
        self._manifest: dict[str, Any] | None = None
        self._clear_epoch = 0
        self._revisions: dict[str, int] = {}
        self._identity_epochs: dict[str, int] = {}

    @staticmethod
    def _entry_key(identity: ArtistIdentity) -> str:
        return hashlib.sha256(identity.cache_identity.encode("utf-8")).hexdigest()

    @staticmethod
    def _identity_key(value: str) -> str:
        return hashlib.sha256(str(value).encode("utf-8")).hexdigest()

    @staticmethod
    def _legacy_entry_key(identity: ArtistIdentity) -> str:
        return hashlib.sha256(identity.normalized_key.encode("utf-8")).hexdigest()

    def _empty_manifest(self) -> dict[str, Any]:
        return {
            "schema_version": ARTIST_IMAGE_CACHE_SCHEMA_VERSION,
            "entries": {},
            "aliases": {},
        }

    def _index_bytes(self) -> bytes | None:
        state = _probe(self.index_path)
        if state == "missing" or (state == "offline" and _probe(self.root) == "missing"):
            return None
        if state != "available":
            # A never-created cache can have more than one missing parent.
            if state == "offline" and any(_probe(p) == "missing" for p in self.index_path.parents if p.name):
                return None
            raise OSError("portrait_cache_unavailable")
        with self.index_path.open("rb") as stream:
            raw = stream.read(MAX_PORTRAIT_INDEX_BYTES + 1)
        if len(raw) > MAX_PORTRAIT_INDEX_BYTES:
            raise OSError("portrait_index_limit")
        return raw

    @staticmethod
    def _valid_selection(record: object) -> bool:
        """A malformed pin or undo record is not consent to discard it."""
        if not isinstance(record, dict):
            return False
        for item in (record, record.get("previous_selection", {})):
            if not isinstance(item, dict):
                return False
            flags = ("pin_override", "pinned", "manual", "is_pinned", "is_manual", "selection_cleared")
            if any(not isinstance(item.get(flag, False), bool) for flag in flags):
                return False
            owners = item.get("protected_selection_keys", [])
            if not isinstance(owners, list) or not all(isinstance(owner, str) for owner in owners):
                return False
        return True

    def _load(self) -> dict[str, Any]:
        if self._manifest is not None:
            return self._manifest
        try:
            raw = self._index_bytes()
            loaded = self._empty_manifest() if raw is None else json.loads(raw.decode("utf-8"))
            if (not isinstance(loaded, dict)
                    or type(loaded.get("schema_version")) is not int
                    or loaded["schema_version"] != ARTIST_IMAGE_CACHE_SCHEMA_VERSION
                    or not isinstance(loaded.get("entries"), dict)
                    or not all(self._valid_selection(r) for r in loaded["entries"].values())
                    or not isinstance(loaded.setdefault("aliases", {}), dict)
                    or not all(isinstance(group, str) or (
                        isinstance(group, list) and all(isinstance(key, str) for key in group)
                    ) for group in loaded["aliases"].values())):
                raise ValueError("unsupported cache manifest")
            self._index_digest = None if raw is None else hashlib.sha256(raw).digest()
            self._index_unreadable = False
            self._manifest = loaded
        except (OSError, ValueError, RecursionError):
            # Never replace a damaged/unsupported manifest with a blank one.
            # It may still contain the only copy of a pin or undo history.
            self._index_unreadable = True
            self._manifest = self._empty_manifest()
        return self._manifest

    def _write_manifest(self, *, remove=()) -> None:
        manifest = self._load()
        if self._index_unreadable:
            raise OSError("portrait_index_unavailable")
        try:
            private_art_directory(self.root)
        except ArtworkError as exc:
            raise OSError("portrait_cache_unavailable") from exc
        lock = QLockFile(str(self.index_path.with_suffix(".lock")))
        if not lock.tryLock(300):
            raise OSError("portrait_index_busy")
        try:
            current = self._index_bytes()
            if (hashlib.sha256(current).digest() if current is not None else None) != self._index_digest:
                raise StalePortraitSelection("portrait_index_changed")
            body = (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
            if len(body) > MAX_PORTRAIT_INDEX_BYTES:
                raise OSError("portrait_index_limit")
            temporary = self.root / f".index-{uuid.uuid4().hex}.tmp"
            owned = temporary.open("xb")
            try:
                with owned as stream:
                    stream.write(body)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.index_path)
            finally:
                temporary.unlink(missing_ok=True)
            self._index_digest = hashlib.sha256(body).digest()
            if remove:
                retained = {path for record in manifest["entries"].values()
                            for path in self._record_files(record)}
                for path in set(remove) - retained:
                    # The manifest is already committed. Failure to delete
                    # redundant bytes must not resurrect discarded authority.
                    if path.parent == self.files_dir and _probe(path) == "available":
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pass
        finally:
            lock.unlock()

    def _safe_cached_path(self, relative_value: object) -> Path | None:
        text = str(relative_value or "").replace("\\", "/")
        if not re.fullmatch(r"files/[0-9a-f]{64}\.(jpg|png|webp)", text):
            return None
        path = self.root / text
        return path if _probe(path) == "available" else None

    def _read_portrait(self, path: Path, content_type: str) -> ValidatedImage:
        with path.open("rb") as stream:
            payload = stream.read(MAX_IMAGE_BYTES + 1)
        if len(payload) > MAX_IMAGE_BYTES:
            raise ArtistImageContentError("image_size_rejected")
        validated = validate_image_payload(payload, content_type)
        if hashlib.sha256(payload).hexdigest() != path.stem:
            # A different, well-formed image is not an owned corrupt cache
            # object. Never discard it as a side effect of browsing.
            raise OSError("portrait_content_changed")
        return validated

    def _drop_broken_entry(self, entry_key: str, file_path: Path | None = None) -> None:
        entries = self._load()["entries"]
        record = entries.get(entry_key)
        if isinstance(record, Mapping) and (self._record_is_pinned(record) or record.get("previous_selection")):
            return  # Missing content never removes selection/restore authority.
        before = copy.deepcopy(self._load())
        entries.pop(entry_key, None)
        aliases = self._load().get("aliases") or {}
        for alias_key, targets in tuple(aliases.items()):
            values = [targets] if isinstance(targets, str) else list(targets or ())
            remaining = [value for value in values if value != entry_key]
            if remaining:
                aliases[alias_key] = remaining
            else:
                aliases.pop(alias_key, None)
        try:
            self._write_manifest(remove=(file_path,) if file_path else ())
        except (OSError, StalePortraitSelection, ValueError):
            self._manifest = before

    @staticmethod
    def _record_is_pinned(record: Mapping[str, Any]) -> bool:
        if "pin_override" in record:
            return record["pin_override"] is True
        return any(
            record.get(key) is True
            for key in ("pinned", "manual", "is_pinned", "is_manual")
        ) or str(record.get("portrait_kind") or "").casefold() in {
            "manual",
            "pinned",
            "manual_pinned",
        }

    @staticmethod
    def _record_priority(record: Mapping[str, Any]) -> int:
        if ArtistImageCache._record_is_pinned(record):
            return 0
        kind = str(record.get("portrait_kind") or "").strip().casefold()
        explicit = {
            "musicbrainz_wikimedia": 1,
            "discogs": 2,
            "direct_wikimedia": 3,
        }
        if kind in explicit:
            return explicit[kind]
        provider = str(record.get("image_provider") or "").strip().casefold()
        musicbrainz_id = str(record.get("musicbrainz_artist_id") or "").strip()
        if "wikimedia" in provider and bool(musicbrainz_id):
            return 1
        if "discogs" in provider:
            return 2
        if any(
            marker in provider for marker in ("wikimedia", "wikidata", "wikipedia")
        ):
            return 3
        return 4

    @staticmethod
    def _record_matches_identity(record: Mapping[str, Any], identity: ArtistIdentity) -> bool:
        for name in ("musicbrainz_artist_id", "discogs_artist_id"):
            expected = getattr(identity, name)
            for known in (record.get("requested_" + name), record.get(name)):
                if expected and known and str(expected).casefold() != str(known).casefold():
                    return False
        return True

    def revision_token(self, identity: ArtistIdentity) -> tuple[int, ...]:
        """Cheap, in-memory invalidation only; no GUI-thread file reads or image decoding."""
        return (self._clear_epoch, *(self._revisions.get(key, 0) for key in identity.cache_identities))

    @property
    def index_unavailable(self) -> bool:
        return self._index_unreadable

    def _changed(self, identity: ArtistIdentity) -> None:
        for key in identity.cache_identities:
            self._revisions[key] = self._revisions.get(key, 0) + 1

    def _record_files(self, record: Mapping[str, Any]) -> set[Path]:
        records = (record, record.get("previous_selection"))
        return {path for item in records if isinstance(item, Mapping)
                if (path := self._safe_cached_path(item.get("cache_file"))) is not None}

    def _selection_record(self, identity: ArtistIdentity, result: ArtistImageResult | None):
        entries = self._load()["entries"]
        direct = entries.get(self._entry_key(identity))
        if isinstance(direct, dict) and direct.get("selection_revision") and self._record_matches_identity(direct, identity):
            return direct
        for key in self._candidate_entry_keys((identity,)):
            record = entries.get(key)
            if not isinstance(record, dict) or not self._record_matches_identity(record, identity):
                continue
            if result is not None and (
                (result.cache_file is not None and self._safe_cached_path(record.get("cache_file")) == result.cache_file)
                or (result.pinned and self._record_is_pinned(record))
            ):
                return record
        return None

    def selection(self, identity: ArtistIdentity) -> PortraitSelection:
        """Read selection authority without repairing/deleting missing assets."""
        with self._lock:
            result = self.lookup(identity, repair=False)
            record = self._selection_record(identity, result)
            key = self._entry_key(identity)
            payload = {"identity": (identity.cache_identity, identity.normalized_key, identity.discogs_artist_id, identity.musicbrainz_artist_id),
                       "record": record, "clear": self._clear_epoch, "epoch": self._identity_epochs.get(key, 0)}
            revision = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
            previous = record.get("previous_selection") if record else None
            previous_path = self._safe_cached_path(previous.get("cache_file")) if isinstance(previous, Mapping) else None
            return PortraitSelection(identity, revision, bool(record and self._record_is_pinned(record)),
                                     bool(previous_path and previous_path.is_file()), result)

    def _commit_selection_record(self, identity: ArtistIdentity, record: dict, *, supersede_alias_pins: bool = False) -> ArtistImageResult:
        before = copy.deepcopy(self._load())
        record = copy.deepcopy(record)
        record.update(selection_revision=uuid.uuid4().hex, identity_key=identity.cache_identity,
                      canonical_artist_id=identity.canonical_artist_id, requested_display_name=identity.display_name,
                      normalized_key=identity.normalized_key)
        if supersede_alias_pins:
            aliases = self._load().get("aliases", {})
            permitted_aliases = {self._identity_key(value) for value in identity.cache_identities}
            for candidate_key in self._candidate_entry_keys((identity,)):
                candidate = self._load()["entries"].get(candidate_key)
                if (not isinstance(candidate, dict) or not self._record_is_pinned(candidate)
                        or candidate.get("cache_file") != record.get("cache_file")
                        or not self._record_matches_identity(candidate, identity)):
                    continue
                # A legacy source alias may be retired only when no different
                # canonical/provider alias still claims its pinned authority.
                own_aliases = permitted_aliases | {self._identity_key(str(candidate.get("identity_key") or ""))}
                outside_owner = any(alias not in own_aliases and candidate_key in ([targets] if isinstance(targets, str) else targets)
                                    for alias, targets in aliases.items())
                if not outside_owner:
                    self._load()["entries"][candidate_key] = dict(candidate, pinned=False, pin_override=False)
        self._load()["entries"][self._entry_key(identity)] = record
        for cache_identity in identity.cache_identities:
            alias_key = self._identity_key(cache_identity)
            targets = self._load().setdefault("aliases", {}).get(alias_key, [])
            targets = [targets] if isinstance(targets, str) else list(targets)
            if self._entry_key(identity) not in targets:
                targets.append(self._entry_key(identity))
            self._load()["aliases"][alias_key] = targets
        try:
            self._write_manifest()
        except Exception:
            self._manifest = before
            raise
        self._changed(identity)
        result = self.lookup(identity, repair=False)
        if result is None:
            raise ArtistImageContentError("portrait_selection_unavailable")
        return result

    def set_pinned(self, identity: ArtistIdentity, pinned: bool, *, expected_revision: str) -> ArtistImageResult:
        with self._lock:
            selection = self.selection(identity)
            if selection.revision != expected_revision:
                raise StalePortraitSelection("portrait_selection_changed")
            record = self._selection_record(identity, selection.result)
            if record is None:
                raise ArtistImageContentError("portrait_selection_unavailable")
            if bool(pinned) == selection.pinned:
                return selection.result
            updated = dict(record, pinned=bool(pinned), pin_override=bool(pinned))
            return self._commit_selection_record(identity, updated, supersede_alias_pins=not pinned)

    def restore_previous(self, identity: ArtistIdentity, *, expected_revision: str) -> ArtistImageResult:
        with self._lock:
            selection = self.selection(identity)
            if selection.revision != expected_revision:
                raise StalePortraitSelection("portrait_selection_changed")
            record = self._selection_record(identity, selection.result)
            previous = record.get("previous_selection") if record else None
            if not isinstance(previous, dict) or not self._record_matches_identity(previous, identity):
                raise ArtistImageContentError("portrait_previous_selection_unavailable")
            path = self._safe_cached_path(previous.get("cache_file"))
            if path is None or not path.is_file() or path.stat().st_size > MAX_IMAGE_BYTES:
                raise ArtistImageContentError("portrait_previous_selection_unavailable")
            self._read_portrait(path, str(previous.get("content_type") or ""))
            restored = dict(previous)
            restored["previous_selection"] = {key: value for key, value in record.items() if key != "previous_selection"}
            return self._commit_selection_record(identity, restored)

    @classmethod
    def _selection_key(
        cls,
        record: Mapping[str, Any],
        image: ValidatedImage,
    ) -> tuple[int, int, int, int, float]:
        fetched = _parse_iso(record.get("fetched_at"))
        fetched_timestamp = fetched.timestamp() if fetched is not None else 0.0
        return (
            cls._record_priority(record),
            -min(image.width, image.height),
            -max(image.width, image.height),
            -(image.width * image.height),
            -fetched_timestamp,
        )

    def _candidate_entry_keys(
        self,
        identities: Sequence[ArtistIdentity],
    ) -> tuple[str, ...]:
        manifest = self._load()
        aliases = manifest.get("aliases") or {}
        candidates: list[str] = []
        for identity in identities:
            cache_identities = identity.cache_identities
            for cache_identity in cache_identities:
                alias_key = self._identity_key(cache_identity)
                candidates.append(alias_key)
                targets = aliases.get(alias_key)
                if isinstance(targets, str):
                    candidates.append(targets)
                elif isinstance(targets, Sequence):
                    candidates.extend(str(target) for target in targets)
            if (
                identity.normalized_key
                and any(value.startswith("name:") for value in cache_identities)
            ):
                candidates.append(self._legacy_entry_key(identity))
                for cache_identity in cache_identities:
                    if not cache_identity.startswith("name:"):
                        continue
                    alias = cache_identity.removeprefix("name:")
                    if alias and alias != identity.normalized_key:
                        candidates.append(
                            hashlib.sha256(alias.encode("utf-8")).hexdigest()
                        )
        return tuple(dict.fromkeys(candidates))

    def lookup(
        self,
        identity: ArtistIdentity,
        *,
        repair: bool = True,
    ) -> ArtistImageResult | None:
        """Return a cached result.

        ``repair=False`` is used by quiescent/acceptance paths. It validates
        existing cache data but deliberately avoids index or file mutation
        when a malformed entry is encountered.
        """
        with self._lock:
            entries = self._load()["entries"]
            direct = entries.get(self._entry_key(identity))
            if isinstance(direct, Mapping) and direct.get("selection_cleared"):
                return None
            allowed_names = {
                identity.normalized_key,
                *identity.historical_aliases,
            }
            resolved: list[
                tuple[
                    tuple[int, int, int, int, float],
                    str,
                    Mapping[str, Any],
                    Path,
                    ValidatedImage,
                ]
            ] = []
            negative: list[tuple[str, Mapping[str, Any], ArtistImageStatus]] = []
            broken: list[tuple[str, Path | None]] = []
            missing_authority: list[tuple[str, Mapping[str, Any]]] = []
            for entry_key in self._candidate_entry_keys((identity,)):
                record = entries.get(entry_key)
                if not isinstance(record, Mapping):
                    continue
                if str(record.get("normalized_key") or "") not in allowed_names:
                    continue
                if not self._record_matches_identity(record, identity):
                    continue
                try:
                    status = ArtistImageStatus(str(record.get("status")))
                except ValueError:
                    broken.append((entry_key, None))
                    continue
                if status is not ArtistImageStatus.RESOLVED:
                    retry_at = _parse_iso(record.get("retry_after"))
                    if (
                        retry_at is not None
                        and self.clock().astimezone(timezone.utc) < retry_at
                    ):
                        negative.append((entry_key, record, status))
                    continue
                cache_file = self._safe_cached_path(record.get("cache_file"))
                if cache_file is None or not cache_file.is_file():
                    if self._record_is_pinned(record) or record.get("selection_revision") or record.get("previous_selection"):
                        missing_authority.append((entry_key, record))
                        continue
                    broken.append((entry_key, cache_file))
                    continue
                try:
                    image = self._read_portrait(cache_file, str(record.get("content_type") or ""))
                except (OSError, ArtistImageContentError) as exc:
                    if self._record_is_pinned(record) or record.get("selection_revision") or record.get("previous_selection"):
                        missing_authority.append((entry_key, record))
                        continue
                    if isinstance(exc, ArtistImageContentError):
                        broken.append((entry_key, cache_file))
                    continue
                resolved.append(
                    (
                        self._selection_key(record, image),
                        entry_key,
                        record,
                        cache_file,
                        image,
                    )
                )

            if repair:
                for broken_key, broken_path in broken:
                    self._drop_broken_entry(broken_key, broken_path)

            direct_key = self._entry_key(identity)
            missing_selected = next((record for key, record in missing_authority if key == direct_key and record.get("selection_revision")), None)
            explicit_resolved = any(key == direct_key and record.get("selection_revision") for _, key, record, _, _ in resolved)
            if missing_selected is None and not explicit_resolved:
                missing_selected = next((record for _, record in missing_authority if self._record_is_pinned(record)), None)
            if missing_selected is not None:
                record, cache_file, image = missing_selected, None, None
                status = ArtistImageStatus.UNAVAILABLE
            elif resolved:
                _, _, record, cache_file, image = min(resolved, key=lambda item: (
                    0 if item[1] == direct_key and item[2].get("selection_revision") else 1, item[0],
                ))
                status = ArtistImageStatus.RESOLVED
            elif negative:
                _, record, status = negative[0]
                cache_file = None
                image = None
            else:
                return None

            return ArtistImageResult(
                status=status,
                identity=identity,
                matched_artist_name=record.get("matched_artist_name"),
                musicbrainz_artist_id=record.get("musicbrainz_artist_id"),
                discogs_artist_id=record.get("discogs_artist_id"),
                match_score=record.get("match_score"),
                image_provider=record.get("image_provider"),
                attribution_text=record.get("attribution_text"),
                source_page_url=(
                    str(record.get("source_page_url"))
                    if is_safe_artist_source_url(record.get("source_page_url"))
                    else None
                ),
                image_url=_safe_image_provenance_url(record.get("image_url")),
                cache_file=cache_file,
                fetched_at=record.get("fetched_at"),
                retry_after=record.get("retry_after"),
                error_code=record.get("error_code"),
                content_type=record.get("content_type"),
                width=image.width if image is not None else record.get("width"),
                height=image.height if image is not None else record.get("height"),
                portrait_kind=record.get("portrait_kind"),
                pinned=self._record_is_pinned(record),
                from_cache=True,
            )

    def store(
        self,
        result: ArtistImageResult,
        *,
        replace_existing: bool = False,
        expected_revision: str | None = None,
    ) -> ArtistImageResult:
        if result.status is ArtistImageStatus.DISABLED:
            return result
        now = self.clock().astimezone(timezone.utc)
        with self._lock:
            if not self._record_matches_identity({"musicbrainz_artist_id": result.musicbrainz_artist_id,
                                                 "discogs_artist_id": result.discogs_artist_id}, result.identity):
                raise ArtistImageContentError("portrait_identity_mismatch")
            selection = self.selection(result.identity)
            if self._index_unreadable:
                raise OSError("portrait_index_unavailable")
            if expected_revision is not None and expected_revision != selection.revision:
                raise StalePortraitSelection("portrait_selection_changed")
            existing = selection.result
            if selection.pinned:
                return existing
            if existing is not None and existing.resolved and (not replace_existing or result.status is not ArtistImageStatus.RESOLVED):
                if result.status is not ArtistImageStatus.RESOLVED:
                    return replace(existing, refresh_error=_safe_error_code(result.error_code or result.status.value))
                return existing
            cache_file: Path | None = None
            relative_file: str | None = None
            content_type = result.content_type
            validated: ValidatedImage | None = None
            if result.status is ArtistImageStatus.RESOLVED:
                if result.image_bytes is None:
                    raise ArtistImageContentError("resolved_image_missing")
                validated = validate_new_portrait_quality(
                    validate_image_payload(
                        result.image_bytes,
                        result.content_type or "",
                    )
                )
                digest = hashlib.sha256(validated.payload).hexdigest()
                try:
                    cache_file = store_art_bytes(
                        self.files_dir, f"{digest}.{validated.extension}", validated.payload,
                    )
                except ArtworkError as exc:
                    raise OSError("portrait_cache_unavailable") from exc
                relative_file = cache_file.relative_to(self.root).as_posix()
                content_type = validated.content_type
                retry_after = None
            else:
                ttl = (
                    TEMPORARY_CACHE_TTL
                    if result.status is ArtistImageStatus.TEMPORARY_ERROR
                    else NEGATIVE_CACHE_TTL
                )
                retry_after = _iso(now + ttl)

            musicbrainz_id = str(result.musicbrainz_artist_id or "").strip()
            if not _MUSICBRAINZ_ID_RE.fullmatch(musicbrainz_id):
                musicbrainz_id = None
            source_page_url = (
                str(result.source_page_url)
                if is_safe_artist_source_url(result.source_page_url)
                else None
            )
            image_url = _safe_image_provenance_url(result.image_url)
            record = {
                "status": result.status.value,
                "requested_display_name": result.identity.display_name,
                "normalized_key": result.identity.normalized_key,
                "identity_key": result.identity.cache_identity,
                "canonical_artist_id": result.identity.canonical_artist_id,
                "requested_musicbrainz_artist_id": result.identity.musicbrainz_artist_id,
                "requested_discogs_artist_id": result.identity.discogs_artist_id,
                "historical_aliases": list(result.identity.historical_aliases),
                "matched_artist_name": result.matched_artist_name,
                "musicbrainz_artist_id": musicbrainz_id,
                "discogs_artist_id": (
                    str(result.discogs_artist_id)
                    if re.fullmatch(r"[1-9]\d{0,17}", str(result.discogs_artist_id or ""))
                    else None
                ),
                "match_score": result.match_score,
                "image_provider": result.image_provider,
                "attribution_text": (
                    str(result.attribution_text)[:160]
                    if result.attribution_text
                    else None
                ),
                "source_page_url": source_page_url,
                "image_url": image_url,
                "cache_file": relative_file,
                "content_type": content_type,
                "width": validated.width if validated is not None else result.width,
                "height": validated.height if validated is not None else result.height,
                "portrait_kind": result.portrait_kind,
                "pinned": bool(result.pinned),
                "fetched_at": _iso(now),
                "retry_after": retry_after,
                "error_code": _safe_error_code(result.error_code) if result.error_code else None,
            }
            manifest = self._load()
            before_manifest = copy.deepcopy(manifest)
            entry_key = self._entry_key(result.identity)
            if replace_existing and existing is not None and existing.resolved:
                previous = self._selection_record(result.identity, existing)
                if previous and previous.get("cache_file") == relative_file:
                    return existing
                if previous:
                    record["previous_selection"] = {key: value for key, value in previous.items() if key != "previous_selection"}
                    record["selection_revision"] = uuid.uuid4().hex
            manifest["entries"][entry_key] = record
            aliases = manifest.setdefault("aliases", {})
            for cache_identity in result.identity.cache_identities:
                alias_key = self._identity_key(cache_identity)
                current = aliases.get(alias_key)
                targets = [current] if isinstance(current, str) else list(current or ())
                if entry_key not in targets:
                    targets.append(entry_key)
                aliases[alias_key] = targets
            try:
                self._write_manifest()
            except Exception:
                self._manifest = before_manifest
                raise
            self._changed(result.identity)
            return replace(
                result,
                musicbrainz_artist_id=musicbrainz_id,
                source_page_url=source_page_url,
                image_url=image_url,
                cache_file=cache_file,
                image_bytes=None,
                fetched_at=record["fetched_at"],
                retry_after=retry_after,
                error_code=record["error_code"],
                content_type=content_type,
                width=record["width"],
                height=record["height"],
                portrait_kind=record["portrait_kind"],
                pinned=self._record_is_pinned(record),
            )

    def clear(self, identity: ArtistIdentity | None = None) -> None:
        """Clear unpinned cache selections; explicit unpin precedes removal."""
        with self._lock:
            if identity is None:
                self._clear_epoch += 1
                entries = self._load()["entries"]
                pinned_keys = {key for key, record in entries.items() if isinstance(record, Mapping) and self._record_is_pinned(record)}
                if pinned_keys:
                    before = copy.deepcopy(self._load())
                    cleared_records: list[Mapping[str, Any]] = []
                    pinned_keys.update(key for key, record in entries.items()
                                       if isinstance(record, Mapping) and record.get("selection_cleared")
                                       and pinned_keys.intersection(record.get("protected_selection_keys") or ()))
                    # Keep explicit canonical choices linked to a legacy pinned
                    # entry too, so clearing cannot resurrect an older pin.
                    for targets in self._load().get("aliases", {}).values():
                        targets = [targets] if isinstance(targets, str) else list(targets or ())
                        if pinned_keys.intersection(targets):
                            owners = [key for key in targets if isinstance(entries.get(key), Mapping)
                                      and self._record_is_pinned(entries[key])]
                            for key in targets:
                                record = entries.get(key)
                                if (owners and isinstance(record, Mapping) and record.get("selection_revision")
                                        and not self._record_is_pinned(record) and not record.get("selection_cleared")):
                                    cleared_records.append(record)
                                    entries[key] = {
                                        "status": ArtistImageStatus.UNAVAILABLE.value, "selection_cleared": True,
                                        "selection_revision": uuid.uuid4().hex,
                                        "normalized_key": record.get("normalized_key"),
                                        "identity_key": record.get("identity_key"),
                                        "canonical_artist_id": record.get("canonical_artist_id"),
                                        "pinned": False, "pin_override": False,
                                        "protected_selection_keys": sorted(owners),
                                    }
                            pinned_keys.update(key for key in targets if isinstance(entries.get(key), Mapping) and entries[key].get("selection_revision"))
                    removed = cleared_records + [record for key, record in entries.items() if key not in pinned_keys and isinstance(record, Mapping)]
                    self._load()["entries"] = {key: record for key, record in entries.items() if key in pinned_keys}
                    aliases = self._load().get("aliases", {})
                    self._load()["aliases"] = {key: [target for target in ([value] if isinstance(value, str) else value) if target in pinned_keys]
                                               for key, value in aliases.items()}
                    try:
                        self._write_manifest(remove={path for record in removed for path in self._record_files(record)})
                    except Exception:
                        self._manifest = before
                        raise
                    return
                if self._index_unreadable:
                    raise OSError("portrait_index_unavailable")
                if not entries and not self._load()["aliases"]:
                    return
                # Clear only content-addressed objects owned by these entries,
                # never the whole folder, user files or another writer's temp.
                before = self._load()
                removed = {path for record in entries.values() for path in self._record_files(record)}
                self._manifest = self._empty_manifest()
                try:
                    self._write_manifest(remove=removed)
                except Exception:
                    self._manifest = before
                    raise
                return

            key = self._entry_key(identity)
            self._identity_epochs[key] = self._identity_epochs.get(key, 0) + 1
            self._changed(identity)
            if self.selection(identity).pinned:
                return
            before = copy.deepcopy(self._load())
            entry_keys = set(self._candidate_entry_keys((identity,)))
            aliases = self._load().get("aliases") or {}
            own_aliases = {self._identity_key(value) for value in identity.cache_identities}
            protected_keys = {
                entry_key for entry_key in entry_keys
                if isinstance(self._load()["entries"].get(entry_key), Mapping)
                and self._record_is_pinned(self._load()["entries"][entry_key])
                and any(alias not in own_aliases and entry_key in ([targets] if isinstance(targets, str) else targets)
                        for alias, targets in aliases.items())
            }
            removed_keys = entry_keys - protected_keys
            records = [
                self._load()["entries"].pop(entry_key, None)
                for entry_key in removed_keys
            ]
            for alias_key, targets in tuple(aliases.items()):
                values = [targets] if isinstance(targets, str) else list(targets or ())
                excluded = entry_keys if alias_key in own_aliases else removed_keys
                remaining_targets = [value for value in values if value not in excluded]
                if remaining_targets:
                    aliases[alias_key] = remaining_targets
                else:
                    aliases.pop(alias_key, None)
            if protected_keys:
                # A different canonical selection still owns a shared pin.
                # Clear this identity without deleting that record or allowing
                # a legacy name alias to resurrect it for the cleared subject.
                self._load()["entries"][key] = {
                    "status": ArtistImageStatus.UNAVAILABLE.value, "selection_cleared": True,
                    "selection_revision": uuid.uuid4().hex, "normalized_key": identity.normalized_key,
                    "identity_key": identity.cache_identity, "canonical_artist_id": identity.canonical_artist_id,
                    "pinned": False, "pin_override": False,
                    "protected_selection_keys": sorted(protected_keys),
                }
            try:
                self._write_manifest(remove={path for record in records if isinstance(record, dict)
                                             for path in self._record_files(record)})
            except Exception:
                self._manifest = before
                raise

    def has_entries(self) -> bool:
        with self._lock:
            return bool(self._load()["entries"])

    def rekey(self, old_identity: ArtistIdentity, new_identity: ArtistIdentity) -> bool:
        return bool(self.rekey_many([((old_identity,), new_identity)]))

    def rekey_many(
        self, groups: Sequence[tuple[Sequence[ArtistIdentity], ArtistIdentity]]
    ) -> int:
        """Apply ordered, first-match aliases in a single atomic index update.

        The count denotes matches, not writes. An already-canonical hit must
        still suppress fallback to potentially unrelated name-only records.
        """
        with self._lock:
            original = self._load()
            if not original["entries"] or not groups:
                return 0
            # The helper replaces records and alias lists, never mutates
            # their contents. Only the two mapping shells need copying.
            pending = dict(original, entries=original["entries"].copy(),
                           aliases=original["aliases"].copy())
            matched = 0
            try:
                for candidates, target in groups:
                    for candidate in candidates:
                        if self._rekey_entry(pending, candidate, target):
                            matched += 1
                            break
                if pending != original:
                    self._manifest = pending
                    self._write_manifest()
                    for _, target in groups:
                        self._changed(target)
            except Exception:
                self._manifest = original
                raise
            return matched

    def _rekey_entry(self, manifest: dict, old_identity: ArtistIdentity, new_identity: ArtistIdentity) -> bool:
        """Expose an old cache entry through a canonical identity without loss.

        Resolved source entries remain in the manifest so a later rekey cannot
        discard a higher-priority portrait that is already cached under another
        provider identity. Canonical aliases point at every valid candidate and
        normal lookup applies the deterministic portrait-selection policy.
        """

        entries = manifest["entries"]
        # Provider-backed identities must never consume an unrelated
        # same-name legacy entry. The caller may explicitly issue a
        # separate name-only rekey after exact provider probes fail.
        source_key = self._entry_key(old_identity)
        if not isinstance(entries.get(source_key), dict):
            return False
        record = dict(entries[source_key])
        if not self._record_matches_identity(record, new_identity):
            return False
        target_key = self._entry_key(new_identity)
        current = entries.get(target_key)
        if (isinstance(current, Mapping) and current.get("selection_cleared")
                or record.get("selection_cleared")):
            return False
        if record.get("status") == ArtistImageStatus.RESOLVED.value:
            target = entries.get(target_key)
            if source_key == target_key:
                historical_aliases = list(record.get("historical_aliases") or ())
                old_normalized = str(record.get("normalized_key") or "")
                if old_normalized and old_normalized != new_identity.normalized_key:
                    historical_aliases.append(old_normalized)
                record["requested_display_name"] = new_identity.display_name
                record["normalized_key"] = new_identity.normalized_key
                record["identity_key"] = new_identity.cache_identity
                record["canonical_artist_id"] = new_identity.canonical_artist_id
                record["historical_aliases"] = list(
                    dict.fromkeys(
                        (*historical_aliases, *new_identity.historical_aliases)
                    )
                )
                entries[target_key] = record
            elif (
                not isinstance(target, dict)
                or target.get("status") != ArtistImageStatus.RESOLVED.value
            ):
                canonical_record = dict(record)
                canonical_record["requested_display_name"] = new_identity.display_name
                canonical_record["normalized_key"] = new_identity.normalized_key
                canonical_record["identity_key"] = new_identity.cache_identity
                canonical_record["canonical_artist_id"] = (
                    new_identity.canonical_artist_id
                )
                canonical_record["historical_aliases"] = list(
                    new_identity.historical_aliases
                )
                entries[target_key] = canonical_record
            aliases = manifest.setdefault("aliases", {})
            for cache_identity in new_identity.cache_identities:
                alias_key = self._identity_key(cache_identity)
                values = aliases.get(alias_key)
                targets = [values] if isinstance(values, str) else list(values or ())
                for candidate_key in (source_key, target_key):
                    if candidate_key not in targets:
                        targets.append(candidate_key)
                aliases[alias_key] = targets
        else:
            # Negative malformed-name cache entries intentionally disappear
            # so an explicitly enabled refresh may retry the canonical
            # identity. They never represent portrait content to preserve.
            entries.pop(source_key, None)
            aliases = manifest.get("aliases") or {}
            for alias_key, targets in tuple(aliases.items()):
                values = [targets] if isinstance(targets, str) else list(targets or ())
                remaining = [value for value in values if value != source_key]
                if remaining:
                    aliases[alias_key] = remaining
                else:
                    aliases.pop(alias_key, None)
        return True

    def repair_index(
        self,
        groups: Mapping[ArtistIdentity, Sequence[ArtistIdentity]]
        | Sequence[ArtistIdentity],
        *,
        backup_path: str | Path | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Repoint bounded canonical aliases to the best valid cached portrait.

        The operation is strictly offline: it inspects only the existing
        manifest and files, never invokes a provider, never creates a negative
        cache entry, and never removes an image. When changes are applied, an
        exact ``index.json`` backup is created before the atomic replacement.
        """

        if isinstance(groups, Mapping):
            normalized_groups = tuple(
                (canonical, tuple(related))
                for canonical, related in groups.items()
            )
        else:
            normalized_groups = tuple((identity, ()) for identity in groups)
        if len(normalized_groups) > MAX_CACHE_REPAIR_GROUPS:
            raise ValueError("Artist-image cache repair group limit exceeded.")
        if any(
            not isinstance(canonical, ArtistIdentity)
            or len(related) > MAX_CACHE_IDENTITIES_PER_GROUP
            or any(not isinstance(identity, ArtistIdentity) for identity in related)
            for canonical, related in normalized_groups
        ):
            raise ValueError("Artist-image cache repair identities are invalid or unbounded.")

        with self._lock:
            manifest = self._load()
            entries = manifest["entries"]
            aliases = manifest.setdefault("aliases", {})
            proposed: dict[str, list[str]] = {}
            selected_count = 0
            valid_candidate_count = 0
            keys_consolidated_count = 0
            preferred_change_count = 0
            conflict_aliases: set[str] = set()

            for canonical, related in normalized_groups:
                identities = (canonical, *related)
                allowed_names = {
                    name
                    for identity in identities
                    for name in (identity.normalized_key, *identity.historical_aliases)
                    if name
                }
                candidates: list[
                    tuple[
                        tuple[int, int, int, int, float],
                        str,
                    ]
                ] = []
                for entry_key in self._candidate_entry_keys(identities):
                    record = entries.get(entry_key)
                    if (
                        not isinstance(record, Mapping)
                        or record.get("status") != ArtistImageStatus.RESOLVED.value
                        or str(record.get("normalized_key") or "") not in allowed_names
                    ):
                        continue
                    file_path = self._safe_cached_path(record.get("cache_file"))
                    if file_path is None or not file_path.is_file():
                        continue
                    try:
                        image = self._read_portrait(file_path, str(record.get("content_type") or ""))
                    except (OSError, ArtistImageContentError):
                        continue
                    valid_candidate_count += 1
                    candidates.append((self._selection_key(record, image), entry_key))
                if not candidates:
                    continue
                selected_key = min(candidates, key=lambda item: item[0])[1]
                selected_count += 1
                distinct_candidate_keys = {entry_key for _, entry_key in candidates}
                keys_consolidated_count += max(0, len(distinct_candidate_keys) - 1)
                canonical_alias_key = self._identity_key(canonical.cache_identity)
                current_preferred = aliases.get(canonical_alias_key)
                current_targets = (
                    [current_preferred]
                    if isinstance(current_preferred, str)
                    else list(current_preferred or ())
                )
                if current_targets and current_targets != [selected_key]:
                    preferred_change_count += 1
                cache_identities = tuple(
                    dict.fromkeys(
                        cache_identity
                        for identity in identities
                        for cache_identity in identity.cache_identities
                    )
                )
                for cache_identity in cache_identities:
                    alias_key = self._identity_key(cache_identity)
                    previous = proposed.get(alias_key)
                    if previous is not None and previous != [selected_key]:
                        conflict_aliases.add(alias_key)
                        proposed.pop(alias_key, None)
                    elif alias_key not in conflict_aliases:
                        proposed[alias_key] = [selected_key]

            changed_aliases = sum(
                1
                for alias_key, targets in proposed.items()
                if aliases.get(alias_key) != targets
            )
            report: dict[str, Any] = {
                "group_count": len(normalized_groups),
                "selected_group_count": selected_count,
                "valid_candidate_count": valid_candidate_count,
                "changed_alias_count": changed_aliases,
                "keys_consolidated_count": keys_consolidated_count,
                "preferred_change_count": preferred_change_count,
                "conflict_count": len(conflict_aliases),
                "dry_run": bool(dry_run),
                "backup_path": None,
                "backup_sha256": None,
            }
            if dry_run or not changed_aliases:
                return report

            raw = self._index_bytes()
            if raw is None or hashlib.sha256(raw).digest() != self._index_digest:
                raise StalePortraitSelection("portrait_index_changed")
            source_hash = hashlib.sha256(raw).hexdigest()
            if backup_path is None:
                timestamp = self.clock().astimezone(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
                backup = self.root / f"index.batch10_5_{timestamp}.json.bak"
            else:
                backup = Path(backup_path).expanduser().absolute()
            try:
                private_art_directory(backup.parent)
            except ArtworkError as exc:
                raise OSError("portrait_backup_unavailable") from exc
            if _probe(backup) != "missing":
                raise OSError("portrait_backup_unavailable")
            with backup.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            with backup.open("rb") as stream:
                if stream.read(len(raw) + 1) != raw:
                    raise OSError("Artist-image cache index backup verification failed.")
            report["backup_path"] = str(backup)
            report["backup_sha256"] = source_hash

            previous_aliases = dict(aliases)
            aliases.update(proposed)
            try:
                self._write_manifest()
            except Exception:
                self._load()["aliases"] = previous_aliases
                raise
            return report

    def statistics(self) -> dict[str, int]:
        with self._lock:
            entries = self._load()["entries"]
            if self._index_unreadable:
                raise OSError("portrait_index_unavailable")
            owned = {path for record in entries.values() for path in self._record_files(record)}
            return {
                "entry_count": len(entries),
                "file_count": len(owned),
                "total_bytes": sum(path.stat().st_size for path in owned),
            }


@dataclass
class _PendingRequest:
    future: Future[tuple[tuple[int, ...], ArtistImageResult]]
    cancel_event: threading.Event
    callbacks: list[Callable[[ArtistImageResult], None]]
    generation: int


class ArtistImageService(QObject):
    """Capped, coalescing background resolver with GUI-thread delivery."""

    result_ready = Signal(str, object)
    _completed = Signal(object, object, int)

    def __init__(
        self,
        provider: ArtistImageProvider | None,
        cache: ArtistImageCache,
        *,
        provider_factory: Callable[[], ArtistImageProvider] | None = None,
        max_workers: int = 2,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if provider is None and provider_factory is None:
            raise ValueError("An artist-image provider or provider factory is required.")
        self.provider = provider
        self._provider_factory = provider_factory
        self.cache = cache
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, min(int(max_workers), 4)),
            thread_name_prefix="artist-images",
        )
        self._lock = threading.RLock()
        self._pending: dict[tuple[tuple, bool, bool], _PendingRequest] = {}
        self._generation = 0
        self._closed = False
        self._completed.connect(self._deliver)

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def _resolve_job(
        self,
        identity: ArtistIdentity,
        *,
        force: bool,
        network_enabled: bool,
        cancel_event: threading.Event,
        generation: int,
        expected_revision: str | None = None,
        missing_only: bool = False,
        queued_revision: tuple[int, ...] | None = None,
    ) -> ArtistImageResult:
        if cancel_event.is_set():
            raise CancelledError()
        selection = self.cache.selection(identity)
        if self.cache.index_unavailable:
            return ArtistImageResult(ArtistImageStatus.UNAVAILABLE, identity, error_code="portrait_index_unavailable")
        cached = selection.result
        # Check *after* reading the selection. A clear/restore can happen
        # while a worker waits for the cache; never refresh that new choice.
        if queued_revision is not None and queued_revision != self.cache.revision_token(identity):
            return cached or ArtistImageResult(ArtistImageStatus.UNAVAILABLE, identity, error_code="portrait_selection_changed")
        if expected_revision is not None and selection.revision != expected_revision:
            return cached or ArtistImageResult(ArtistImageStatus.UNAVAILABLE, identity, error_code="portrait_selection_changed")
        expected_revision = selection.revision
        if selection.pinned or (cached is not None and (
            not (force and network_enabled) or (missing_only and cached.resolved)
        )):
            return cached
        if not network_enabled:
            return ArtistImageResult(ArtistImageStatus.DISABLED, identity)
        if cancel_event.is_set():
            raise CancelledError()
        try:
            provider = self.provider
            if provider is None:
                with self._lock:
                    provider = self.provider
                    if provider is None:
                        factory = self._provider_factory
                        if factory is None:
                            return cached or ArtistImageResult(ArtistImageStatus.DISABLED, identity)
                        provider = factory()
                        self.provider = provider
            result = provider.resolve(identity, cancel_event)
            subject = lambda value: (value.cache_identity, value.normalized_key, value.discogs_artist_id, value.musicbrainz_artist_id)
            if not isinstance(result, ArtistImageResult) or subject(result.identity) != subject(identity):
                raise ArtistImageContentError("portrait_identity_mismatch")
            # Provider success is not authority to create a user pin.
            result = replace(result, pinned=False, portrait_kind=(
                None if str(result.portrait_kind or "").strip().casefold() in {"manual", "pinned", "manual_pinned"}
                else result.portrait_kind
            ))
        except CancelledError:
            raise
        except Exception as exc:
            result = ArtistImageResult(ArtistImageStatus.TEMPORARY_ERROR, identity,
                                       error_code=_safe_error_code(exc) if isinstance(exc, ArtistImageError) else "service_error")
        with self._lock:
            if cancel_event.is_set() or generation != self._generation or self._closed:
                raise CancelledError()
            try:
                return self.cache.store(result, replace_existing=force, expected_revision=expected_revision)
            except StalePortraitSelection:
                return self.cache.selection(identity).result or ArtistImageResult(
                    ArtistImageStatus.UNAVAILABLE, identity, error_code="portrait_selection_changed",
                )
            except ArtistImageContentError as exc:
                return self.cache.store(
                    ArtistImageResult(
                        ArtistImageStatus.UNAVAILABLE,
                        identity,
                        error_code=_safe_error_code(exc),
                    ),
                    expected_revision=expected_revision,
                )
            except Exception:
                current = self.cache.selection(identity).result
                if current is not None and current.resolved:
                    return replace(current, refresh_error="portrait_cache_write_failed")
                return ArtistImageResult(ArtistImageStatus.TEMPORARY_ERROR, identity, error_code="portrait_cache_write_failed")

    def _queued_lookup(self, identity, stamp, **options):
        # The GUI can invalidate a queued lookup before it even reaches a
        # worker (for example while another artist is waiting on the network).
        result = self._resolve_job(identity, queued_revision=stamp, **options)
        # A pin, clear, restore or successful store may have won while the
        # previous request was running. Reconcile here, never on the GUI.
        current = self.cache.revision_token(identity)
        if current != stamp:
            selected = self.cache.lookup(identity, repair=False)
            if selected is not None and (selected.cache_file != result.cache_file
                                         or selected.status != result.status or selected.pinned != result.pinned):
                result = replace(selected, refresh_error=result.refresh_error)
            elif selected is None and result.resolved:
                result = ArtistImageResult(ArtistImageStatus.UNAVAILABLE, identity)
        return current, result

    def read_cached(self, identity: ArtistIdentity, callback: Callable[[ArtistImageResult], None]) -> bool:
        """Run a local-only, non-repairing read even on a migration launch."""
        return self._submit(identity, callback, force=False, network_enabled=False, missing_only=False)

    def request(
        self,
        display_name: object,
        callback: Callable[[ArtistImageResult], None] | None = None,
        *,
        force: bool = False,
        network_enabled: bool = True,
        missing_only: bool = False,
        discogs_artist_id: object = None,
        musicbrainz_artist_id: object = None,
    ) -> bool:
        """Queue a lookup; return False only when coalesced with an existing job."""
        identity = (
            display_name
            if isinstance(display_name, ArtistIdentity)
            else ArtistIdentity.from_display_name(
                display_name,
                discogs_artist_id=discogs_artist_id,
                musicbrainz_artist_id=musicbrainz_artist_id,
            )
        )
        return self._submit(identity, callback, force=force, network_enabled=network_enabled,
                            missing_only=missing_only)

    def _submit(self, identity, callback, *, force, network_enabled, missing_only):
        subject = (identity.cache_identity, identity.normalized_key, identity.discogs_artist_id,
                   identity.musicbrainz_artist_id, identity.cache_identities, bool(missing_only))
        key = (subject, bool(force), bool(network_enabled))
        with self._lock:
            if self._closed:
                return False
            existing = self._pending.get(key)
            if existing is not None:
                if callback is not None:
                    existing.callbacks.append(callback)
                return False
            cancel_event = threading.Event()
            generation = self._generation
            stamp = self.cache.revision_token(identity)
            if network_enabled:
                record_provider_task_dispatch()
            future = self._executor.submit(
                self._queued_lookup,
                identity, stamp,
                missing_only=missing_only,
                force=bool(force),
                network_enabled=bool(network_enabled),
                cancel_event=cancel_event,
                generation=generation,
            )
            pending = _PendingRequest(
                future,
                cancel_event,
                [callback] if callback is not None else [],
                generation,
            )
            self._pending[key] = pending

        def completed(completed_future: Future) -> None:
            try:
                result = completed_future.result()
            except CancelledError:
                return
            except Exception:
                result = ArtistImageResult(
                    ArtistImageStatus.TEMPORARY_ERROR,
                    identity,
                    error_code="service_error",
                )
            try:
                self._completed.emit(key, result, generation)
            except RuntimeError:
                pass

        future.add_done_callback(completed)
        return True

    @Slot(object, object, int)
    def _deliver(
        self,
        key: tuple[tuple, bool, bool],
        result: ArtistImageResult | tuple[tuple[int, ...], ArtistImageResult],
        generation: int,
    ) -> None:
        with self._lock:
            pending = self._pending.get(key)
            if (
                pending is None
                or self._closed
                or generation != self._generation
                or generation != pending.generation
            ):
                return
            self._pending.pop(key)
            callbacks = tuple(pending.callbacks)
        if isinstance(result, tuple):
            stamp, result = result
            if stamp != self.cache.revision_token(result.identity):
                # No provider retry: deliver only the newer local selection.
                self.read_cached(result.identity, lambda fresh: self._notify(callbacks, fresh))
                return
        self.result_ready.emit(result.identity.normalized_key, result)
        self._notify(callbacks, result)

    @staticmethod
    def _notify(callbacks, result):
        for callback in callbacks:
            try:
                callback(result)
            except Exception:
                pass

    def cancel_all(self) -> None:
        with self._lock:
            self._generation += 1
            pending = tuple(self._pending.values())
            self._pending.clear()
        for request in pending:
            request.cancel_event.set()
            request.future.cancel()

    def clear_cache(self, identity: ArtistIdentity | None = None) -> None:
        self.cancel_all()
        self.cache.clear(identity)

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self.cancel_all()
        self._executor.shutdown(wait=False, cancel_futures=True)
