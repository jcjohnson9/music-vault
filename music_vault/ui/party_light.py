"""Art-directed light fields shared by both Qt paint paths.

All coordinates are in logical pixels. Only the broad environmental glow
is prefiltered; art, highlights, silhouettes and lettering use the screen DPR.
"""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor, QConicalGradient, QLinearGradient, QPainter, QPainterPath,
    QPen, QPixmap, QRadialGradient,
)

from music_vault.ui.party_palette import interpolate_color, palette_for_preset


def light(rgb, alpha=255):
    return QColor(*rgb, max(0, min(255, round(alpha))))


def _glow(p, x, y, radius, rgb, intensity):
    brush = QRadialGradient(x, y, radius)
    for t, a in ((0, 1), (.24, .80), (.56, .31), (.81, .064), (1, 0)):
        brush.setColorAt(t, light(rgb, a * intensity))
    p.setBrush(brush)
    p.drawEllipse(QPointF(x, y), radius, radius)


def night_field(palette, artwork):
    """Softbox lighting, kept off the text between the two wings."""
    w, h = 840, 480
    pixmap = QPixmap(w, h)
    pixmap.fill(light(palette.background))
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    p.setPen(Qt.NoPen)
    try:
        if artwork:
            tiny = artwork.scaled(10, 7, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            p.setOpacity(.077)
            p.drawPixmap(0, 0, w, h, tiny)
            p.setOpacity(1)
        _glow(p, w*.13, h*.32, h*.85, interpolate_color((32, 117, 176), palette.accent, .31), 68)
        _glow(p, w*.87, h*.66, h*.76, interpolate_color((132, 66, 141), palette.primary, .48), 58)
        _glow(p, w*.50, h*.24, h*.55, palette.primary, 15)
        _glow(p, w*.5, h*.7, h*.5, (2, 3, 12), 172)
        fade = QLinearGradient(0, 0, 0, h)
        for stop, alpha in ((0, 122), (.36, 0), (.67, 6), (1, 183)):
            fade.setColorAt(stop, light((2, 5, 11), alpha))
        p.fillRect(pixmap.rect(), fade)
    finally:
        p.end()
    return pixmap


def sleeve_shadow(p, rect, palette):
    """A narrow edge and a soft floor anchor the cover without moving it."""
    p.save()
    p.setPen(Qt.NoPen)
    edge = rect.width()
    p.translate(rect.center())
    p.scale(edge, edge)
    for step, alpha in ((.11, 9), (.062, 14), (.036, 23), (.019, 36), (.009, 43)):
        p.setBrush(QColor(0, 1, 9, alpha))
        p.drawRoundedRect(QRectF(-.5-step, -.5-step*.20, 1+step*2, 1+step*2),
                          .065+step, .065+step)
    p.setBrush(light(palette.foreground, 52))
    p.drawRoundedRect(QRectF(-.502, -.502, 1.004, 1.004), .054, .054)
    p.restore()


def _arc(p, extent, start, sweep, color, width):
    r = extent * .5
    pen = QPen(color, width)
    pen.setCapStyle(Qt.RoundCap)
    p.setPen(pen)
    p.drawArc(QRectF(-r, -r, extent, extent), round(start*16), round(sweep*16))


def glass_plate(edge, artwork):
    """Achromatic, reusable Fresnel rim and an inverted, softened sleeve.

    The live lights, hue and outer glints are separate. A colour transition
    never requires another refraction texture or a cache per palette sample.
    """
    pix = QPixmap(edge, edge)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    p.setPen(Qt.NoPen)
    p.translate(edge*.5, edge*.5)
    p.scale(edge/200, edge/200)
    bounds = QRectF(-99, -99, 198, 198)
    try:
        p.setBrush(QColor(2, 8, 17, 125))
        p.drawEllipse(bounds)
        if artwork:
            # Two opposite virtual images in the rim and the centre. Bound
            # detail to avoid repeating small lettering on every surface.
            ref = artwork.scaled(26, 26, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            for radius, turn, strength in ((98, 0, .29), (80, 180, .29)):
                p.save()
                clip = QPainterPath()
                clip.addEllipse(QPointF(0, 0), radius, radius)
                p.setClipPath(clip)
                p.rotate(turn)
                p.setOpacity(strength)
                p.drawPixmap(QRectF(-168, -116, 305, 299), ref, QRectF(ref.rect()))
                p.restore()
        lens = QRadialGradient(0, 0, 99)
        for t, rgba in (
            (0, (6, 18, 24, 30)), (.58, (5, 14, 19, 92)),
            (.75, (2, 8, 17, 146)), (.855, (8, 22, 26, 43)),
            (.92, (187, 238, 246, 39)), (.974, (12, 24, 36, 110)),
            (.994, (219, 249, 255, 162)), (1, (243, 255, 255, 124)),
        ):
            lens.setColorAt(t, QColor(*rgba))
        p.setBrush(lens)
        p.drawEllipse(bounds)
        # Reflected strip lights turn across the curvature instead of
        # fading to transparency halfway around an off-centre gradient.
        reflection = QConicalGradient(0, 0, 0)
        for angle, alpha in (
            (0, 12), (32, 1), (75, 34), (128, 164), (155, 54), (170, 1),
            (199, 103), (219, 3), (264, 20), (306, 214), (343, 9), (360, 12),
        ):
            reflection.setColorAt(angle/360, QColor(237, 248, 255, alpha))
        p.setBrush(Qt.NoBrush)
        _arc(p, 195, 0, 360, reflection, 2.15)
        _arc(p, 171, 178, 25, QColor(208, 249, 255, 109), 1.6)
        _arc(p, 154, 284, 44, QColor(255, 230, 206, 71), 3.2)
    finally:
        p.end()
    return pix


# Fractional stage anchors; excursion and optical diameters share ONE pixel
# scale. The same actors persist at all qualities. Lower tiers omit far lights.
LENSES = (
    (.177, .408, .257, .99, 1),
    (.736, .342, .159, .91, 1),
    (.733, .703, .092, .78, 2),
    (.883, .596, .212, .96, 0),
    (.278, .701, .106, .75, 2),
    (.327, .214, .080, .57, 1),
    (.074, .750, .058, .58, 1),
    (.655, .235, .054, .55, 0),
    (.626, .816, .042, .48, 1),
    (.455, .136, .046, .44, 2),
    (.396, .787, .036, .48, 0),
    (.945, .277, .032, .55, 2),
)


def separation(x, y, r, guards, feather):
    """Fade out the *whole* lens before any part hits a protected surface."""
    clearance = 1.0
    for left, top, right, bottom in guards:
        distance = max(left-x, x-right, top-y, y-bottom)
        if distance <= r:
            return 0.
        clearance = min(clearance, (distance - r) / feather)
    return clearance * clearance * (3 - 2 * clearance)


def glass(p, canvas, frame):
    width, height = canvas.width(), canvas.height()
    unit = min(width, height)
    if unit <= 0:
        return
    palette = palette_for_preset(canvas._palette, "orb_cluster")
    hues = palette.primary, palette.secondary, palette.accent
    p.save()
    p.setPen(Qt.NoPen)
    opacity = p.opacity()
    guards = canvas._effect_guards()
    phase = frame.orb_rotation[1]
    for orb in frame.orbs:
        i = orb.lane
        if 0 <= i < len(LENSES):
            u, v, diameter, depth, tint = LENSES[i]
            angle = phase*2 + i * 2.4
            travel = (.003 if frame.reduced_motion else .065) * unit
            x = u*width + travel * (math.sin(angle) + .32 * (orb.x-.5))
            y = v*height + travel * (.76 * math.cos(angle) + .26 * (orb.y-.5))
            push = .008 if frame.reduced_motion else .088
            size = unit * diameter * (1 + push * (frame.bass + .64*orb.accent)
                                      + .43*(frame.cluster_radius_scale-1) * min(1, frame.energy*6))
            # Narrow aspect ratios keep the primary pair well clear of the art.
            x = max(size*.59, min(width-size*.59, x))
            y = max(size*.6, min(height-size*.6, y))
            strength = depth * (.92 + .07 * orb.opacity)
        else:
            x, y = orb.x * width, orb.y * height
            size = max(4, unit * (.010 + .042 * orb.depth**2) * orb.size)
            strength = orb.opacity
            tint = orb.color_index % 3
        radius = size*.5
        clearance = separation(x, y, radius+3, guards, max(4., .038*unit))
        if clearance <= .001:
            continue
        tone = interpolate_color(hues[tint], hues[(tint+1)%3], orb.color_mix*.39)
        source = canvas._orb_sprite(orb, size*canvas.devicePixelRatioF())
        p.save()
        p.translate(x, y)
        p.scale(size/200, size/200)
        p.setOpacity(opacity * strength * clearance)
        p.rotate(9*math.sin(phase + i*1.8))
        p.drawPixmap(QRectF(-100, -100, 200, 200), source, QRectF(source.rect()))
        p.setCompositionMode(QPainter.CompositionMode_Plus)
        gleam = math.sin(phase + 1.63 * i)
        caustic = QRadialGradient(0, 0, 99)
        for stop, level in ((0, .07), (.65, .02), (.815, .44), (.92, .6), (.98, .12), (1, .47)):
            caustic.setColorAt(stop, light(tone, (89 + frame.energy*41)*level))
        p.setBrush(caustic)
        p.drawEllipse(QPointF(0, 0), 99, 99)
        if size >= 24:
            p.rotate(12*gleam)
            _glow(p, 40, 55, 41, tone, 100 + 40*frame.energy)
            _glow(p, -45, -53, 40, (159, 232, 255), 56 + 24*frame.high)
            p.setBrush(Qt.NoBrush)
            _arc(p, 146, 112, 23, QColor(255, 250, 240, 30), 8)
            _arc(p, 146, 112, 23, QColor(255, 253, 244, 218), 2.9)
            _arc(p, 134, 127, 4, QColor(255, 255, 255, 200), 2.8)
            _arc(p, 178, 289, 20, light(tone, 103), 3.5)
            _arc(p, 177, 304, 5, light((255, 251, 243), 112+64*frame.high), 2.6)
        p.restore()
    p.restore()


def _thread(span, h, t, sweep, depth, energy, side):
    """A folded sheet. Depth crosses at the crest, then opens on the fall."""
    f = math.sin(t)
    g = math.cos(t*.89 + side*1.9)
    bend = .16*depth
    start = .605 + .127*f + (.31+.108*g)*depth
    crest = .282 + .117*g - .119*energy - .167*depth
    fall = .445 + .033*f + .07*sweep
    path = QPainterPath(QPointF(-.13*span, h*start))
    path.cubicTo(
        span*(.086 + .45*bend), h*(start-.045),
        span*(.166 + sweep*.042 - .24*bend), h*(crest-.006),
        span*(.333 + sweep*.094 + .079*depth), h*crest,
    )
    path.cubicTo(
        span*(.518 + .023*depth + sweep*.072), h*crest,
        span*(.664 + sweep*.046 + bend), h*(fall+.038+bend),
        span*1.04, h*(.455 + .09*g-.07*depth),
    )
    return path


def silk(p, canvas, frame):
    """Two displaced, self-shading ribbons. Glints are attached to the weave."""
    w, h = canvas.width(), canvas.height()
    if min(w, h) <= 0:
        return
    palette = canvas._palette
    detail = {"low": 12, "medium": 18, "high": 26}[frame.quality]
    drift = frame.light_time
    gain = .17 if frame.reduced_motion else 1.
    amplitude = frame.silk_envelope * gain
    native = canvas._surface is not None and p.device() is canvas._surface
    p.save()
    p.setCompositionMode(QPainter.CompositionMode_Plus)
    p.setPen(Qt.NoPen)
    for side, first, second in (
        (1, palette.primary, palette.accent),
        (-1, palette.accent, palette.secondary),
    ):
        p.save()
        t = drift*.58 + 1.2*side
        sweep = math.sin(t*1.15 - side) * (.39 + .61*gain)
        span = w*.54
        if side > 0:
            p.translate(w, h*.99)
            p.scale(-1, -1)
        # Both ends dissolve before reaching the central type. The edge of
        # the fold carries more light than the interior.
        grad = QLinearGradient(0, 0, span, 0)
        grad.setColorAt(0, light(second, 129))
        grad.setColorAt(.225, light(first, 200))
        grad.setColorAt(.358+.065*sweep, light(interpolate_color(first, (254, 255, 255), .52)))
        grad.setColorAt(.619, light(second, 164))
        grad.setColorAt(.812, light(first, 24))
        grad.setColorAt(.93, light(first, 0))
        # Integrate the same light in wider strips on the raster path.
        # Keep the entire weave at display resolution on either renderer.
        step = 1 if native else 3
        opacity = p.opacity()
        spread = .87 + 1.12*amplitude
        edge = None
        p.setBrush(Qt.NoBrush)
        tone = interpolate_color(first, (246, 249, 255), .45)
        for i in range(detail + 1):
            f = i/detail
            depth = (f-.37)*spread
            trace = _thread(span, h, t, sweep, depth, amplitude, side)
            if i % step == 0 or i == detail:
                if edge is not None:
                    layer = QPainterPath(edge)
                    layer.connectPath(trace.toReversed())
                    layer.closeSubpath()
                    u = f if native else max(0, f - 1/detail)
                    power = (.49*(1-u)**2 + .095*(1-u)) * (.78 + amplitude*.59)
                    p.setOpacity(opacity*power)
                    p.fillPath(layer, grad)
                edge = trace
            if i == 0:
                for weight, amount in ((.034, .019), (.014, .048), (.006, .068)):
                    p.setPen(QPen(grad, max(1, h*weight)))
                    p.setOpacity(opacity*amount)
                    p.drawPath(trace)
            density = .5 + .5*math.cos(f*31 + side*t)
            sheen = (.68 + .26*gain*frame.high) if i == 0 else (.087+.185*density)*(1-f)**1.4
            if native or i == 0:
                p.setOpacity(opacity*sheen)
                p.setPen(QPen(grad, max(.64, h*(.0016 if i == 0 else .00081))))
            else:
                p.setOpacity(1.)
                p.setPen(QPen(light(tone, 215*opacity*sheen), 0))
            p.drawPath(trace)

        p.setPen(Qt.NoPen)
        for index, particle in enumerate(frame.particles[::2]):
            lane = (particle.x + .015*drift*particle.depth) % .85
            if lane > .78:
                continue
            depth = (particle.y-.37)*spread
            thread = _thread(span, h, t, sweep, depth, amplitude, side)
            point = thread.pointAtPercent(lane)
            y = point.y()+h*(.18*(particle.depth-.5))
            fade = min(1., lane*9, (.78-lane)*6)
            p.setOpacity(opacity * fade * (.20 + .38*frame.high*gain))
            p.setBrush(light(interpolate_color(first if index%3 else second, (240, 250, 252), .42)))
            p.drawEllipse(QPointF(point.x(), y), particle.size*.38, particle.size*.38)
        p.restore()
    p.restore()
