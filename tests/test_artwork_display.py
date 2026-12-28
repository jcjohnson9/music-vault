"""Synthetic edge markers only; no private media, external providers or real playback."""
from __future__ import annotations

import math
from threading import Event
import time

import pytest
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QLabel

from music_vault.metadata import display_decoder
from music_vault.ui import thumbnail_cache
from music_vault.ui.artwork_display import compose_sleeve, sleeve_pixmap
from music_vault.ui.media_grid import MediaGridModel, MediaItem, MediaKind, MediaRole
from music_vault.ui.thumbnail_cache import SleeveBinding, ThumbnailCache
from music_vault.ui.track_list import TrackTableView
from test_batch9_party_mode import party_surface
from test_windows_transport import native_host


def wait_for(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "Timed out waiting for synthetic cover"
        QApplication.processEvents()
        time.sleep(0.005)


def striped_frame():
    image = QImage(320, 180, QImage.Format.Format_ARGB32)
    image.fill(QColor("green"))
    with QPainter(image) as painter:
        painter.fillRect(0, 0, 40, 180, QColor("red"))
        painter.fillRect(280, 0, 40, 180, QColor("blue"))
    return image


def save(path, color=None):
    image = striped_frame()
    if color:
        image.fill(QColor(color))
    assert image.save(str(path), "PNG")
    return str(path)


def assert_full_width(image):
    assert image.width() == image.height()
    edge = image.width()
    center = edge // 2
    assert image.pixelColor(2, center).red() > 245
    assert image.pixelColor(edge - 3, center).blue() > 245
    assert image.pixelColor(center, center).green() >= 125
    # The short edge remains in proportion, with a dim, coloured matte.
    assert 0 < image.pixelColor(center, round(edge * 0.15)).green() < 100
    assert image.pixelColor(center, round(edge * 0.32)).green() >= 125


@pytest.mark.parametrize("size,dpr", [(42, 1.0), (72, 1.5), (84, 2), (108, 1), (156, 1.25), (420, 2)])
def test_non_square_art_never_loses_edges_to_square_presentation(qapp, size, dpr):
    source = striped_frame()
    source.setDevicePixelRatio(2)
    pixmap = sleeve_pixmap(source, size, dpr=dpr, radius=6)
    assert pixmap.width() == math.ceil(size * dpr)
    assert pixmap.devicePixelRatio() == dpr
    assert pixmap.toImage().pixelColor(0, 0).alpha() == 0
    assert_full_width(pixmap.toImage())
    assert source.devicePixelRatio() == 2


def test_square_art_transparency_vertical_frames_and_artist_only_crop():
    source = QImage(128, 128, QImage.Format.Format_ARGB32)
    source.fill(QColor(44, 80, 122, 180))
    source.setPixelColor(0, 0, QColor("red"))
    source.setPixelColor(127, 127, QColor(0, 0, 0, 0))
    canvas = compose_sleeve(source, 128)
    assert canvas.pixelColor(0, 0) == QColor("red")
    assert canvas.pixelColor(127, 127).alpha() == 0
    assert canvas.pixelColor(50, 50).alpha() == 180
    tall = QImage(160, 300, QImage.Format.Format_ARGB32)
    tall.fill(QColor("yellow"))
    with QPainter(tall) as painter:
        painter.fillRect(0, 0, 160, 50, QColor("blue"))
        painter.fillRect(0, 250, 160, 50, QColor("red"))
    canvas = compose_sleeve(tall, 120)
    assert canvas.pixelColor(60, 1) == QColor("blue")
    assert canvas.pixelColor(60, 118) == QColor("red")
    portrait = compose_sleeve(tall, 120, portrait=True)
    assert portrait.pixelColor(60, 1) == portrait.pixelColor(60, 118) == QColor("yellow")


def test_local_file_and_bytes_share_bounds_and_no_url_or_svg_decoding(qapp, tmp_path, monkeypatch):
    path = tmp_path / "frame.png"
    save(path)
    assert_full_width(sleeve_pixmap(path, 108).toImage())
    assert_full_width(sleeve_pixmap(path.read_bytes(), 108).toImage())
    assert display_decoder.read_artwork(b'<svg width="10" height="10"/>', 48).isNull()
    assert display_decoder.read_artwork("https://example.invalid/image.png", 48).isNull()
    monkeypatch.setattr(display_decoder, "_MAX_PIXELS", 100)
    assert display_decoder.read_artwork(path, 48).isNull()
    monkeypatch.setattr(display_decoder, "_MAX_BYTES", 50)
    assert display_decoder.read_artwork(path.read_bytes(), 48).isNull()
    assert display_decoder.read_artwork(path, 48).isNull()


def test_visible_tile_and_track_use_ordered_fallback_without_mutating_references(qapp, tmp_path):
    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(b"not an image")
    paths = (str(tmp_path / "missing.png"), save(tmp_path / "frame.png"), save(tmp_path / "later.png", "yellow"))
    cache = ThumbnailCache()
    model = MediaGridModel([
        MediaItem("album", MediaKind.ALBUM, "Album", artwork_path=corrupt, cover_alternatives=paths),
        MediaItem("portrait", MediaKind.ARTIST, "Artist", artwork_path=corrupt, cover_alternatives=paths),
    ])
    model.bind_thumbnail_cache(cache)
    tracks = TrackTableView(thumbnail_cache=cache)
    tracks.set_tracks([dict(id=1, title="Synthetic", cover_path=str(corrupt), cover_alternatives=paths)])
    try:
        assert cache.stats.requests == 0
        model.request_thumbnail("album", 156, 1.5)
        model.request_thumbnail("portrait", 156, 1.5)
        tracks.show()
        wait_for(lambda: tracks.thumbnail_for_track(1) is not None and not cache.pending_count)
        assert_full_width(model.index(0).data(MediaRole.THUMBNAIL).toImage())
        assert_full_width(tracks.thumbnail_for_track(1).toImage())
        assert model.index(1).data(MediaRole.THUMBNAIL) is None
        assert model.item_for_key("album").artwork_path == str(corrupt)
        assert tracks.track_model.track_for_id(1).cover_path == str(corrupt)
        assert cache.invalidate_source(paths[1]) == 2
        assert model.index(0).data(MediaRole.THUMBNAIL) is None
        model.replace_item("album", cover_alternatives=(paths[2],))
        model.request_thumbnail("album", 156, 1.5)
        wait_for(lambda: not cache.pending_count)
        assert model.index(0).data(MediaRole.THUMBNAIL).toImage().pixelColor(100, 100) == QColor("yellow")
    finally:
        tracks.close()
        cache.close()


def test_dock_survives_browser_generation_and_rejects_stale_track_or_invalidated_master(qapp, tmp_path, monkeypatch):
    old = save(tmp_path / "old.png", "red")
    new = save(tmp_path / "new.png", "blue")
    original = thumbnail_cache._decode_thumbnail
    release, started = Event(), Event()

    def delayed(key):
        result = original(key)
        if key.source.endswith("old.png"):
            started.set()
            release.wait(5)
        return result

    monkeypatch.setattr(thumbnail_cache, "_decode_thumbnail", delayed)
    cache = ThumbnailCache(max_workers=2)
    label = QLabel()
    placeholder = QPixmap(16, 16)
    placeholder.fill(QColor("black"))
    dock = SleeveBinding(cache, label, 72, radius=10, placeholder=placeholder)
    try:
        dock.show_source(old)
        wait_for(started.is_set)
        dock.show_source(str(tmp_path / "broken.png"), alternatives=(new,))
        cache.advance_generation()
        wait_for(lambda: label.pixmap().width() >= 72)
        center = label.pixmap().width() // 2
        assert label.pixmap().toImage().pixelColor(center, center) == QColor("blue")
        release.set()
        wait_for(lambda: not cache.pending_count)
        assert label.pixmap().toImage().pixelColor(center, center) == QColor("blue")
        save(tmp_path / "new.png", "green")
        cache.invalidate_source(new)
        wait_for(lambda: label.pixmap().width() >= 72)
        assert label.pixmap().toImage().pixelColor(center, center) == QColor("green")
        dock.show_source(None)
        assert label.pixmap().width() == 16
    finally:
        release.set()
        cache.close()
        label.deleteLater()


def test_party_off_has_no_io_then_one_master_for_overlay_palette_and_canvas(party_surface, tmp_path, monkeypatch):
    host, party = party_surface
    host.db.tracks[3] = dict(title="Fixture", artist="Synthetic", album="Fixture",
                             path=str(tmp_path / "not-media.wav"), cover_path=save(tmp_path / "wide.png"))
    host.current_track_id = 3
    reads = []
    original = thumbnail_cache.read_artwork

    def counted(*args, **kwargs):
        reads.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(thumbnail_cache, "read_artwork", counted)
    monkeypatch.setattr(party._palette_extractor, "_read_path_sample", lambda *_: pytest.fail("Duplicate read"))
    party.apply_settings({"party_mode_show_artwork": False})
    party.show()
    assert not reads and not party._art_binding.cache.pending_count
    party.apply_settings({"party_mode_show_artwork": True})
    wait_for(lambda: party.canvas._artwork_cache is not None)
    assert_full_width(party.canvas._artwork_cache.toImage())
    assert_full_width(party.overlay_artwork.pixmap().toImage())
    party.refresh_from_host(force=True)
    assert len(reads) == 1
    party.apply_settings({"party_mode_show_artwork": False})
    assert party.canvas._artwork is None and party._art_binding.key is None


def test_native_artwork_shares_master_and_never_relabels_previous_track(native_host, tmp_path):
    host = native_host
    controller = host.transport
    cache = controller._artwork_binding.cache
    label = QLabel()
    dock = SleeveBinding(cache, label, 72, placeholder=QPixmap(8, 8))
    host.row["cover_path"] = save(tmp_path / "first.png")
    dock.show_source(host.row["cover_path"])
    assert not controller.snapshot().artwork
    wait_for(lambda: bool(controller.snapshot().artwork))
    assert cache.stats.decodes == 1
    assert_full_width(label.pixmap().toImage())
    image = QImage.fromData(controller.snapshot().artwork)
    assert image.width() / image.height() == pytest.approx(16 / 9)
    host.current_track_id = 2
    host.row["cover_path"] = None
    assert controller.snapshot().artwork == b""
    label.deleteLater()
