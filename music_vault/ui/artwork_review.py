"""Deliberate album-front discovery and review, independent of library scans."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QSizePolicy, QVBoxLayout,
)

from music_vault.core.runtime_policy import RuntimePolicy
from music_vault.metadata.artwork import CoverArtArchiveProvider, prepare_local_artwork
from music_vault.metadata.artwork_review import (
    ReviewedImage, apply_artwork, edition_targets, inspect_assets, release_id, review_scope,
    undo_artwork,
)
from music_vault.metadata.musicbrainz_enricher import MusicBrainzProvider
from music_vault.metadata.service import MetadataService
from .artwork_display import sleeve_pixmap
from .icons import ui_icon
from .metadata_tasks import MetadataTaskRunner


@dataclass(frozen=True)
class _Release:
    identifier: str
    label: str
    family: str | None = None


def _label(text="", style="MutedLabel"):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName(style)
    label.setWordWrap(True)
    label.setText(text)
    return label


def _preview(layout, heading):
    column = QVBoxLayout()
    column.addWidget(_label(heading, "CardTitle"))
    image = QLabel()
    image.setFixedSize(180, 180)
    image.setAlignment(Qt.AlignmentFlag.AlignCenter)
    column.addWidget(image, 0, Qt.AlignmentFlag.AlignHCenter)
    details = _label()
    column.addWidget(details)
    column.addStretch(1)
    layout.addLayout(column, 1)
    return image, details


def _show(image, source=None):
    pixmap = sleeve_pixmap(source, 180, dpr=image.devicePixelRatioF(), radius=10)
    image.setPixmap(pixmap if not pixmap.isNull() else ui_icon("albums", 48).pixmap(48, 48))
    return not pixmap.isNull()


class ArtworkReviewDialog(QDialog):
    metadata_changed = Signal(object)
    applied_batch = Signal(object)

    def __init__(
        self, service: MetadataService, track_id: int, parent=None, *,
        runtime_policy: RuntimePolicy | None = None, musicbrainz_provider=None, cover_provider=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Find album art")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(860, 660)
        self.service = service
        self.track_id = int(track_id)
        self.policy = runtime_policy or getattr(parent, "runtime_policy", None) or RuntimePolicy.from_environment()
        self.online = not self.policy.startup_provider_work_deferred
        self.musicbrainz_provider = musicbrainz_provider
        self.cover_provider = cover_provider
        self.runner = MetadataTaskRunner(self)
        self.runner.completed.connect(self._completed)
        self._active = None
        self._closed = False
        self.choice = None
        self.assets = None
        self.scope = None
        self._build()
        self._load_current()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(10)
        self.heading = _label("", "CardTitle")
        layout.addWidget(self.heading)
        previews = QHBoxLayout()
        self.current, self.current_info = _preview(previews, "Current cover")
        self.proposed, self.proposed_info = _preview(previews, "Proposed cover")
        layout.addLayout(previews)
        layout.addWidget(_label(
            "Search sends the song title and artist to MusicBrainz. Preview sends the selected "
            "release ID to Cover Art Archive. Title matches require review."
            if self.online else
            "Online lookup is disabled for this launch. No provider will be contacted."
        ))
        search_row = QHBoxLayout()
        self.title = QLineEdit()
        self.artist = QLineEdit()
        for editor, name in ((self.title, "Song title"), (self.artist, "Artist")):
            editor.setPlaceholderText(name)
            editor.setAccessibleName(name)
            editor.setMaxLength(256)
            editor.textEdited.connect(self._query_changed)
            search_row.addWidget(editor, 1)
        self.search = QPushButton("Search MusicBrainz")
        self.search.clicked.connect(self._search)
        search_row.addWidget(self.search)
        layout.addLayout(search_row)
        release_row = QHBoxLayout()
        self.releases = QComboBox()
        self.releases.setAccessibleName("Release edition")
        self.releases.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.releases.setPlaceholderText("Select an edition to preview")
        self.releases.currentIndexChanged.connect(self._selection_changed)
        release_row.addWidget(self.releases, 1)
        self.preview = QPushButton("Preview front")
        self.preview.clicked.connect(self._preview_release)
        release_row.addWidget(self.preview)
        self.local = QPushButton("Choose local image…")
        self.local.clicked.connect(self._choose_local)
        release_row.addWidget(self.local)
        layout.addLayout(release_row)
        self.edition_info = _label()
        layout.addWidget(self.edition_info)
        self.status = _label("", "MetadataInfoBanner")
        self.status.setAccessibleName("Artwork review status")
        layout.addWidget(self.status)
        layout.addStretch(1)
        controls = QHBoxLayout()
        self.undo = QPushButton("Undo for this track")
        self.undo.clicked.connect(self._undo)
        controls.addWidget(self.undo)
        controls.addStretch(1)
        self.keep = QPushButton("Keep current")
        self.keep.clicked.connect(self.reject)
        self.apply_edition = QPushButton("Use for this edition")
        self.apply_track = QPushButton("Use for this track")
        self.apply_track.setObjectName("PrimaryButton")
        self.apply_track.clicked.connect(lambda: self._apply(False))
        self.apply_edition.clicked.connect(lambda: self._apply(True))
        for button in (self.keep, self.apply_edition, self.apply_track):
            controls.addWidget(button)
        layout.addLayout(controls)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

    def _load_current(self, message=""):
        self.assets = self.scope = self.choice = None
        self._message = message
        self._clear_choice()
        self.status.setText("Checking current cover and exact edition…")
        try:
            self.scope = review_scope(self.service, self.track_id)
            self.snapshot = self.service.snapshot(self.track_id)
        except (KeyError, ValueError, sqlite3.Error):
            self.status.setText("The track is no longer available or changed. Reopen to review.")
            self._controls()
            return
        album = self.snapshot.value("album") or "No album"
        artist = self.snapshot.value("artist") or ""
        title = self.snapshot.value("title") or ""
        self.heading.setText(f"{title or 'Untitled track'}  ·  {artist or 'Unknown Artist'}  ·  {album}"[:170])
        self.title.setText(title)
        self.artist.setText(artist)
        self._set_releases([])
        scope = self.scope
        self._submit("current", lambda cancel: inspect_assets(scope, cancel))

    def _controls(self):
        ready = self._active is None and self.assets is not None
        editable = ready and not self.policy.migration_performed
        for widget in (self.title, self.artist, self.search, self.releases):
            widget.setEnabled(ready and self.online)
        self.preview.setEnabled(ready and self.online and self.releases.currentData() is not None)
        self.local.setEnabled(editable)
        self.undo.setEnabled(bool(editable and self.scope.undo_group and self.assets.current.status == "valid"))
        allowed = editable and self.choice is not None and self.assets.current.status in {"missing", "invalid", "valid"}
        self.apply_track.setEnabled(allowed)
        count = len(edition_targets(self.scope, self.assets, self.choice)) if allowed else 0
        self.apply_edition.setText(f"Use for this edition ({count})" if count > 1 else "Use for this edition")
        self.apply_edition.setEnabled(count > 1)

    def _clear_choice(self):
        self.choice = None
        _show(self.proposed)
        self.proposed_info.setText("Choose a local image or preview a release.")
        self._controls()

    def _query_changed(self):
        self._set_releases([])
        self.status.setText("Search to review matching releases.")

    def _set_releases(self, candidates):
        self.releases.blockSignals(True)
        self.releases.clear()
        stored = release_id(self.snapshot.musicbrainz_release_id)
        seen = set()
        if stored:
            entry = _Release(stored, "Stored MusicBrainz edition · verify before applying")
            self.releases.addItem(entry.label, entry)
        for candidate in candidates:
            identifier = release_id(candidate.release_id)
            if not identifier or identifier in seen or candidate.provider.casefold() != "musicbrainz":
                continue
            seen.add(identifier)
            label = " · ".join(filter(None, (
                candidate.album or "Untitled release", candidate.album_artist or candidate.artist,
                candidate.release_date, candidate.country, candidate.release_status,
            )))
            label = f"{label[:150]} · {identifier[:8]}"
            entry = _Release(identifier, label, candidate.release_group_id)
            if identifier == stored:
                self.releases.setItemText(0, "Stored · " + label)
                self.releases.setItemData(0, entry)
            else:
                self.releases.addItem(label, entry)
            if len(seen) >= 60:
                break
        self.releases.setCurrentIndex(0 if stored and not candidates else -1)
        self.releases.blockSignals(False)
        self._selection_changed()

    def _selection_changed(self):
        if self._active is not None and self._active[0] != "current":
            self.runner.cancel(self._active[1])
            self._active = None
        self._clear_choice()
        selected = self.releases.currentData()
        self.edition_info.setText(
            f"MusicBrainz release: {selected.identifier}" if selected else
            "An edition is a specific release, not every album with that name."
        )
        if selected:
            self.status.setText("Preview the front before choosing. No metadata will be changed by preview.")

    def _submit(self, kind, callback):
        self._active = (kind, self.runner.submit(kind, callback))
        self._controls()

    def _search(self):
        if not self.online or self._active or self._closed:
            return
        title = self.title.text().strip()
        artist = self.artist.text().strip() or None
        if not title:
            self.status.setText("Enter a song title to search.")
            return
        self._set_releases([])
        self.status.setText("Searching MusicBrainz for editions…")
        provider = self.musicbrainz_provider or MusicBrainzProvider()
        self._submit("search", lambda cancel: provider.search(title, artist, cancel_event=cancel))

    def _preview_release(self):
        selected = self.releases.currentData()
        if not self.online or self._active or self._closed or not selected:
            return
        self._clear_choice()
        self.status.setText("Retrieving only this edition’s front cover…")
        provider = self.cover_provider or CoverArtArchiveProvider()

        def fetch(cancel):
            image = provider.fetch(selected.identifier)
            return ReviewedImage(image, selected.identifier, selected.family) if image else None

        self._submit("front", fetch)

    def _choose_local(self):
        if self._active or self._closed or self.policy.migration_performed:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Choose local artwork", "", "Images (*.png *.jpg *.jpeg *.webp)")
        if path:
            self.releases.setCurrentIndex(-1)
            self._clear_choice()
            edition = self.scope.current.edition
            self.edition_info.setText(
                f"Stored edition: {edition} · Only the image will be copied." if edition else
                "Only the image will be copied. The original file stays where it is."
            )
            self.status.setText("Checking the selected image…")
            self._submit("local", lambda cancel: ReviewedImage(prepare_local_artwork(path)))

    def _completed(self, result):
        if self._closed or (result.kind, result.request_id) != self._active:
            return
        self._active = None
        if result.error:
            self.status.setText("Could not load that image or release. Nothing changed. Try again or choose a local image.")
        elif result.kind == "current":
            self.assets = result.value
            asset = self.assets.current
            _show(self.current, self.assets.preview)
            art = self.snapshot.fields["artwork"]
            dimensions = (
                f"{asset.width} × {asset.height}" if asset.status == "valid" else asset.status.replace("_", " ").title()
            )
            authority = "Manual clear" if art.is_manual and not art.value else (
                "Locked" if art.is_locked else "Manual selection" if art.is_manual else "Unlocked"
            )
            source = art.provenance.replace("_", " ").title()
            identifier = release_id(art.provider_reference) if art.provenance.startswith("cover_art_archive") else None
            reference = f"\nRelease {identifier}" if identifier else ""
            self.current_info.setText(f"{source} · {dimensions} · {authority}{reference}")
            self.status.setText(self._message or "Nothing changes until you confirm. Audio files and tags are never edited here.")
        elif result.kind == "search":
            self._set_releases(result.value or [])
            self.status.setText(
                "Select an edition, then preview the front. A title match is not confirmation."
                if self.releases.count() else "No editions found. Try another title or choose a local image."
            )
        elif result.value is None:
            self.status.setText("No front cover was available for this release. Your current cover is unchanged.")
        elif result.kind != "front" or (
            self.releases.currentData() and result.value.edition == self.releases.currentData().identifier
        ):
            self._show_choice(result.value)
        self._controls()

    def _show_choice(self, choice):
        image = choice.image
        if not _show(self.proposed, image.data):
            self.status.setText("The image could not be displayed. No change was made.")
            return
        self.choice = choice
        provider = "Cover Art Archive" if choice.edition else "Local image"
        self.proposed_info.setText(f"{provider} · {image.width} × {image.height} · Locks on save")
        current = self.assets.current
        warnings = []
        if current.status not in {"valid", "invalid", "missing"}:
            warnings.append("Current image cannot be verified; replacement blocked.")
        elif self.scope.current.protected:
            warnings.append("Protected cover or manual clear. Replacing it requires your confirmation.")
        if choice.edition and self.scope.current.edition and choice.edition != self.scope.current.edition:
            warnings.append("This release differs from the stored edition. The release link will not change.")
        if min(image.width, image.height) < min(current.width, current.height):
            warnings.append("Lower resolution than the current cover.")
        targets = edition_targets(self.scope, self.assets, choice)
        if len(targets) > 1:
            skipped = self.scope.excluded + len(self.scope.members) - len(targets)
            warnings.append(f"{len(targets)} eligible tracks share the exact release; {skipped} protected, unavailable or conflicting skipped.")
        else:
            warnings.append("This track only. No eligible shared edition.")
        self.status.setText(" ".join(warnings))

    def _apply(self, edition):
        if not self.choice or not self.assets or self._active or self._closed:
            return
        scope, assets, choice = self.scope, self.assets, self.choice
        if edition:
            count = len(edition_targets(scope, assets, choice))
            if count < 2:
                return
            message = (
                f"Replace and lock covers for {count} tracks with this exact release ID?\n"
                f"{scope.current.edition}\nProtected and conflicting tracks are excluded. "
                "Each track has its own Undo."
            )
        else:
            message = "Replace and lock the artwork for this track only?"
            if scope.current.protected:
                message += "\nThis overrides your existing protected image or manual clear."
        answer = QMessageBox.question(
            self, "Use this cover?", message + "\nNo tags, track details or release links change.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes or self._closed or self.choice is not choice:
            return
        try:
            results = apply_artwork(
                self.service, scope, assets, choice, policy=self.policy, edition=edition,
                override_protected=scope.current.protected and not edition,
            )
        except (ValueError, OSError, RuntimeError, sqlite3.Error, KeyError):
            self._clear_choice()
            self.status.setText("The selection changed or could not be stored safely. No tracks updated. Reopen to review.")
            return
        self._updated(results, f"Saved artwork for {len(results)} track(s)." if results else "The same cover was already saved.")

    def _undo(self):
        if not self.undo.isEnabled() or self._closed:
            return
        scope, assets = self.scope, self.assets
        answer = QMessageBox.question(
            self, "Undo artwork for this track?",
            "Restore this track’s previous cover and lock? Other tracks are not affected.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes or self._closed:
            return
        try:
            result = undo_artwork(self.service, scope, assets, policy=self.policy)
        except (ValueError, OSError, RuntimeError, sqlite3.Error, KeyError):
            self.status.setText("The reviewed change is no longer current. Nothing was restored.")
            return
        self._updated((result,), "Restored this track’s previous artwork and lock.")

    def _updated(self, changes, message):
        if changes:
            for result in changes:
                self.metadata_changed.emit(result)
            self.applied_batch.emit(changes)
        self.keep.setText("Done")
        self._load_current(message)

    def done(self, result):
        if self._closed:
            return
        self._closed = True
        self.runner.retire()
        self._active = self.choice = None
        super().done(result)
