from __future__ import annotations

import sys
import random
import json
import sqlite3
import os
import time
from functools import partial
from contextlib import nullcontext
from pathlib import Path

from PySide6.QtCore import (
    Qt,
    QUrl,
    QThread,
    Signal,
    QSize,
    QTimer,
    QEvent,
    QObject,
)
from PySide6.QtGui import (
    QPixmap,
    QDesktopServices,
    QIcon,
    QKeySequence,
    QShortcut,
)
from PySide6.QtMultimedia import (
    QAudioBuffer,
    QAudioBufferOutput,
    QAudioOutput,
    QMediaDevices,
    QMediaPlayer,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QAbstractSlider,
    QAbstractSpinBox,
    QMainWindow,
    QWidget,
    QFileDialog,
    QVBoxLayout,
    QHBoxLayout,
    QPushButton,
    QLabel,
    QAbstractItemView,
    QMessageBox,
    QInputDialog,
    QListWidget,
    QListWidgetItem,
    QLineEdit,
    QPlainTextEdit,
    QFrame,
    QCheckBox,
    QComboBox,
    QTextEdit,
    QStackedWidget,
    QSlider,
    QScrollArea,
    QGridLayout,
    QMenu,
    QSizePolicy,
    QButtonGroup,
    QDialog,
    QSpinBox,
)

from music_vault.version import DISPLAY_VERSION, RELEASE_CHANNEL
from music_vault.core.acceptance_network import (
    install_acceptance_network_guard,
    record_provider_factory_invocation,
    record_provider_task_dispatch,
)

# Install before importing provider modules so any resolver callables captured
# as default arguments are also the acceptance-only blocked implementations.
# The installer is inert during every ordinary Music Vault launch.
_BOOTSTRAP_ACCEPTANCE_NETWORK_GUARD = install_acceptance_network_guard()

from music_vault.core.db import MusicVaultDB, UpgradeDeclined
from music_vault.core.source_download_folders import SourceDownloadFolders
from music_vault.core.desktop_shortcut import create_or_update_desktop_shortcut
from music_vault.core.ffmpeg import FFmpegDiscoveryResult, discover_ffmpeg
from music_vault.core.app_status import _api_ready as stored_api_key
from music_vault.core.app_status import write_app_status as export_app_status
from music_vault.core.audio_quality import profile_description
from music_vault.core.audio_quality_config import (
    BEST_ORIGINAL_PROFILE,
    DEFAULT_COMPATIBILITY_MP3_BITRATE_KBPS,
    DEFAULT_DOWNLOAD_QUALITY_PROFILE,
    MP3_320_COMPATIBILITY_PROFILE,
    migrate_audio_quality_config,
    normalize_download_quality_profile,
)
from music_vault.core.importer import (
    ImportSourceContext,
    import_file,
)
from music_vault.core.library_browser import (
    AlbumSummary,
    ArtistSummary,
    BrowserInvalidationReason,
    BrowserKind,
    BrowserSummaryCache,
    browser_revision,
    load_album_summaries,
    load_artist_summaries,
    query_album_tracks,
    query_artist_track_sections,
)
from music_vault.core.playback_errors import PlaybackRecovery, playback_error_message
from music_vault.core.library_availability import LibraryAvailability
from music_vault.core.navigation import Route
from music_vault.core.queue_editor import ManualQueueEditor, continuation_ids
from music_vault.ui.track_list import TrackTableView
from music_vault.ui.listening_controller import ListeningController
from music_vault.ui.listening_library import ListeningLibraryController
from music_vault.ui.listening_history import ListeningHistoryBridge
from music_vault.ui.windows_transport import WindowsTransportController
from music_vault.core.runtime_policy import RuntimePolicy
from music_vault.core.settings_store import (
    read_config,
    remove_credential,
    validate_youtube_key,
    write_config,
    write_credential,
)
from music_vault.core.playback_state import (
    DEFAULT_VOLUME_PERCENT,
    build_track_row_map,
    is_track_file,
    normalize_volume_percent,
)
from music_vault.core.paths import (
    app_status_path,
    artist_images_dir,
    config_path,
    data_dir,
    data_directory_source,
    database_path,
    default_downloads_dir,
    discogs_token_path,
    icon_path,
    path_resolution_source,
    portable_root,
    project_root,
    configure_data_dir,
    youtube_api_key_path,
    youtube_download_archive_path,
    youtube_failed_ids_path,
)
from music_vault.core.safety import sanitize_error_text
from music_vault.core.playlist_membership import PlaylistMembershipService
from music_vault.core.sync_sources import (
    SyncSourceService,
    normalize_youtube_playlist_source,
)
from music_vault.core.sync_result import SyncFailure, SyncResult, sync_ui_values
from music_vault.metadata.service import MetadataChangeResult, MetadataService
from music_vault.metadata.display_sources import display_references, source_fallbacks
from music_vault.metadata.intelligence_settings import (
    DISCOGS_CONSENT_VERSION,
    METADATA_INTELLIGENCE_CONSENT_VERSION,
    METADATA_INTELLIGENCE_DEFAULTS,
    DiscogsTokenStore,
    normalize_metadata_intelligence_settings,
)
from music_vault.metadata.intelligence import (
    AUTOMATIC_IMPORT_JOB_ID,
    MetadataIntelligenceService,
)
from music_vault.metadata.artist_images import (
    ArtistIdentity,
    ArtistImageCache,
    ArtistImageResult,
    ArtistImageService,
    ArtistImageStatus,
    create_artist_image_provider,
    is_safe_artist_source_url,
)
from music_vault.ui.components import (
    ElidedLabel,
    EmptyState,
    IconButton,
    VolumeButton,
    OverflowActionButton,
    SearchField,
)
from music_vault.ui.browser_loader import BrowserSummaryLoader
from music_vault.ui.status_publisher import StatusPublisher
from music_vault.ui.icons import render_icon_pixmap, ui_icon
from music_vault.ui.media_grid import (
    MediaFilterProxyModel,
    MediaCardDelegate,
    MediaGridModel,
    MediaGridState,
    MediaGridView,
    MediaImageState,
    MediaItem,
    MediaKind,
)
from music_vault.ui.metadata_tasks import MetadataTaskResult, MetadataTaskRunner
from music_vault.ui.onboarding import (
    FirstRunWizard,
    OnboardingResult,
    inspect_runtime_evidence,
    sanitized_onboarding_config,
    should_show_first_run,
)
from music_vault.ui.party_mode import (
    PARTY_MODE_DEFAULTS,
    PARTY_PRESETS,
    PARTY_QUALITIES,
    PartyAudioAnalysisThread,
    PartyModeWindow,
    normalize_party_mode_settings,
    party_preset_label,
    party_preset_value,
)
from music_vault.ui.party_lyrics import (
    LYRICS_CACHE_SCHEMA_VERSION,
    LYRICS_CONSENT_VERSION,
    LYRICS_DEFAULTS,
    normalize_lyrics_settings,
)
from music_vault.lyrics.cache import LyricsCache
from music_vault.ui.sync_center import (
    SyncCenterController,
    SyncCenterWidget,
    explain_source_managed_removal,
    multi_source_status_payload,
    sync_outcome_summary,
)
from music_vault.ui.theme import COLORS, application_stylesheet, apply_dark_title_bar, repolish
from music_vault.ui.artwork_display import sleeve_pixmap
from music_vault.ui.thumbnail_cache import SleeveBinding, ThumbnailCache
from music_vault.ui.listening_room import ContextLink, DestinationButton, Notice, RoomSurface, TrackHeading
from music_vault.ui.room_style import room_stylesheet


NOW_PLAYING_ROLE = int(Qt.UserRole) + 1
VOLUME_SAVE_DEBOUNCE_MS = 500
FFMPEG_SETUP_URL = "https://github.com/jcjohnson9/music-vault#requirements"
DISCOGS_TOKEN_SETUP_URL = "https://www.discogs.com/settings/developers"
DISCOGS_NOTICE = (
    "This application uses Discogs’ API but is not affiliated with, sponsored or "
    "endorsed by Discogs. “Discogs” is a trademark of Zink Media, LLC."
)
DOWNLOAD_PROFILE_OPTIONS = (
    ("Best Original — Recommended", BEST_ORIGINAL_PROFILE),
    ("MP3 320 Compatibility", MP3_320_COMPATIBILITY_PROFILE),
)


def _config_supports_completion_inference(path: Path) -> bool:
    if not path.exists():
        return True
    try:
        return isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False


class _PolicyGuardedDiscogsTokenStore:
    """Read-only provider view that obeys this process's runtime policy."""

    def __init__(self, delegate: DiscogsTokenStore, policy: RuntimePolicy) -> None:
        self._delegate = delegate
        self._policy = policy

    def read(self) -> str:
        if not self._policy.provider_construction_allowed:
            return ""
        return self._delegate.read()

    def configured(self) -> bool:
        return bool(self.read())


def write_imported_archive(path, identities):
    from music_vault.core.youtube_sync import write_imported_archive as save

    return save(path, identities)


class YouTubeSyncWorker(QThread):
    progress = Signal(str)
    finished_ok = Signal(object)

    def __init__(
        self,
        playlist_url: str,
        output_dir: str,
        audio_quality: str = "320",
        existing_video_ids: frozenset[str] = frozenset(),
        ffmpeg_location: str | None = None,
        download_quality_profile: str = DEFAULT_DOWNLOAD_QUALITY_PROFILE,
        compatibility_mp3_bitrate_kbps: int = (
            DEFAULT_COMPATIBILITY_MP3_BITRATE_KBPS
        ),
    ) -> None:
        super().__init__()
        self.playlist_url = playlist_url
        self.output_dir = output_dir
        self.audio_quality = audio_quality
        self.existing_video_ids = existing_video_ids
        self.ffmpeg_location = ffmpeg_location
        self.download_quality_profile = normalize_download_quality_profile(
            download_quality_profile
        )
        self.compatibility_mp3_bitrate_kbps = (
            DEFAULT_COMPATIBILITY_MP3_BITRATE_KBPS
        )

    def run(self) -> None:
        try:
            from music_vault.core.youtube_sync import (
                AuthorizedYouTubePlaylistSyncer,
                YouTubeSyncConfig,
            )

            output = Path(self.output_dir)
            config = YouTubeSyncConfig(
                playlist_url=self.playlist_url,
                output_dir=output,
                archive_file=youtube_download_archive_path(),
                audio_format="mp3",
                audio_quality=self.audio_quality,
                existing_video_ids=self.existing_video_ids,
                ffmpeg_location=self.ffmpeg_location,
                download_quality_profile=self.download_quality_profile,
                compatibility_mp3_bitrate_kbps=(
                    self.compatibility_mp3_bitrate_kbps
                ),
            )
            syncer = AuthorizedYouTubePlaylistSyncer(config, progress=self.progress.emit)
            result = syncer.sync()
            self.finished_ok.emit(result)
        except Exception as exc:
            self.finished_ok.emit(SyncResult.failed_result(exc))


def should_handle_global_play_pause(
    focus_widget: QWidget | None,
    *,
    active_modal_widget: QWidget | None = None,
    party_mode_active: bool = False,
) -> bool:
    """Return whether application-wide Space may control playback.

    The global shortcut is deliberately conservative.  Text editors and
    controls that have their own meaningful Space interaction keep the key,
    while ordinary page containers may route it to the existing player.
    """

    if party_mode_active or active_modal_widget is not None:
        return False

    widget = focus_widget
    while widget is not None:
        if isinstance(widget, (QLineEdit, QTextEdit, QPlainTextEdit)):
            return False
        if isinstance(widget, QComboBox):
            return False
        if isinstance(widget, QAbstractSpinBox):
            return False
        if isinstance(widget, (QAbstractButton, QAbstractSlider)):
            return False
        if (
            isinstance(widget, QAbstractItemView)
            and widget.state() == QAbstractItemView.EditingState
        ):
            return False
        parent = widget.parentWidget()
        if parent is widget:
            break
        widget = parent

    return True


class _GlobalPlayPauseEventFilter(QObject):
    """Route unmodified Space presses without intercepting focused controls."""

    def __init__(self, callback, party_mode_active, parent: QObject | None = None):
        super().__init__(parent)
        self._callback = callback
        self._party_mode_active = party_mode_active

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type() != QEvent.Type.KeyPress
            or event.key() != Qt.Key.Key_Space
            or event.modifiers() != Qt.KeyboardModifier.NoModifier
            or event.isAutoRepeat()
        ):
            return super().eventFilter(watched, event)
        if not should_handle_global_play_pause(
            QApplication.focusWidget(),
            active_modal_widget=QApplication.activeModalWidget(),
            party_mode_active=bool(self._party_mode_active()),
        ):
            # Returning False is essential: checkboxes, buttons, sliders, and
            # editors must receive their own Space key event normally.
            return super().eventFilter(watched, event)
        self._callback()
        return True


def confirm_discovery_upgrade() -> bool:
    dialog = QMessageBox()
    dialog.setWindowTitle("Music Vault · Library update")
    dialog.setText("Update your library for local discovery?")
    dialog.setInformativeText(
        "Music Vault will back up and verify your database before upgrading it "
        "from version 10 to 11. This adds empty tables for filters and collections. "
        "Music files and tags stay unchanged. Older versions will need the backup.\n\n"
        "Choose Not now to close without upgrading."
    )
    update = dialog.addButton("Back up and update", QMessageBox.ButtonRole.AcceptRole)
    cancel = dialog.addButton("Not now", QMessageBox.ButtonRole.RejectRole)
    dialog.setDefaultButton(cancel)
    dialog.setEscapeButton(cancel)
    dialog.exec()
    return dialog.clickedButton() is update


class MusicVaultWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()

        self.setWindowTitle(f"Music Vault {DISPLAY_VERSION}")

        app_icon_path = icon_path()
        if app_icon_path.exists():
            self.setWindowIcon(QIcon(str(app_icon_path)))
        # Scale stays native even on smaller high-DPI displays.
        available = self.screen().availableGeometry()
        self.setMinimumSize(min(1100, max(940, available.width() - 24)),
                            min(720, max(578, available.height() - 50)))
        self.resize(min(1380, available.width() - 24), min(860, available.height() - 50))

        # Declining a database upgrade must not also migrate the user's
        # preferences. Keep inference in memory until the database is ready.
        self.config = self.load_config(defer_save=True)
        self.discogs_token_store = DiscogsTokenStore(discogs_token_path())
        self._last_ffmpeg_discovery: FFmpegDiscoveryResult | None = None
        if (
            self.config.get("onboarding_completed") is not True
            and self._config_state in {"primary", "missing"}
            and _config_supports_completion_inference(config_path())
            and inspect_runtime_evidence(
                config_file=config_path(), database_file=database_path(),
                api_key_file=youtube_api_key_path(), status_file=app_status_path(),
            ).established
        ):
            # Existing installations predate the guide. Infer completion rather
            # than interrupting or resetting a working personal library.
            self.config["onboarding_completed"] = True
            self._save_startup_preferences = True
        self.volume_percent = normalize_volume_percent(
            self.config.get("volume_percent"),
            DEFAULT_VOLUME_PERCENT,
        )
        self.config["volume_percent"] = self.volume_percent
        self._pending_volume_percent: int | None = None
        self.db = MusicVaultDB(
            youtube_download_root=self.config.get("download_folder"),
            legacy_failure_file=youtube_failed_ids_path(),
            confirm_upgrade=confirm_discovery_upgrade,
        )
        self.runtime_policy = RuntimePolicy.from_environment(
            migration_performed=self.db.migration_performed
        )
        self.playlist_membership_service = PlaylistMembershipService(self.db)
        self.sync_source_service = SyncSourceService(
            self.db,
            membership_service=self.playlist_membership_service,
        )
        if self.db.migrated_from_version != 10 and self._config_state in {"primary", "missing"}:
            if self._save_startup_preferences:
                self.save_config()
            self._migrate_legacy_sync_source_from_config()
        self.sync_center_controller: SyncCenterController | None = None
        self._close_after_sync = False
        self.metadata_service = MetadataService(self.db)
        self._metadata_wake_requested = False
        self._metadata_closing = False
        self.metadata_intelligence_tasks = MetadataTaskRunner(self, max_workers=1)
        self.metadata_intelligence_tasks.completed.connect(
            self.on_metadata_intelligence_task_completed
        )
        self.metadata_intelligence_service = MetadataIntelligenceService(
            self.db,
            lambda: self.config,
            token_store=_PolicyGuardedDiscogsTokenStore(
                self.discogs_token_store,
                self.runtime_policy,
            ),
            discogs_provider_factory=self._create_discogs_metadata_provider,
            musicbrainz_provider_factory=self._create_musicbrainz_metadata_provider,
            runtime_policy=self.runtime_policy,
        )
        self.artist_image_cache = ArtistImageCache()
        if self.runtime_policy.background_provider_work_allowed:
            self._rekey_consolidated_artist_portraits()
        self.artist_image_service = ArtistImageService(
            None,
            self.artist_image_cache,
            provider_factory=partial(
                create_artist_image_provider,
                runtime_policy=self.runtime_policy,
            ),
            parent=self,
        )
        self._pending_artist_image_keys: set[str] = set()
        self._artist_lookup_until: dict[tuple[str, bool], float] = {}
        self._portrait_scan = MetadataTaskRunner(self, max_workers=1)
        self._portrait_scan.completed.connect(self._missing_portraits_ready)
        self.current_track_id: int | None = None
        self.sync_worker: YouTubeSyncWorker | None = None
        self.is_seeking = False
        self._recovery = PlaybackRecovery()
        self.current_view_kind = "library"
        self.current_playlist_id: int | None = None
        self.current_playlist_name = "Library"
        self.autoplay_enabled = True
        self.shuffle_enabled = False
        self.repeat_mode = "off"  # off, all, one
        self.manual_queue: list[int] = []
        self.base_playback_context: dict | None = None
        self.track_row_map: dict[int, int] = {}
        self._playing_row: int | None = None
        self._styled_now_playing_track_id: int | None = None
        self._dark_title_bar_applied = False
        self._dark_title_bar_attempted = False
        self.browser_summary_cache = BrowserSummaryCache()
        self._detail_browser_context = None
        self._metadata_editor: MetadataEditorDialog | None = None
        self._artwork_dialog = None
        self._metadata_remediation_dialog: MetadataRemediationDialog | None = None
        self.browser_summary_loader = BrowserSummaryLoader(self)
        self.browser_summary_loader.loaded.connect(self._browser_summaries_loaded)
        self.browser_summary_loader.failed.connect(self._browser_summaries_failed)
        self.thumbnail_cache = ThumbnailCache(parent=self)
        self._browser_summary_maps: dict[str, dict[str, AlbumSummary | ArtistSummary]] = {
            "albums": {},
            "artists": {},
        }
        self._browser_model_revisions: dict[str, object | None] = {
            "albums": None,
            "artists": None,
        }
        self._browser_scroll_positions = {"albums": 0, "artists": 0}
        self._active_browser_kind: str | None = None

        self.app_sync_status: dict | None = None
        self.party_mode_window: PartyModeWindow | None = None
        self.party_audio_thread: PartyAudioAnalysisThread | None = None
        self.party_mode_active = False
        self.party_audio_reactivity_available = False
        self.party_lyrics_available = False
        self.party_lyrics_synchronized = False

        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.player.setAudioOutput(self.audio_output)
        self.audio_buffer_output = QAudioBufferOutput(self)
        self.player.setAudioBufferOutput(self.audio_buffer_output)
        self.audio_buffer_output.audioBufferReceived.connect(
            self.on_party_audio_buffer_received
        )
        self.audio_output.setVolume(self.volume_percent / 100.0)

        self.volume_save_timer = QTimer(self)
        self.volume_save_timer.setSingleShot(True)
        self.volume_save_timer.setInterval(VOLUME_SAVE_DEBOUNCE_MS)
        self.volume_save_timer.timeout.connect(self.flush_pending_volume_save)

        self.current_audio_device_key = None
        self.use_system_default_audio_output()

        self.audio_device_timer = QTimer(self)
        self.audio_device_timer.timeout.connect(self.use_system_default_audio_output)
        self._media_devices = QMediaDevices(self)
        self._media_devices.audioOutputsChanged.connect(self.use_system_default_audio_output)
        # A few drivers miss a default-only change. Retain a low-frequency fallback.
        self.audio_device_timer.start(30000)

        self.player.positionChanged.connect(self.on_position_changed)
        self.player.durationChanged.connect(self.on_duration_changed)
        self.player.playbackStateChanged.connect(self.on_playback_state_changed)
        self.player.mediaStatusChanged.connect(self._current_media_status)
        self.player.errorOccurred.connect(self._current_media_error)

        self.party_mode_shortcut = QShortcut(QKeySequence(Qt.Key_F11), self)
        self.party_mode_shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self.party_mode_shortcut.activated.connect(self.toggle_party_mode)

        self.global_play_pause_event_filter = _GlobalPlayPauseEventFilter(
            self.on_global_play_pause_shortcut,
            lambda: bool(getattr(self, "party_mode_active", False)),
            self,
        )
        QApplication.instance().installEventFilter(
            self.global_play_pause_event_filter
        )

        self.status_publisher = StatusPublisher(self, export_app_status)
        self.status_publisher.changed.connect(self._refresh_health_display)
        self.listening = ListeningController(self)
        self.listening_library = ListeningLibraryController(self)
        self.build_ui()
        self.update_playback_mode_buttons()
        self.load_library()
        self.load_playlists()
        self.refresh_settings_status()
        self.on_multi_source_status_transition(
            {"active_sync_batch": False, "active_sync_source_index": None}
        )
        self.windows_transport = WindowsTransportController(self)
        self.listening_history = ListeningHistoryBridge(self, self.db.listening)
        self.listening_history.changed.connect(self.listening_library.changed)
        self.listening_history.degraded.connect(
            lambda degraded, _code: self.statusBar().showMessage(
                "Listening history could not be saved completely. Playback is unaffected."
                if degraded else "Listening history is saving again.", 6000,
            )
        )
        if self.runtime_policy.background_provider_work_allowed:
            QTimer.singleShot(0, self.wake_metadata_intelligence)

    def _current_runtime_policy(self) -> RuntimePolicy:
        policy = getattr(self, "runtime_policy", None)
        if isinstance(policy, RuntimePolicy):
            return policy
        database = getattr(self, "db", None)
        return RuntimePolicy.from_environment(
            migration_performed=bool(
                getattr(database, "migration_performed", False)
            )
        )

    def _provider_work_allowed(self) -> bool:
        return MusicVaultWindow._current_runtime_policy(
            self
        ).background_provider_work_allowed

    def _show_provider_deferred(self) -> None:
        reason = self._current_runtime_policy().defer_reason
        messages = {
            "migration_startup": (
                "Provider work deferred until the next launch after database migration."
            ),
            "acceptance_no_network": "Provider work is disabled for this acceptance launch.",
            "acceptance_no_secrets": "Provider work is disabled for this acceptance launch.",
        }
        status_bar = self.statusBar() if hasattr(self, "statusBar") else None
        if status_bar is not None:
            status_bar.showMessage(messages.get(reason, "Provider work is unavailable."), 8000)

    def _runtime_lyrics_settings(self, values: dict) -> dict:
        settings = dict(values)
        if not self._provider_work_allowed():
            settings["lyrics_online_lookup_enabled"] = False
        return settings

    def _create_discogs_metadata_provider(self, token: str):
        record_provider_factory_invocation()
        if not self._current_runtime_policy().provider_construction_allowed:
            raise RuntimeError("Optional provider work is deferred for this launch.")
        from music_vault.metadata.providers.discogs import DiscogsProvider

        return DiscogsProvider(token=token)

    def _create_musicbrainz_metadata_provider(self):
        record_provider_factory_invocation()
        if not self._provider_work_allowed():
            raise RuntimeError("Optional provider work is deferred for this launch.")
        from music_vault.metadata.musicbrainz_enricher import MusicBrainzProvider

        return MusicBrainzProvider()


    def config_file_path(self) -> Path:
        return config_path()

    def _migrate_legacy_sync_source_from_config(self) -> None:
        """Register one genuine persisted legacy URL without exposing or syncing it."""

        for key in (
            "youtube_playlist_url",
            "youtube_sync_playlist_url",
            "playlist_url",
        ):
            value = self.config.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            try:
                normalize_youtube_playlist_source(value)
                self.sync_source_service.create_source(
                    value,
                    destination_kind="library",
                )
            except Exception:
                pass
            return

    def default_config(self) -> dict:
        return {
            "download_folder": str(default_downloads_dir()),
            "audio_quality": "320",
            "download_quality_profile": DEFAULT_DOWNLOAD_QUALITY_PROFILE,
            "compatibility_mp3_bitrate_kbps": (
                DEFAULT_COMPATIBILITY_MP3_BITRATE_KBPS
            ),
            "volume_percent": DEFAULT_VOLUME_PERCENT,
            "artist_image_fetch_enabled": False,
            "onboarding_completed": False,
            **PARTY_MODE_DEFAULTS,
            **LYRICS_DEFAULTS,
            **METADATA_INTELLIGENCE_DEFAULTS,
        }

    def load_config(self, *, defer_save=False) -> dict:
        config = self.default_config()
        path = self.config_file_path()
        saved, self._config_state = read_config(path)
        if saved is not None:
            folder = saved.get("download_folder")
            if not isinstance(folder, str) or not folder.strip() or "\x00" in folder:
                saved.pop("download_folder", None)
            config.update(saved)

        audio_source = saved if isinstance(saved, dict) else config
        migrated_audio, needs_audio_migration = migrate_audio_quality_config(
            audio_source
        )
        config.update(migrated_audio)

        config["volume_percent"] = normalize_volume_percent(
            config.get("volume_percent"),
            DEFAULT_VOLUME_PERCENT,
        )
        # Only the JSON boolean true opts in. Strings and numeric values must
        # never silently enable an external artist-name lookup.
        config["artist_image_fetch_enabled"] = (
            config.get("artist_image_fetch_enabled") is True
        )
        party_source = dict(config)
        needs_party_migration = bool(
            isinstance(saved, dict)
            and "party_mode_config_version" not in saved
        )
        if needs_party_migration:
            party_source.pop("party_mode_config_version", None)
        config.update(normalize_party_mode_settings(party_source))
        config.update(normalize_lyrics_settings(config))
        config.update(normalize_metadata_intelligence_settings(config))
        self._save_startup_preferences = self._config_state == "primary" and (
            needs_party_migration or needs_audio_migration
        )
        if self._save_startup_preferences and not defer_save:
            try:
                write_config(path, config)
            except (OSError, ValueError, TypeError, RecursionError):
                # An unwritable config must never prevent Music Vault startup.
                pass
        return config

    def save_config(self) -> bool:
        try:
            write_config(self.config_file_path(), self.config)
        except (OSError, ValueError, TypeError, RecursionError):
            self.statusBar().showMessage("Settings could not be saved. Check Settings for details.", 6000)
            return False
        self._config_state = "primary"
        return True

    def initialize_volume_controls(self) -> int:
        volume = normalize_volume_percent(
            self.config.get("volume_percent"),
            DEFAULT_VOLUME_PERCENT,
        )
        self.volume_percent = volume
        self.config["volume_percent"] = volume

        previous_signal_state = self.volume_slider.blockSignals(True)
        try:
            self.volume_slider.setValue(volume)
        finally:
            self.volume_slider.blockSignals(previous_signal_state)

        self.audio_output.setVolume(volume / 100.0)
        return volume

    def on_volume_changed(self, value: int) -> None:
        volume = normalize_volume_percent(value, self.volume_percent)
        self.volume_percent = volume
        self.config["volume_percent"] = volume
        self.audio_output.setVolume(volume / 100.0)
        self.update_volume_icon()
        self._pending_volume_percent = volume
        self.volume_save_timer.start()

    def update_volume_icon(self) -> None:
        if not hasattr(self, "volume_icon"):
            return
        self.volume_icon.show_state(self.volume_percent, self.audio_output.isMuted())

    def toggle_mute(self) -> bool:
        self.audio_output.setMuted(not self.audio_output.isMuted())
        return self.audio_output.isMuted()

    def flush_pending_volume_save(self) -> bool:
        if self._pending_volume_percent is None:
            return False

        self.volume_save_timer.stop()
        self.config["volume_percent"] = self._pending_volume_percent
        self.save_config()
        self._pending_volume_percent = None
        return True

    def api_key_path(self) -> Path:
        return youtube_api_key_path()

    def read_saved_api_key(self) -> str:
        """Compatibility shim: an existing credential never goes into a widget."""
        return ""

    def youtube_key_stored(self) -> bool:
        return stored_api_key(self.db)

    def save_youtube_api_key(self) -> None:
        policy = self._current_runtime_policy()
        if policy.startup_provider_work_deferred:
            self._show_provider_deferred()
            return
        try:
            key = validate_youtube_key(self.settings_api_key.text(), policy)
            write_credential(self.api_key_path(), key, policy)
        except (ValueError, OSError):
            QMessageBox.warning(
                self, "Key not saved",
                "Check the new key and access to the data folder. The saved key was not changed.",
            )
            return
        self._youtube_key_changed("YouTube API key saved.")

    def remove_youtube_api_key(self) -> None:
        policy = self._current_runtime_policy()
        if policy.startup_provider_work_deferred:
            self._show_provider_deferred()
            return
        answer = QMessageBox.question(
            self, "Remove YouTube API key?",
            "Sync will need a new key. Downloaded music and playlists will be kept.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            remove_credential(self.api_key_path(), policy)
        except (ValueError, OSError):
            QMessageBox.warning(self, "Key not removed", "Check access to the data folder.")
            return
        self._youtube_key_changed("YouTube API key removed.")

    def _youtube_key_changed(self, message: str) -> None:
        self.settings_api_key.setText("")
        stored = self.youtube_key_stored()
        self.api_key_status.setText(
            "YouTube API Key: Configured" if stored else "YouTube API Key: Missing"
        )
        self.api_status_card.value_label.setText("Key found" if stored else "Missing")
        self.write_app_status()
        self.statusBar().showMessage(message, 4000)

    def write_app_status(self, extra: dict | None = None) -> None:
        try:
            status_extra = {
                "playback": {
                    "is_playing": self.player.playbackState() == QMediaPlayer.PlayingState,
                    "shuffle_enabled": self.shuffle_enabled,
                    "autoplay_enabled": self.autoplay_enabled,
                    "repeat_mode": self.repeat_mode,
                    "queue_count": len(self.manual_queue),
                },
                "party_mode_active": self.party_mode_active,
                "party_mode_preset": str(
                    self.config.get("party_mode_preset", "static")
                ),
                "audio_reactivity_available": (
                    self.party_audio_reactivity_available
                ),
                "party_mode_lyrics_enabled": bool(
                    self.config.get("party_mode_lyrics_enabled") is True
                ),
                "lyrics_available": bool(
                    getattr(self, "party_lyrics_available", False)
                ),
                "lyrics_synchronized": bool(
                    getattr(self, "party_lyrics_synchronized", False)
                ),
                **MusicVaultWindow._current_runtime_policy(self).status_fields(),
            }

            if self.app_sync_status is not None:
                status_extra["sync"] = dict(self.app_sync_status)

            if isinstance(extra, dict):
                for section in ("health", "playback", "sync"):
                    values = extra.get(section)
                    if isinstance(values, dict) and isinstance(status_extra.get(section), dict):
                        status_extra[section].update(values)
                    elif isinstance(values, dict):
                        status_extra[section] = values
                for field in (
                    "party_mode_active",
                    "party_mode_preset",
                    "audio_reactivity_available",
                    "party_mode_lyrics_enabled",
                    "lyrics_available",
                    "lyrics_synchronized",
                ):
                    if field in extra:
                        status_extra[field] = extra[field]

            publisher = getattr(self, "status_publisher", None)
            if publisher is not None:
                publisher.publish(status_extra)
            else:
                export_app_status(self.db, self.config, status_extra)
        except Exception:
            if getattr(self, "status_publisher", None) is not None:
                self.status_publisher.failed = True

    def _ensure_party_audio_thread(self) -> PartyAudioAnalysisThread:
        thread = self.party_audio_thread
        if thread is None or thread.isFinished():
            thread = PartyAudioAnalysisThread(self)
            thread.features_ready.connect(self.on_party_audio_features)
            self.party_audio_thread = thread
            thread.start()
        return thread

    def _shutdown_party_audio_thread(self) -> None:
        thread = self.party_audio_thread
        self.party_audio_thread = None
        if thread is None:
            return
        try:
            thread.features_ready.disconnect(self.on_party_audio_features)
        except (RuntimeError, TypeError):
            pass
        stopped = thread.shutdown()
        if stopped:
            thread.deleteLater()
        else:
            thread.finished.connect(thread.deleteLater)

    def on_party_audio_buffer_received(self, buffer: QAudioBuffer) -> None:
        """Copy one bounded decoded buffer only while Party Mode is active."""

        thread = self.party_audio_thread
        if (
            not self.party_mode_active
            or thread is None
            or not thread.isRunning()
            or not buffer.isValid()
            or buffer.byteCount() <= 0
        ):
            return

        try:
            audio_format = buffer.format()
            channels = int(audio_format.channelCount())
            sample_rate = int(audio_format.sampleRate())
            if channels <= 0 or sample_rate <= 0:
                return

            view = buffer.constData()
            byte_count = min(len(view), 1_048_576)
            pcm = bytes(view[len(view) - byte_count :])
            timestamp_ms = time.monotonic_ns() // 1_000_000
            thread.submit(
                pcm,
                audio_format.sampleFormat(),
                channels,
                sample_rate,
                timestamp_ms,
            )
        except (AttributeError, RuntimeError, TypeError, ValueError):
            # Decoded-audio availability varies by backend. Visual fallback is
            # intentionally sufficient and playback must never be interrupted.
            return

    def on_party_audio_features(self, features: object) -> None:
        window = self.party_mode_window
        if self.party_mode_active and window is not None and window.isVisible():
            window.on_audio_features(features)

    def toggle_party_mode(self) -> None:
        window = self.party_mode_window
        if self.party_mode_active and window is not None and window.isVisible():
            window.close()
            return
        self.open_party_mode()

    def open_party_mode(self) -> None:
        window = self.party_mode_window
        if window is None:
            window = PartyModeWindow(self)
            window.party_closed.connect(self.on_party_mode_closed)
            window.preset_changed.connect(self.on_party_mode_preset_changed)
            window.audio_reactivity_changed.connect(
                self.on_party_audio_reactivity_changed
            )
            window.lyrics_status_changed.connect(
                self.on_party_lyrics_status_changed
            )
            self.party_mode_window = window

        self.party_audio_reactivity_available = False
        self.party_lyrics_available = False
        self.party_lyrics_synchronized = False
        window.apply_settings(self._runtime_lyrics_settings(self.config))
        self._ensure_party_audio_thread()
        self.party_mode_active = True

        screen = QApplication.screenAt(self.frameGeometry().center())
        if screen is None:
            screen = self.screen() or QApplication.primaryScreen()
        window.show_on_screen(screen)
        self.write_app_status()

    def on_party_mode_closed(self) -> None:
        self.party_mode_active = False
        self.party_audio_reactivity_available = False
        self.party_lyrics_available = False
        self.party_lyrics_synchronized = False
        self._shutdown_party_audio_thread()
        self.write_app_status()

    def on_party_mode_preset_changed(self, preset: str) -> None:
        normalized = normalize_party_mode_settings(
            {**self.config, "party_mode_preset": preset}
        )
        self.config.update(normalized)
        if hasattr(self, "settings_party_preset"):
            previous = self.settings_party_preset.blockSignals(True)
            try:
                self.settings_party_preset.setCurrentText(
                    party_preset_label(preset)
                )
            finally:
                self.settings_party_preset.blockSignals(previous)
        self.write_app_status()

    def on_party_audio_reactivity_changed(self, available: bool) -> None:
        normalized = bool(available)
        if normalized == self.party_audio_reactivity_available:
            return
        self.party_audio_reactivity_available = normalized
        self.write_app_status()

    def on_party_lyrics_status_changed(
        self,
        enabled: bool,
        available: bool,
        synchronized: bool,
    ) -> None:
        next_enabled = bool(enabled)
        previous_enabled = bool(
            self.config.get("party_mode_lyrics_enabled", False)
        )
        self.config["party_mode_lyrics_enabled"] = next_enabled
        next_available = bool(available)
        next_synchronized = bool(synchronized)
        if (
            next_enabled == previous_enabled
            and next_available == self.party_lyrics_available
            and next_synchronized == self.party_lyrics_synchronized
        ):
            return
        self.party_lyrics_available = next_available
        self.party_lyrics_synchronized = next_synchronized
        self.write_app_status()

    def build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("AppRoot")
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        body = self._body = QHBoxLayout()
        body.setSpacing(0)
        self.room = RoomSurface()
        self.sidebar = self.build_sidebar()
        self.pages = QStackedWidget()

        self.library_page = self.build_library_page()
        # Keep route widget identities stable while deferring the two optional trees.
        self.sync_page = QWidget()
        self.settings_page = QWidget()

        self.pages.addWidget(self.library_page)
        self.pages.addWidget(self.sync_page)
        self.pages.addWidget(self.settings_page)
        self.pages.currentChanged.connect(self._ensure_page)
        self.pages.currentChanged.connect(self.update_sidebar_navigation_state)
        self.pages.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.room_layout = QVBoxLayout(self.room)
        self.room_layout.setSpacing(0)
        self.room_layout.addWidget(self.listening.navigation_bar())
        self.room_layout.addWidget(self.pages, 1)
        self.pages.currentChanged.connect(self.listening.update_toolbar)
        body.addWidget(self.sidebar)
        body.addWidget(self.room, 1)
        body.addWidget(self.listening.queue_panel())
        self._floating_queue = False
        root_layout.addLayout(body, 1)

        self.player_bar = self.build_player_bar()
        root_layout.addWidget(self.player_bar)
        self.setCentralWidget(root)
        self.statusBar().setSizeGripEnabled(False)
        self.statusBar().hide()
        self._notice = Notice(self)
        self._size_workspace()
        self.apply_styles()
        self.update_sidebar_navigation_state()

    def _ensure_page(self, index: int) -> None:
        if index not in (1, 2):
            return
        page = self.pages.widget(index)
        if page.layout() is not None:
            return
        content = self.build_sync_page() if index == 1 else self.build_settings_page()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(content)
        if index == 2:
            self.refresh_settings_status()

    def build_sidebar(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(11, 11, 11, 12)
        layout.setSpacing(2)

        brand_row = QHBoxLayout()
        brand_row.setSpacing(6)
        logo = QLabel()
        logo.setObjectName("LogoBadge")
        logo.setFixedSize(56, 56)
        logo.setAlignment(Qt.AlignCenter)
        logo.setAccessibleName("Music Vault")
        mark = self.windowIcon().pixmap(logo.size(), self.devicePixelRatioF())
        if mark.isNull():
            mark = render_icon_pixmap("music-note", 36, COLORS["accent"])
        logo.setPixmap(mark)

        brand = QLabel("Music Vault")
        brand.setObjectName("Brand")
        brand_row.addWidget(logo)
        brand_row.addWidget(brand, 1)

        self.library_btn = self.sidebar_button("Tracks", 0, "library")
        self.sync_btn_nav = self.sidebar_button("Sync Center", 1, "sync")
        self.settings_btn = self.sidebar_button("Settings", 2, "settings")
        self.sidebar_button_group = QButtonGroup(self)
        self.sidebar_button_group.setExclusive(True)
        for index, button in enumerate(
            (self.library_btn, self.sync_btn_nav, self.settings_btn)
        ):
            self.sidebar_button_group.addButton(button, index)

        divider = QFrame()
        divider.setObjectName("Divider")
        divider.setFixedHeight(1)

        section = QLabel("PLAYLISTS")
        section.setObjectName("SectionLabel")
        self.create_playlist_btn = self.make_action_button(
            "", "add", self.create_playlist, object_name="NewPlaylist", tooltip="New playlist",
        )
        self.create_playlist_btn.setAccessibleName("New playlist")
        self.create_playlist_btn.setFixedSize(30, 30)
        playlists_heading = QHBoxLayout()
        playlists_heading.setContentsMargins(11, 0, 4, 0)
        playlists_heading.addWidget(section, 1)
        playlists_heading.addWidget(self.create_playlist_btn)

        self.playlists = QListWidget()
        self.playlists.setObjectName("PlaylistList")
        self.playlists.setTextElideMode(Qt.ElideRight)
        self.playlists.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.playlists.setAccessibleName("Playlists")
        self.playlists.itemClicked.connect(self.on_playlist_clicked)
        self.playlists.setMinimumHeight(40)
        self.playlists.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        for key in (Qt.Key_Return, Qt.Key_Enter):
            shortcut = QShortcut(QKeySequence(key), self.playlists)
            shortcut.setContext(Qt.WidgetShortcut)
            shortcut.activated.connect(self._open_selected_playlist)

        layout.addLayout(brand_row)
        layout.addSpacing(13)
        layout.addWidget(self.library_btn)
        self.library_view_buttons = {"library": self.library_btn}
        for kind, label, icon in (
            ("albums", "Albums", "albums"), ("artists", "Artists", "artists"),
            ("recent", "Recently Added", "recently-added"),
            ("liked", "Liked Tracks", "heart"),
            ("recently_played", "Recently Played", "history"),
            ("rediscover", "Rediscover", "rediscover"),
        ):
            button = DestinationButton(label, icon)
            button.clicked.connect(
                lambda checked=False, k=kind, title=label: self.listening.navigate(Route(k, label=title))
            )
            self.sidebar_button_group.addButton(button)
            self.library_view_buttons[kind] = button
            layout.addWidget(button)
        layout.addSpacing(10)
        layout.addWidget(divider)
        layout.addSpacing(7)
        layout.addLayout(playlists_heading)
        layout.addWidget(self.playlists, 1)
        layout.addWidget(self.sync_btn_nav)
        layout.addWidget(self.settings_btn)
        for button in self.sidebar_button_group.buttons():
            button.setFixedHeight(39)

        return sidebar

    def sidebar_button(self, text: str, page_index: int, icon_name: str) -> QPushButton:
        btn = DestinationButton(text, icon_name)
        kind = ("library", "sync", "settings")[page_index]
        btn.clicked.connect(lambda: self.listening.navigate(Route(kind, label=("Library", "Sync Center", "Settings")[page_index])))
        return btn

    def update_sidebar_navigation_state(self, _index: int | None = None) -> None:
        if not hasattr(self, "pages"):
            return
        current = self.pages.currentIndex()
        group = self.sidebar_button_group
        group.setExclusive(False)
        for kind, button in {**self.library_view_buttons, "sync": self.sync_btn_nav, "settings": self.settings_btn}.items():
            parent = {"album_tracks": "albums", "artist_tracks": "artists"}.get(
                self.current_view_kind, self.current_view_kind
            )
            active = (current == 1 and kind == "sync") or (current == 2 and kind == "settings") or (current == 0 and kind == parent)
            button.setChecked(active)
            repolish(button)
        group.setExclusive(True)
        for row in range(self.playlists.count()):
            item = self.playlists.item(row)
            data = item.data(Qt.UserRole) or {}
            item.setSelected(current == 0 and self.current_view_kind == "custom" and data.get("id") == self.current_playlist_id)

    def make_action_button(
        self,
        text: str,
        icon_name: str,
        callback,
        *,
        object_name: str = "SoftButton",
        tooltip: str | None = None,
    ) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(object_name)
        if object_name == "PrimaryButton":
            normal_icon_color = active_icon_color = COLORS["accent_ink"]
        elif object_name == "DangerButton":
            normal_icon_color = COLORS["danger"]
            active_icon_color = COLORS["danger_hover"]
        else:
            normal_icon_color = COLORS["text_secondary"]
            active_icon_color = COLORS["text_primary"]
        button.setIcon(
            ui_icon(
                icon_name,
                18,
                color=normal_icon_color,
                active_color=active_icon_color,
            )
        )
        button.setIconSize(QSize(18, 18))
        button.setCursor(Qt.PointingHandCursor)
        button.setToolTip(tooltip or text)
        button.setAccessibleName(text)
        button.clicked.connect(callback)
        return button




    def build_library_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.playlist_managed_badge = QLabel("Managed")
        self.playlist_managed_badge.setObjectName("ManagedSourceBadge")
        self.playlist_managed_badge.setToolTip(
            "This local playlist is ordered by a saved synchronization source."
        )
        self.playlist_managed_badge.setAccessibleName("Managed source playlist")
        self.playlist_managed_badge.hide()
        self.page_subtitle = QLabel(page)
        self.page_subtitle.setTextFormat(Qt.PlainText)
        self.page_subtitle.hide()
        hero = self.heading = TrackHeading(self)
        self.page_title = hero.title
        self.track_count_label = hero.count
        action_row = hero.controls
        self.import_btn = self.make_action_button(
            "Import", "import", self.import_music_folder,
            object_name="ImportFolder",
            tooltip="Import a folder of local music",
        )
        self.import_btn.setAccessibleName("Import a folder")
        self.add_playlist_btn = self.make_action_button(
            "Add to Playlist", "playlists", self.add_selected_to_playlist
        )
        self.queue_next_btn = self.make_action_button(
            "Add to queue", "queue-next", self.queue_selected_next,
            tooltip="Append this track after anything already queued (FIFO)",
        )
        self.library_overflow = OverflowActionButton(self)
        self.library_overflow.setToolTip("More library actions")
        self.library_overflow.setAccessibleName("More library actions")
        self.library_overflow.add_action(
            "Remove From Playlist",
            "remove",
            self.remove_selected_from_current_playlist,
            destructive=True,
        )
        self.edit_metadata_action = self.library_overflow.add_action(
            "Edit Metadata", "metadata", self.open_metadata_editor
        )
        self.edit_metadata_action.setEnabled(False)
        self.find_art_action = self.library_overflow.add_action(
            "Find album art…", "albums", lambda: self.find_album_art(self.selected_track_id()),
        )
        self.find_art_action.setEnabled(False)
        self.library_overflow.add_action(
            "Review Library Metadata", "metadata", self.open_metadata_remediation
        )
        self.library_overflow.add_action(
            "Review Missing Files", "warning", self.remove_missing_tracks,
        )
        self.library_overflow.add_action(
            "Rescan embedded art", "refresh", self.refresh_artwork
        )

        self.context_play_btn = self.make_action_button("Play", "play", self.play_current_view, object_name="PrimaryButton")
        self.context_shuffle_btn = self.make_action_button("Shuffle", "shuffle", self.shuffle_current_view)
        self.queue_next_btn.setObjectName("QueueTrack")
        self.context_play_btn.setFixedSize(91, 36)
        self.context_shuffle_btn.setFixedHeight(34)
        self.library_overflow.setFixedSize(34, 34)
        action_row.addWidget(self.context_play_btn)
        action_row.addWidget(self.context_shuffle_btn)
        action_row.addWidget(self.queue_next_btn)
        action_row.addWidget(self.library_overflow)
        self.add_playlist_btn.setParent(page)
        self.add_playlist_btn.hide()
        self.library_overflow.add_action("Import Folder", "import", self.import_music_folder)
        self.library_overflow.add_action("New Playlist", "add", self.create_playlist)
        self.library_overflow.add_action("Add to Playlist", "playlists", self.add_selected_to_playlist)
        self.library_overflow.add_action("Recently Added", "recently-added", lambda: self.listening.navigate(Route("recent", label="Recently Added")))
        self.library_overflow.add_action("Downloaded", "downloaded", lambda: self.listening.navigate(Route("downloaded", label="Downloaded")))
        self.library_overflow.add_action("Unavailable favorites", "heart", self.listening_library.open_unavailable_favorites)

        self.search_box = SearchField(
            placeholder="Search songs, artists, albums...",
            parent=page,
        )
        self.search_box.textChanged.connect(self.filter_library)
        self.search_box.setObjectName("SearchBox")
        self.search_box.setAccessibleName("Search the current music view")

        self.track_count_card = self.stat_card("Tracks", "0")
        self.download_folder_card = self.stat_card("Downloads", "Ready")
        self.api_status_card = self.stat_card("API", "Checking...")
        for card in (self.track_count_card, self.download_folder_card, self.api_status_card):
            card.setParent(page)
            card.hide()

        table_card = QFrame()
        table_card.setObjectName("RoomTracks")
        table_layout = QVBoxLayout(table_card)
        table_layout.setContentsMargins(0, 0, 0, 0)
        table_layout.setSpacing(0)

        self.artist_section_selector = QComboBox()
        self.artist_section_selector.setObjectName("ArtistSectionSelector")
        self.artist_section_selector.setAccessibleName("Artist track section")
        self.artist_section_selector.setMinimumWidth(190)
        self.artist_section_selector.currentIndexChanged.connect(
            self.on_artist_section_changed
        )
        self.artist_section_selector.hide()
        hero.aux.layout().insertWidget(0, self.artist_section_selector)

        self.library_table = TrackTableView(thumbnail_cache=self.thumbnail_cache)
        self.library_table.setObjectName("LibraryTable")
        self.library_table.doubleClicked.connect(self.play_selected)
        self.library_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.library_table.customContextMenuRequested.connect(self.open_song_context_menu)
        self.library_table.selected_tracks_changed.connect(self.update_metadata_action_state)
        self.library_table.row_action.connect(self.listening.row_action)

        self.library_empty_state = EmptyState(
            "library",
            "Your library is ready for music",
            "Import a folder to begin building your local collection.",
            action_text="Import folder", parent=table_card,
        )
        self.search_empty_state = EmptyState(
            "search",
            "No matching tracks",
            "Try a shorter title, artist, or album search.",
            action_text="Clear filter", parent=table_card,
        )
        self.library_empty_state.action_button.clicked.connect(self._empty_track_action)
        self.search_empty_state.action_button.clicked.connect(self.search_box.clear)
        self.library_body_stack = QStackedWidget()
        self.library_body_stack.setObjectName("LibraryBodyStack")
        self.library_body_stack.addWidget(self.library_table)
        self.library_body_stack.addWidget(self.library_empty_state)
        self.library_body_stack.addWidget(self.search_empty_state)

        table_layout.addWidget(self.library_body_stack, 1)

        browser_page = QFrame()
        browser_page.setObjectName("RoomBrowser")
        browser_layout = QVBoxLayout(browser_page)
        browser_layout.setContentsMargins(0, 0, 0, 0)
        browser_layout.setSpacing(0)
        self.browser_action_btn = self.make_action_button(
            "Enable Artist Photos",
            "artists",
            self.confirm_enable_artist_photos,
        )
        self.browser_action_btn.setFixedHeight(34)
        self.browser_action_btn.hide()
        hero.controls.insertWidget(0, self.browser_action_btn)
        self.uncatalogued_btn = self.make_action_button(
            "Uncatalogued", "albums", self._open_uncatalogued,
        )
        self.retry_browser_btn = self.make_action_button("Try again", "refresh", self.refresh_current_view)
        for button in (self.uncatalogued_btn, self.retry_browser_btn):
            button.setFixedHeight(34)
            button.hide()
            hero.controls.insertWidget(0, button)

        self.album_browser_model = MediaGridModel(parent=browser_page)
        self.artist_browser_model = MediaGridModel(parent=browser_page)
        self.album_browser_proxy = MediaFilterProxyModel(browser_page)
        self.artist_browser_proxy = MediaFilterProxyModel(browser_page)
        self.album_browser_proxy.setSourceModel(self.album_browser_model)
        self.artist_browser_proxy.setSourceModel(self.artist_browser_model)
        self.album_browser_model.bind_thumbnail_cache(self.thumbnail_cache)
        self.artist_browser_model.bind_thumbnail_cache(self.thumbnail_cache)

        self.browser_view = MediaGridView(browser_page)
        self.browser_view.item_opened.connect(self.open_browser_item)
        self.browser_view.item_context_requested.connect(self.show_browser_context_menu)
        self.browser_view.visible_items_changed.connect(self.load_visible_browser_images)

        browser_layout.addWidget(self.browser_view, 1)

        self.library_content_stack = QStackedWidget()
        self.library_content_stack.addWidget(table_card)
        self.library_content_stack.addWidget(browser_page)

        layout.addWidget(hero)
        layout.addWidget(self.library_content_stack, 1)

        return page


    def sync_metric_card(self, label: str, value: str) -> QFrame:
        card = QFrame()
        card.setObjectName("SyncMetricCard")

        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(4)

        value_label = QLabel(value)
        value_label.setObjectName("SyncMetricValue")

        text_label = QLabel(label)
        text_label.setObjectName("MutedLabel")

        card.value_label = value_label

        layout.addWidget(value_label)
        layout.addWidget(text_label)

        return card

    def reset_sync_dashboard(self) -> None:
        if hasattr(self, "sync_status_card"):
            self.sync_status_card.value_label.setText("Idle")

        if hasattr(self, "sync_downloaded_card"):
            self.sync_downloaded_card.value_label.setText("0")

        if hasattr(self, "sync_skipped_card"):
            self.sync_skipped_card.value_label.setText("—")

        if hasattr(self, "sync_failed_card"):
            self.sync_failed_card.value_label.setText("0")

        if hasattr(self, "sync_progress"):
            self.sync_progress.setRange(0, 100)
            self.sync_progress.setValue(0)
            self.sync_progress.setFormat("Ready")
        self.set_sync_visual_state("idle")

    def set_sync_status(self, status: str) -> None:
        if hasattr(self, "sync_status_card"):
            self.sync_status_card.value_label.setText(status)

        if hasattr(self, "sync_progress") and self.sync_progress.maximum() != 0:
            self.sync_progress.setFormat(status)

    def set_sync_visual_state(self, state: str) -> None:
        normalized = state if state in {
            "idle", "syncing", "complete", "complete_with_issues", "failed"
        } else "idle"
        for widget_name in (
            "sync_status_card",
            "sync_failed_card",
            "sync_progress",
            "youtube_log",
        ):
            widget = getattr(self, widget_name, None)
            if widget is not None:
                widget.setProperty("syncState", normalized)
                repolish(widget)

    def clear_sync_log(self) -> None:
        if hasattr(self, "youtube_log"):
            self.youtube_log.clear()

        self.reset_sync_dashboard()

    def update_sync_quality_label(self) -> None:
        if hasattr(self, "sync_quality_label"):
            profile = normalize_download_quality_profile(
                self.config.get("download_quality_profile")
            )
            label = next(
                label for label, value in DOWNLOAD_PROFILE_OPTIONS if value == profile
            )
            self.sync_quality_label.setText(f"Saved profile: {label}")


    def build_sync_page(self) -> QWidget:
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)

        self.sync_center = SyncCenterWidget(page)
        self.sync_center.reveal_track_requested.connect(self.show_track_in_folder)
        self.sync_center.phone_requested.connect(self.send_to_android)
        self.sync_center_controller = SyncCenterController(
            self.sync_center,
            self.sync_source_service,
            normalize_source=normalize_youtube_playlist_source,
            orchestrator_factory=self.create_multi_source_orchestrator,
            playlist_provider=self.db.list_playlists,
            playlist_creator=self.db.create_playlist,
            download_folder_provider=self.saved_source_download_folder,
            dialog_parent=self,
        )
        self.sync_center_controller.sources_changed.connect(
            self.on_sync_sources_changed
        )
        self.sync_center_controller.sync_started.connect(
            lambda: self.write_app_status()
        )
        self.sync_center_controller.sync_finished.connect(
            self.multi_source_sync_finished
        )
        self.sync_center_controller.status_transition.connect(
            self.on_multi_source_status_transition
        )

        # Compatibility aliases retain the established single-result helpers
        # and older non-network UI checks without exposing the obsolete URL form.
        self.youtube_sync_btn = self.sync_center.sync_all_button
        self.youtube_log = self.sync_center.activity_log
        self.sync_progress = self.sync_center.progress
        self.sync_status_card = self.sync_center.summary_cards["completed_sources"]
        self.sync_downloaded_card = self.sync_center.summary_cards["downloaded"]
        self.sync_skipped_card = self.sync_center.summary_cards["existing"]
        self.sync_failed_card = self.sync_center.summary_cards["failed_items"]

        self.youtube_url = QLineEdit(page)
        self.youtube_url.setAccessibleName("Legacy authorized YouTube playlist URL")
        self.youtube_url.hide()
        self.youtube_output = QLineEdit(
            self.config.get("download_folder", str(default_downloads_dir())),
            page,
        )
        self.youtube_output.hide()
        self.youtube_confirm = QCheckBox(page)
        self.youtube_confirm.setChecked(False)
        self.youtube_confirm.hide()
        self.sync_quality_label = QLabel(page)
        self.sync_quality_label.hide()

        self.sync_scroll = QScrollArea()
        self.sync_scroll.setObjectName("SyncScroll")
        self.sync_scroll.setWidgetResizable(True)
        self.sync_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.sync_scroll.setWidget(self.sync_center)
        page_layout.addWidget(self.sync_scroll)

        self.sync_center.start_allowed = self._provider_work_allowed()
        self.sync_center_controller.refresh(preserve_detail=False)
        self._refresh_health_display()

        return page

    def send_to_android(self) -> None:
        controller = self.sync_center_controller
        if ((self.sync_worker is not None and self.sync_worker.isRunning())
                or (controller is not None and controller._batch_running())
                or self.library_scan_active()):
            self.statusBar().showMessage("Finish the sync or scan before sending playlists.", 5000)
            return
        from music_vault.ui.phone_transfer import TransferDialog

        dialog = TransferDialog(self.db, self._current_runtime_policy(), self)
        try:
            dialog.exec()
        finally:
            dialog.revoke()
            dialog.deleteLater()

    def saved_source_download_folder(self, source) -> str | None:
        try:
            folder = SourceDownloadFolders(
                self.db, self.config.get("download_folder") or default_downloads_dir()
            ).get(source)
            return str(folder) if folder is not None else None
        except (OSError, ValueError):
            return "Unavailable — check the download folder in Settings"

    def create_multi_source_orchestrator(self, progress, transition):
        """Create a worker-thread-owned database/service/orchestrator graph."""

        if not self._provider_work_allowed():
            raise RuntimeError("Synchronization is disabled for this launch.")
        from music_vault.core.multi_source_sync import MultiSourceSyncOrchestrator

        worker_db = MusicVaultDB(
            self.db.db_path,
            backup_dir=self.db.backup_dir,
            youtube_download_root=self.config.get("download_folder"),
        )
        membership = PlaylistMembershipService(worker_db)
        service = SyncSourceService(worker_db, membership_service=membership)
        orchestrator = MultiSourceSyncOrchestrator(
            worker_db,
            self.config.get("download_folder", str(default_downloads_dir())),
            archive_file=youtube_download_archive_path(),
            audio_quality=str(self.config.get("audio_quality", "320")),
            download_quality_profile=normalize_download_quality_profile(
                self.config.get("download_quality_profile")
            ),
            compatibility_mp3_bitrate_kbps=(
                DEFAULT_COMPATIBILITY_MP3_BITRATE_KBPS
            ),
            ffmpeg_location=(
                str(self.config.get("ffmpeg_location") or "").strip() or None
            ),
            source_service=service,
            membership_service=membership,
            progress=progress,
            transition_callback=transition,
        )
        orchestrator._music_vault_worker_db = worker_db
        return orchestrator

    def on_sync_sources_changed(self) -> None:
        self.load_playlists()
        if self.current_view_kind == "custom":
            self.refresh_current_view()
        self.refresh_settings_status()
        self.on_multi_source_status_transition({})

    def on_multi_source_status_transition(self, values: object) -> None:
        sources = self.sync_source_service.list_active()
        status = {
            "last_sync_playlist_title": None,
            "last_sync_playlist_id": None,
            "last_sync_failures": [],
            "last_sync_error": None,
            "sync_source_count": len(sources),
            "enabled_sync_source_count": sum(source.enabled for source in sources),
        }
        if isinstance(values, dict):
            status.update(values)
        self.app_sync_status = status
        self.write_app_status()

    def multi_source_sync_finished(self, result: object) -> None:
        sources = self.sync_source_service.list_active()
        self.app_sync_status = multi_source_status_payload(
            result,
            sync_source_count=len(sources),
            enabled_sync_source_count=sum(source.enabled for source in sources),
        )
        if int(getattr(result, "total_imported", 0) or 0):
            self.invalidate_browser_data(BrowserInvalidationReason.YOUTUBE_IMPORT)
            # Includes partial batches: successfully committed imports already
            # have their own pending jobs. Do not wait for a later app restart.
            self.wake_metadata_intelligence()
        self.load_playlists()
        self.refresh_current_view()
        self.refresh_settings_status()
        self.write_app_status()
        status = str(getattr(result, "status", "failed"))
        summary = sync_outcome_summary(result)
        reused_profiles = getattr(result, "reused_quality_profile_counts", {})
        reused_codecs = getattr(result, "reused_stored_codec_counts", {})
        if isinstance(reused_profiles, dict) and any(reused_profiles.values()):
            profile_labels = {
                "best_original": "Best Original",
                "mp3_320_compatibility": "MP3 320 Compatibility",
                "legacy_youtube_mp3": "Legacy YouTube MP3",
                "local_import": "Local Original",
                "unknown": "Unknown",
            }
            profile_summary = ", ".join(
                f"{profile_labels.get(profile, 'Unknown')} {int(count)}"
                for profile, count in sorted(reused_profiles.items())
                if int(count) > 0
            )
            codec_summary = ", ".join(
                f"{str(codec).upper()} {int(count)}"
                for codec, count in sorted(
                    reused_codecs.items()
                    if isinstance(reused_codecs, dict)
                    else ()
                )
                if int(count) > 0
            )
            summary += f"\nAlready in library: {profile_summary}."
            if codec_summary:
                summary += f" Stored codecs: {codec_summary}."
            summary += " See Files for actual folders."
        if status == "complete":
            QMessageBox.information(self, "Source synchronization complete", summary)
        else:
            QMessageBox.warning(self, "Source synchronization result", summary)

    def update_settings_quality_description(self, _index: int = -1) -> None:
        combo = getattr(self, "settings_download_quality_profile", None)
        label = getattr(self, "settings_quality_description", None)
        if combo is None or label is None:
            return
        label.setText(profile_description(combo.currentData()))

    def build_settings_page(self) -> QWidget:
        from music_vault.ui.preferences import Preferences, group

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        header = QHBoxLayout()
        header.setContentsMargins(0, 8, 2, 6)
        title = QLabel("Settings")
        title.setObjectName("AdminTitle")
        header.addWidget(title, 1)
        self.preferences = Preferences(page)
        listening = self.preferences.section("Listening")
        files = self.preferences.section("Files && library")
        artwork = self.preferences.section("Artwork")
        providers = self.preferences.section("Providers")
        privacy = self.preferences.section("Privacy && shortcuts")
        advanced = self.preferences.section("Advanced")
        self.settings_scroll = self.preferences.widget(0)
        release_title = QLabel("This installation")

        self.release_status = QLabel()
        self.release_status.setObjectName("StatusLine")
        self.release_status.setWordWrap(True)

        self.runtime_data_status = QLabel()
        self.runtime_data_status.setObjectName("StatusLine")
        self.runtime_data_status.setWordWrap(True)

        self.change_ffmpeg_btn = self.make_action_button(
            "Change FFmpeg Location", "folder", self.choose_ffmpeg_location
        )
        self.shortcut_btn = self.make_action_button(
            "Create or Update Shortcut", "settings", self.create_desktop_shortcut
        )
        self.reopen_guide_btn = self.make_action_button(
            "Reopen First-Run Guide", "refresh", self.reopen_first_run_guide
        )
        shortcut_actions = QHBoxLayout()
        shortcut_actions.addWidget(self.shortcut_btn)
        shortcut_actions.addWidget(self.reopen_guide_btn)
        shortcut_actions.addStretch()

        youtube_title = QLabel("YouTube Sync")
        youtube_title.setObjectName("CardTitle")

        self.settings_api_key = QLineEdit()
        self.settings_api_key.setObjectName("SearchBox")
        self.settings_api_key.setPlaceholderText("Paste a new key, then select Save Key")
        self.settings_api_key.setEchoMode(QLineEdit.Password)
        self.settings_api_key.setAccessibleName("YouTube API key")
        self.settings_save_key = self.make_action_button(
            "Save Key", "settings", self.save_youtube_api_key,
            tooltip="Save or replace the stored YouTube API key. Saved keys are never displayed.",
        )
        self.settings_remove_key = self.make_action_button(
            "Remove Key", "remove", self.remove_youtube_api_key, object_name="DangerButton",
        )
        key_row = QHBoxLayout()
        for widget in (self.settings_api_key, self.settings_save_key, self.settings_remove_key):
            widget.setEnabled(self._provider_work_allowed())
            key_row.addWidget(widget)
        key_row.setStretch(0, 1)

        folder_label = QLabel("Default Download Folder")
        folder_label.setObjectName("MutedLabel")

        folder_row = QHBoxLayout()
        self.settings_download_folder = QLineEdit()
        self.settings_download_folder.setObjectName("SearchBox")
        self.settings_download_folder.setAccessibleName("Default download folder")
        self.settings_download_folder.setText(
            self.config.get("download_folder", str(default_downloads_dir()))
        )

        choose_folder_btn = self.make_action_button(
            "Choose", "folder", self.choose_default_download_folder
        )
        open_downloads_btn = self.make_action_button(
            "Open Downloads", "downloaded", self.open_default_download_folder
        )

        folder_row.addWidget(self.settings_download_folder, 1)
        folder_row.addWidget(choose_folder_btn)
        folder_row.addWidget(open_downloads_btn)

        quality_label = QLabel("Future Download Profile")
        quality_label.setObjectName("MutedLabel")

        self.settings_download_quality_profile = QComboBox()
        self.settings_download_quality_profile.setObjectName("QualityProfileCombo")
        self.settings_download_quality_profile.setAccessibleName(
            "Future download quality profile"
        )
        for profile_label, profile_value in DOWNLOAD_PROFILE_OPTIONS:
            self.settings_download_quality_profile.addItem(
                profile_label,
                profile_value,
            )
        selected_profile = normalize_download_quality_profile(
            self.config.get("download_quality_profile")
        )
        profile_index = self.settings_download_quality_profile.findData(
            selected_profile
        )
        self.settings_download_quality_profile.setCurrentIndex(max(0, profile_index))

        self.settings_quality_description = QLabel(
            profile_description(selected_profile)
        )
        self.settings_quality_description.setObjectName("StatusLine")
        self.settings_quality_description.setWordWrap(True)
        self.settings_download_quality_profile.currentIndexChanged.connect(
            self.update_settings_quality_description
        )

        # One-release compatibility control for older callers and persisted
        # configurations. The visible profile control above is authoritative.
        self.settings_quality = QComboBox()
        self.settings_quality.setObjectName("QualityCombo")
        self.settings_quality.setAccessibleName("Download audio quality")
        self.settings_quality.addItems(["192", "256", "320"])

        quality = str(self.config.get("audio_quality", "320"))

        if quality in ["192", "256", "320"]:
            self.settings_quality.setCurrentText(quality)
        else:
            self.settings_quality.setCurrentText("320")
        self.settings_quality.hide()

        ffmpeg_location_label = QLabel("FFmpeg Location")
        ffmpeg_location_label.setObjectName("MutedLabel")
        self.settings_ffmpeg_location = QLineEdit()
        self.settings_ffmpeg_location.setObjectName("SearchBox")
        self.settings_ffmpeg_location.setAccessibleName("FFmpeg location")
        self.settings_ffmpeg_location.setPlaceholderText(
            "Optional folder containing ffmpeg.exe and ffprobe.exe"
        )
        self.settings_ffmpeg_location.setText(
            str(self.config.get("ffmpeg_location") or "")
        )

        metadata_title = QLabel("Metadata Intelligence")
        metadata_title.setObjectName("CardTitle")
        metadata_description = QLabel(
            "Consent-gated Discogs-first catalogue matching can enrich new imports "
            "in the background. MusicBrainz remains an optional secondary provider."
        )
        metadata_description.setObjectName("MutedLabel")
        metadata_description.setWordWrap(True)

        discogs_notice = QLabel(DISCOGS_NOTICE)
        discogs_notice.setObjectName("StatusLine")
        discogs_notice.setWordWrap(True)

        discogs_token_label = QLabel("Personal Discogs Token")
        discogs_token_label.setObjectName("MutedLabel")
        self.settings_discogs_token = QLineEdit()
        self.settings_discogs_token.setObjectName("SearchBox")
        self.settings_discogs_token.setEchoMode(QLineEdit.Password)
        self.settings_discogs_token.setPlaceholderText(
            "Configured tokens are never displayed; enter a new token to replace it"
        )
        self.settings_discogs_token.setAccessibleName("Personal Discogs token")

        discogs_actions = QGridLayout()
        save_discogs_token_btn = self.make_action_button(
            "Save Token", "settings", self.save_discogs_token
        )
        remove_discogs_token_btn = self.make_action_button(
            "Remove Token", "remove", self.remove_discogs_token,
            object_name="DangerButton",
        )
        test_discogs_btn = self.make_action_button(
            "Test Connection", "refresh", self.test_discogs_connection
        )
        discogs_guide_btn = self.make_action_button(
            "Open Discogs Token Setup Guide", "settings", self.open_discogs_token_guide
        )
        discogs_actions.addWidget(save_discogs_token_btn, 0, 0)
        discogs_actions.addWidget(remove_discogs_token_btn, 0, 1)
        discogs_actions.addWidget(test_discogs_btn, 1, 0)
        discogs_actions.addWidget(discogs_guide_btn, 1, 1)
        discogs_actions.setColumnStretch(2, 1)

        self.discogs_provider_status = QLabel()
        self.discogs_provider_status.setObjectName("StatusLine")
        self.discogs_provider_status.setWordWrap(True)

        intelligence_settings = normalize_metadata_intelligence_settings(self.config)
        self.settings_metadata_intelligence = QCheckBox(
            "Enable Automatic Metadata Intelligence"
        )
        self.settings_metadata_intelligence.setChecked(
            intelligence_settings["metadata_intelligence_enabled"]
        )
        self.settings_metadata_intelligence.clicked.connect(
            self.on_metadata_intelligence_setting_clicked
        )
        self.settings_metadata_discogs = QCheckBox("Use Discogs")
        self.settings_metadata_discogs.setChecked(
            intelligence_settings["metadata_discogs_enabled"]
        )
        self.settings_metadata_musicbrainz = QCheckBox(
            "Use MusicBrainz as Secondary Provider"
        )
        self.settings_metadata_musicbrainz.setChecked(
            intelligence_settings["metadata_musicbrainz_secondary_enabled"]
        )
        self.settings_metadata_writeback = QCheckBox(
            "Automatically Write High-Confidence Text Tags"
        )
        self.settings_metadata_writeback.setChecked(
            intelligence_settings["metadata_writeback_enabled"]
        )
        self.settings_metadata_artwork = QCheckBox(
            "Fill missing art from verified Discogs releases"
        )
        self.settings_metadata_artwork.setChecked(
            intelligence_settings["metadata_fill_missing_artwork_enabled"]
        )
        self.settings_thumbnail_upgrade = QCheckBox(
            "Also replace unlocked video thumbnails with verified album covers"
        )
        self.settings_thumbnail_upgrade.setToolTip(
            "Applies to matched editions in approved metadata jobs. "
            "Keeps the original thumbnail and never writes an image to the audio file."
        )
        self.settings_thumbnail_upgrade.setChecked(
            intelligence_settings["metadata_upgrade_source_thumbnails_enabled"]
        )
        for prerequisite in (
            self.settings_metadata_intelligence, self.settings_metadata_discogs,
            self.settings_metadata_artwork,
        ):
            prerequisite.toggled.connect(self._update_thumbnail_upgrade_control)
        self._update_thumbnail_upgrade_control()
        self.settings_metadata_scan_existing = QCheckBox(
            "Scan Existing Library After Setup"
        )
        self.settings_metadata_scan_existing.setChecked(
            intelligence_settings["metadata_scan_existing_after_setup"]
        )
        intelligence_options = QVBoxLayout()
        intelligence_options.addWidget(self.settings_metadata_intelligence)
        intelligence_options.addWidget(self.settings_metadata_discogs)
        intelligence_options.addWidget(self.settings_metadata_musicbrainz)
        intelligence_options.addWidget(self.settings_metadata_writeback)

        metadata_actions = QHBoxLayout()
        analyze_existing_btn = self.make_action_button(
            "Analyze and Fix Existing Library",
            "metadata",
            self.start_existing_library_intelligence,
        )
        metadata_dashboard_btn = self.make_action_button(
            "Open Metadata Intelligence Dashboard",
            "metadata",
            self.open_metadata_intelligence_dashboard,
        )
        metadata_actions.addWidget(analyze_existing_btn)
        metadata_actions.addWidget(metadata_dashboard_btn)
        metadata_actions.addStretch(1)
        self.metadata_intelligence_status = QLabel()
        self.metadata_intelligence_status.setObjectName("StatusLine")
        self.metadata_intelligence_status.setWordWrap(True)

        party_mode_title = QLabel("Party Mode")
        party_mode_title.setObjectName("CardTitle")
        party_mode_description = QLabel(
            "Choose the full-screen visual preset, performance limits, and "
            "overlay behavior. Press F11 anywhere in Music Vault to enter."
        )
        party_mode_description.setObjectName("MutedLabel")
        party_mode_description.setWordWrap(True)

        party_controls = QGridLayout()
        party_controls.setHorizontalSpacing(16)
        party_controls.setVerticalSpacing(10)

        party_preset_label = QLabel("Visual Preset")
        party_preset_label.setObjectName("MutedLabel")
        self.settings_party_preset = QComboBox()
        self.settings_party_preset.setObjectName("QualityCombo")
        self.settings_party_preset.setAccessibleName("Party Mode visual preset")
        self.settings_party_preset.addItems(
            [preset.title() for preset in PARTY_PRESETS]
        )

        party_quality_label = QLabel("Visual Quality")
        party_quality_label.setObjectName("MutedLabel")
        self.settings_party_quality = QComboBox()
        self.settings_party_quality.setObjectName("QualityCombo")
        self.settings_party_quality.setAccessibleName("Party Mode visual quality")
        self.settings_party_quality.addItems(
            [quality.title() for quality in PARTY_QUALITIES]
        )

        party_frame_rate_label = QLabel("Frame Rate")
        party_frame_rate_label.setObjectName("MutedLabel")
        self.settings_party_frame_rate = QComboBox()
        self.settings_party_frame_rate.setObjectName("QualityCombo")
        self.settings_party_frame_rate.setAccessibleName("Party Mode frame rate")
        self.settings_party_frame_rate.addItems(
            ["Auto", "30 FPS", "60 FPS"]
        )

        party_timeout_label = QLabel("Overlay Timeout")
        party_timeout_label.setObjectName("MutedLabel")
        self.settings_party_overlay_timeout = QSpinBox()
        self.settings_party_overlay_timeout.setObjectName("QualityCombo")
        self.settings_party_overlay_timeout.setAccessibleName(
            "Party Mode overlay timeout in seconds"
        )
        self.settings_party_overlay_timeout.setRange(1, 10)
        self.settings_party_overlay_timeout.setSuffix(" seconds")

        party_controls.addWidget(party_preset_label, 0, 0)
        party_controls.addWidget(self.settings_party_preset, 1, 0)
        party_controls.addWidget(party_quality_label, 0, 1)
        party_controls.addWidget(self.settings_party_quality, 1, 1)
        party_controls.addWidget(party_frame_rate_label, 2, 0)
        party_controls.addWidget(self.settings_party_frame_rate, 3, 0)
        party_controls.addWidget(party_timeout_label, 2, 1)
        party_controls.addWidget(self.settings_party_overlay_timeout, 3, 1)

        self.settings_party_reduced_motion = QCheckBox(
            "Use reduced motion"
        )
        self.settings_party_reduced_motion.setAccessibleName(
            "Use reduced motion in Party Mode"
        )
        self.settings_party_show_artwork = QCheckBox(
            "Show current artwork"
        )
        self.settings_party_show_artwork.setAccessibleName(
            "Show current artwork in Party Mode"
        )
        self.settings_party_auto_hide = QCheckBox(
            "Automatically hide controls"
        )
        self.settings_party_auto_hide.setAccessibleName(
            "Automatically hide Party Mode controls"
        )

        party_options_row = QVBoxLayout()
        party_options_row.addWidget(self.settings_party_reduced_motion)
        party_options_row.addWidget(self.settings_party_show_artwork)
        party_options_row.addWidget(self.settings_party_auto_hide)

        lyrics_title = QLabel("Party Mode Lyrics")
        lyrics_title.setObjectName("CardTitle")
        lyrics_description = QLabel(
            "Lyrics are off by default. Music Vault checks private manual, "
            "same-stem sidecar, embedded, and cached lyrics before any optional "
            "LRCLIB request."
        )
        lyrics_description.setObjectName("MutedLabel")
        lyrics_description.setWordWrap(True)
        self.settings_lyrics_enabled = QCheckBox("Show lyrics in Party Mode")
        self.settings_lyrics_enabled.setAccessibleName(
            "Show lyrics in Party Mode"
        )
        self.settings_lyrics_online = QCheckBox(
            "Enable online lyrics lookup through LRCLIB"
        )
        self.settings_lyrics_online.setAccessibleName(
            "Enable online lyrics lookup through LRCLIB"
        )
        self.settings_lyrics_online.clicked.connect(
            self.on_lyrics_online_setting_clicked
        )
        lyrics_options_row = QVBoxLayout()
        lyrics_options_row.addWidget(self.settings_lyrics_enabled)
        lyrics_options_row.addWidget(self.settings_lyrics_online)

        self.lyrics_provider_status = QLabel("Lyrics Provider: LRCLIB")
        self.lyrics_provider_status.setObjectName("StatusLine")
        self.lyrics_cache_status = QLabel()
        self.lyrics_cache_status.setObjectName("StatusLine")
        self.lyrics_cache_status.setWordWrap(True)
        lyrics_actions = QHBoxLayout()
        clear_lyrics_cache_btn = self.make_action_button(
            "Clear Lyrics Cache",
            "remove",
            self.clear_lyrics_cache,
            object_name="DangerButton",
        )
        open_lyrics_cache_btn = self.make_action_button(
            "Open Lyrics Folder",
            "folder",
            self.open_lyrics_cache_folder,
        )
        lyrics_actions.addWidget(clear_lyrics_cache_btn)
        lyrics_actions.addWidget(open_lyrics_cache_btn)
        lyrics_actions.addStretch(1)

        save_btn = QPushButton("Save Settings")
        save_btn.setObjectName("SavePreferences")
        save_btn.setIcon(
            ui_icon(
                "settings",
                18,
                color=COLORS["accent_ink"],
                active_color=COLORS["accent_ink"],
            )
        )
        save_btn.setToolTip("Save Music Vault settings")
        save_btn.setAccessibleName("Save Music Vault settings")
        save_btn.clicked.connect(self.save_settings_from_ui)

        artist_images_title = QLabel("Artist Photos")
        artist_images_title.setObjectName("CardTitle")
        artist_images_description = QLabel(
            "Optional private lookup for canonical artists. Existing valid cache "
            "wins, followed by MusicBrainz-linked Wikimedia, full-size Discogs "
            "when your personal token is configured, then strict Wikimedia "
            "fallback. Cached photos remain local."
        )
        artist_images_description.setObjectName("MutedLabel")
        artist_images_description.setWordWrap(True)

        self.settings_artist_images_enabled = QCheckBox(
            "Enable external artist-photo fetching"
        )
        self.settings_artist_images_enabled.setAccessibleName(
            "Enable external artist-photo fetching"
        )
        self.settings_artist_images_enabled.setChecked(
            self.config.get("artist_image_fetch_enabled") is True
        )
        self.settings_artist_images_enabled.clicked.connect(
            self.on_artist_image_setting_clicked
        )

        artist_images_row = QGridLayout()
        self.refresh_missing_artist_images_btn = self.make_action_button(
            "Refresh Missing Artist Photos",
            "refresh",
            self.refresh_missing_artist_photos,
        )
        self.refresh_missing_artist_images_btn.setEnabled(
            self._provider_work_allowed()
        )
        clear_artist_images_btn = self.make_action_button(
            "Clear Artist Photos",
            "remove",
            self.clear_artist_image_cache,
            object_name="DangerButton",
        )
        open_artist_images_btn = self.make_action_button(
            "Open Artist Cache",
            "folder",
            self.open_artist_image_cache_folder,
        )
        artist_images_row.addWidget(self.refresh_missing_artist_images_btn, 0, 0)
        artist_images_row.addWidget(open_artist_images_btn, 0, 1)
        artist_images_row.addWidget(clear_artist_images_btn, 1, 0)
        artist_images_row.setColumnStretch(2, 1)

        self.artist_images_status = QLabel()
        self.artist_images_status.setObjectName("StatusLine")
        self.artist_images_status.setWordWrap(True)

        maintenance_title = QLabel("Maintenance")
        maintenance_title.setObjectName("CardTitle")

        self.source_maintenance_status = QLabel()
        self.source_maintenance_status.setObjectName("StatusLine")
        self.source_maintenance_status.setWordWrap(True)

        open_data_btn = self.make_action_button(
            "Open Runtime Data Folder", "folder", self.open_data_folder
        )
        clear_failed_btn = self.make_action_button(
            "Clear Failure History", "remove", self.clear_failed_downloads,
            object_name="DangerButton",
        )
        open_source_root_btn = self.make_action_button(
            "Open Downloads Folder",
            "folder",
            self.open_source_download_root,
        )
        refresh_btn = self.make_action_button(
            "Refresh Status", "refresh", self.refresh_settings_status
        )
        clean_btn = self.make_action_button(
            "Review Missing Files", "warning", self.remove_missing_tracks,
        )

        file_actions = QHBoxLayout()
        file_actions.addWidget(open_data_btn)
        file_actions.addWidget(open_source_root_btn)
        file_actions.addStretch()

        status_title = QLabel("Status")
        status_title.setObjectName("CardTitle")

        self.api_key_status = QLabel()
        self.api_key_status.setObjectName("StatusLine")
        self.api_key_status.setWordWrap(True)

        self.ffmpeg_status = QLabel()
        self.ffmpeg_status.setObjectName("StatusLine")
        self.ffmpeg_status.setWordWrap(True)

        self.db_status = QLabel()
        self.db_status.setObjectName("StatusLine")
        self.db_status.setWordWrap(True)

        self.config_status = QLabel()
        self.config_status.setObjectName("StatusLine")
        self.config_status.setWordWrap(True)

        self.quality_inventory_status = QLabel()
        self.quality_inventory_status.setObjectName("StatusLine")
        self.quality_inventory_status.setWordWrap(True)

        self.app_status_line = QLabel()
        self.app_status_line.setObjectName("StatusLine")
        self.app_status_line.setWordWrap(True)

        self.save_preferences_button = save_btn
        header.addWidget(save_btn)
        layout.addLayout(header)
        layout.addWidget(self.preferences, 1)
        group(listening, party_mode_title, party_mode_description, party_controls, party_options_row)
        group(listening, lyrics_title, lyrics_description, lyrics_options_row,
              self.lyrics_provider_status, self.lyrics_cache_status, lyrics_actions)
        group(files, "Downloads", folder_label, folder_row, quality_label,
              self.settings_download_quality_profile, self.settings_quality_description, self.settings_quality)
        group(files, maintenance_title, self.source_maintenance_status, file_actions, clean_btn)
        group(files, "Import and sync quality", self.quality_inventory_status)
        group(artwork, "Album covers",
              "For one track, right-click and choose Find album art. Automatic covers require "
              "metadata matching and Discogs in Providers. Existing locks stay in effect.",
              self.settings_metadata_artwork, self.settings_thumbnail_upgrade)
        group(artwork, artist_images_title, artist_images_description, self.settings_artist_images_enabled,
              artist_images_row, self.artist_images_status)
        group(providers, youtube_title, self.api_key_status, key_row)
        group(providers, metadata_title, metadata_description, intelligence_options,
              self.settings_metadata_scan_existing, metadata_actions, self.metadata_intelligence_status)
        group(providers, "Discogs", discogs_notice, discogs_token_label,
              self.settings_discogs_token, discogs_actions, self.discogs_provider_status)
        group(privacy, "Local history",
              "Likes and listening history are stored on this computer. You can review history from "
              "Recently Played. Lyrics, artist photos and catalogue matching have separate online controls.",
              self.make_action_button("View listening history", "history", self.listening_library.open_history))
        group(privacy, "Shortcuts",
              "Ctrl+K   Search everywhere       Ctrl+F   Filter this view\n"
              "Alt+Left / Right   Back / Forward       Ctrl+Shift+Q   Queue\n"
              "Space   Play or pause       F11   Party Mode       Esc   Dismiss",
              shortcut_actions)
        group(advanced, "Sync tools", ffmpeg_location_label, self.settings_ffmpeg_location,
              self.change_ffmpeg_btn, self.ffmpeg_status)
        group(advanced, status_title, self.db_status, self.config_status, self.app_status_line, refresh_btn)
        group(advanced, release_title, self.release_status, self.runtime_data_status)
        group(advanced, "Failure history",
              "Clearing the list removes recorded failures. It does not repair or download files.",
              clear_failed_btn)
        for section in (listening, files, artwork, providers, privacy, advanced):
            section.addStretch(1)

        return page

    def build_player_bar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("PlayerBar")
        bar.setFixedHeight(96)
        layout = QGridLayout(bar)
        layout.setContentsMargins(16, 6, 16, 6)
        layout.setHorizontalSpacing(8)
        # Equal wings keep the transport centered even with long credits or a docked queue.
        for column, weight in enumerate((3, 4, 3)):
            layout.setColumnStretch(column, weight)

        left_region = QFrame()
        left_region.setObjectName("PlayerRegion")
        left_region.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        left_layout = QHBoxLayout(left_region)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(12)

        self.cover_art = QLabel()
        self.cover_art.setObjectName("CoverArt")
        self.cover_art.setFixedSize(64, 64)
        self.cover_art.setAlignment(Qt.AlignCenter)
        self._dock_art = SleeveBinding(
            self.thumbnail_cache, self.cover_art, 64, radius=10.0,
            placeholder=render_icon_pixmap("music-note", 30, COLORS["text_primary"]),
        )

        track_info = QVBoxLayout()
        track_info.setSpacing(4)
        track_info.setContentsMargins(0, 0, 0, 0)

        self.now_title = ElidedLabel("No track selected")
        self.now_title.setObjectName("NowTitle")

        self.now_artist = ElidedLabel("Double-click a song to play")
        self.now_artist.setObjectName("MutedLabel")

        self.transport_note = ElidedLabel()
        self.transport_note.setObjectName("TransportNote")
        self.transport_note.hide()
        self.player.mediaStatusChanged.connect(self._transport_note)
        self.player.playbackStateChanged.connect(self._transport_note)
        self.player.errorOccurred.connect(self._transport_note)
        self.audio_output.mutedChanged.connect(self._transport_note)
        track_info.addStretch(1)
        track_info.addWidget(self.now_title)
        track_info.addWidget(self.now_artist)
        track_info.addWidget(self.transport_note)
        track_info.addStretch(1)
        left_layout.addWidget(self.cover_art)
        left_layout.addLayout(track_info, 1)
        left_layout.addWidget(self.listening_library.like_button(bar))
        self._dock_art.master.changed.connect(self.room.set_track)
        self._context_links = [
            ContextLink(widget, self.listening.return_to_context)
            for widget in (self.cover_art, self.now_title)
        ]

        self.player_center = QFrame()
        self.player_center.setObjectName("PlayerCenter")
        self.player_center.setMinimumWidth(260)
        self.player_center.setMaximumWidth(580)
        center_layout = QVBoxLayout(self.player_center)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(3)

        controls = QHBoxLayout()
        controls.setSpacing(10)
        controls.addStretch(1)
        self.prev_btn = IconButton(
            "previous", "Previous track", size=22, variant="circle", parent=bar
        )
        self.prev_btn.setObjectName("CircleButton")
        self.prev_btn.clicked.connect(self.play_previous)

        self.play_btn = IconButton(
            "play", "Play or pause", size=24, variant="play", parent=bar
        )
        self.play_btn.setObjectName("PlayButton")
        self.play_btn.setToolTip("Play or pause (Space)")
        self.play_btn.setAccessibleDescription(
            "Play or pause the current track. Keyboard shortcut: Space."
        )
        self.play_btn.setProperty("accessibleShortcut", "Space")
        self.play_btn.setIcon(
            ui_icon(
                "play",
                24,
                color=COLORS["app_background"],
                active_color=COLORS["app_background"],
            )
        )
        self.play_btn.clicked.connect(self.toggle_play)

        self.next_btn = IconButton(
            "next", "Next track", size=22, variant="circle", parent=bar
        )
        self.next_btn.setObjectName("CircleButton")
        self.next_btn.clicked.connect(self.play_next)
        self.shuffle_btn = QPushButton()
        self.shuffle_btn.setObjectName("ModeButton")
        self.shuffle_btn.setIcon(ui_icon("shuffle", 17))
        self.shuffle_btn.setFixedWidth(34)
        self.shuffle_btn.setToolTip("Toggle shuffle")
        self.shuffle_btn.setAccessibleName("Toggle shuffle")
        self.shuffle_btn.clicked.connect(self.toggle_shuffle)

        self.repeat_btn = QPushButton()
        self.repeat_btn.setObjectName("ModeButton")
        self.repeat_btn.setIcon(ui_icon("repeat", 17))
        self.repeat_btn.setFixedWidth(34)
        self.repeat_btn.setToolTip("Cycle repeat mode")
        self.repeat_btn.setAccessibleName("Cycle repeat mode")
        self.repeat_btn.clicked.connect(self.cycle_repeat)
        self.play_btn.setFixedSize(42, 42)
        for button in (self.shuffle_btn, self.prev_btn, self.play_btn, self.next_btn, self.repeat_btn):
            if button is not self.play_btn:
                button.setFixedSize(34, 34)
            button.setCursor(Qt.PointingHandCursor)
            controls.addWidget(button)
        controls.addStretch(1)

        self.progress_slider = QSlider(Qt.Horizontal)
        self.progress_slider.setObjectName("ProgressSlider")
        self.progress_slider.setAccessibleName("Playback position")
        self.progress_slider.sliderPressed.connect(self.on_slider_pressed)
        self.progress_slider.sliderReleased.connect(self.on_slider_released)

        time_row = QHBoxLayout()
        self.elapsed_label = QLabel("0:00")
        self.elapsed_label.setObjectName("TinyLabel")
        self.duration_label = QLabel("0:00")
        self.duration_label.setObjectName("TinyLabel")
        self.progress_slider.setFixedHeight(22)
        self.elapsed_label.setAlignment(Qt.AlignVCenter | Qt.AlignRight)
        self.elapsed_label.setMinimumWidth(40)
        self.duration_label.setMinimumWidth(40)
        time_row.setSpacing(9)
        time_row.addWidget(self.elapsed_label)
        time_row.addWidget(self.progress_slider, 1)
        time_row.addWidget(self.duration_label)
        center_layout.addStretch(1)
        center_layout.addLayout(controls)
        center_layout.addLayout(time_row)
        center_layout.addStretch(1)

        right_region = QFrame()
        right_region.setObjectName("PlayerRegion")
        right_region.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        right_layout = QHBoxLayout(right_region)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(5)
        right_layout.addStretch(1)
        self.autoplay_btn = QPushButton("Auto")
        self.autoplay_btn.setObjectName("ModeButtonActive")
        self.autoplay_btn.setIcon(ui_icon("autoplay", 16))
        self.autoplay_btn.setFixedWidth(58)
        self.autoplay_btn.setToolTip("Toggle autoplay next track")
        self.autoplay_btn.setAccessibleName("Toggle autoplay")
        self.autoplay_btn.clicked.connect(self.toggle_autoplay)
        self.party_mode_btn = IconButton(
            "party-mode",
            "Party Mode (F11)",
            "Open Party Mode",
            size=18,
            variant="circle",
            parent=bar,
        )
        self.party_mode_btn.setObjectName("CircleButton")
        self.party_mode_btn.clicked.connect(self.toggle_party_mode)
        self.volume_icon = VolumeButton(bar)
        self.volume_icon.clicked.connect(self.toggle_mute)
        self.audio_output.mutedChanged.connect(self.update_volume_icon)
        self.volume_slider = QSlider(Qt.Horizontal)
        self.volume_slider.setObjectName("VolumeSlider")
        self.volume_slider.setAccessibleName("Playback volume")
        self.volume_slider.setMinimumWidth(96)
        self.volume_slider.setMaximumWidth(118)
        self.volume_slider.setRange(0, 100)
        self.initialize_volume_controls()
        self.volume_slider.valueChanged.connect(self.on_volume_changed)
        self.update_volume_icon()
        self.queue_label = self.listening.queue_button
        for button, width in (
            (self.autoplay_btn, 64), (self.queue_label, 54), (self.party_mode_btn, 34),
            (self.volume_icon, 30),
        ):
            button.setFixedSize(width, 34)
            button.setCursor(Qt.PointingHandCursor)
            right_layout.addWidget(button)
        right_layout.addWidget(self.volume_slider)
        layout.addWidget(left_region, 0, 0)
        layout.addWidget(self.player_center, 0, 1)
        layout.addWidget(right_region, 0, 2)

        return bar

    def stat_card(self, label: str, value: str) -> QFrame:
        card = QFrame()
        card.setObjectName("StatCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 14, 18, 14)

        value_label = QLabel(value)
        value_label.setObjectName("StatValue")

        text_label = QLabel(label)
        text_label.setObjectName("MutedLabel")

        card.value_label = value_label

        layout.addWidget(value_label)
        layout.addWidget(text_label)

        return card


    def apply_styles(self) -> None:
        self.setStyleSheet(application_stylesheet() + room_stylesheet())


    def rebuild_track_row_map(self) -> dict[int, int]:
        self.track_row_map = build_track_row_map(self.library_table.visible_track_ids())
        return dict(self.track_row_map)

    def locate_visible_track_row(self, track_id: int | None) -> int | None:
        return self.library_table.row_for_track_id(track_id)

    def locate_track_row_in_table(self, track_id: int | None) -> int | None:
        return self.library_table.row_for_track_id(track_id)

    def library_table_is_currently_visible(self) -> bool:
        if hasattr(self, "pages") and hasattr(self, "library_page"):
            if self.pages.currentWidget() is not self.library_page:
                return False
        if hasattr(self, "library_content_stack"):
            if self.library_content_stack.currentIndex() != 0:
                return False
        return True

    def restore_table_selection(self, track_id: int | None) -> int | None:
        self.library_table.restore_selection(
            () if track_id is None else (track_id,), current_track_id=track_id
        )
        return self.library_table.row_for_track_id(track_id)

    def set_playing_row_treatment(self, row: int, playing: bool) -> None:
        track_id = self.library_table.track_id_at(row)
        if track_id is not None:
            self.library_table.set_now_playing(track_id if playing else None)

    def apply_now_playing_row_state(
        self,
        *,
        select_if_visible: bool = False,
        scroll_if_visible: bool = False,
    ) -> int | None:
        self.library_table.set_now_playing(self.current_track_id)
        row = self.library_table.row_for_track_id(self.current_track_id)
        self._playing_row = row
        self._styled_now_playing_track_id = self.current_track_id
        if row is None or not self.library_table_is_currently_visible():
            return row
        if select_if_visible:
            self.library_table.select_track(self.current_track_id)
        if scroll_if_visible:
            self.library_table.scroll_to_track(self.current_track_id)
        return row

    def update_now_playing_indicator(
        self,
        track_id: int,
        *,
        select_if_visible: bool = True,
        scroll_if_visible: bool = True,
    ) -> int | None:
        self.current_track_id = int(track_id)
        return self.apply_now_playing_row_state(
            select_if_visible=select_if_visible,
            scroll_if_visible=scroll_if_visible,
        )

    def load_library(self, tracks=None, title: str | None = None, subtitle: str | None = None) -> None:
        self._remember_browser_scroll()
        self._active_browser_kind = None
        if hasattr(self, "artist_section_selector") and self.current_view_kind != "artist_tracks":
            self.artist_section_selector.hide()
        if hasattr(self, "library_content_stack"):
            self.library_content_stack.setCurrentIndex(0)

        if tracks is None:
            tracks = self.db.list_tracks()

        hidden = frozenset()
        if self.current_view_kind in {"library", "recent", "downloaded"}:
            hidden = LibraryAvailability(self.db).hidden_track_ids()
            if hidden:
                tracks = [row for row in tracks if row["id"] not in hidden]

        selected_track_id = self.selected_track_id()

        self.library_table.set_tracks(self._with_cover_sources(tracks))
        self.track_row_map = {}
        self._playing_row = None
        self._styled_now_playing_track_id = None

        self.track_count_card.value_label.setText(str(len(tracks)))
        self.page_subtitle.setText(subtitle or "")
        self.update_managed_playlist_presentation()
        self.listening_library.refresh_favorites()
        self.heading.show_view(title, self.library_table.track_model.rows(), self.listening.detail_summary())
        self.page_title.setAccessibleDescription(self.page_subtitle.text())
        self.listening.update_toolbar()

        if not tracks and hasattr(self, "library_empty_state"):
            local = self.current_view_kind == "library"
            action = self.library_empty_state.action_button
            self._empty_hidden = bool(hidden)
            label = "Review missing files" if hidden else "Import folder" if local else "Browse tracks"
            action.setText(label)
            action.setAccessibleName(label)
            if self.current_view_kind == "custom":
                self.library_empty_state.title_label.setText("This playlist is empty")
                self.library_empty_state.description_label.setText(
                    "Add a track from Library to begin this playlist."
                )
            elif hidden:
                self.library_empty_state.title_label.setText("No visible tracks here")
                self.library_empty_state.description_label.setText(
                    "Use Review Missing Files to restore hidden tracks."
                )
            elif not local:
                self.library_empty_state.title_label.setText("No tracks here yet")
                self.library_empty_state.description_label.setText(
                    "Downloads appear here after a successful import." if self.current_view_kind == "downloaded"
                    else "Browse all tracks to find something else to listen to."
                )
            else:
                self.library_empty_state.title_label.setText(
                    "Your library is ready for music"
                )
                self.library_empty_state.description_label.setText(
                    "Import a folder to begin building your local collection."
                )

        self.filter_library(self.search_box.text() if hasattr(self, "search_box") else "")
        self.restore_table_selection(selected_track_id)
        self.apply_now_playing_row_state()
        self.update_metadata_action_state()
        self.write_app_status()

    def _empty_track_action(self):
        if getattr(self, "_empty_hidden", False):
            self.remove_missing_tracks()
        elif self.current_view_kind == "library":
            self.import_music_folder()
        else:
            self.listening.navigate(Route("library", label="Tracks"))

    def _open_selected_playlist(self):
        item = self.playlists.currentItem()
        if item is not None:
            self.on_playlist_clicked(item)

    def update_managed_playlist_presentation(self) -> None:
        badge = getattr(self, "playlist_managed_badge", None)
        if badge is None:
            return
        managed = None
        if self.current_view_kind == "custom" and self.current_playlist_id is not None:
            managed = next(
                (
                    playlist
                    for playlist in self.db.list_playlists()
                    if int(playlist["id"]) == int(self.current_playlist_id)
                    and bool(playlist["source_managed"])
                ),
                None,
            )
        badge.setVisible(managed is not None)
        if managed is not None:
            self.page_subtitle.setText(
                "Managed from a saved YouTube source. Manual additions appear after source tracks."
            )

    def load_playlists(self) -> None:
        self.playlists.clear()

        def add_sidebar_item(
            label: str,
            kind: str,
            playlist_id: int | None = None,
            managing_source_id: int | None = None,
        ) -> None:
            item = QListWidgetItem(label)
            icon_name = {
                "library": "library",
                "recent": "recently-added",
                "downloaded": "downloaded",
                "albums": "albums",
                "artists": "artists",
                "new": "add",
                "custom": "sync" if managing_source_id is not None else "playlists",
            }.get(kind, "playlists")
            item.setIcon(ui_icon(icon_name, 18))
            item.setToolTip(
                f"{label}\nManaged from a saved source"
                if managing_source_id is not None
                else label
            )
            item.setData(Qt.UserRole, {
                "kind": kind,
                "id": playlist_id,
                "name": label,
                "managing_source_id": managing_source_id,
            })
            self.playlists.addItem(item)

        for playlist in self.db.list_playlists():
            add_sidebar_item(
                playlist["name"],
                "custom",
                playlist["id"],
                (
                    int(playlist["managing_source_id"])
                    if playlist["managing_source_id"] is not None
                    else None
                ),
            )
        self.update_sidebar_navigation_state()


    def rounded_cover_pixmap(
        self,
        source: QPixmap,
        size: int,
        radius: float = 14.0,
        *,
        dpr: float | None = None,
    ) -> QPixmap:
        return sleeve_pixmap(
            source, size, dpr=self.devicePixelRatioF() if dpr is None else dpr, radius=radius,
        )

    def _with_cover_sources(self, tracks):
        # Keep a cheap current reference for all rows. Load alternate strings
        # in bulk, then let the visible-row workers decode only when needed.
        try:
            alternatives = source_fallbacks(self.db.conn, (
                row["id"] for row in tracks if "cover_path" in row.keys() and row["cover_path"]
            ))
        except sqlite3.Error:
            return tracks
        if not alternatives:
            return tracks
        return [
            dict(row, cover_alternatives=alternatives[row["id"]])
            if row["id"] in alternatives else row
            for row in tracks
        ]

    def _browser_model(self, kind: str) -> MediaGridModel:
        return self.album_browser_model if kind == "albums" else self.artist_browser_model

    def _browser_proxy(self, kind: str) -> MediaFilterProxyModel:
        return self.album_browser_proxy if kind == "albums" else self.artist_browser_proxy

    def _remember_browser_scroll(self) -> None:
        if self._active_browser_kind and hasattr(self, "browser_view"):
            self._browser_scroll_positions[self._active_browser_kind] = (
                self.browser_view.verticalScrollBar().value()
            )

    def _activate_browser_view(self, kind: str) -> None:
        if self._active_browser_kind != kind:
            self._remember_browser_scroll()
        self._active_browser_kind = kind
        proxy = self._browser_proxy(kind)
        if self.browser_view.model() is not proxy:
            self.browser_view.setModel(proxy)
        self.browser_view.setAccessibleName(
            "Album browser" if kind == "albums" else "Artist browser"
        )
        scroll_position = self._browser_scroll_positions.get(kind, 0)

        def restore_scroll() -> None:
            if self._active_browser_kind == kind and self.browser_view.model() is proxy:
                self.browser_view.verticalScrollBar().setValue(scroll_position)

        QTimer.singleShot(0, restore_scroll)

    def _request_browser_summaries(self, kind: str) -> None:
        self.retry_browser_btn.hide()
        self.uncatalogued_btn.hide()
        revision = browser_revision(self.db.conn)
        browser_kind = BrowserKind(kind)
        cached = self.browser_summary_cache.get(browser_kind, revision)
        if cached is not None:
            self._apply_browser_summaries(kind, cached, revision)
            return

        self.browser_view.set_view_state(
            MediaGridState.LOADING,
            f"Loading {kind.title()}",
            "Preparing your local library summary.",
            "albums" if kind == "albums" else "artist-unknown",
        )
        token = self.browser_summary_cache.token(browser_kind, revision)
        db_path = Path(getattr(self.db, "db_path", database_path()))
        query = (
            partial(load_album_summaries, db_path)
            if kind == "albums"
            else partial(load_artist_summaries, db_path)
        )
        self.browser_summary_loader.request(kind, token, query)

    def _browser_summaries_loaded(
        self,
        kind: str,
        _request_token: int,
        cache_token: object,
        summaries: object,
    ) -> None:
        try:
            accepted = self.browser_summary_cache.put(cache_token, tuple(summaries))
        except (TypeError, ValueError):
            accepted = False
        if not accepted or self._active_browser_kind != kind:
            return
        if self.current_view_kind != kind:
            return
        self._apply_browser_summaries(kind, tuple(summaries), cache_token.revision)

    def _browser_summaries_failed(
        self,
        kind: str,
        _request_token: int,
        _cache_token: object,
        message: str,
    ) -> None:
        if self._active_browser_kind != kind or self.current_view_kind != kind:
            return
        self.retry_browser_btn.show()
        self.track_count_card.value_label.setText("0")
        self.browser_view.set_view_state(
            MediaGridState.ERROR,
            f"Could not load {kind.title()}",
            message,
            "error",
        )

    @staticmethod
    def _track_count_text(count: int) -> str:
        return f"{count} track" if int(count) == 1 else f"{count} tracks"

    def _album_media_item(self, summary: AlbumSummary) -> MediaItem:
        facts = []
        if summary.edition_count > 1:
            facts.append(f"{summary.edition_count} editions")
        if summary.canonical_year:
            facts.append(str(summary.canonical_year))
        facts.append(self._track_count_text(summary.track_count))
        credit = "Not grouped by album" if summary.key.virtual_kind else summary.album_artist
        cover_path = summary.representative_cover_path
        return MediaItem(
            key=summary.browser_key,
            kind=MediaKind.ALBUM,
            title=summary.album_title,
            subtitle=" • ".join(filter(None, (credit, *facts))),
            credit_line=credit,
            facts="  ·  ".join(facts),
            artwork_path=cover_path,
            cover_alternatives=summary.cover_alternatives,
            image_state=(MediaImageState.LOADING if cover_path else MediaImageState.MISSING),
        )

    def _artist_media_item(self, summary: ArtistSummary) -> MediaItem:
        # Artist cards deliberately start with no track cover. A dedicated
        # artist-image cache may supply an artwork path later.
        details = [self._track_count_text(summary.track_count)]
        if summary.featured_track_count:
            details.append(f"{summary.featured_track_count} featured")
        if summary.collaboration_track_count:
            details.append(f"{summary.collaboration_track_count} collaboration")
        if summary.group_appearance_track_count:
            details.append(
                f"{summary.group_appearance_track_count} group appearance"
                + ("s" if summary.group_appearance_track_count != 1 else "")
            )
        return MediaItem(
            key=summary.browser_key,
            kind=MediaKind.ARTIST,
            title=summary.display_name,
            subtitle=" • ".join(details),
            credit_line=details[0],
            facts="  ·  ".join(details[1:]),
            artwork_path=None,
            image_state=MediaImageState.MISSING,
        )

    def _apply_browser_summaries(
        self,
        kind: str,
        summaries: tuple[AlbumSummary | ArtistSummary, ...],
        revision: object,
    ) -> None:
        model = self._browser_model(kind)
        proxy = self._browser_proxy(kind)
        changed = self._browser_model_revisions.get(kind) != revision
        if changed and kind == "artists":
            # A canonical card can acquire new provider identity while its old
            # request is in flight. Retire that generation before replacing the
            # summaries; rejecting its stale callback must not strand the card.
            self.artist_image_service.cancel_all()
            self._pending_artist_image_keys.clear()
            self._artist_lookup_until.clear()
        self._browser_summary_maps[kind] = {
            summary.browser_key: summary for summary in summaries
        }
        if changed:
            items = (
                tuple(self._album_media_item(summary) for summary in summaries)
                if kind == "albums"
                else tuple(self._artist_media_item(summary) for summary in summaries)
            )
            model.set_items(items)
            model.set_thumbnail_generation(self.thumbnail_cache.generation)
            self._browser_model_revisions[kind] = revision
            self._browser_scroll_positions[kind] = 0
            self.browser_view.clearSelection()

        proxy.set_filter_text(self.search_box.text() if hasattr(self, "search_box") else "")
        self.track_count_card.value_label.setText(str(proxy.rowCount()))
        self.heading.set_count(proxy.rowCount(), len(summaries))
        self.heading.count.show()
        self.retry_browser_btn.hide()
        self.uncatalogued_btn.setVisible(kind == "albums" and any(
            summary.key.virtual_kind == "singles_uncatalogued" for summary in summaries
        ))
        if not summaries:
            title = "No albums yet" if kind == "albums" else "No artists yet"
            description = (
                "Imported tracks with album metadata will appear here."
                if kind == "albums"
                else "Imported artist metadata will appear here."
            )
            self.browser_view.set_view_state(
                MediaGridState.EMPTY,
                title,
                description,
                "albums" if kind == "albums" else "artist-unknown",
            )
        elif proxy.rowCount() == 0:
            self.browser_view.set_view_state(
                MediaGridState.EMPTY,
                "No matching cards",
                "Try a shorter album or artist search.",
                "search",
            )
        else:
            self.browser_view.set_view_state(MediaGridState.CONTENT)
        self.browser_view.schedule_visible_items()
        self.listening.restore_browser_view(kind)

    def show_album_browser(self) -> None:
        self.current_view_kind = "albums"
        self.current_playlist_id = None
        self.current_playlist_name = "Albums"
        self.library_content_stack.setCurrentIndex(1)
        self._show_browser_heading("Albums")
        self._activate_browser_view("albums")
        self._request_browser_summaries("albums")

    def show_artist_browser(self) -> None:
        self.current_view_kind = "artists"
        self.current_playlist_id = None
        self.current_playlist_name = "Artists"
        self.library_content_stack.setCurrentIndex(1)
        self._show_browser_heading("Artists")
        self._activate_browser_view("artists")
        self._request_browser_summaries("artists")

    def _show_browser_heading(self, label):
        self.artist_section_selector.hide()
        self.playlist_managed_badge.hide()
        self.page_subtitle.clear()
        self.heading.show_view(label, ())
        self.heading.count.hide()
        self.listening.update_toolbar()

    def _open_uncatalogued(self) -> None:
        if self.current_view_kind == "albums":
            for summary in self._browser_summary_maps["albums"].values():
                if summary.key.virtual_kind == "singles_uncatalogued":
                    self.open_album(summary.browser_key)
                    return

    def open_browser_item(self, browser_key: str) -> None:
        if self._active_browser_kind == "albums":
            self.open_album(browser_key)
        elif self._active_browser_kind == "artists":
            self.open_artist(browser_key)

    def show_browser_context_menu(self, browser_key: str, global_position) -> None:
        summary = self._browser_summary_maps.get(self._active_browser_kind or "", {}).get(
            browser_key
        )
        if summary is None:
            return
        menu = QMenu(self)
        action = menu.addAction(
            ui_icon("albums" if self._active_browser_kind == "albums" else "artists", 18),
            "Open Album" if self._active_browser_kind == "albums" else "Open Artist",
        )
        action.triggered.connect(lambda: self.open_browser_item(browser_key))
        if self._active_browser_kind == "albums" and isinstance(summary, AlbumSummary):
            find_cover = menu.addAction(ui_icon("albums", 18), "Find album art…")
            find_cover.triggered.connect(lambda: self.find_album_art_for_group(summary))
        if self._active_browser_kind == "artists":
            item = self.artist_browser_model.item_for_key(browser_key)
            if item is not None:
                menu.addSeparator()
                identity = self.artist_image_identity(summary)
                selection = self.artist_image_cache.selection(identity)
                local_selection_allowed = not self._current_runtime_policy().migration_performed
                if selection.result is not None and (selection.result.resolved or selection.pinned):
                    pin_action = menu.addAction(
                        "Unpin Artist Photo" if selection.pinned else "Keep This Artist Photo"
                    )
                    pin_action.setEnabled(local_selection_allowed)
                    pin_action.triggered.connect(
                        lambda: self.change_artist_photo_selection(
                            browser_key, "unpin" if selection.pinned else "pin",
                            identity, selection.revision,
                        )
                    )
                if selection.can_restore:
                    restore_action = menu.addAction("Restore Previous Artist Photo")
                    restore_action.setEnabled(local_selection_allowed)
                    restore_action.triggered.connect(
                        lambda: self.change_artist_photo_selection(
                            browser_key, "restore", identity, selection.revision,
                        )
                    )
                if self.config.get("artist_image_fetch_enabled") is True:
                    summary = self._browser_summary_maps["artists"].get(browser_key)
                    if (
                        isinstance(summary, ArtistSummary)
                        and summary.key.normalized_name
                    ):
                        refresh_action = menu.addAction(
                            ui_icon("refresh", 18),
                            "Refresh Artist Photo",
                        )
                        refresh_action.setEnabled(self._provider_work_allowed() and not selection.pinned)
                        refresh_action.triggered.connect(
                            lambda: self.refresh_artist_photo(browser_key)
                        )
                if item.has_cached_image:
                    clear_action = menu.addAction(
                        ui_icon("remove", 18),
                        "Clear Cached Artist Photo",
                    )
                    clear_action.triggered.connect(
                        lambda: self.clear_cached_artist_photo(browser_key)
                    )
                    clear_action.setEnabled(not selection.pinned)
                if item.source_url and is_safe_artist_source_url(item.source_url):
                    source_action = menu.addAction(
                        ui_icon("folder", 18),
                        "View Image Source",
                    )
                    source_action.triggered.connect(
                        lambda: self.open_artist_image_source(browser_key)
                    )
        menu.exec(global_position)

    def load_visible_browser_images(self, browser_keys: tuple[str, ...]) -> None:
        kind = self._active_browser_kind
        if kind not in {"albums", "artists"}:
            return
        model = self._browser_model(kind)
        dpr = self.browser_view.devicePixelRatioF()
        model.set_thumbnail_generation(self.thumbnail_cache.generation)
        for browser_key in browser_keys:
            model.request_thumbnail(browser_key, MediaCardDelegate.ARTWORK_SIZE, dpr)

        if kind != "artists":
            return
        network_enabled = bool(
            self.config.get("artist_image_fetch_enabled") is True
            and self._provider_work_allowed()
        )
        now = time.monotonic()
        for browser_key in browser_keys:
            item = self.artist_browser_model.item_for_key(browser_key)
            summary = self._browser_summary_maps["artists"].get(browser_key)
            if (
                item is None or item.artwork_path
                or not isinstance(summary, ArtistSummary)
                or not summary.key.normalized_name
                or browser_key in self._pending_artist_image_keys
                or self._artist_lookup_until.get((browser_key, network_enabled), 0) > now
            ):
                continue
            # Allow name aliases only when the canonical summary proves
            # them safe, even in a quiescent, cache-only process.
            self._pending_artist_image_keys.add(browser_key)
            identity = self.artist_image_identity(summary)
            def receive(result, key=browser_key):
                self._portrait_ready(key, result, network_enabled)

            if network_enabled:
                self.artist_image_service.request(identity, receive)
            else:
                self.artist_image_service.read_cached(identity, receive)

    def _portrait_ready(self, browser_key, result, enabled):
        if not result.resolved:
            # Rendering a placeholder emits dataChanged too. A miss is not a
            # request to immediately retry in a tight worker/paint loop.
            self._artist_lookup_until[browser_key, enabled] = time.monotonic() + 60
        self._artist_image_result(browser_key, result)

    @staticmethod
    def artist_image_identity(summary: ArtistSummary) -> ArtistIdentity:
        return ArtistIdentity.from_display_name(
            summary.image_identity_name or summary.display_name,
            discogs_artist_id=summary.discogs_artist_id,
            musicbrainz_artist_id=summary.musicbrainz_artist_id,
            canonical_artist_id=summary.canonical_artist_id,
            historical_aliases=summary.historical_aliases,
            allow_normalized_name_cache=summary.allow_normalized_name_cache,
            allow_historical_alias_cache=summary.allow_historical_alias_cache,
        )

    def _rekey_consolidated_artist_portraits(self) -> int:
        """Move unambiguous legacy portrait entries to canonical identities."""

        try:
            if not self.artist_image_cache.has_entries():
                return 0
            rows = self.db.conn.execute(
                """
                WITH unambiguous_aliases AS (
                    SELECT normalized_alias
                    FROM artist_aliases
                    WHERE alias_kind IN (
                        'display_variant',
                        'corrected_version_suffix',
                        'legacy_credit_string'
                    )
                    GROUP BY normalized_alias
                    HAVING COUNT(DISTINCT artist_id)=1
                )
                SELECT alias.alias_name, artist.id AS artist_id, artist.display_name,
                       artist.discogs_artist_id, artist.musicbrainz_artist_id
                FROM artist_aliases alias
                JOIN unambiguous_aliases safe
                  ON safe.normalized_alias=alias.normalized_alias
                JOIN artists artist ON artist.id=alias.artist_id
                WHERE alias.alias_kind IN (
                    'display_variant',
                    'corrected_version_suffix',
                    'legacy_credit_string'
                )
                ORDER BY alias.id
                """
            ).fetchall()
        except Exception:
            # Portrait migration is cache-only polish and must never prevent
            # application startup or database migration.
            return 0

        groups = []
        for row in rows:
            new_identity = ArtistIdentity.from_display_name(
                row["display_name"],
                discogs_artist_id=row["discogs_artist_id"],
                musicbrainz_artist_id=row["musicbrainz_artist_id"],
                canonical_artist_id=row["artist_id"],
                historical_aliases=(row["alias_name"],),
                allow_historical_alias_cache=True,
            )
            old_identities = []
            if row["discogs_artist_id"]:
                old_identities.append(
                    ArtistIdentity.from_display_name(
                        row["alias_name"],
                        discogs_artist_id=row["discogs_artist_id"],
                    )
                )
            if row["musicbrainz_artist_id"]:
                old_identities.append(
                    ArtistIdentity.from_display_name(
                        row["alias_name"],
                        musicbrainz_artist_id=row["musicbrainz_artist_id"],
                    )
                )
            old_identities.append(
                ArtistIdentity.from_display_name(row["alias_name"])
            )
            groups.append((old_identities, new_identity))
        try:
            return self.artist_image_cache.rekey_many(groups)
        except (OSError, TypeError, ValueError):
            # The cache retains its prior manifest. A read-only or malformed
            # portrait cache must not keep the library from opening.
            return 0

    def _artist_image_result(
        self,
        browser_key: str,
        result: ArtistImageResult,
    ) -> None:
        summary = self._browser_summary_maps["artists"].get(browser_key)
        item = self.artist_browser_model.item_for_key(browser_key)
        if not isinstance(summary, ArtistSummary) or item is None:
            return
        if not self._same_artist_image_identity(result.identity, self.artist_image_identity(summary)):
            return
        self._pending_artist_image_keys.discard(browser_key)
        if not result.resolved and item.artwork_path and item.has_cached_image:
            # Negative refresh results never displace a good displayed
            # selection. A clear explicitly removes that binding instead.
            if item.image_state == MediaImageState.LOADING:
                self.artist_browser_model.replace_item(browser_key, image_state=MediaImageState.READY)
            return

        if (
            result.status is ArtistImageStatus.RESOLVED
            and result.cache_file is not None
        ):
            route = self.listening.content_route
            if route.kind == "artist_tracks" and route.entity_key == summary.key:
                self.heading.show_artist(route, result.cache_file)
            self.artist_browser_model.replace_item(
                browser_key,
                artwork_path=str(result.cache_file),
                image_state=MediaImageState.LOADING,
                has_cached_image=True,
                source_url=(
                    result.source_page_url
                    if is_safe_artist_source_url(result.source_page_url)
                    else None
                ),
            )
            if browser_key in self.browser_view.visible_item_keys():
                self.load_visible_browser_images((browser_key,))
            return

        self.artist_browser_model.replace_item(
            browser_key,
            artwork_path=None,
            image_state=(
                MediaImageState.FAILED
                if result.status
                in {ArtistImageStatus.TEMPORARY_ERROR, ArtistImageStatus.UNAVAILABLE}
                else MediaImageState.MISSING
            ),
            has_cached_image=False,
            source_url=None,
        )

    @staticmethod
    def _same_artist_image_identity(left: ArtistIdentity, right: ArtistIdentity) -> bool:
        return (
            left.normalized_key, left.canonical_artist_id,
            left.discogs_artist_id, left.musicbrainz_artist_id,
        ) == (
            right.normalized_key, right.canonical_artist_id,
            right.discogs_artist_id, right.musicbrainz_artist_id,
        )

    def change_artist_photo_selection(
        self, browser_key: str, action: str, identity: ArtistIdentity, revision: str,
    ) -> None:
        """Change only a revision-bound local portrait selection, never media."""
        if self._current_runtime_policy().migration_performed:
            self._show_provider_deferred()
            return
        summary = self._browser_summary_maps["artists"].get(browser_key)
        item = self.artist_browser_model.item_for_key(browser_key)
        if (not isinstance(summary, ArtistSummary) or item is None
                or not self._same_artist_image_identity(identity, self.artist_image_identity(summary))):
            return
        try:
            if action == "restore":
                result = self.artist_image_cache.restore_previous(identity, expected_revision=revision)
            elif action in {"pin", "unpin"}:
                result = self.artist_image_cache.set_pinned(identity, action == "pin", expected_revision=revision)
            else:
                return
        except Exception:
            self.statusBar().showMessage("Photo selection changed or is unavailable. Reopen the menu to try again.", 7000)
            return
        if item.artwork_path:
            self.thumbnail_cache.invalidate_source(item.artwork_path)
        self._artist_image_result(browser_key, result)
        self.refresh_artist_cache_status()
        self.statusBar().showMessage(
            {"restore": "Previous artist photo restored.", "pin": "Artist photo pinned; automatic replacement is disabled.",
             "unpin": "Artist photo unpinned."}[action], 6000,
        )

    def refresh_artist_photo(self, browser_key: str) -> None:
        if not self._provider_work_allowed():
            self._show_provider_deferred()
            return
        if self.config.get("artist_image_fetch_enabled") is not True:
            return
        summary = self._browser_summary_maps["artists"].get(browser_key)
        item = self.artist_browser_model.item_for_key(browser_key)
        if (
            not isinstance(summary, ArtistSummary)
            or not summary.key.normalized_name
            or item is None
            or browser_key in self._pending_artist_image_keys
        ):
            return
        if self.artist_image_cache.selection(self.artist_image_identity(summary)).pinned:
            self.statusBar().showMessage("Unpin this artist photo before refreshing it.", 6000)
            return
        self._pending_artist_image_keys.add(browser_key)
        self.artist_browser_model.replace_item(
            browser_key,
            image_state=MediaImageState.LOADING,
        )
        self.artist_image_service.request(
            self.artist_image_identity(summary),
            lambda result, key=browser_key: self._artist_image_result(key, result),
            force=True,
            network_enabled=True,
        )

    def refresh_missing_artist_photos(self) -> None:
        """Queue canonical artists without a valid portrait after explicit opt-in."""

        if not self._provider_work_allowed():
            self._show_provider_deferred()
            return
        if self.config.get("artist_image_fetch_enabled") is not True:
            self.confirm_enable_artist_photos()
        if self.config.get("artist_image_fetch_enabled") is not True:
            return

        if self._portrait_scan.pending_count:
            return
        database = Path(self.db.db_path)
        cache = self.artist_image_cache

        def collect(cancel):
            targets = []
            for summary in load_artist_summaries(database):
                if cancel.is_set():
                    return ()
                if not summary.key.normalized_name:
                    continue
                identity = MusicVaultWindow.artist_image_identity(summary)
                selection = cache.selection(identity)
                if not selection.pinned and not (selection.result and selection.result.resolved):
                    targets.append((summary.browser_key, identity))
            return tuple(targets)

        self.statusBar().showMessage("Checking the local artist photo cache…", 8000)
        self._portrait_scan.submit("missing_portraits", collect)

    def _missing_portraits_ready(self, result):
        if (self._metadata_closing or not self._provider_work_allowed()
                or self.config.get("artist_image_fetch_enabled") is not True):
            return
        if result.error:
            self.statusBar().showMessage("Could not check the local artist photos.", 8000)
            return
        queued = 0
        for browser_key, identity in result.value:
            if browser_key in self._pending_artist_image_keys:
                continue
            if browser_key in self._browser_summary_maps["artists"]:
                self._pending_artist_image_keys.add(browser_key)
            queued += int(self.artist_image_service.request(
                identity, lambda value, key=browser_key: self._portrait_ready(key, value, True),
                force=True, network_enabled=True, missing_only=True,
            ))
        self.statusBar().showMessage(
            f"Queued {queued} missing artist photo{'s' if queued != 1 else ''}."
            if queued else "No missing artist photos needed refresh.", 8000,
        )

    def _clear_portraits(self, identity=None) -> bool:
        if self._current_runtime_policy().migration_performed:
            self._show_provider_deferred()
            return False
        self._portrait_scan.cancel_all()
        self._pending_artist_image_keys.clear()
        self._artist_lookup_until.clear()
        try:
            self.artist_image_service.clear_cache(identity)
        except (OSError, TypeError, ValueError):
            self._reset_abandoned_artist_image_states()
            self.statusBar().showMessage(
                "Artist photo index changed or is unavailable. Nothing cleared. Reopen to retry.", 8000,
            )
            return False
        return True

    def clear_cached_artist_photo(self, browser_key: str) -> None:
        summary = self._browser_summary_maps["artists"].get(browser_key)
        item = self.artist_browser_model.item_for_key(browser_key)
        if not isinstance(summary, ArtistSummary) or item is None:
            return
        identity = self.artist_image_identity(summary)
        if self.artist_image_cache.selection(identity).pinned:
            self.statusBar().showMessage("Unpin this artist photo before clearing it.", 6000)
            return
        if not self._clear_portraits(identity):
            return
        if item.artwork_path:
            self.thumbnail_cache.invalidate_source(item.artwork_path)
        self._reset_abandoned_artist_image_states()
        self.artist_browser_model.replace_item(
            browser_key,
            artwork_path=None,
            image_state=MediaImageState.MISSING,
            has_cached_image=False,
            source_url=None,
        )
        retained = self.artist_image_cache.lookup(self.artist_image_identity(summary), repair=False)
        if retained is not None:
            self._artist_image_result(browser_key, retained)
        if self.current_view_kind == "artists":
            self.load_visible_browser_images(
                tuple(
                    key
                    for key in self.browser_view.visible_item_keys()
                    if key != browser_key
                )
            )
        self.refresh_artist_cache_status()

    def open_artist_image_source(self, browser_key: str) -> None:
        item = self.artist_browser_model.item_for_key(browser_key)
        if item is None or not is_safe_artist_source_url(item.source_url):
            return
        QDesktopServices.openUrl(QUrl(str(item.source_url)))

    def invalidate_browser_data(
        self,
        reason: BrowserInvalidationReason | str,
        *,
        artwork_paths=None,
    ) -> None:
        """Invalidate only browser data affected by a real library mutation."""
        plan = self.browser_summary_cache.invalidate(reason)
        publisher = getattr(self, "status_publisher", None)
        if publisher is not None and (plan.album_summaries or plan.artist_summaries):
            publisher.invalidate_library()
        if plan.album_summaries:
            self.browser_summary_loader.invalidate("albums")
            self._browser_model_revisions["albums"] = None
        if plan.artist_summaries:
            scan = getattr(self, "_portrait_scan", None)
            if scan:
                scan.cancel_all()
            self.browser_summary_loader.invalidate("artists")
            self._browser_model_revisions["artists"] = None
        if plan.album_thumbnails and artwork_paths is None:
            artwork_paths = (
                path for item in self.album_browser_model.items()
                for path in (item.artwork_path, *getattr(item, "cover_alternatives", ())) if path
            )
        if plan.artist_thumbnails:
            artwork_paths = (*tuple(artwork_paths or ()), *(
                item.artwork_path for item in self.artist_browser_model.items() if item.artwork_path
            ))
        if artwork_paths is not None:
            self.thumbnail_cache.invalidate_sources(artwork_paths)

    def open_album(self, browser_key: str) -> None:
        summary = self._browser_summary_maps["albums"].get(str(browser_key))
        if not isinstance(summary, AlbumSummary):
            return
        self.listening.navigate(Route("album_tracks", entity_key=summary.key, label=summary.album_title))

    def open_artist(self, browser_key: str) -> None:
        summary = self._browser_summary_maps["artists"].get(str(browser_key))
        if not isinstance(summary, ArtistSummary):
            return
        self.listening.navigate(Route("artist_tracks", entity_key=summary.key, label=summary.display_name))

    def on_artist_section_changed(self, _index: int) -> None:
        if self.current_view_kind != "artist_tracks":
            return
        context = self._detail_browser_context
        if not context or context[0] != "artist_tracks":
            return
        _kind, key, label = context
        section = str(self.artist_section_selector.currentData() or "tracks")
        if not self.listening.restoring:
            self.listening.navigate(Route("artist_tracks", entity_key=key, section=section, label=label))

    def refresh_artwork(self) -> None:
        self._start_library_scan(None)

    def library_scan_active(self) -> bool:
        return getattr(self, "_library_scan", None) is not None

    def cancel_library_scan(self, *, close_when_finished: bool = False) -> None:
        if self.library_scan_active():
            self._library_scan.close_when_finished |= close_when_finished
            self._library_scan.request_stop()

    def _start_library_scan(self, folder: str | None, *, wait_for_metadata: bool = False) -> bool:
        from music_vault.ui.library_scan import LibraryScan

        if self.library_scan_active():
            self.statusBar().showMessage("A local library operation is already running.", 5000)
            return False
        controller = self.sync_center_controller
        if ((self.sync_worker is not None and self.sync_worker.isRunning())
                or (controller is not None and controller._batch_running())
                or self._metadata_remediation_dialog is not None
                or getattr(self, "_metadata_editor", None) is not None
                or getattr(self, "_artwork_dialog", None) is not None
                or (not wait_for_metadata and self.metadata_intelligence_tasks.pending_count)):
            self.statusBar().showMessage("Finish sync or metadata work before scanning local files.", 6000)
            return False
        self._library_scan = LibraryScan(self, folder)
        self._library_scan.settled.connect(self._library_scan_finished)
        self._library_scan.start()
        return True

    def _library_scan_finished(self, result) -> None:
        closing = self._library_scan.close_when_finished
        self._library_scan = None
        if result.changed:
            self.invalidate_browser_data(
                BrowserInvalidationReason.IMPORT_FOLDER if result.importing
                else BrowserInvalidationReason.ARTWORK_REFRESH
            )
        if closing:
            QTimer.singleShot(0, self, self.close)
            return
        if result.changed:
            self.refresh_current_view()
            if self.current_track_id is not None:
                track = self.db.get_track(self.current_track_id)
                if track is not None:
                    self.set_cover_art(track["cover_path"])
                    if self.party_mode_active and self.party_mode_window is not None:
                        self.party_mode_window.refresh_from_host(force=True)
            self.write_app_status()
        if not result.cancelled and not result.failed and (
            (result.changed and result.importing) or getattr(self, "_metadata_wake_requested", False)
        ):
            self.wake_metadata_intelligence()
        self.statusBar().show()
        self.statusBar().showMessage(result.summary(), 10000)


    def refresh_current_view(self) -> None:
        collections = getattr(self, "listening_library", None)
        if collections is not None and collections.show_route(self.current_view_kind):
            return
        if self.current_view_kind == "search":
            route = self.listening.content_route
            rows = [track for track_id in (route.entity_key or ()) if (track := self.db.get_track(track_id)) is not None]
            self.load_library(rows, route.label, "Captured playback context")
            return
        if self.current_view_kind in {"album_tracks", "artist_tracks"}:
            context = self._detail_browser_context
            if context and context[0] == self.current_view_kind:
                kind, key, label = context
                rows = (
                    query_album_tracks(self.db.conn, key)
                    if kind == "album_tracks"
                    else getattr(
                        query_artist_track_sections(self.db.conn, key),
                        str(self.artist_section_selector.currentData() or "tracks"),
                    )
                )
                self.load_library(
                    rows,
                    label,
                    "Album view"
                    if kind == "album_tracks"
                    else f"Artist view • {self.artist_section_selector.currentText() or 'Tracks'}",
                )
                return

        if self.current_view_kind == "albums":
            self.show_album_browser()
            self.write_app_status()
            return

        if self.current_view_kind == "artists":
            self.show_artist_browser()
            self.write_app_status()
            return

        if self.current_view_kind == "recent":
            self.load_library(
                self.db.list_recent_tracks(),
                "Recently Added",
                "The newest tracks imported into Music Vault."
            )
            return

        if self.current_view_kind == "downloaded":
            self.load_library(
                self.db.list_downloaded_tracks(),
                "Downloaded",
                "Tracks downloaded through Sync Center."
            )
            return

        if self.current_view_kind == "custom" and self.current_playlist_id is not None:
            self.load_library(
                self.db.get_playlist_tracks(self.current_playlist_id),
                self.current_playlist_name,
                "Custom playlist"
            )
            return

        self.current_view_kind = "library"
        self.current_playlist_id = None
        self.current_playlist_name = "Library"
        self.load_library(
            self.db.list_tracks(),
            "Library",
            "Your local music collection."
        )

    def on_playlist_clicked(self, item: QListWidgetItem) -> None:
        data = item.data(Qt.UserRole) or {}
        kind = data.get("kind")
        playlist_id = data.get("id")
        name = data.get("name") or item.text()

        if kind == "new":
            self.create_playlist()
            return

        self.listening.navigate(Route(kind or "library", playlist_id=playlist_id if kind == "custom" else None, label=name))

    def create_playlist(self) -> None:
        name, ok = QInputDialog.getText(self, "New Playlist", "Playlist name:")

        if not ok:
            return

        name = name.strip()

        if not name:
            return

        try:
            playlist_id = self.db.create_playlist(name)
        except Exception as exc:
            QMessageBox.warning(self, "Playlist error", str(exc))
            return

        self.load_playlists()
        self.listening.navigate(Route("custom", playlist_id, label=name))

    def add_selected_to_playlist(self) -> None:
        track_id = self.selected_track_id()

        if track_id is None:
            QMessageBox.information(self, "Select a track", "Select a song first.")
            return

        self.add_track_to_playlist_by_id(track_id)

    def add_track_to_playlist_by_id(self, track_id: int) -> None:
        if self.db.get_track(track_id) is None:
            return

        playlists = self.db.list_playlists()
        names = [row["name"] for row in playlists]
        names.append("+ Create New Playlist")

        choice, ok = QInputDialog.getItem(
            self,
            "Add to Playlist",
            "Choose playlist:",
            names,
            0,
            False
        )

        if not ok or not choice:
            return

        if choice == "+ Create New Playlist":
            name, ok = QInputDialog.getText(self, "New Playlist", "Playlist name:")

            if not ok or not name.strip():
                return

            playlist_id = self.db.create_playlist(name.strip())
            playlist_name = name.strip()
        else:
            playlist = next((row for row in playlists if row["name"] == choice), None)

            if playlist is None:
                return

            playlist_id = playlist["id"]
            playlist_name = playlist["name"]

        self.db.add_track_to_playlist(playlist_id, track_id)
        self.load_playlists()

        QMessageBox.information(self, "Added", f"Added selected song to {playlist_name}.")

    def remove_selected_from_current_playlist(self) -> None:
        if self.current_view_kind != "custom" or self.current_playlist_id is None:
            QMessageBox.information(self, "Playlist only", "Open a custom playlist first.")
            return

        track_id = self.selected_track_id()

        if track_id is None:
            QMessageBox.information(self, "Select a track", "Select a song first.")
            return

        result = self.db.remove_track_from_playlist(self.current_playlist_id, track_id)
        self.refresh_current_view()
        if result.source_managed and result.remains_visible:
            explain_source_managed_removal(
                self,
                manual_origin_removed=result.manual_origin_removed,
            )

    def import_music_folder(self) -> None:
        if self.library_scan_active():
            self.statusBar().showMessage("A local library operation is already running.", 5000)
            return
        folder = QFileDialog.getExistingDirectory(self, "Choose music folder")
        if folder:
            self._start_library_scan(folder)

    def choose_youtube_output(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Choose YouTube download folder")

        if folder:
            self.youtube_output.setText(folder)

    def open_youtube_output(self) -> None:
        folder = Path(self.youtube_output.text().strip())

        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder.resolve())))


    def log_youtube(self, message: str) -> None:
        message = sanitize_error_text(message)
        if hasattr(self, "youtube_log"):
            self.youtube_log.append(message)

        lower = message.lower()

        if "download" in lower:
            self.set_sync_status("Downloading")
        elif "skip" in lower or "archive" in lower:
            self.set_sync_status("Skipping")
        elif "fail" in lower or "error" in lower:
            self.set_sync_status("Issue")
        elif "import" in lower:
            self.set_sync_status("Importing")


    def sync_youtube_playlist(self) -> None:
        if MusicVaultWindow._wait_for_library_scan(self):
            return
        if not self._provider_work_allowed():
            self._show_provider_deferred()
            return
        controller = getattr(self, "sync_center_controller", None)
        if controller is not None and controller._batch_running():
            QMessageBox.information(
                self,
                "Synchronization active",
                "A saved-source synchronization batch is already running.",
            )
            return
        playlist_url = self.youtube_url.text().strip()
        output_dir = self.youtube_output.text().strip()

        if not output_dir:
            output_dir = self.config.get(
                "download_folder",
                str(default_downloads_dir())
            )
            self.youtube_output.setText(output_dir)

        if not playlist_url:
            QMessageBox.information(self, "Playlist required", "Paste your YouTube playlist URL first.")
            return

        if not self.youtube_confirm.isChecked():
            QMessageBox.information(
                self,
                "Authorization required",
                "Confirm this playlist contains music you own or have permission to download it."
            )
            return

        self.config["download_folder"] = str(Path(output_dir).resolve())

        if hasattr(self, "settings_quality"):
            self.config["audio_quality"] = self.settings_quality.currentText()
        else:
            self.config["audio_quality"] = str(self.config.get("audio_quality", "320"))
        if hasattr(self, "settings_download_quality_profile"):
            self.config["download_quality_profile"] = (
                normalize_download_quality_profile(
                    self.settings_download_quality_profile.currentData()
                )
            )
        self.config["compatibility_mp3_bitrate_kbps"] = (
            DEFAULT_COMPATIBILITY_MP3_BITRATE_KBPS
        )

        self.save_config()
        self.update_sync_quality_label()

        self.youtube_sync_btn.setEnabled(False)
        self.youtube_sync_btn.setText("Syncing...")
        self.youtube_log.clear()

        self.sync_status_card.value_label.setText("Starting")
        self.sync_downloaded_card.value_label.setText("0")
        self.sync_skipped_card.value_label.setText("—")
        self.sync_failed_card.value_label.setText("0")

        self.sync_progress.setRange(0, 0)
        self.sync_progress.setFormat("Syncing...")
        self.set_sync_visual_state("syncing")

        self.log_youtube("Starting Music Vault sync.")
        self.log_youtube("Download folder configured.")
        active_profile = normalize_download_quality_profile(
            self.config.get("download_quality_profile")
        )
        profile_label = next(
            label
            for label, profile_value in DOWNLOAD_PROFILE_OPTIONS
            if profile_value == active_profile
        )
        self.log_youtube(f"Future download profile: {profile_label}")

        self.sync_worker = YouTubeSyncWorker(
            playlist_url,
            self.config["download_folder"],
            self.config["audio_quality"],
            frozenset(self.db.existing_youtube_video_ids()),
            str(self.config.get("ffmpeg_location") or "").strip() or None,
            active_profile,
            DEFAULT_COMPATIBILITY_MP3_BITRATE_KBPS,
        )

        self.sync_worker.progress.connect(self.log_youtube)
        self.sync_worker.finished_ok.connect(self.youtube_sync_finished)
        self.sync_worker.start()


    def youtube_sync_finished(self, result: SyncResult) -> None:
        if not isinstance(result, SyncResult):
            result = SyncResult.failed_result("The sync worker returned an invalid result.")

        imported_count = self._import_legacy_youtube_items(result)
        self._record_legacy_youtube_reused_quality_facts(result)

        result.finish_imports(imported_count)
        self._archive_legacy_youtube_imports(result)
        if imported_count:
            self.invalidate_browser_data(BrowserInvalidationReason.YOUTUBE_IMPORT)
            self.wake_metadata_intelligence()
        for failure in result.failures:
            if not failure.video_id:
                continue
            self.db.record_sync_failure(
                playlist_id=result.playlist_id or "unknown",
                playlist_title=result.playlist_title,
                video_id=failure.video_id,
                title=failure.title,
                reason=failure.reason,
                error_category=failure.error_category,
                attempted_at=result.finished_at,
            )
        for video_id in result.successful_video_ids:
            self.db.resolve_sync_failure(video_id, result.finished_at)

        self.youtube_sync_btn.setEnabled(True)
        self.youtube_sync_btn.setText("Start Sync")

        self.sync_progress.setRange(0, 100)
        self.sync_progress.setValue(0 if result.status == "failed" else 100)
        values = sync_ui_values(result)
        self.sync_progress.setFormat(values["status"])
        self.sync_status_card.value_label.setText(values["status"])
        self.set_sync_visual_state(result.status)

        if hasattr(self, "refresh_current_view"):
            self.refresh_current_view()
        else:
            self.load_library()

        self.refresh_settings_status()

        self.sync_downloaded_card.value_label.setText(values["downloaded"])
        self.sync_skipped_card.value_label.setText(values["existing"])
        self.sync_failed_card.value_label.setText(values["failed"])

        self.log_youtube("")
        self.log_youtube("Sync summary:")
        self.log_youtube(f"Status: {values['status']}")
        self.log_youtube(f"Playlist: {result.playlist_title or 'Unavailable'}")
        self.log_youtube(f"New items: {result.new_item_count}")
        self.log_youtube(f"Downloaded: {result.downloaded_count}")
        self.log_youtube(f"Existing: {result.existing_count}")
        self.log_youtube(f"Imported/refreshed: {result.imported_count}")
        self.log_youtube(f"Failed: {result.failed_count}")
        for failure in result.failures:
            self.log_youtube(f"- {failure.title or failure.video_id or 'Sync'}: {failure.reason}")

        sources = self.sync_source_service.list_active()
        self.app_sync_status = self._legacy_youtube_status_payload(
            result,
            sync_source_count=len(sources),
            enabled_sync_source_count=sum(source.enabled for source in sources),
        )
        self.write_app_status()

        summary = (
            f"{values['status']}. Downloaded {result.downloaded_count}, "
            f"imported {result.imported_count}, failed {result.failed_count}."
        )
        if result.status == "complete":
            QMessageBox.information(self, "YouTube sync complete", summary)
        else:
            QMessageBox.warning(self, "YouTube sync result", summary)

    def _import_legacy_youtube_items(self, result: SyncResult) -> int:
        """Import legacy-worker results only from the configured download root."""

        download_root = Path(
            self.config.get("download_folder") or default_downloads_dir()
        ).expanduser().resolve()
        import_ffprobe_path = (
            self.import_ffprobe_path()
            if any(
                Path(item.path).suffix.casefold() == ".webm"
                for item in result.import_items
            )
            else None
        )
        imported_count = 0
        for item in result.import_items:
            try:
                item_path = Path(item.path).expanduser().resolve()
                if not item_path.is_relative_to(download_root):
                    raise RuntimeError(
                        "The downloaded source file is outside the configured download folder."
                    )
                if not item_path.is_file():
                    raise RuntimeError("The downloaded source file is missing.")
                imported = import_file(
                    self.db,
                    item_path,
                    ImportSourceContext(
                        source_kind="youtube",
                        source_video_id=item.video_id,
                        source_upload_date=item.source_upload_date,
                        private_cover_path=item.private_cover_path,
                        ffprobe_path=import_ffprobe_path,
                    ),
                )
                if not imported:
                    raise RuntimeError("The downloaded source file could not be imported.")
                canonical_track_id = self.db.canonical_track_id(
                    "youtube",
                    item.video_id,
                    require_existing_file=True,
                )
                if canonical_track_id is None:
                    raise RuntimeError("The imported source track could not be located.")
                canonical_track = self.db.get_track(canonical_track_id)
                if canonical_track is None:
                    raise RuntimeError("The imported source track could not be located.")
                canonical_path = Path(str(canonical_track["path"])).resolve()
                if canonical_path != item_path:
                    raise RuntimeError(
                        "The imported source track does not match the downloaded file."
                    )
                if item.quality_facts:
                    self.db.upsert_track_media_quality(
                        canonical_track_id,
                        **dict(item.quality_facts),
                    )
                    result.record_quality_facts(item.quality_facts)
                imported_count += 1
                result.successful_video_ids.add(item.video_id)
            except Exception as exc:
                result.add_failure(
                    SyncFailure(
                        item.video_id,
                        Path(item.path).stem,
                        sanitize_error_text(exc),
                        "import",
                    )
                )
        return imported_count

    def _archive_legacy_youtube_imports(self, result: SyncResult) -> None:
        """Compatibility archive follows committed canonical imports, never download alone."""
        try:
            if self.db.conn.in_transaction:
                raise RuntimeError("Uncommitted library transaction")
            identities = self.db.existing_youtube_video_ids()
            identities.difference_update(
                failure.video_id for failure in result.failures if failure.video_id
            )
            write_imported_archive(youtube_download_archive_path(), identities)
        except Exception:
            # Archive is reconstructible compatibility state, not the source
            # of truth. Never relabel committed imports as rolled back.
            self.log_youtube("Compatibility archive was not updated; committed library imports remain available.")

    def _record_legacy_youtube_reused_quality_facts(
        self,
        result: SyncResult,
    ) -> None:
        """Record reused representations without counting a new acquisition."""

        import_video_ids = {item.video_id for item in result.import_items}
        for video_id in sorted(result.successful_video_ids - import_video_ids):
            canonical_track_id = self.db.canonical_track_id(
                "youtube",
                video_id,
                require_existing_file=True,
            )
            if canonical_track_id is None:
                continue
            stored_facts = self.db.get_track_media_quality(canonical_track_id)
            if stored_facts is not None:
                result.record_reused_quality_facts(dict(stored_facts))

    @staticmethod
    def _legacy_youtube_status_payload(
        result: SyncResult,
        *,
        sync_source_count: int,
        enabled_sync_source_count: int,
    ) -> dict[str, object]:
        """Return the identity-free legacy summary with quality aggregates."""

        return {
            "last_sync_at": result.finished_at,
            "last_sync_status": result.status,
            "last_sync_playlist_title": None,
            "last_sync_new_items": result.new_item_count,
            "last_sync_imported_count": result.imported_count,
            "last_sync_error": None,
            "last_sync_playlist_id": None,
            "last_sync_visible_item_count": result.visible_item_count,
            "last_sync_downloaded_count": result.downloaded_count,
            "last_sync_existing_count": result.existing_count,
            "last_sync_failed_count": result.failed_count,
            "last_sync_failures": [],
            "sync_source_count": int(sync_source_count),
            "enabled_sync_source_count": int(enabled_sync_source_count),
            "active_sync_batch": False,
            "active_sync_source_index": None,
            "last_sync_source_preserved_count": result.source_preserved_count,
            "last_sync_source_preserved_remux_count": (
                result.source_preserved_remux_count
            ),
            "last_sync_mp3_compatibility_transcode_count": (
                result.mp3_compatibility_transcode_count
            ),
            "last_sync_quality_failure_count": result.quality_failure_count,
            "last_sync_total_stored_bytes": result.total_stored_bytes,
            "last_sync_acquisition_circuit_open": result.acquisition_circuit_open,
            "last_sync_acquisition_deferred_count": result.acquisition_deferred_count,
            "last_sync_acquisition_diagnostic": (
                result.acquisition_diagnostic.to_dict() if result.acquisition_diagnostic else None
            ),
        }

    def selected_track_id(self) -> int | None:
        return self.library_table.current_track_id()

    def selected_track_ids(self) -> list[int]:
        return self.library_table.selected_track_ids()

    def update_metadata_action_state(self) -> None:
        action = getattr(self, "edit_metadata_action", None)
        if action is not None:
            table_active = (
                getattr(self, "_active_browser_kind", None) is None
                and (
                    not hasattr(self, "library_content_stack")
                    or self.library_content_stack.currentIndex() == 0
                )
            )
            enabled = table_active and len(self.selected_track_ids()) == 1
            action.setEnabled(enabled)
            if hasattr(self, "queue_next_btn"):
                self.queue_next_btn.setEnabled(enabled)
            if hasattr(self, "find_art_action"):
                self.find_art_action.setEnabled(enabled)

    def open_metadata_editor(self, *, musicbrainz_tab: bool = False) -> None:
        track_ids = self.selected_track_ids()
        table_active = (
            getattr(self, "_active_browser_kind", None) is None
            and (
                not hasattr(self, "library_content_stack")
                or self.library_content_stack.currentIndex() == 0
            )
        )
        if not table_active or len(track_ids) != 1:
            QMessageBox.information(
                self,
                "Select one track",
                "Select exactly one track to edit its metadata.",
            )
            return
        self.open_metadata_editor_for_track(track_ids[0], musicbrainz_tab=musicbrainz_tab)

    def _wait_for_library_scan(self) -> bool:
        if getattr(self, "_library_scan", None) is None:
            return False
        self.statusBar().showMessage("Wait for the local file scan to finish, or cancel it first.", 5000)
        return True

    def open_metadata_editor_for_track(
        self, track_id: int, *, musicbrainz_tab: bool = False
    ) -> None:
        if MusicVaultWindow._wait_for_library_scan(self):
            return
        if self._metadata_editor is not None and self._metadata_editor.isVisible():
            self._metadata_editor.raise_()
            self._metadata_editor.activateWindow()
            return
        if self.db.get_track(int(track_id)) is None:
            return
        from music_vault.ui.metadata_editor import MetadataEditorDialog

        dialog = MetadataEditorDialog(
            self.metadata_service, int(track_id), self,
            runtime_policy=self._current_runtime_policy(),
        )
        dialog.metadata_changed.connect(self.metadata_change_applied)
        dialog.applied_batch.connect(self.artwork_batch_applied)
        dialog.finished.connect(lambda _result: setattr(self, "_metadata_editor", None))
        self._metadata_editor = dialog
        if musicbrainz_tab:
            dialog.tabs.setCurrentWidget(dialog.musicbrainz_tab)
        dialog.open()

    def find_album_art_for_group(self, summary: AlbumSummary) -> None:
        # A canonical album can contain more than one pressing. Ask for an
        # anchor track, not implicit authority over the entire browser card.
        rows = query_album_tracks(self.db.conn, summary.key)
        if not rows:
            self.statusBar().showMessage("This album has changed. Reopen it to try again.", 5000)
            return
        index = 0
        if len(rows) > 1:
            labels = [
                f"{i}. {row['title'] or 'Untitled'} — {row['artist'] or 'Unknown artist'}"
                + (f" ({row['year']})" if row["year"] else "")
                for i, row in enumerate(rows, start=1)
            ]
            selected, accepted = QInputDialog.getItem(
                self, "Find album art", "Choose a track to review its edition:",
                labels, 0, False,
            )
            if not accepted or selected not in labels:
                return
            index = labels.index(selected)
        self.find_album_art(int(rows[index]["id"]))

    def find_album_art(self, track_id: int | None) -> None:
        if track_id is None or self._wait_for_library_scan():
            return
        if self._artwork_dialog is not None:
            self._artwork_dialog.raise_()
            self._artwork_dialog.activateWindow()
            return
        if self.db.get_track(track_id) is None:
            self.statusBar().showMessage("This track is no longer available.", 5000)
            return
        from music_vault.ui.artwork_review import ArtworkReviewDialog

        dialog = ArtworkReviewDialog(
            self.metadata_service, track_id, self, runtime_policy=self._current_runtime_policy(),
        )
        dialog.applied_batch.connect(self.artwork_batch_applied)
        dialog.finished.connect(lambda _result: setattr(self, "_artwork_dialog", None))
        dialog.finished.connect(dialog.deleteLater)
        self._artwork_dialog = dialog
        dialog.open()

    def open_metadata_remediation(self) -> None:
        if MusicVaultWindow._wait_for_library_scan(self):
            return
        dialog = self._metadata_remediation_dialog
        if dialog is not None and dialog.isVisible():
            dialog.raise_()
            dialog.activateWindow()
            return
        from music_vault.ui.metadata_remediation import MetadataRemediationDialog

        dialog = MetadataRemediationDialog(self.db, self)
        dialog.tracks_changed.connect(self.remediation_tracks_changed)
        dialog.edit_track_requested.connect(self.open_metadata_editor_for_track)
        dialog.finished.connect(
            lambda _result: setattr(self, "_metadata_remediation_dialog", None)
        )
        self._metadata_remediation_dialog = dialog
        dialog.open()

    def remediation_tracks_changed(self, track_ids: object) -> None:
        try:
            changed_ids = tuple(sorted({int(value) for value in track_ids}))
        except (TypeError, ValueError):
            return
        if not changed_ids:
            return

        self.invalidate_browser_data(BrowserInvalidationReason.FUTURE_METADATA)
        for track_id in changed_ids:
            self.refresh_visible_track_metadata(track_id)

        if self.current_track_id in changed_ids:
            track = self.db.get_track(self.current_track_id)
            if track is not None:
                self.now_title.setText(track["title"] or Path(track["path"]).stem)
                self.now_artist.setText(track["artist"] or "Unknown Artist")
                self.set_cover_art(track["cover_path"])
                party_window = getattr(self, "party_mode_window", None)
                if party_window is not None and getattr(
                    self, "party_mode_active", False
                ):
                    party_window.refresh_from_host(force=True)

        if self.current_view_kind in {"albums", "artists"}:
            if self.current_view_kind == "albums":
                self.show_album_browser()
            else:
                self.show_artist_browser()
        elif self.current_view_kind in {"album_tracks", "artist_tracks"}:
            self.refresh_current_view()
        self.write_app_status()

    def play_selected(self) -> None:
        track_id = self.selected_track_id()

        if track_id is None:
            return

        self.play_track_by_id(track_id)

    def play_current_view(self) -> None:
        track_id = self.selected_track_id()
        if self.current_view_kind in {"albums", "artists"}:
            self.listening.navigate(Route())
            track_id = None
        track_ids = self.visible_track_ids()
        if track_ids:
            self.play_track_by_id(track_id if track_id in track_ids else track_ids[0])

    def shuffle_current_view(self) -> None:
        if self.current_view_kind in {"albums", "artists"}:
            self.listening.navigate(Route())
        if self.visible_track_ids():
            self.shuffle_enabled = True
            self.autoplay_enabled = False
            self.update_playback_mode_buttons()
            self.play_random_visible()

    def visible_track_ids(self) -> list[int]:
        return self.library_table.visible_track_ids()

    def capture_base_playback_context(self, track_id: int) -> None:
        track_ids = self.visible_track_ids()

        if track_id not in track_ids:
            track_ids.insert(0, track_id)

        self.base_playback_context = {
            "kind": self.current_view_kind,
            "playlist_id": self.current_playlist_id,
            "playlist_name": self.current_playlist_name,
            "track_ids": track_ids,
            "current_track_id": track_id,
        }
        if hasattr(self, "listening"):
            self.base_playback_context["route"] = self.listening.content_route
            if self.listening.history.current.route == self.listening.content_route:
                self.base_playback_context["view"] = self.listening._capture_view()

    def base_track_ids(self) -> list[int]:
        if self.base_playback_context:
            track_ids = self.base_playback_context.get("track_ids") or []

            if track_ids:
                return list(track_ids)

        selected_track_id = self.selected_track_id()

        if selected_track_id is None:
            return []

        self.capture_base_playback_context(selected_track_id)
        return list(self.base_playback_context["track_ids"])

    def play_track_by_id(
        self,
        track_id: int,
        capture_base_context: bool = True,
        show_missing_warning: bool = True,
    ) -> bool:
        track = self.db.get_track(track_id)

        if not track:
            return False

        if not is_track_file(track["path"]):
            if show_missing_warning:
                QMessageBox.warning(
                    self,
                    "File unavailable",
                    "Check your drive or use Settings > Review Missing Files to locate this track."
                )
            return False

        path = Path(track["path"])
        if capture_base_context:
            self.capture_base_playback_context(track_id)

        recovery = getattr(self, "_recovery", None)
        source = QUrl.fromLocalFile(str(path))
        if recovery is not None:
            # setSource can be a no-op for the identical URL. A duplicate
            # occurrence of an invalid source still deserves its own attempt.
            if (self.player.mediaStatus() == QMediaPlayer.MediaStatus.InvalidMedia
                    and self.player.source() == source):
                self.player.setSource(QUrl())
            recovery.begin(deliberate=capture_base_context or show_missing_warning)
        history = getattr(self, "listening_history", None)
        if history is not None:
            history.prepare_track(track, context=self.base_playback_context)
        self.update_now_playing_indicator(track_id)
        self.player.setSource(source)
        self.player.play()

        artist = track["artist"] or "Unknown Artist"
        title = track["title"] or path.stem

        self.now_title.setText(title)
        self.now_artist.setText(artist)

        self.set_cover_art(track["cover_path"])
        party_window = getattr(self, "party_mode_window", None)
        if party_window is not None and getattr(self, "party_mode_active", False):
            party_window.refresh_from_host(force=True)
        self.write_app_status()
        if hasattr(self, "listening"):
            self.listening.refresh_queue()
        collections = getattr(self, "listening_library", None)
        if collections is not None:
            collections.refresh_like()
        return True

    def set_cover_art(self, cover_path: str | None) -> None:
        transport = getattr(self, "windows_transport", None)
        if transport is not None:
            transport.invalidate_metadata()
        alternatives = display_references(self.db.conn, self.current_track_id, cover_path)
        self._dock_art.show_source(cover_path, alternatives=alternatives[1:])

    def toggle_play(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause()
            return

        if self.player.source().isEmpty():
            self.play_selected()
        elif getattr(self, "_recovery", None) and self._recovery.rejected:
            self.play_track_by_id(self.current_track_id, capture_base_context=False)
        else:
            self.player.play()

    def toggle_loaded_playback_from_global_shortcut(self) -> bool:
        """Toggle the existing player only when it already has a source."""

        source = self.player.source()
        if source is None or source.isEmpty():
            return False
        self.toggle_play()
        return True

    def on_global_play_pause_shortcut(self) -> bool:
        """Handle guarded application-wide Space without stealing control input."""

        if not should_handle_global_play_pause(
            QApplication.focusWidget(),
            active_modal_widget=QApplication.activeModalWidget(),
            party_mode_active=bool(getattr(self, "party_mode_active", False)),
        ):
            return False
        return self.toggle_loaded_playback_from_global_shortcut()



    def play_next(self) -> None:
        if getattr(self, "_recovery", None):
            self._recovery.begin(deliberate=True)
        history = getattr(self, "listening_history", None)
        with history.intent(reason="next") if history is not None else nullcontext():
            if self.play_next_from_manual_queue():
                return

            if self.shuffle_enabled:
                self.play_random_from_base_context()
                return

            self.play_next_from_base_context()

    def play_next_from_manual_queue(self) -> bool:
        while self.manual_queue:
            queued_track_id = self._manual_queue_editor().pop_next()
            self.update_queue_label()
            self.write_app_status()

            history = getattr(self, "listening_history", None)
            with history.intent(origin="manual_queue") if history is not None else nullcontext():
                if self.play_track_by_id(
                    queued_track_id,
                    capture_base_context=False,
                    show_missing_warning=False,
                ):
                    return True

        return False

    def play_next_from_base_context(self) -> bool:
        track_ids = self.base_track_ids()
        context = self.base_playback_context or {}
        candidates = continuation_ids(track_ids, context.get("current_track_id"), self.repeat_mode)
        for track_id in candidates:
            if self.play_base_track_by_id(track_id):
                return True

        return False

    def play_base_track_by_id(self, track_id: int) -> bool:
        recovery = getattr(self, "_recovery", None)
        if recovery is not None and track_id in recovery.failed:
            return False
        history = getattr(self, "listening_history", None)
        with history.intent(origin="base") if history is not None else nullcontext():
            if not self.play_track_by_id(
                track_id,
                capture_base_context=False,
                show_missing_warning=False,
            ):
                return False

        if self.base_playback_context is None:
            self.capture_base_playback_context(track_id)
        else:
            self.base_playback_context["current_track_id"] = track_id

        if hasattr(self, "listening"):
            self.listening.refresh_queue()

        return True

    def play_random_from_base_context(self) -> bool:
        track_ids = self.base_track_ids()

        if not track_ids:
            return False

        context = self.base_playback_context or {}
        choices = list(continuation_ids(
            track_ids, context.get("current_track_id"), self.repeat_mode, shuffle=True,
        ))
        random.shuffle(choices)

        for track_id in choices:
            if self.play_base_track_by_id(track_id):
                return True

        return False

    def play_previous(self) -> None:
        if getattr(self, "_recovery", None):
            self._recovery.begin(deliberate=True)
        track_ids = self.base_track_ids()

        if not track_ids:
            return

        context = self.base_playback_context or {}
        candidates = continuation_ids(
            track_ids, context.get("current_track_id"), self.repeat_mode, previous=True,
        )
        for track_id in candidates:
            history = getattr(self, "listening_history", None)
            with history.intent(reason="previous") if history is not None else nullcontext():
                if self.play_base_track_by_id(track_id):
                    return



    def update_queue_label(self) -> None:
        transport = getattr(self, "windows_transport", None)
        if transport is not None:
            transport.schedule_update()
        if hasattr(self, "queue_label"):
            count = len(self.manual_queue)
            self.queue_label.setText(str(count))
            self.queue_label.setAccessibleName(f"Playback queue, {count} added by you")
        party_window = getattr(self, "party_mode_window", None)
        if party_window is not None and getattr(self, "party_mode_active", False):
            party_window.refresh_from_host()
        if hasattr(self, "listening"):
            self.listening.refresh_queue()

    def _manual_queue_editor(self) -> ManualQueueEditor:
        editor = getattr(self, "_queue_editor", None)
        if editor is None:
            editor = ManualQueueEditor(lambda: self.manual_queue)
            self._queue_editor = editor
        return editor

    def queue_selected_next(self) -> None:
        track_id = self.selected_track_id()

        if track_id is None:
            QMessageBox.information(self, "Select a track", "Select a song first.")
            return

        self.queue_track_by_id(track_id)

    def queue_track_by_id(self, track_id: int) -> None:
        track = self.db.get_track(track_id)
        if track is None:
            return
        # The editor mutates the same authoritative list, preserving FIFO.
        self._manual_queue_editor().append(track_id)
        self.update_queue_label()
        self.write_app_status()

        title = "Selected song"
        artist = ""

        if track:
            title = track["title"] or Path(track["path"]).stem
            artist = track["artist"] or ""

        self.statusBar().showMessage(f"Added to queue: {title}" + (f" — {artist}" if artist else ""), 3000)

    def open_song_context_menu(self, position) -> None:
        row = self.library_table.rowAt(position.y())

        if row < 0:
            return

        self.library_table.selectRow(row)

        menu = QMenu(self)

        play_action = menu.addAction("Play")
        play_action.setIcon(ui_icon("play", 18))
        play_next_action = menu.addAction("Add to queue")
        play_next_action.setIcon(ui_icon("queue-next", 18))
        add_playlist_action = menu.addAction("Add to Playlist")
        add_playlist_action.setIcon(ui_icon("playlists", 18))
        track_id = self.selected_track_id()
        try:
            liked = self.db.listening.is_favorite(track_id)
            favorite_action = menu.addAction("Unlike track" if liked else "Like track")
            favorite_action.setIcon(ui_icon("heart", 18))
        except Exception:
            favorite_action = None
        menu.addSeparator()
        artist_action = menu.addAction("Go to artist")
        album_action = menu.addAction("Go to album")
        menu.addSeparator()
        show_folder_action = menu.addAction("Show in Folder")
        show_folder_action.setIcon(ui_icon("folder", 18))
        artwork_action = menu.addAction("Find album art…")
        artwork_action.setIcon(ui_icon("albums", 18))
        discovery_action = menu.addAction("Genres, styles && decade…")
        discovery_action.setIcon(ui_icon("rediscover", 18))
        edit_metadata_action = menu.addAction("Edit Metadata")
        edit_metadata_action.setIcon(ui_icon("metadata", 18))

        action = menu.exec(self.library_table.viewport().mapToGlobal(position))

        if action == play_action:
            self.play_selected()
        elif action == play_next_action:
            self.queue_selected_next()
        elif action == add_playlist_action:
            self.add_selected_to_playlist()
        elif action == edit_metadata_action:
            self.open_metadata_editor()
        elif action == show_folder_action:
            self.show_track_in_folder(track_id)
        elif action == artwork_action:
            self.find_album_art(track_id)
        elif action == discovery_action:
            self.listening_library.discovery.edit(track_id)
        elif favorite_action is not None and action == favorite_action:
            self.listening_library.toggle_favorite(track_id)
        elif action in (artist_action, album_action):
            self.listening.row_action(track_id, "artist" if action == artist_action else "album")

    def show_track_in_folder(self, track_id: int | None) -> None:
        """Open the stored track's containing folder without moving or playing it."""
        if track_id is None:
            return
        try:
            track = self.db.get_track(track_id)
            if track is None or not track["path"]:
                self.statusBar().showMessage("This song no longer has a file location.", 5000)
                return
            path = Path(track["path"]).expanduser()
            # Imported media paths are absolute. Never guess a location from CWD.
            if not path.is_absolute() or path.is_dir():
                self.statusBar().showMessage("This song has an invalid file location.", 5000)
                return
            folder = path.parent
            if not folder.is_dir():
                self.statusBar().showMessage("This song's folder is missing or unavailable.", 5000)
                return
            file_exists = path.is_file()
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                self.statusBar().showMessage("Could not open this song's folder.", 5000)
                return
            self.statusBar().showMessage(
                "Opened song folder." if file_exists
                else "Opened song folder, but the song file is missing or unavailable.",
                5000,
            )
        except (OSError, RuntimeError, ValueError):
            self.statusBar().showMessage("Could not open this song's folder.", 5000)

    def visible_track_rows(self) -> list[int]:
        return list(range(self.library_table.visible_track_count()))

    def play_row(self, row: int) -> None:
        if row < 0 or row >= self.library_table.visible_track_count():
            return

        self.library_table.selectRow(row)
        self.play_selected()

    def play_random_visible(self) -> None:
        rows = self.visible_track_rows()

        if not rows:
            return

        current_row = self.library_table.currentIndex().row()

        choices = [row for row in rows if row != current_row]

        if not choices:
            choices = rows

        self.play_row(random.choice(choices))


    def _current_media_status(self, status) -> None:
        # A signal queued by an old backend must not advance a newer source.
        if status == self.player.mediaStatus():
            self.on_media_status_changed(status)

    def _current_media_error(self, error, message: str = "") -> None:
        if error == self.player.error():
            self.on_media_error(error, message)

    def on_media_status_changed(self, status) -> None:
        if status == QMediaPlayer.MediaStatus.InvalidMedia:
            self.on_media_error(QMediaPlayer.Error.FormatError)
            return
        if status != QMediaPlayer.EndOfMedia:
            return

        recovery = getattr(self, "_recovery", None)
        if recovery is not None:
            if recovery.rejected:
                return
            # A completed song ends the failure chain. Loading/brief playback
            # alone is not proof that a broken file can finish decoding.
            recovery.begin(deliberate=True)
        if self.repeat_mode == "one":
            history = getattr(self, "listening_history", None)
            if history is not None:
                history.repeat_current(context=self.base_playback_context)
            self.player.setPosition(0)
            self.player.play()
            return

        history = getattr(self, "listening_history", None)
        if history is not None:
            history.finish("ended")
        # Queued songs should play next even if Auto is off.
        if self.manual_queue:
            if self.play_next_from_manual_queue():
                return

        if self.shuffle_enabled:
            self.play_random_from_base_context()
        elif self.autoplay_enabled:
            self.play_next_from_base_context()
        elif self.repeat_mode == "all":
            self.play_next_from_base_context()

    def on_media_error(self, _error, _error_string: str = "") -> None:
        if _error == QMediaPlayer.Error.NoError:
            return
        ticket = self._recovery.reject(self.current_track_id)
        if ticket is None:
            return
        publisher = getattr(self, "status_publisher", None)
        if publisher is not None:
            publisher.invalidate_library()
        failed_source = self.player.source()
        history = getattr(self, "listening_history", None)
        if history is not None:
            history.finish("error")
        track = self.db.get_track(self.current_track_id) if self.current_track_id else None
        title = track["title"] if track else None
        self.statusBar().showMessage(playback_error_message(title), 7000)
        def recover() -> None:
            if self._recovery.consume(ticket) and self.player.source() == failed_source:
                self.continue_after_media_error()

        QTimer.singleShot(0, self, recover)

    def continue_after_media_error(self) -> None:
        """Skip an unplayable item without changing queue/base-context ordering."""
        if self.play_next_from_manual_queue():
            return
        if self.shuffle_enabled:
            if self.play_random_from_base_context():
                return
        elif self.autoplay_enabled or self.repeat_mode == "all":
            if self.play_next_from_base_context():
                return
        self.statusBar().showMessage(
            "Playback stopped. No playable next track. Choose another track or retry.", 9000
        )
        self.write_app_status()


    def toggle_autoplay(self) -> None:
        self.autoplay_enabled = not self.autoplay_enabled

        if self.autoplay_enabled:
            self.shuffle_enabled = False

        self.update_playback_mode_buttons()


    def toggle_shuffle(self) -> None:
        self.shuffle_enabled = not self.shuffle_enabled

        if self.shuffle_enabled:
            self.autoplay_enabled = False

        self.update_playback_mode_buttons()

    def cycle_repeat(self) -> None:
        if self.repeat_mode == "off":
            self.repeat_mode = "all"
        elif self.repeat_mode == "all":
            self.repeat_mode = "one"
        else:
            self.repeat_mode = "off"

        self.update_playback_mode_buttons()


    def update_playback_mode_buttons(self) -> None:
        if self.autoplay_enabled:
            self.autoplay_btn.setText("Auto")
            self.autoplay_btn.setObjectName("ModeButtonActive")
            self.autoplay_btn.setIcon(
                ui_icon("autoplay", 16, color=COLORS["accent"])
            )
            self.autoplay_btn.setToolTip("Autoplay is on")
        else:
            self.autoplay_btn.setText("Auto")
            self.autoplay_btn.setObjectName("ModeButton")
            self.autoplay_btn.setIcon(ui_icon("autoplay", 16))
            self.autoplay_btn.setToolTip("Autoplay is off")

        if self.shuffle_enabled:
            self.shuffle_btn.setObjectName("ModeButtonActive")
            self.shuffle_btn.setIcon(
                ui_icon("shuffle", 17, color=COLORS["accent"])
            )
            self.shuffle_btn.setToolTip("Shuffle is on")
        else:
            self.shuffle_btn.setObjectName("ModeButton")
            self.shuffle_btn.setIcon(ui_icon("shuffle", 17))
            self.shuffle_btn.setToolTip("Shuffle is off")

        if self.repeat_mode == "off":
            self.repeat_btn.setObjectName("ModeButton")
            self.repeat_btn.setIcon(ui_icon("repeat", 17))
            self.repeat_btn.setToolTip("Repeat is off")
        elif self.repeat_mode == "all":
            self.repeat_btn.setObjectName("ModeButtonActive")
            self.repeat_btn.setIcon(
                ui_icon("repeat", 17, color=COLORS["accent"])
            )
            self.repeat_btn.setToolTip("Repeat all is on")
        else:
            self.repeat_btn.setObjectName("ModeButtonActive")
            self.repeat_btn.setIcon(
                ui_icon("repeat-one", 17, color=COLORS["accent"])
            )
            self.repeat_btn.setToolTip("Repeat one is on")

        self.update_queue_label()

        for btn in [self.autoplay_btn, self.shuffle_btn, self.repeat_btn]:
            repolish(btn)

        party_window = getattr(self, "party_mode_window", None)
        if party_window is not None and getattr(self, "party_mode_active", False):
            party_window.refresh_from_host()
        self.write_app_status()

    def _transport_note(self, *_args):
        # Read the one active backend; a late signal from an old track is not authoritative.
        status = self.player.mediaStatus()
        state = self.player.playbackState()
        details = []
        media = QMediaPlayer.MediaStatus
        if self.audio_output.isMuted():
            details.append("Muted")
        if status == media.InvalidMedia or self.player.error() != QMediaPlayer.Error.NoError:
            details.append("Unavailable")
        elif status in {media.LoadingMedia, media.StalledMedia}:
            details.append("Waiting for audio")
        elif state == QMediaPlayer.PausedState:
            details.append("Paused")
        elif status == media.EndOfMedia:
            details.append("Finished")
        self.transport_note.setText("  ·  ".join(details))
        self.transport_note.setVisible(bool(details))

    def on_playback_state_changed(self, state) -> None:
        if state == QMediaPlayer.PlayingState:
            self.play_btn.setIcon(
                ui_icon(
                    "pause",
                    24,
                    color=COLORS["app_background"],
                    active_color=COLORS["app_background"],
                )
            )
            self.play_btn.setToolTip("Pause")
            self.play_btn.setAccessibleName("Pause")
        else:
            self.play_btn.setIcon(
                ui_icon(
                    "play",
                    24,
                    color=COLORS["app_background"],
                    active_color=COLORS["app_background"],
                )
            )
            self.play_btn.setToolTip("Play")
            self.play_btn.setAccessibleName("Play")

        self.write_app_status()

    def on_position_changed(self, position: int) -> None:
        if not self.is_seeking:
            self.progress_slider.setValue(position)

        self.elapsed_label.setText(self.format_time(position))

    def on_duration_changed(self, duration: int) -> None:
        self.progress_slider.setRange(0, duration)
        self.duration_label.setText(self.format_time(duration))

    def on_slider_pressed(self) -> None:
        self.is_seeking = True

    def on_slider_released(self) -> None:
        self.is_seeking = False
        history = getattr(self, "listening_history", None)
        if history is not None:
            history.before_seek()
        self.player.setPosition(self.progress_slider.value())

    def format_time(self, milliseconds: int) -> str:
        seconds = max(0, milliseconds // 1000)
        minutes = seconds // 60
        seconds = seconds % 60
        return f"{minutes}:{seconds:02d}"

    def enrich_selected(self) -> None:
        """Compatibility entry point: open explicit candidate review, never auto-apply."""

        self.open_metadata_editor(musicbrainz_tab=True)

    def refresh_visible_track_metadata(self, track_id: int) -> None:
        track = self.db.get_track(track_id)
        if track is None:
            return
        self.library_table.replace_track(self._with_cover_sources([track])[0])
        self.apply_now_playing_row_state()

    def artwork_batch_applied(self, results) -> None:
        changes = {
            result.track_id: result for result in results
            if isinstance(result, MetadataChangeResult) and result.changed
            and "artwork" in result.changed_fields
        }
        if not changes:
            return
        paths = {
            snapshot.value("artwork")
            for result in changes.values() for snapshot in (result.before, result.after)
        }
        self.invalidate_browser_data(BrowserInvalidationReason.ARTWORK_REFRESH, artwork_paths=paths)
        if self.current_view_kind == "albums":
            self.show_album_browser()
        elif self.library_table_is_currently_visible():
            visible = set(self.library_table.source_track_ids()).intersection(changes)
            if len(visible) > 24:
                self.refresh_current_view()
            else:
                tracks = [track for track_id in visible if (track := self.db.get_track(track_id))]
                for track in self._with_cover_sources(tracks):
                    self.library_table.replace_track(track)
                self.apply_now_playing_row_state()
                if visible and self.current_view_kind == "album_tracks":
                    self.heading.show_view(self.page_title.fullText(), self.library_table.track_model.rows())
        if self.current_track_id in changes:
            self.set_cover_art(changes[self.current_track_id].after.value("artwork"))
            if self.party_mode_window is not None and self.party_mode_active:
                self.party_mode_window.refresh_from_host(force=True)
        self.listening.refresh_queue()
        self.write_app_status()

    def metadata_change_applied(self, result: MetadataChangeResult) -> None:
        if not isinstance(result, MetadataChangeResult) or not result.changed:
            return
        changed = set(result.changed_fields)
        if changed == {"artwork"}:
            self.artwork_batch_applied((result,))
            return
        old_artwork = result.before.value("artwork")
        new_artwork = result.after.value("artwork")
        if "artwork" in changed:
            for path in (old_artwork, new_artwork):
                if path:
                    self.thumbnail_cache.invalidate_source(path)

        identity_fields = {"artist", "album", "album_artist", "release_date"}
        if changed & identity_fields:
            self.invalidate_browser_data(BrowserInvalidationReason.FUTURE_METADATA)
        elif "artwork" in changed:
            self.invalidate_browser_data(BrowserInvalidationReason.ARTWORK_REFRESH)

        self.refresh_visible_track_metadata(result.track_id)
        if self.current_track_id == result.track_id:
            track = self.db.get_track(result.track_id)
            if track is not None:
                self.now_title.setText(track["title"] or Path(track["path"]).stem)
                self.now_artist.setText(track["artist"] or "Unknown Artist")
                self.set_cover_art(track["cover_path"])
                party_window = getattr(self, "party_mode_window", None)
                if party_window is not None and getattr(
                    self, "party_mode_active", False
                ):
                    party_window.refresh_from_host(force=True)

        if self.current_view_kind in {"albums", "artists"}:
            if self.current_view_kind == "albums":
                self.show_album_browser()
            else:
                self.show_artist_browser()
        elif self.current_view_kind in {"album_tracks", "artist_tracks", "rediscover"}:
            self.refresh_current_view()
        self.write_app_status()

    def filter_library(self, text: str) -> None:
        if (
            self.current_view_kind in {"albums", "artists"}
            and getattr(self, "_active_browser_kind", None) == self.current_view_kind
            and hasattr(self, "browser_view")
        ):
            kind = self.current_view_kind
            proxy = self._browser_proxy(kind)
            source_count = proxy.sourceModel().rowCount() if proxy.sourceModel() else 0
            proxy.set_filter_text(text)
            self.track_count_card.value_label.setText(str(proxy.rowCount()))
            if hasattr(self, "heading"):
                self.heading.set_count(proxy.rowCount(), source_count)
            if self.browser_view.view_state() not in {
                MediaGridState.LOADING,
                MediaGridState.ERROR,
            }:
                if source_count and proxy.rowCount() == 0:
                    self.browser_view.set_view_state(
                        MediaGridState.EMPTY,
                        "No matching cards",
                        "Try a shorter album or artist search.",
                        "search",
                    )
                elif source_count:
                    self.browser_view.set_view_state(MediaGridState.CONTENT)
                else:
                    self.browser_view.set_view_state(
                        MediaGridState.EMPTY,
                        "No albums yet" if kind == "albums" else "No artists yet",
                        (
                            "Imported tracks with album metadata will appear here."
                            if kind == "albums"
                            else "Imported artist metadata will appear here."
                        ),
                        "albums" if kind == "albums" else "artist-unknown",
                    )
            self.browser_view.schedule_visible_items()
            return

        self.library_table.set_filter(text)
        visible_count = self.library_table.visible_track_count()
        if hasattr(self, "heading"):
            self.heading.set_count(visible_count, self.library_table.total_track_count())

        if hasattr(self, "library_body_stack"):
            if self.library_table.total_track_count() == 0:
                self.library_body_stack.setCurrentIndex(1)
            elif visible_count == 0:
                self.library_body_stack.setCurrentIndex(2)
            else:
                self.library_body_stack.setCurrentIndex(0)


    def remove_missing_tracks(self) -> None:
        """Review unavailable files without deleting tracks or playlist origins."""
        from music_vault.ui.availability import LibraryAvailabilityDialog

        if MusicVaultWindow._wait_for_library_scan(self):
            return
        controller = getattr(self, "sync_center_controller", None)
        if controller is not None and controller._batch_running():
            QMessageBox.information(
                self, "Synchronization active", "Review files after synchronization finishes."
            )
            return
        dialog = LibraryAvailabilityDialog(
            LibraryAvailability(self.db, ffprobe_path=self.import_ffprobe_path()), self
        )
        dialog.exec()
        changed = dialog.changed
        dialog.deleteLater()
        if not changed:
            self.status_publisher.invalidate_library()
            return
        self.invalidate_browser_data(BrowserInvalidationReason.REMOVE_MISSING)
        self.refresh_current_view()
        self.listening.refresh_queue()
        self.write_app_status()

    def audio_device_key(self, device) -> str:
        try:
            return bytes(device.id()).decode("utf-8", errors="ignore")
        except Exception:
            try:
                return str(device.description())
            except Exception:
                return "unknown"

    def use_system_default_audio_output(self) -> None:
        try:
            device = QMediaDevices.defaultAudioOutput()
            key = self.audio_device_key(device)

            if key and key != self.current_audio_device_key:
                volume = self.audio_output.volume()
                muted = self.audio_output.isMuted()
                self.audio_output.setDevice(device)
                self.audio_output.setMuted(muted)
                self.audio_output.setVolume(volume)
                self.current_audio_device_key = key

                try:
                    description = device.description()
                except Exception:
                    description = "System Default"

                self._audio_device_description = description
                if hasattr(self, "ffmpeg_status"):
                    self._refresh_health_display()

        except Exception:
            pass



    def choose_default_download_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self,
            "Choose default download folder",
            self.settings_download_folder.text().strip()
        )

        if folder:
            self.settings_download_folder.setText(folder)

    def discover_ffmpeg_readiness(
        self, configured_location: str | None = None
    ) -> FFmpegDiscoveryResult:
        if configured_location is None and self._last_ffmpeg_discovery is not None:
            return self._last_ffmpeg_discovery
        location = (
            configured_location
            if configured_location is not None
            else str(self.config.get("ffmpeg_location") or "").strip() or None
        )
        result = discover_ffmpeg(
            configured_location=location,
            portable_tools_location=(portable_root() / "tools" if portable_root() else None),
            probe=True,
            timeout=3.0,
        )
        if configured_location is None:
            self._last_ffmpeg_discovery = result
        return result

    def import_ffprobe_path(self) -> Path | None:
        """Return the centrally resolved probe used for guarded WebM imports."""

        try:
            result = self.discover_ffmpeg_readiness()
        except (OSError, RuntimeError, ValueError):
            return None
        return result.ffprobe_path if result.ready else None

    def invalidate_ffmpeg_discovery(self) -> None:
        self._last_ffmpeg_discovery = None
        publisher = getattr(self, "status_publisher", None)
        if publisher is not None:
            publisher.invalidate_tools()

    @staticmethod
    def onboarding_ffmpeg_validator(location: str | None) -> tuple[bool, str]:
        result = discover_ffmpeg(
            configured_location=location,
            portable_tools_location=(portable_root() / "tools" if portable_root() else None),
            probe=True,
            timeout=3.0,
        )
        if result.ready:
            return True, f"Detected via {result.source}."
        return False, result.error or "Both ffmpeg.exe and ffprobe.exe are required."

    def choose_ffmpeg_location(self, _checked: bool = False) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self,
            "Choose ffmpeg.exe",
            self.settings_ffmpeg_location.text().strip(),
            "FFmpeg executable (ffmpeg.exe);;All files (*)",
        )
        if not selected:
            return
        self.settings_ffmpeg_location.setText(selected)
        result = self.discover_ffmpeg_readiness(selected)
        if result.ready:
            self.ffmpeg_status.setText(
                f"FFmpeg and ffprobe: Ready ({result.source})\n{result.bin_dir}"
            )
        else:
            QMessageBox.warning(
                self,
                "FFmpeg not ready",
                result.error or "The selected location must provide both ffmpeg.exe and ffprobe.exe.",
            )
            self.ffmpeg_status.setText(
                "FFmpeg and ffprobe: Not ready\n"
                + (result.error or "Both executables are required.")
            )

    def _shortcut_executable(self) -> Path | None:
        if getattr(sys, "frozen", False):
            executable = Path(sys.executable).resolve()
            return executable if executable.is_file() else None
        development_executable = project_root() / "dist" / "MusicVault" / "MusicVault.exe"
        return development_executable.resolve() if development_executable.is_file() else None

    def create_desktop_shortcut(
        self,
        _checked: bool = False,
        *,
        quiet: bool = False,
    ) -> bool:
        executable = self._shortcut_executable()
        if executable is None:
            if not quiet:
                QMessageBox.information(
                    self,
                    "Shortcut unavailable",
                    "Build MusicVault.exe before creating a desktop shortcut from source.",
                )
            return False

        root = portable_root() or project_root()
        result = create_or_update_desktop_shortcut(
            executable_path=executable,
            portable_root=root,
            icon_path=icon_path() if icon_path().is_file() else None,
            replace_existing_different_target=False,
        )
        status = str(result.status).casefold()
        if "conflict" in status:
            answer = QMessageBox.question(
                self,
                "Update existing shortcut?",
                "The existing Music Vault shortcut points to another copy. Update it to this copy?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return False
            result = create_or_update_desktop_shortcut(
                executable_path=executable,
                portable_root=root,
                icon_path=icon_path() if icon_path().is_file() else None,
                replace_existing_different_target=True,
            )
            status = str(result.status).casefold()

        succeeded = result.succeeded
        if not quiet:
            if succeeded:
                QMessageBox.information(
                    self,
                    "Desktop shortcut ready",
                    f"Music Vault shortcut: {result.shortcut_path}",
                )
            else:
                QMessageBox.warning(
                    self,
                    "Shortcut not created",
                    result.error or "Music Vault could not create the shortcut.",
                )
        return succeeded

    def _new_onboarding_wizard(
        self,
        *,
        allow_data_folder_change: bool,
        create_shortcut_default: bool,
    ) -> FirstRunWizard:
        ffmpeg = self.discover_ffmpeg_readiness()
        wizard = FirstRunWizard(
            portable_folder=portable_root() or project_root(),
            data_folder=data_dir(),
            download_folder=Path(
                self.config.get("download_folder", str(default_downloads_dir()))
            ),
            config=self.config,
            ffmpeg_ready=ffmpeg.ready,
            ffmpeg_location=str(self.config.get("ffmpeg_location") or "") or None,
            ffmpeg_validator=self.onboarding_ffmpeg_validator,
            setup_docs_url=FFMPEG_SETUP_URL,
            allow_data_folder_change=allow_data_folder_change,
            create_shortcut_default=create_shortcut_default,
            credential_changes_allowed=self._provider_work_allowed(),
            parent=self,
        )
        if self.config.get("authorized_use_acknowledged") is True:
            wizard.authorized_ack.setChecked(True)
        return wizard

    def reopen_first_run_guide(self, _checked: bool = False) -> None:
        wizard = self._new_onboarding_wizard(
            allow_data_folder_change=False,
            create_shortcut_default=False,
        )
        try:
            if wizard.exec() == QDialog.Accepted:
                self.apply_onboarding_result(wizard.result_values())
        finally:
            wizard.api_key.setText("")
            wizard.deleteLater()

    def apply_onboarding_result(
        self, result: OnboardingResult, *, already_persisted: bool = False,
    ) -> None:
        if not already_persisted:
            try:
                selected = _persist_setup(self.config, result, self._current_runtime_policy(), self)
            except (OSError, RuntimeError, TypeError, ValueError):
                QMessageBox.warning(
                    self, "Setup not saved",
                    "Check the selected folders and any new API key. No settings were changed.",
                )
                return
            ffmpeg_changed = selected.get("ffmpeg_location") != self.config.get("ffmpeg_location")
            self.config = selected
            self._config_state = "primary"
            if ffmpeg_changed:
                self.invalidate_ffmpeg_discovery()

        if result.local_import_folder is not None:
            folder = str(result.local_import_folder)
            QTimer.singleShot(
                0, self,
                lambda: self._start_library_scan(folder, wait_for_metadata=True),
            )

        shortcut_ready = (
            self.create_desktop_shortcut(quiet=True)
            if result.create_shortcut
            else None
        )

        if hasattr(self, "settings_download_folder"):
            self.settings_download_folder.setText(str(result.download_folder))
        if hasattr(self, "settings_quality"):
            self.settings_quality.setCurrentText(result.audio_quality)
        if hasattr(self, "settings_download_quality_profile"):
            profile_index = self.settings_download_quality_profile.findData(
                normalize_download_quality_profile(
                    self.config.get("download_quality_profile")
                )
            )
            self.settings_download_quality_profile.setCurrentIndex(
                max(0, profile_index)
            )
        if hasattr(self, "settings_ffmpeg_location"):
            self.settings_ffmpeg_location.setText(result.ffmpeg_location or "")
        if hasattr(self, "youtube_output"):
            self.youtube_output.setText(str(result.download_folder))

        if hasattr(self, "settings_api_key"):
            self.refresh_settings_status()
        self.write_app_status()
        setup_parts = [
            "Local import: queued" if result.local_import_folder is not None else "Local import: skipped",
            "YouTube API: key stored"
            if self.youtube_key_stored()
            else "YouTube API: not configured",
            "FFmpeg: ready"
            if bool(
                getattr(self, "_last_ffmpeg_discovery", None)
                and self._last_ffmpeg_discovery.ready
            )
            else "FFmpeg: not yet verified",
            (
                "Shortcut: ready"
                if shortcut_ready is True
                else "Shortcut: not created"
                if shortcut_ready is False
                else "Shortcut: skipped"
            ),
        ]
        setup_bar = self.statusBar()
        setup_bar.setStyleSheet(
            f"background: {COLORS['elevated_surface']}; color: {COLORS['text_secondary']};"
        )
        setup_bar.showMessage("Setup complete — " + "; ".join(setup_parts), 15000)
        QTimer.singleShot(15000, setup_bar.hide)

    def confirm_enable_artist_photos(self) -> None:
        if not self._provider_work_allowed():
            if hasattr(self, "settings_artist_images_enabled"):
                self.settings_artist_images_enabled.setChecked(
                    self.config.get("artist_image_fetch_enabled") is True
                )
            self._show_provider_deferred()
            return
        if self.config.get("artist_image_fetch_enabled") is True:
            return
        answer = QMessageBox.question(
            self,
            "Enable Artist Photos?",
            "When enabled, Music Vault sends visible artist names to public "
            "MusicBrainz and Wikimedia/Wikipedia services and, when your personal "
            "Discogs token is configured, to Discogs. Results are validated and "
            "cached locally. Continue?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            if hasattr(self, "settings_artist_images_enabled"):
                self.settings_artist_images_enabled.setChecked(False)
            return
        self.config["artist_image_fetch_enabled"] = True
        if hasattr(self, "settings_artist_images_enabled"):
            self.settings_artist_images_enabled.setChecked(True)
        self.save_config()
        self.refresh_artist_cache_status()
        if hasattr(self, "browser_action_btn"):
            self.browser_action_btn.setVisible(False)
        if self.current_view_kind == "artists":
            self.load_visible_browser_images(self.browser_view.visible_item_keys())

    def on_artist_image_setting_clicked(self, checked: bool) -> None:
        if not self._provider_work_allowed():
            self.settings_artist_images_enabled.setChecked(
                self.config.get("artist_image_fetch_enabled") is True
            )
            self._show_provider_deferred()
            return
        if checked:
            self.confirm_enable_artist_photos()
            return
        self.config["artist_image_fetch_enabled"] = False
        self._portrait_scan.cancel_all()
        self.artist_image_service.cancel_all()
        self._pending_artist_image_keys.clear()
        self._reset_abandoned_artist_image_states()
        self.save_config()
        self.refresh_artist_cache_status()
        if self.current_view_kind == "artists":
            self.browser_action_btn.setVisible(True)

    def _reset_abandoned_artist_image_states(self) -> None:
        for item in self.artist_browser_model.items():
            if item.image_state is not MediaImageState.LOADING:
                continue
            self.artist_browser_model.replace_item(
                item.key,
                image_state=(
                    MediaImageState.READY
                    if item.artwork_path
                    else MediaImageState.MISSING
                ),
            )

    def clear_artist_image_cache(self) -> None:
        answer = QMessageBox.question(
            self,
            "Clear artist-photo cache?",
            "Delete unpinned cached artist photos and lookup results only? Pinned photos are kept. Your music, "
            "metadata, database, and album artwork will not be changed.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        if not self._clear_portraits():
            return
        self.thumbnail_cache.invalidate_sources(
            item.artwork_path for item in self.artist_browser_model.items() if item.artwork_path
        )
        for item in self.artist_browser_model.items():
            self.artist_browser_model.replace_item(
                item.key,
                artwork_path=None,
                image_state=MediaImageState.MISSING,
                has_cached_image=False,
                source_url=None,
            )
            summary = self._browser_summary_maps["artists"].get(item.key)
            if isinstance(summary, ArtistSummary):
                retained = self.artist_image_cache.lookup(self.artist_image_identity(summary), repair=False)
                if retained is not None:
                    self._artist_image_result(item.key, retained)
        self.refresh_artist_cache_status()
        QMessageBox.information(
            self,
            "Artist photos cleared",
            "Unpinned cached photos were cleared. Pinned photos were kept.",
        )

    def open_artist_image_cache_folder(self) -> None:
        folder = artist_images_dir()
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder.resolve())))

    @staticmethod
    def _format_cache_bytes(value: int) -> str:
        size = max(0, int(value))
        if size < 1024:
            return f"{size} B"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size / (1024 * 1024):.1f} MB"

    def refresh_artist_cache_status(self) -> None:
        if not hasattr(self, "artist_images_status"):
            return
        try:
            stats = self.artist_image_cache.statistics()
            policy = self._current_runtime_policy()
            deferred_line = (
                f"\nProvider Work: Deferred ({policy.defer_reason})"
                if policy.startup_provider_work_deferred
                else ""
            )
            self.artist_images_status.setText(
                "Artist Photo Fetching: "
                + (
                    "Enabled"
                    if self.config.get("artist_image_fetch_enabled") is True
                    else "Disabled"
                )
                + f"\nCached Results: {stats['entry_count']}"
                + f"\nCached Images: {stats['file_count']} "
                + f"({self._format_cache_bytes(stats['total_bytes'])})"
                + deferred_line
                + f"\nCache Folder: {artist_images_dir()}"
            )
        except Exception:
            self.artist_images_status.setText(
                "Artist Photo Cache: Status unavailable"
            )

    def on_lyrics_online_setting_clicked(self, checked: bool) -> None:
        if checked and not self._provider_work_allowed():
            if hasattr(self, "settings_lyrics_online"):
                self.settings_lyrics_online.setChecked(
                    bool(
                        normalize_lyrics_settings(self.config)[
                            "lyrics_online_lookup_enabled"
                        ]
                    )
                )
            self._show_provider_deferred()
            return
        enabled = bool(checked)
        consent_version = int(
            normalize_lyrics_settings(self.config)["lyrics_lookup_consent_version"]
        )
        if enabled and consent_version < LYRICS_CONSENT_VERSION:
            dialog = QMessageBox(self)
            dialog.setIcon(QMessageBox.Icon.Information)
            dialog.setWindowTitle("Online Lyrics")
            dialog.setText(
                "Enable optional online lyrics lookup through LRCLIB?"
            )
            dialog.setInformativeText(
                "Only after private manual, same-stem sidecar, embedded, and "
                "cached lyrics are unavailable, Music Vault sends the current "
                "track title, artist, optional album, and duration to LRCLIB over "
                "HTTPS. Successful results are cached privately. No API key or "
                "audio file is sent."
            )
            accept = dialog.addButton(
                "Enable Online Lyrics", QMessageBox.ButtonRole.AcceptRole
            )
            dialog.addButton(
                "Keep Local Only", QMessageBox.ButtonRole.RejectRole
            )
            dialog.setDefaultButton(accept)
            dialog.exec()
            enabled = dialog.clickedButton() is accept
            self.settings_lyrics_online.setChecked(enabled)
            self.config["lyrics_lookup_consent_version"] = LYRICS_CONSENT_VERSION
        self.config["lyrics_online_lookup_enabled"] = enabled
        self.save_config()
        if self.party_mode_window is not None:
            self.party_mode_window.apply_settings(self.config)
        self.refresh_lyrics_cache_status()

    def refresh_lyrics_cache_status(self) -> None:
        if not hasattr(self, "lyrics_cache_status"):
            return
        folder = data_dir() / "lyrics"
        try:
            stats = LyricsCache(folder).statistics()
            self.lyrics_cache_status.setText(
                f"Lyrics Cache: {folder.resolve()}\n"
                f"Private Tracks: {stats['track_count']}  ·  "
                f"Automatic: {stats['automatic_count']}  ·  "
                f"Manual: {stats['manual_count']}  ·  "
                f"Size: {self._format_cache_bytes(stats['total_bytes'])}"
            )
        except Exception:
            self.lyrics_cache_status.setText(
                f"Lyrics Cache: {folder.resolve()}\nStatus unavailable"
            )

    def clear_lyrics_cache(self) -> None:
        answer = QMessageBox.question(
            self,
            "Clear automatic lyrics cache?",
            "Remove Music Vault-managed automatic lyric results and lookup "
            "history? Manually imported, embedded, and sidecar lyrics are preserved.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        party_window = self.party_mode_window
        try:
            if party_window is not None:
                party_window.prepare_lyrics_cache_clear()
            LyricsCache(data_dir() / "lyrics").clear_automatic()
            self.refresh_lyrics_cache_status()
        except Exception:
            QMessageBox.warning(
                self,
                "Lyrics cache",
                "The automatic lyrics cache could not be cleared.",
            )
        finally:
            if party_window is not None:
                try:
                    party_window.lyrics_cache_cleared()
                except RuntimeError:
                    pass

    def open_lyrics_cache_folder(self) -> None:
        folder = data_dir() / "lyrics"
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder.resolve())))

    def open_discogs_token_guide(self) -> None:
        QDesktopServices.openUrl(QUrl(DISCOGS_TOKEN_SETUP_URL))

    def save_discogs_token(self) -> None:
        if not self._provider_work_allowed():
            self._show_provider_deferred()
            return
        try:
            self.discogs_token_store.save(self.settings_discogs_token.text())
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Discogs token", sanitize_error_text(exc))
            return
        self.settings_discogs_token.clear()
        self.refresh_metadata_intelligence_status()
        self.write_app_status()
        QMessageBox.information(
            self,
            "Discogs token",
            "The personal Discogs token was saved in the local runtime-data folder.",
        )

    def remove_discogs_token(self) -> None:
        if not self._provider_work_allowed():
            self._show_provider_deferred()
            return
        try:
            removed = self.discogs_token_store.remove()
        except OSError:
            QMessageBox.warning(
                self, "Discogs token", "The local Discogs token could not be removed."
            )
            return
        self.settings_discogs_token.clear()
        self.config["metadata_discogs_enabled"] = False
        self.config["metadata_fill_missing_artwork_enabled"] = False
        self.config["metadata_upgrade_source_thumbnails_enabled"] = False
        self.settings_metadata_discogs.setChecked(False)
        self.settings_metadata_artwork.setChecked(False)
        self.settings_thumbnail_upgrade.setChecked(False)
        self.save_config()
        self.refresh_metadata_intelligence_status()
        self.write_app_status()
        QMessageBox.information(
            self,
            "Discogs token",
            "The local Discogs token was removed." if removed else "No Discogs token was stored.",
        )

    def test_discogs_connection(self) -> None:
        if not self._provider_work_allowed():
            self._show_provider_deferred()
            return
        token = self.discogs_token_store.read()
        if not token:
            QMessageBox.information(
                self,
                "Discogs connection",
                "Save a personal Discogs token before testing the connection.",
            )
            return
        if self.metadata_intelligence_tasks.pending_count:
            QMessageBox.information(
                self, "Discogs connection", "A metadata provider request is already active."
            )
            return
        self.discogs_provider_status.setText("Discogs: Testing connection…")

        def request(cancel_event):
            from music_vault.metadata.providers.discogs import DiscogsProvider

            record_provider_factory_invocation()
            provider = DiscogsProvider(token=token)
            return provider.test_connection(cancel_event=cancel_event)

        record_provider_task_dispatch()
        self.metadata_intelligence_tasks.submit("discogs_connection", request)

    def wake_metadata_intelligence(self) -> None:
        if getattr(self, "_metadata_closing", False) or getattr(self, "_close_after_sync", False):
            return
        if not MusicVaultWindow._current_runtime_policy(
            self
        ).background_provider_work_allowed:
            return
        settings = normalize_metadata_intelligence_settings(self.config)
        if not settings["metadata_intelligence_enabled"]:
            self._metadata_wake_requested = False
            return
        if getattr(self, "_library_scan", None) is not None or self.metadata_intelligence_tasks.pending_count:
            # One follow-up for any number of arrivals during a connection
            # test, existing-library job, import or active automatic run.
            self._metadata_wake_requested = True
            return
        self._metadata_wake_requested = False
        try:
            record_provider_task_dispatch()
            self.metadata_intelligence_tasks.submit(
                "metadata_automatic_imports",
                lambda cancel: self.metadata_intelligence_service.process_automatic_queue(
                    cancel_event=cancel
                ),
            )
        except RuntimeError:
            # No credentials, provider details or library names in diagnostics.
            # Work remains durable; retry on the next explicit wake, not a loop.
            self.statusBar().showMessage("Album details will be checked later.", 5000)

    def on_metadata_intelligence_task_completed(self, result: MetadataTaskResult) -> None:
        if self._metadata_closing:
            return
        # MetadataTaskRunner removes the completed request before this slot.
        # Re-enter through policy and consent, never directly resubmit a callback.
        if self._metadata_wake_requested and not self.metadata_intelligence_tasks.pending_count:
            self.wake_metadata_intelligence()
        if result.kind == "discogs_connection":
            if result.error:
                self.discogs_provider_status.setText(
                    "Discogs: Unavailable (credential and provider details were sanitized)"
                )
                QMessageBox.warning(
                    self,
                    "Discogs connection",
                    "Discogs could not be reached or did not accept the personal token.",
                )
            else:
                self.discogs_provider_status.setText("Discogs: Ready")
                QMessageBox.information(
                    self, "Discogs connection", "The personal Discogs connection is ready."
                )
            self.write_app_status()
            return
        if result.kind in {"metadata_existing_library", "metadata_automatic_imports"}:
            self.refresh_metadata_intelligence_status()
            if result.kind == "metadata_automatic_imports" and result.value is not None and not (
                getattr(result.value, "processed", 0) or getattr(result.value, "artwork_updated", 0)
            ):
                return
            self.invalidate_browser_data(BrowserInvalidationReason.METADATA_ENRICHMENT)
            self.refresh_current_view()
            if self.current_track_id is not None:
                track = self.db.get_track(self.current_track_id)
                if track is not None:
                    self.now_title.setText(track["title"] or Path(track["path"]).stem)
                    self.now_artist.setText(track["artist"] or "Unknown Artist")
                    self.set_cover_art(track["cover_path"])
                    if self.party_mode_window is not None and self.party_mode_active:
                        self.party_mode_window.refresh_from_host(force=True)
            self.write_app_status()

    def _update_thumbnail_upgrade_control(self) -> None:
        self.settings_thumbnail_upgrade.setEnabled(
            self._provider_work_allowed()
            and self.settings_metadata_intelligence.isChecked()
            and self.settings_metadata_discogs.isChecked()
            and self.settings_metadata_artwork.isChecked()
        )

    def on_metadata_intelligence_setting_clicked(self, checked: bool) -> None:
        if not checked:
            return
        current = normalize_metadata_intelligence_settings(self.config)
        if (
            current["metadata_intelligence_consent_version"]
            >= METADATA_INTELLIGENCE_CONSENT_VERSION
        ):
            return
        answer = QMessageBox.question(
            self,
            "Enable Metadata Intelligence?",
            "When enabled, Music Vault may send the current or parsed title, artist, "
            "album hint, duration, and version hint to the providers you select. It "
            "does not send local paths, playlists, API keys, lyrics, or source labels.\n\n"
            "Do you consent to these provider lookups?",
        )
        if answer != QMessageBox.Yes:
            self.settings_metadata_intelligence.setChecked(False)
            return
        self.config["metadata_intelligence_consent_version"] = (
            METADATA_INTELLIGENCE_CONSENT_VERSION
        )
        self.config["metadata_discogs_consent_version"] = DISCOGS_CONSENT_VERSION

    def start_existing_library_intelligence(self) -> None:
        if MusicVaultWindow._wait_for_library_scan(self):
            return
        if not self._provider_work_allowed():
            self._show_provider_deferred()
            return
        settings = normalize_metadata_intelligence_settings(self.config)
        if not settings["metadata_intelligence_enabled"]:
            QMessageBox.information(
                self,
                "Metadata Intelligence",
                "Enable Metadata Intelligence and save Settings before starting a scan.",
            )
            return
        service = getattr(self, "metadata_intelligence_service", None)
        if service is None:
            QMessageBox.warning(
                self, "Metadata Intelligence", "The metadata job service is unavailable."
            )
            return
        if self.metadata_intelligence_tasks.pending_count:
            QMessageBox.information(
                self, "Metadata Intelligence", "A metadata provider task is already active."
            )
            return
        answer = QMessageBox.question(
            self,
            "Analyze existing library?",
            "Analyze each canonical track once in the background? Only high-confidence, "
            "unlocked fields may be applied; uncertain items remain for review.",
        )
        if answer != QMessageBox.Yes:
            return

        def analyze(cancel_event):
            return service.analyze_existing_library(cancel_event=cancel_event)

        record_provider_task_dispatch()
        self.metadata_intelligence_tasks.submit("metadata_existing_library", analyze)
        self.refresh_metadata_intelligence_status()

    def open_metadata_intelligence_dashboard(self) -> None:
        if MusicVaultWindow._wait_for_library_scan(self):
            return
        from music_vault.ui.metadata_intelligence import MetadataIntelligenceDialog

        dialog = MetadataIntelligenceDialog(
            self.db,
            getattr(self, "metadata_intelligence_service", None),
            self,
        )
        dialog.edit_track_requested.connect(self.open_metadata_editor_for_track)
        dialog.review_applied.connect(self.on_metadata_review_applied)
        dialog.resume_requested.connect(self.resume_metadata_intelligence_job)
        dialog.exec()

    def resume_metadata_intelligence_job(self, job_id: str, job_kind: str) -> None:
        if MusicVaultWindow._wait_for_library_scan(self):
            return
        if not MusicVaultWindow._current_runtime_policy(
            self
        ).background_provider_work_allowed:
            self._show_provider_deferred()
            return
        if self.metadata_intelligence_tasks.pending_count:
            return
        persisted_id = str(job_id)
        persisted_kind = str(job_kind)
        if persisted_kind == "new_import" and persisted_id == AUTOMATIC_IMPORT_JOB_ID:
            task_kind = "metadata_automatic_imports"
            work = lambda cancel: self.metadata_intelligence_service.process_automatic_queue(
                job_id=persisted_id,
                cancel_event=cancel,
            )
        elif persisted_kind == "existing_library":
            task_kind = "metadata_existing_library"
            work = lambda cancel: self.metadata_intelligence_service.analyze_existing_library(
                job_id=persisted_id,
                cancel_event=cancel,
            )
        else:
            return
        record_provider_task_dispatch()
        self.metadata_intelligence_tasks.submit(task_kind, work)

    def on_metadata_review_applied(self, track_id: int) -> None:
        self.invalidate_browser_data(BrowserInvalidationReason.METADATA_ENRICHMENT)
        self.refresh_current_view()
        if self.current_track_id == int(track_id):
            track = self.db.get_track(track_id)
            if track is not None:
                self.now_title.setText(track["title"] or Path(track["path"]).stem)
                self.now_artist.setText(track["artist"] or "Unknown Artist")
                self.set_cover_art(track["cover_path"])
                if self.party_mode_window is not None and self.party_mode_active:
                    self.party_mode_window.refresh_from_host(force=True)
        self.refresh_metadata_intelligence_status()
        self.write_app_status()

    def save_settings_from_ui(self) -> None:
        candidate = dict(self.config)

        runtime_policy = self._current_runtime_policy()
        provider_settings_deferred = runtime_policy.startup_provider_work_deferred
        persisted_intelligence_settings = normalize_metadata_intelligence_settings(
            candidate
        )

        download_folder = self.settings_download_folder.text().strip()
        try:
            destination = Path(download_folder or default_downloads_dir()).expanduser().resolve()
            destination.mkdir(parents=True, exist_ok=True)
        except (OSError, RuntimeError, ValueError):
            QMessageBox.warning(
                self, "Settings not saved", "Choose an accessible download folder.",
            )
            return

        candidate["download_folder"] = str(destination)
        candidate["audio_quality"] = self.settings_quality.currentText()
        candidate["download_quality_profile"] = normalize_download_quality_profile(
            self.settings_download_quality_profile.currentData()
        )
        candidate["compatibility_mp3_bitrate_kbps"] = (
            DEFAULT_COMPATIBILITY_MP3_BITRATE_KBPS
        )
        previous_ffmpeg_location = str(
            candidate.get("ffmpeg_location") or ""
        ).strip()
        ffmpeg_location = self.settings_ffmpeg_location.text().strip()
        if ffmpeg_location:
            candidate["ffmpeg_location"] = ffmpeg_location
        else:
            candidate.pop("ffmpeg_location", None)
        if not provider_settings_deferred:
            candidate["artist_image_fetch_enabled"] = bool(
                self.settings_artist_images_enabled.isChecked()
                and candidate.get("artist_image_fetch_enabled") is True
            )
        party_settings = normalize_party_mode_settings(
            {
                "party_mode_config_version": candidate.get(
                    "party_mode_config_version"
                ),
                "party_mode_preset": party_preset_value(
                    self.settings_party_preset.currentText()
                ),
                "party_mode_quality": self.settings_party_quality.currentText().lower(),
                "party_mode_frame_rate": (
                    self.settings_party_frame_rate.currentText().split()[0].lower()
                ),
                "party_mode_reduced_motion": (
                    self.settings_party_reduced_motion.isChecked()
                ),
                "party_mode_show_artwork": (
                    self.settings_party_show_artwork.isChecked()
                ),
                "party_mode_auto_hide_overlay": (
                    self.settings_party_auto_hide.isChecked()
                ),
                "party_mode_overlay_timeout_seconds": (
                    self.settings_party_overlay_timeout.value()
                ),
            }
        )
        candidate.update(party_settings)
        existing_lyrics = normalize_lyrics_settings(candidate)
        consent_version = int(existing_lyrics["lyrics_lookup_consent_version"])
        online_enabled = (
            existing_lyrics["lyrics_online_lookup_enabled"]
            if provider_settings_deferred else bool(self.settings_lyrics_online.isChecked())
        )
        if online_enabled and consent_version < LYRICS_CONSENT_VERSION:
            online_enabled = False
            self.settings_lyrics_online.setChecked(False)
        lyrics_settings = normalize_lyrics_settings(
            {
                "party_mode_lyrics_enabled": (
                    self.settings_lyrics_enabled.isChecked()
                ),
                "lyrics_online_lookup_enabled": online_enabled,
                "lyrics_lookup_consent_version": consent_version,
                "lyrics_cache_schema_version": LYRICS_CACHE_SCHEMA_VERSION,
            }
        )
        candidate.update(lyrics_settings)
        intelligence_enabled = self.settings_metadata_intelligence.isChecked()
        consent_version = int(
            candidate.get("metadata_intelligence_consent_version") or 0
        )
        if (
            intelligence_enabled
            and consent_version < METADATA_INTELLIGENCE_CONSENT_VERSION
        ):
            intelligence_enabled = False
            self.settings_metadata_intelligence.setChecked(False)
        if provider_settings_deferred:
            # A quiescent migration/acceptance launch cannot inspect provider
            # readiness safely. Preserve the user's existing opt-ins instead
            # of interpreting unavailable credentials or transports as an
            # intentional request to disable them.
            discogs_enabled = persisted_intelligence_settings[
                "metadata_discogs_enabled"
            ]
        else:
            discogs_enabled = bool(
                intelligence_enabled
                and self.settings_metadata_discogs.isChecked()
                and runtime_policy.secrets_allowed
                and self.discogs_token_store.stored()
                and int(candidate.get("metadata_discogs_consent_version") or 0)
                >= DISCOGS_CONSENT_VERSION
            )
        writeback_enabled = bool(
            intelligence_enabled and self.settings_metadata_writeback.isChecked()
        )
        if (
            not provider_settings_deferred
            and writeback_enabled
            and candidate.get("metadata_writeback_enabled") is not True
        ):
            answer = QMessageBox.question(
                self,
                "Enable automatic text-tag writeback?",
                "High-confidence text metadata may update supported media tags using "
                "verified full-file backups, temporary-copy writeback, readback, and "
                "unchanged-audio checks. Discogs artwork is never embedded automatically.\n\n"
                "Enable verified text-tag writeback?",
            )
            if answer != QMessageBox.Yes:
                writeback_enabled = False
                self.settings_metadata_writeback.setChecked(False)
        intelligence_settings = normalize_metadata_intelligence_settings(
            {
                "metadata_intelligence_enabled": intelligence_enabled,
                "metadata_discogs_enabled": discogs_enabled,
                "metadata_musicbrainz_secondary_enabled": bool(
                    intelligence_enabled and self.settings_metadata_musicbrainz.isChecked()
                ),
                "metadata_writeback_enabled": writeback_enabled,
                "metadata_fill_missing_artwork_enabled": (
                    persisted_intelligence_settings[
                        "metadata_fill_missing_artwork_enabled"
                    ]
                    if provider_settings_deferred
                    else bool(
                        discogs_enabled
                        and self.settings_metadata_artwork.isChecked()
                    )
                ),
                "metadata_upgrade_source_thumbnails_enabled": (
                    persisted_intelligence_settings["metadata_upgrade_source_thumbnails_enabled"]
                    if provider_settings_deferred
                    else self.settings_thumbnail_upgrade.isChecked()
                ),
                "metadata_scan_existing_after_setup": bool(
                    intelligence_enabled
                    and self.settings_metadata_scan_existing.isChecked()
                ),
                "metadata_intelligence_consent_version": consent_version,
                "metadata_discogs_consent_version": candidate.get(
                    "metadata_discogs_consent_version", 0
                ),
            }
        )
        if provider_settings_deferred:
            intelligence_settings = persisted_intelligence_settings
        candidate.update(intelligence_settings)
        try:
            write_config(
                self.config_file_path(), candidate, repair=self._config_state == "recovered",
            )
        except (OSError, ValueError, TypeError, RecursionError):
            QMessageBox.warning(
                self, "Settings not saved",
                "Check the existing settings file and access to the data folder.",
            )
            return
        self.config = candidate
        self._config_state = "primary"
        if ffmpeg_location != previous_ffmpeg_location:
            self.invalidate_ffmpeg_discovery()

        if self.party_mode_window is not None:
            self.party_mode_window.apply_settings(
                self._runtime_lyrics_settings(
                    {**party_settings, **lyrics_settings}
                )
            )

        if hasattr(self, "youtube_output"):
            self.youtube_output.setText(candidate["download_folder"])

        self.refresh_settings_status()
        self.write_app_status()

        QMessageBox.information(self, "Settings saved", "Music Vault settings were saved.")
        if self._provider_work_allowed():
            if intelligence_settings["metadata_scan_existing_after_setup"]:
                QTimer.singleShot(0, self.start_existing_library_intelligence)
            else:
                QTimer.singleShot(0, self.wake_metadata_intelligence)

    def open_data_folder(self) -> None:
        folder = data_dir()
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder.resolve())))

    def open_default_download_folder(self) -> None:
        self._reveal_download_folder(Path(
            self.settings_download_folder.text().strip()
            or self.config.get("download_folder")
            or default_downloads_dir()
        ))

    def open_source_download_root(self) -> None:
        self._reveal_download_folder(Path(self.config.get("download_folder") or default_downloads_dir()))

    def _reveal_download_folder(self, folder: Path) -> None:
        try:
            folder = folder.expanduser()
            if folder.is_absolute() and folder.is_dir():
                if QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                    return
        except (OSError, ValueError, RuntimeError):
            pass
        self.statusBar().showMessage(
            "Downloads folder unavailable. Check the drive and download location in Settings.", 5000
        )

    def clear_failed_downloads(self) -> None:
        controller = getattr(self, "sync_center_controller", None)
        if controller is not None and controller._batch_running():
            QMessageBox.information(
                self,
                "Synchronization active",
                "Failure history can be cleared after the active synchronization finishes.",
            )
            return
        if self.db.unresolved_failure_count() == 0:
            QMessageBox.information(self, "Failure history", "There are no unresolved failures to clear.")
            return

        confirm = QMessageBox.question(
            self,
            "Clear failure history?",
            "Clear structured synchronization failure history? This does not delete any music."
        )

        if confirm != QMessageBox.Yes:
            return

        self.db.clear_failure_history()
        QMessageBox.information(self, "Failure history cleared", "Synchronization failure history was cleared.")
        if self.sync_center_controller is not None:
            self.sync_center_controller.refresh()
        self.refresh_settings_status()

    def refresh_metadata_intelligence_status(self) -> None:
        if not hasattr(self, "discogs_provider_status"):
            return
        policy = self._current_runtime_policy()
        settings = normalize_metadata_intelligence_settings(self.config)
        if policy.startup_provider_work_deferred:
            self.discogs_provider_status.setText(
                "Providers: Deferred until an allowed launch"
            )
        else:
            token_ready = self.discogs_token_store.stored()
            self.discogs_provider_status.setText(
                "Discogs: Token configured"
                if token_ready
                else "Discogs: Personal token missing"
            )
        total = analyzed = accepted = pending = 0
        job_status = "not started"
        try:
            columns = {
                str(row[1])
                for row in self.db.conn.execute(
                    "PRAGMA table_info(metadata_intelligence_items)"
                )
            }
            state_column = "state" if "state" in columns else "status"
            counts = self.db.conn.execute(
                f"""
                SELECT COUNT(*),
                       SUM(CASE WHEN {state_column} NOT IN ('created', 'queued', 'pending') THEN 1 ELSE 0 END),
                       SUM(CASE WHEN {state_column} IN (
                           'applied', 'complete', 'applied_with_gaps', 'source_fallback'
                       ) THEN 1 ELSE 0 END),
                       SUM(CASE WHEN {state_column} IN (
                           'created', 'queued', 'pending', 'analyzing', 'ready', 'review'
                       ) THEN 1 ELSE 0 END)
                FROM metadata_intelligence_items
                """
            ).fetchone()
            if counts is not None:
                total, analyzed, accepted, pending = (
                    int(value or 0) for value in counts
                )
            job = self.db.conn.execute(
                "SELECT status FROM metadata_intelligence_jobs "
                "ORDER BY created_at DESC, id DESC LIMIT 1"
            ).fetchone()
            if job is not None:
                job_status = str(job[0]).replace("_", " ")
        except Exception:
            pass
        self.metadata_intelligence_status.setText(
            f"Automatic Intelligence: {'Enabled' if settings['metadata_intelligence_enabled'] else 'Disabled'}\n"
            f"Current Job: {job_status.title()}\n"
            f"Total: {total}  •  Analyzed: {analyzed}  •  "
            f"Accepted Outcomes: {accepted}  •  Pending: {pending}"
        )


    def _refresh_health_display(self) -> None:
        """Never overwrite draft settings when a background probe completes."""
        publisher = self.status_publisher
        if publisher.ffmpeg is not None:
            self._last_ffmpeg_discovery = publisher.ffmpeg
        status = publisher.snapshot
        center = getattr(self, "sync_center", None)
        if center is not None:
            if not center.start_allowed:
                note = "Sync is paused for this session."
            elif not self.youtube_key_stored():
                note = "Set up YouTube in Settings → Providers."
            elif status.tools_pending:
                note = "Checking sync tools…"
            elif not (publisher.ffmpeg and publisher.ffmpeg.ready and status.acquisition.ready):
                note = "Check sync tools in Settings → Advanced."
            else:
                note = "Sync runs only when you start it."
            center.sync_health.setText(f"{note} Local files play without sync.")
        if not hasattr(self, "ffmpeg_status"):
            return
        parts = ["Local library: Ready. Playback does not require YouTube or an API key."]
        if status.files_pending:
            parts.append("Checking local file availability…")
        elif status.missing is None:
            parts.append("File availability unavailable. Check connected drives.")
        else:
            parts.append(f"Missing files: {status.missing}  ·  Last checked {status.files_checked_at}")
        if status.browser_albums is not None:
            parts.append(
                f"Browse: {status.browser_albums} album cards · {status.browser_artists} artist cards. "
                "App Status also counts distinct non-empty text labels separately."
            )
        if status.tools_pending:
            parts.append("Checking optional sync tools…")
        else:
            ffmpeg = publisher.ffmpeg
            if ffmpeg is not None and ffmpeg.ready:
                parts.append(f"FFmpeg and ffprobe: Ready ({ffmpeg.source})\n{ffmpeg.bin_dir}")
            else:
                parts.append("FFmpeg and ffprobe: Not ready. Check the configured tool folder.")
            components = status.acquisition.public_summary()
            parts.append(
                "Acquisition components: Ready (network success not yet verified)"
                if status.acquisition.ready else
                "Acquisition components: Not ready — " + str(components["error_code"])
            )
            parts.append(
                "yt-dlp " + str(components["extractor_version"] or "missing")
                + " • EJS " + str(components["solver_version"] or "missing")
                + " • Deno " + str(components["runtime_version"] or "missing")
            )
        if getattr(self, "_audio_device_description", None):
            parts.append(f"Audio Output: Following system default ({self._audio_device_description})")
        if publisher.failed:
            parts.append("App Status could not be saved. Local playback is unaffected.")
        self.ffmpeg_status.setText("\n".join(parts))

    def refresh_settings_status(self) -> None:
        api_ready = self.youtube_key_stored()
        self.api_status_card.value_label.setText("Key found" if api_ready else "Missing")
        download_folder = Path(self.config.get("download_folder") or default_downloads_dir())
        if not hasattr(self, "api_key_status"):
            return
        self.download_folder_card.value_label.setText(
            "Ready" if download_folder.exists() else "Not Made"
        )
        self.api_key_status.setText(
            "YouTube API Key: Configured" if api_ready else
            "YouTube API Key: Deferred" if not self._provider_work_allowed() else
            "YouTube API Key: Missing"
        )
        self._refresh_health_display()

        db_path = getattr(self.db, "db_path", database_path())
        self.db_status.setText(f"Database: {Path(db_path).resolve()}")

        failed_count = self.db.unresolved_failure_count()
        active_sources = self.sync_source_service.list_active()
        archived_sources = self.sync_source_service.list_archived()
        unresolved_source_failures = sum(
            self.sync_source_service.unresolved_failure_count(source.id)
            for source in (*active_sources, *archived_sources)
        )
        source_identity_conflicts = self.sync_source_service.identity_conflict_count()

        config_lines = [
            f"Config: {self.config_file_path().resolve()}",
            f"Download Folder: {download_folder.resolve()}",
            "Future Downloads: "
            + next(
                label
                for label, value in DOWNLOAD_PROFILE_OPTIONS
                if value
                == normalize_download_quality_profile(
                    self.config.get("download_quality_profile")
                )
            ),
            f"MP3 Compatibility Bitrate: {DEFAULT_COMPATIBILITY_MP3_BITRATE_KBPS} kbps",
            f"Unresolved Sync Failures: {failed_count}",
        ]

        quality_summary = self.db.track_media_quality_summary()
        if hasattr(self, "quality_inventory_status"):
            self.quality_inventory_status.setText(
                "Library Quality Inventory\n"
                f"Best Original: {quality_summary.get('best_original', 0)}\n"
                f"MP3 Compatibility: {quality_summary.get('mp3_320_compatibility', 0)}\n"
                f"Legacy YouTube MP3: {quality_summary.get('legacy_youtube_mp3', 0)}\n"
                f"Local Original: {quality_summary.get('local_import', 0)}\n"
                f"Unknown: {quality_summary.get('unknown', 0)}"
            )

        if self._config_state == "recovered":
            config_lines.insert(0, "Recovered settings from the last valid copy. Online features are off. Save Settings to repair the configuration.")
        elif self._config_state == "damaged":
            config_lines.insert(0, "Settings are unreadable. The original file was preserved. Repair it before saving.")
        self.config_status.setText(chr(10).join(config_lines))

        if hasattr(self, "source_maintenance_status"):
            self.source_maintenance_status.setText(
                f"Active Sources: {len(active_sources)}\n"
                f"Archived Sources: {len(archived_sources)}\n"
                f"Unresolved Source Failures: {unresolved_source_failures}\n"
                f"Source Identity Conflicts: {source_identity_conflicts}"
            )

        if hasattr(self, "app_status_line"):
            self.app_status_line.setText(
                f"App Status: {app_status_path()}"
            )

        if hasattr(self, "release_status"):
            self.release_status.setText(
                f"Application: Music Vault {DISPLAY_VERSION}\n"
                f"Release Channel: {RELEASE_CHANNEL}"
            )

        if hasattr(self, "runtime_data_status"):
            self.runtime_data_status.setText(
                f"Runtime Data: {data_dir().resolve()}\n"
                f"Portable Application: {(portable_root() or project_root()).resolve()}\n"
                f"Runtime Source: {data_directory_source()}\n"
                f"Application Source: {path_resolution_source()}"
            )

        self.refresh_metadata_intelligence_status()

        if hasattr(self, "settings_download_folder"):
            self.settings_download_folder.setText(str(download_folder.resolve()))

        if hasattr(self, "settings_quality"):
            quality = str(self.config.get("audio_quality", "320"))

            if quality in ["192", "256", "320"]:
                self.settings_quality.setCurrentText(quality)

        if hasattr(self, "settings_download_quality_profile"):
            profile_index = self.settings_download_quality_profile.findData(
                normalize_download_quality_profile(
                    self.config.get("download_quality_profile")
                )
            )
            previous = self.settings_download_quality_profile.blockSignals(True)
            try:
                self.settings_download_quality_profile.setCurrentIndex(
                    max(0, profile_index)
                )
            finally:
                self.settings_download_quality_profile.blockSignals(previous)
            self.update_settings_quality_description()

        if hasattr(self, "settings_ffmpeg_location"):
            self.settings_ffmpeg_location.setText(
                str(self.config.get("ffmpeg_location") or "")
            )


        if hasattr(self, "settings_artist_images_enabled"):
            previous = self.settings_artist_images_enabled.blockSignals(True)
            try:
                self.settings_artist_images_enabled.setChecked(
                    self.config.get("artist_image_fetch_enabled") is True
                )
            finally:
                self.settings_artist_images_enabled.blockSignals(previous)
        if hasattr(self, "refresh_missing_artist_images_btn"):
            self.refresh_missing_artist_images_btn.setEnabled(
                self._provider_work_allowed()
            )
        intelligence_settings = normalize_metadata_intelligence_settings(self.config)
        intelligence_checks = (
            ("settings_metadata_intelligence", "metadata_intelligence_enabled"),
            ("settings_metadata_discogs", "metadata_discogs_enabled"),
            (
                "settings_metadata_musicbrainz",
                "metadata_musicbrainz_secondary_enabled",
            ),
            ("settings_metadata_writeback", "metadata_writeback_enabled"),
            (
                "settings_metadata_artwork",
                "metadata_fill_missing_artwork_enabled",
            ),
            (
                "settings_thumbnail_upgrade",
                "metadata_upgrade_source_thumbnails_enabled",
            ),
            (
                "settings_metadata_scan_existing",
                "metadata_scan_existing_after_setup",
            ),
        )
        for attribute, key in intelligence_checks:
            widget = getattr(self, attribute, None)
            if widget is None:
                continue
            previous = widget.blockSignals(True)
            try:
                widget.setChecked(bool(intelligence_settings[key]))
            finally:
                widget.blockSignals(previous)
        if hasattr(self, "settings_thumbnail_upgrade"):
            self._update_thumbnail_upgrade_control()
        party_settings = normalize_party_mode_settings(self.config)
        party_controls = (
            (
                "settings_party_preset",
                party_preset_label(party_settings["party_mode_preset"]),
            ),
            (
                "settings_party_quality",
                party_settings["party_mode_quality"].title(),
            ),
            (
                "settings_party_frame_rate",
                (
                    "Auto"
                    if party_settings["party_mode_frame_rate"] == "auto"
                    else f"{party_settings['party_mode_frame_rate']} FPS"
                ),
            ),
        )
        for attribute, value in party_controls:
            widget = getattr(self, attribute, None)
            if widget is None:
                continue
            previous = widget.blockSignals(True)
            try:
                widget.setCurrentText(str(value))
            finally:
                widget.blockSignals(previous)
        party_checks = (
            (
                "settings_party_reduced_motion",
                party_settings["party_mode_reduced_motion"],
            ),
            (
                "settings_party_show_artwork",
                party_settings["party_mode_show_artwork"],
            ),
            (
                "settings_party_auto_hide",
                party_settings["party_mode_auto_hide_overlay"],
            ),
        )
        for attribute, value in party_checks:
            widget = getattr(self, attribute, None)
            if widget is None:
                continue
            previous = widget.blockSignals(True)
            try:
                widget.setChecked(bool(value))
            finally:
                widget.blockSignals(previous)
        if hasattr(self, "settings_party_overlay_timeout"):
            previous = self.settings_party_overlay_timeout.blockSignals(True)
            try:
                self.settings_party_overlay_timeout.setValue(
                    int(party_settings["party_mode_overlay_timeout_seconds"])
                )
            finally:
                self.settings_party_overlay_timeout.blockSignals(previous)
        lyrics_settings = normalize_lyrics_settings(self.config)
        lyrics_checks = (
            (
                "settings_lyrics_enabled",
                lyrics_settings["party_mode_lyrics_enabled"],
            ),
            (
                "settings_lyrics_online",
                lyrics_settings["lyrics_online_lookup_enabled"],
            ),
        )
        for attribute, value in lyrics_checks:
            widget = getattr(self, attribute, None)
            if widget is None:
                continue
            previous = widget.blockSignals(True)
            try:
                widget.setChecked(bool(value))
            finally:
                widget.blockSignals(previous)
        self.refresh_lyrics_cache_status()
        self.refresh_artist_cache_status()

    def _size_workspace(self):
        width = self.width()
        self.sidebar.setFixedWidth(192 if width < 1220 else 212)
        for button in self.sidebar_button_group.buttons():
            button.setFixedHeight(34 if self.height() < 665 else 39)
        pad = 13 if width < 1080 else 20 if width < 1220 else 30
        self.room_layout.setContentsMargins(pad, 4, pad, 6)
        self.listening.panel.setFixedWidth(272 if width < 1080 else 294 if width < 1250 else 326)
        self.listening.update_toolbar()
        self._notice.reposition()

    def position_queue(self):
        """Keep the queue docked only when neither surface has to be clipped."""
        panel = self.listening.panel
        floating = self.width() < 1080 or self.pages.currentIndex() != 0
        if floating != self._floating_queue:
            if floating:
                self._body.removeWidget(panel)
            else:
                self._body.addWidget(panel)
            self._floating_queue = floating
        if floating:
            panel.setGeometry(self.centralWidget().width() - panel.width(), 0, panel.width(),
                              max(1, self.centralWidget().height() - self.player_bar.height()))
            panel.raise_()
            self._notice.raise_()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_notice"):
            self._size_workspace()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._dark_title_bar_attempted:
            self._dark_title_bar_attempted = True
            self._dark_title_bar_applied = apply_dark_title_bar(self)
            # First library frame precedes optional, network-free diagnostics.
            QTimer.singleShot(100, self.status_publisher, self.status_publisher.start)

    def closeEvent(self, event) -> None:
        if getattr(self, "_library_scan", None) is not None:
            self.cancel_library_scan(close_when_finished=True)
            event.ignore()
            return
        controller = getattr(self, "sync_center_controller", None)
        worker = getattr(controller, "worker", None)
        if worker is not None and worker.isRunning():
            controller.stop_after_current()
            if not self._close_after_sync:
                self._close_after_sync = True
                worker.finished.connect(self.close)
                QMessageBox.information(
                    self,
                    "Finishing current source",
                    "Music Vault will close after the active source finishes safely. "
                    "No later source will start.",
                )
            event.ignore()
            return
        self._metadata_closing = True
        self._metadata_wake_requested = False
        transport = getattr(self, "windows_transport", None)
        if transport is not None and not transport.close():
            event.ignore()
            QTimer.singleShot(100, self.close)
            return
        self._recovery.close()
        self._portrait_scan.close()
        self.metadata_intelligence_tasks.close()
        history = getattr(self, "listening_history", None)
        if history is not None:
            saved = history.accepted_close()
            if not saved and getattr(getattr(history, "observer", None), "pending_count", 0):
                # Let a finishing metadata transaction release SQLite without
                # holding the UI in a blocking retry. Never trap the user on exit.
                now = time.monotonic()
                if not hasattr(self, "_history_exit_deadline"):
                    self._history_exit_deadline = now + 5.0
                if now < self._history_exit_deadline:
                    event.ignore()
                    QTimer.singleShot(100, self, self.close)
                    return
        if self.party_mode_window is not None:
            try:
                self.party_mode_window.shutdown()
            except RuntimeError:
                pass
        self._shutdown_party_audio_thread()
        self.flush_pending_volume_save()
        self.listening.close_search()
        self.listening_library.discovery.close()
        self.status_publisher.close()
        self.browser_summary_loader.close()
        self.thumbnail_cache.close()
        self.artist_image_service.shutdown()
        super().closeEvent(event)

    def find_ffmpeg_bin(self) -> str | None:
        result = self.discover_ffmpeg_readiness()
        return result.yt_dlp_location if result.ready else None


