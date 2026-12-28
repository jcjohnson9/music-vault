# Party Mode • light, motion and space

Ordinary implementation batch within the V1.1 milestone. No settings
migration. **F11** opens Party Mode, **V** changes the scene, **H** toggles
controls, **L** toggles lyrics and **Esc** returns to the library.

## Two looks, one clock

**Aurora** (light ribbons) and **Orb Cluster** (optical glass) keep their
saved names and positions. So do Static (the default), Starfield, Fireworks
and Pulse. Only Pulse moves the sleeve. Audio callbacks supply the newest
levels and one pending onset. They cannot tick the animation independently
of the timer. The ribbon's two-stage envelope takes the sharp edge off a
kick. Decoded silence eases the ribbons and glass to rest. Comets expire;
no feedback texture accumulates. Hidden windows stop the render timer.

The cover and its byline share their geometry with the lyric layout and
effect guards. Timed text uses a compact rail when space is tight, keeping
the complete line available as accessible text. Plain text stays scrollable.
Only the ambient layer is softly prefiltered. Sleeve and lens caches are
bounded, and changing a palette does not discard the glass material.

## Graphics and diagnostics

On Windows the Party window probes desktop OpenGL on demand. A child Qt
surface paints under the ordinary lyrics and controls. Unavailable contexts
use Qt's raster paint path. Set `MUSIC_VAULT_PARTY_SOFTWARE=1` before
starting Music Vault to skip the probe for troubleshooting. This does not
change saved settings, the audio engine or the local library.

The isolated `party_light` review uses synthetic levels and generated art
with the listening fixture and both runtime guards. It compares two distinct
frames, checks fallback where applicable, and exits without loading media.
Offscreen frame times measure render cost, not presentation by a monitor.
