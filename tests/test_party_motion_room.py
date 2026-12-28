"""No audio, provider, live runtime, GPU or display is needed for these checks."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QPixmap

from music_vault.ui import party_light, party_surface as surface
from music_vault.ui.party_lyrics import LyricLine
from music_vault.ui.party_visuals import (
    FireworksSimulation, PartyCanvas, PartyVisualEngine, center_artwork_rect,
)
from test_batch9_party_mode import party_surface  # noqa: F401


def test_level_callbacks_coalesce_without_discarding_the_onset(qapp):
    canvas = PartyCanvas(preset="aurora")
    canvas.set_audio_reactivity_available(True)
    initial = canvas._frame
    for i in range(200):
        canvas.set_features(SimpleNamespace(
            timestamp=i/100, beat=i == 185, beat_strength=.8, energy=i/250, bass=.23,
        ))
    assert canvas._frame is initial
    assert canvas._engine.last_frame is initial
    sample = canvas._consume_features()
    assert sample["timestamp"] == 1.85
    assert sample["beat"] and sample["energy"] == 199/250
    assert canvas._consume_features().beat is False
    canvas.set_features(dict(beat=True, timestamp=3.))
    canvas.set_audio_reactivity_available(False)
    assert not canvas._consume_features().get("beat")
    assert canvas._pending_onset is None
    canvas.deleteLater()


@pytest.mark.parametrize("fps", (30, 60))
def test_ribbon_inertia_does_not_move_on_callbacks_or_snap_on_a_drop(fps):
    engine = PartyVisualEngine(preset="aurora")
    quiet, loud = dict(energy=0., bass=0.), dict(energy=1., bass=1.)
    initial = engine.update(0., quiet)
    for _ in range(45):
        idle = engine.update(0., loud)
        assert idle.silk_envelope == initial.silk_envelope
        assert idle.energy == initial.energy and idle.light_time == 0
    first = engine.update(1/fps, loud)
    assert 0 < first.silk_envelope < .015 < first.energy
    for _ in range(fps):
        strong = engine.update(1/fps, loud)
    assert strong.silk_envelope > .95
    for _ in range(8*fps):
        still = engine.update(1/fps, quiet)
    assert still.silk_envelope < .004
    after = engine.update(1/fps, quiet)
    assert still.light_time == after.light_time
    assert [p.x for p in after.particles] == [p.x for p in still.particles]
    engine.reset()
    assert engine.update(0., quiet) == initial


def test_simulation_follows_time_not_rate_and_preserves_cover_identity():
    def sample(fps):
        engine = PartyVisualEngine(preset="aurora")
        engine.update(0, dict(energy=.24))
        return [engine.update(1/fps, dict(energy=.86)) for _ in range(fps)][-1]

    lo, hi = sample(30), sample(60)
    assert lo.light_time == pytest.approx(hi.light_time)
    assert lo.silk_envelope == pytest.approx(hi.silk_envelope, abs=.005)
    assert lo.album_transform == hi.album_transform
    assert hi.album_transform.scale == 1


def test_crown_velocity_respects_physical_aspect_ratio():
    def velocities(w, h):
        engine = FireworksSimulation(seed=17)
        engine.set_viewport(w, h)
        state = engine.update(
            0, trigger=True, particles_per_burst=36, maximum_bursts=1,
            maximum_particles=36, reduced_motion=False,
        )
        assert len(state) == 36
        return [(p.velocity_x*w, p.velocity_y*h) for p in state]

    for wide, square in zip(velocities(3440, 1440), velocities(1440, 1440)):
        assert wide == pytest.approx(square)


def test_lens_fades_as_a_whole_and_uses_bounded_materials(qapp):
    guards = ((200, 100, 300, 200),)
    levels = [party_light.separation(x, 150, 50, guards, 20) for x in (130, 140, 150, 160)]
    assert levels == [1., .5, 0., 0.]
    canvas = PartyCanvas(preset="orb_cluster")
    base = canvas._palette
    art = QPixmap(250, 250)
    art.fill(QColor("#2b7169"))
    canvas.set_artwork(art)
    lens = canvas._frame.orbs[0]
    for edge in (48, 123, 260, 472, 720, 2048):
        before = canvas._orb_sprite(lens, edge).cacheKey()
        canvas.set_palette(replace(base, primary=(edge % 255, 100, 200)))
        assert canvas._orb_sprite(lens, edge).cacheKey() == before
    assert len(canvas._orb_sprite_cache) == 4
    canvas.resize(800, 600)
    for _ in range(2):
        assert not canvas.grab().isNull()
    assert canvas._field and canvas._field_raster
    canvas.set_artwork(None)
    assert not canvas._orb_sprite_cache and not canvas._field_raster
    assert not canvas._cover_frame and not canvas._field
    canvas.deleteLater()


def test_opt_out_and_missing_graphics_support_keep_the_same_renderer(qapp, monkeypatch):
    monkeypatch.setenv("MUSIC_VAULT_PARTY_SOFTWARE", "1")
    monkeypatch.setattr(surface.QGuiApplication, "platformName", lambda: "windows")
    monkeypatch.setattr(surface, "_desktop_context_available", lambda: pytest.fail("probed"))
    canvas = PartyCanvas(preset="aurora", accelerate=True)
    assert canvas.performance_metrics()["renderer"] == "software"
    assert not canvas.grab().isNull()
    canvas.deleteLater()
    monkeypatch.delenv("MUSIC_VAULT_PARTY_SOFTWARE")
    monkeypatch.setattr(surface, "_desktop_context_available", lambda: False)
    fallback = PartyCanvas(preset="orb_cluster", accelerate=True)
    assert fallback._surface is None
    fallback.start_rendering()
    assert fallback._timer.isActive()
    fallback.stop_rendering()
    fallback.deleteLater()


def test_static_idle_after_preset_transition_retains_manual_fps(qapp):
    canvas = PartyCanvas(preset="aurora")
    canvas.set_playback_state(True, True)
    canvas.set_frame_rate(60)
    canvas.start_rendering()
    assert canvas._timer.interval() == 17
    canvas.set_reduced_motion(True)
    assert canvas._timer.interval() == 33
    canvas.set_preset("static")
    assert not canvas.rendering_active
    canvas.set_reduced_motion(False)
    canvas.set_preset("orb_cluster")
    assert canvas.rendering_active and canvas._timer.interval() == 17
    canvas.stop_rendering()
    canvas.deleteLater()


@pytest.mark.parametrize("size", [(800, 450), (940, 578), (1280, 720), (1600, 900),
                                 (1920, 1080), (3440, 1440), (900, 1200)])
def test_reading_rails_stay_outside_the_sleeve_text_and_transport(qapp, party_surface, size):
    _, party = party_surface
    party.resize(*size)
    party.show()
    qapp.processEvents()
    party._lyrics_settings["party_mode_lyrics_enabled"] = True
    panel = party.lyrics_panel
    root = party.centralWidget()
    art = center_artwork_rect(root.width(), root.height()).toAlignedRect()
    text = QRect(32, art.bottom()+10, root.width()-64, 65)
    controls = QRect(party.controls_panel.mapTo(root, party.controls_panel.rect().topLeft()),
                     party.controls_panel.size())
    assert not controls.intersects(text)
    for visible in (True, False):
        party.show_overlay() if visible else party.hide_overlay()
        for sync in (False, True):
            line = "Long fixture line " * 35
            panel.show_result(SimpleNamespace(
                available=True, instrumental=False, synchronized=sync,
                plain_text="Plain text\n"*36, attribution="Local attribution",
                synced_lines=(LyricLine(0, "Intro"), LyricLine(500, line), LyricLine(900, "End")),
            ))
            panel.set_position(600)
            party._position_lyrics_panel()
            qapp.processEvents()
            assert panel.isVisible()
            rail = panel.geometry()
            assert root.rect().contains(rail)
            assert not rail.intersects(art)
            assert not rail.intersects(text)
            if visible:
                assert not rail.intersects(controls)
            if sync:
                assert panel.current_label.accessibleName() == line
                assert panel.current_label.height() >= panel.current_label.fontMetrics().height()
                assert panel.current_label.toolTip().strip() == line.strip()
            else:
                assert panel.plain_view.height() >= 60
                assert panel.plain_view.verticalScrollBar().maximum() > 0
    party.hide()
    assert not party._track_loaded and not party.rendering_active