def _load_first_run_config() -> dict | None:
    values, state = read_config(config_path())
    if state in {"recovered", "damaged"}:
        return None  # Never run blank-library setup over an unreadable configuration.
    return values or {}


def _persist_setup(
    existing: dict, result: OnboardingResult, policy: RuntimePolicy, parent=None,
) -> dict:
    if result.api_key:
        if not result.authorized_use_acknowledged:
            raise ValueError("Confirm authorized use before configuring synchronization.")
        key = validate_youtube_key(result.api_key, policy)
    selected = sanitized_onboarding_config(existing, result)
    selected.update(normalize_party_mode_settings(selected))
    write_config(config_path(), selected)
    if result.api_key:
        try:
            write_credential(youtube_api_key_path(), key, policy)
        except (ValueError, OSError):
            QMessageBox.warning(
                parent, "YouTube key not saved",
                "Setup was saved, but the API key was not changed. Retry with Save Key in Settings.",
            )
    return selected


def _first_run_ffmpeg_validator(location: str | None) -> tuple[bool, str]:
    result = discover_ffmpeg(
        configured_location=location,
        portable_tools_location=(portable_root() / "tools" if portable_root() else None),
        probe=True,
        timeout=3.0,
    )
    if result.ready:
        return True, f"Detected via {result.source}."
    return False, result.error or "Both ffmpeg.exe and ffprobe.exe are required."


