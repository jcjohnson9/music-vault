package com.jcjohnson9.musicvault

import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RectF
import android.view.View

/** Original, resolution-independent sleeve print for the first-run page. */
internal class SleeveStack(context: Context) : View(context) {
    private val ink = Paint(Paint.ANTI_ALIAS_FLAG)
    private fun Canvas.sleeve(x: Float, y: Float, angle: Float, color: Int, edition: Int) {
        save()
        translate(x, y)
        rotate(angle, 64f, 64f)
        ink.style = Paint.Style.FILL
        ink.color = 0x60000000
        drawRoundRect(0f, 7f, 128f, 135f, 9f, 9f, ink)
        ink.color = color
        drawRoundRect(0f, 0f, 128f, 128f, 9f, 9f, ink)
        clipPath(Path().apply { addRoundRect(RectF(0f, 0f, 128f, 128f), 9f, 9f, Path.Direction.CW) })
        when (edition) {
            0 -> {
                ink.color = Room.hero
                for (i in 0..7) drawCircle(36f + 14f * i, 64f, 22f, ink)
                ink.color = Room.ivory
                drawCircle(32f, 35f, 10f, ink)
            }
            1 -> {
                ink.color = Room.groove
                for (i in 0..12) drawRect(8f * i, 8f * i, 8f * i + 36, 8f * i + 4, ink)
            }
            else -> {
                ink.color = Room.dark
                ink.strokeWidth = 1.35f
                ink.style = Paint.Style.STROKE
                for (i in 0..14) {
                    drawCircle(64f + i * 1.4f, 64f - i * .8f, 32f + i * 4.7f, ink)
                }
                ink.style = Paint.Style.FILL
                drawCircle(64f, 64f, 29f, ink)
                ink.color = Room.rose
                drawCircle(64f, 64f, 11f, ink)
                ink.color = Room.dark
                drawCircle(64f, 64f, 2f, ink)
            }
        }
        restore()
    }

    override fun onDraw(canvas: Canvas) {
        val scale = minOf(width / 304f, height / 196f)
        canvas.save()
        canvas.translate((width - 304 * scale) / 2, (height - 196 * scale) / 2)
        canvas.scale(scale, scale)
        canvas.sleeve(24f, 38f, -15f, Room.warm, 0)
        canvas.sleeve(152f, 38f, 15f, Room.mint, 1)
        canvas.sleeve(88f, 24f, -3f, Room.ivory, 2)
        canvas.restore()
    }
}