def prepare_first_run(_app: QApplication) -> tuple[bool, OnboardingResult | None]:
    """Collect blank-runtime choices before MusicVaultDB can create a database."""
    config = _load_first_run_config()
    if config is None or config.get("onboarding_completed") is True:
        return True, None
    evidence = inspect_runtime_evidence(
        config_file=config_path(),
        database_file=database_path(),
        api_key_file=youtube_api_key_path(),
        status_file=app_status_path(),
    )
    if not should_show_first_run(config, evidence):
        return True, None

    policy = RuntimePolicy.from_environment()
    portable = portable_root()
    ffmpeg = discover_ffmpeg(
        configured_location=str(config.get("ffmpeg_location") or "").strip() or None,
        portable_tools_location=(portable / "tools" if portable else None),
        probe=True,
        timeout=3.0,
    )
    wizard = FirstRunWizard(
        portable_folder=portable or project_root(),
        data_folder=data_dir(),
        download_folder=Path(
            config.get("download_folder", str(default_downloads_dir()))
        ),
        config=config,
        ffmpeg_ready=ffmpeg.ready,
        ffmpeg_location=str(config.get("ffmpeg_location") or "").strip() or None,
        ffmpeg_validator=_first_run_ffmpeg_validator,
        setup_docs_url=FFMPEG_SETUP_URL,
        allow_data_folder_change=portable is not None,
        create_shortcut_default=portable is not None,
        credential_changes_allowed=policy.background_provider_work_allowed,
    )
    if wizard.exec() != QDialog.Accepted:
        return False, None

    result = wizard.result_values()
    if result.api_key:
        try:
            validate_youtube_key(result.api_key, policy)
        except ValueError:
            QMessageBox.warning(
                None, "Setup not saved",
                "Check the new YouTube API key, or skip sync and configure it later in Settings.",
            )
            return False, None
    configured = configure_data_dir(
        result.data_folder,
        persist=portable is not None,
        create=True,
    )
    if not configured.configured or (portable is not None and not configured.persisted):
        QMessageBox.critical(
            None,
            "Music Vault storage unavailable",
            configured.error
            or "The selected runtime data location could not be saved. Choose another location or exit.",
        )
        return False, None

    try:
        # A portable user may have selected a different, already configured root.
        destination = _load_first_run_config()
        if destination is None:
            raise ValueError("Selected configuration needs repair.")
        _persist_setup(destination, result, policy)
    except (OSError, RuntimeError, TypeError, ValueError):
        QMessageBox.critical(
            None,
            "Music Vault setup unavailable",
            "Music Vault could not save setup in the selected private data folder.",
        )
        return False, None
    return True, result


def main() -> None:
    acceptance_network = (
        _BOOTSTRAP_ACCEPTANCE_NETWORK_GUARD or install_acceptance_network_guard()
    )
    try:
        app = QApplication(sys.argv)
        proceed, onboarding_result = prepare_first_run(app)
        if not proceed:
            return
        try:
            window = MusicVaultWindow()
        except UpgradeDeclined:
            return
        if onboarding_result is not None:
            window.apply_onboarding_result(onboarding_result, already_persisted=True)
            onboarding_result = None
        window.show()
        if os.environ.get("MUSIC_VAULT_UI_REVIEW", "").strip():
            from music_vault.ui.review import schedule_ui_review

            schedule_ui_review(window, app)
        sys.exit(app.exec())
    finally:
        if acceptance_network is not None:
            acceptance_network.finalize()


if __name__ == "__main__":
    main()
