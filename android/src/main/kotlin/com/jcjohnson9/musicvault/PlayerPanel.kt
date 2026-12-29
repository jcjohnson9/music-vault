package com.jcjohnson9.musicvault

import android.graphics.drawable.GradientDrawable
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.View
import android.widget.ImageButton
import android.widget.SeekBar
import androidx.activity.ComponentActivity
import androidx.media3.common.Player

internal fun toggle(player: Player) {
    if (player.playbackState == Player.STATE_ENDED) {
        player.seekToDefaultPosition(0)
    } else if (player.playWhenReady && player.playerError == null) {
        player.pause()
        return
    }
    if (player.playbackState == Player.STATE_IDLE) player.prepare()
    player.play()
}

internal class PlayerPanel(
    private val screen: ComponentActivity,
    private val player: Player,
    private val back: () -> Unit
) {
    private val main = Handler(Looper.getMainLooper())
    private val outer = screen.column()
    val view = screen.scroll(outer)
    private val playlist = screen.eyebrow("", Room.ivory).apply { gravity = Gravity.CENTER }
    private val sleeve = screen.art(18)
    private val title = screen.label("", 27, strong = true, lines = 2)
    private val artist = screen.label("", 17, Room.muted, lines = 2)
    private val album = screen.label("", 14, Room.muted, lines = 2)
    private val elapsed = screen.label("", 12, Room.muted)
    private val length = screen.label("", 12, Room.muted)
    private val slider = SeekBar(screen).apply { max = 10000; contentDescription = "Playback position" }
    private val detail = screen.label("", 13, Room.muted, lines = 1).apply { gravity = Gravity.CENTER }
    private val play = screen.iconButton("Play", R.drawable.ic_play, Room.mint, Room.dark, 18) { toggle(player) }
    private val previous = screen.iconButton("Previous", R.drawable.ic_previous, padding = 10) { player.seekToPrevious() }
    private val next = screen.iconButton("Next", R.drawable.ic_next, padding = 10) { player.seekToNextMediaItem() }
    private val shuffle = screen.iconButton("Shuffle", R.drawable.ic_shuffle) {
        player.shuffleModeEnabled = !player.shuffleModeEnabled
    }
    private val repeat = screen.iconButton("Repeat", R.drawable.ic_repeat) {
        player.repeatMode = when (player.repeatMode) {
            Player.REPEAT_MODE_OFF -> Player.REPEAT_MODE_ALL
            Player.REPEAT_MODE_ALL -> Player.REPEAT_MODE_ONE
            else -> Player.REPEAT_MODE_OFF
        }
    }
    private var editing = false
    private val tick = object : Runnable {
        override fun run() {
            position()
            if (player.isPlaying) main.postDelayed(this, 400)
        }
    }

    init {
        with(screen) {
            outer.background = GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM,
                intArrayOf(Room.hero, Room.dark, Room.dark))
            outer.inset(20, 10, 20, 18)
            val head = outer.put(row())
            head.put(iconButton("Collapse player", R.drawable.ic_down, action = back), dp(48), dp(48))
            head.put(playlist, 0, FIT, 1f)
            head.gap(48)
            val metrics = resources.configuration
            val compact = metrics.screenHeightDp < 650
            val edge = minOf(430, metrics.screenWidthDp - 52, (metrics.screenHeightDp * .43).toInt()).coerceAtLeast(136)
            outer.gap(if (compact) 4 else 18)
            outer.put(sleeve, dp(edge), dp(edge), center = true)
            outer.gap(if (compact) 15 else 28)
            outer.put(this@PlayerPanel.title)
            outer.gap(5)
            outer.put(artist)
            outer.gap(5)
            outer.put(album)
            outer.gap(10)
            outer.put(slider, MATCH, dp(44))
            val times = outer.put(row()).apply { inset(8, 0) }
            times.put(elapsed, 0, FIT, 1f)
            times.put(length, FIT)
            outer.gap(8)
            val controls = outer.put(row())
            controls.gravity = Gravity.CENTER
            controls.put(shuffle, dp(48), dp(48))
            controls.put(previous, 0, dp(54), 1f)
            controls.put(play, dp(70), dp(70))
            controls.put(next, 0, dp(54), 1f)
            controls.put(repeat, dp(48), dp(48))
            outer.gap(16)
            outer.put(detail)
        }
        slider.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onStartTrackingTouch(seek: SeekBar) { editing = true }
            override fun onStopTrackingTouch(seek: SeekBar) {
                editing = false
                if (player.duration > 0) player.seekTo(player.duration * seek.progress / seek.max)
            }
            override fun onProgressChanged(seek: SeekBar, value: Int, fromUser: Boolean) {
                if (fromUser && player.duration > 0) {
                    val target = player.duration * value / seek.max
                    elapsed.text = duration(target)
                    if (!editing) player.seekTo(target)
                }
            }
        })
    }

    fun update() {
        val item = player.currentMediaItem ?: return
        val tags = item.mediaMetadata
        playlist.text = tags.subtitle ?: "Music Vault"
        title.text = tags.title ?: "Loading…"
        artist.text = tags.artist?.takeIf { it.isNotBlank() } ?: "Unknown artist"
        album.text = tags.albumTitle ?: ""
        album.visibility = if (album.text.isEmpty()) View.GONE else View.VISIBLE
        Sleeves.show(sleeve, tags.artworkUri?.schemeSpecificPart, tags.title?.toString().orEmpty(), true)
        val active = player.playWhenReady && player.playbackState != Player.STATE_ENDED && player.playerError == null
        play.setImageResource(if (active) R.drawable.ic_pause else R.drawable.ic_play)
        play.contentDescription = if (active) "Pause" else "Play"
        play.tooltipText = play.contentDescription
        next.isEnabled = player.hasNextMediaItem()
        next.alpha = if (next.isEnabled) 1f else .35f
        fun style(button: ImageButton, enabled: Boolean, label: String) {
            button.setColorFilter(if (enabled) Room.mint else Room.muted)
            button.contentDescription = label
            button.tooltipText = label
            button.isSelected = enabled
        }
        style(shuffle, player.shuffleModeEnabled, if (player.shuffleModeEnabled) "Shuffle on" else "Shuffle off")
        repeat.setImageResource(if (player.repeatMode == Player.REPEAT_MODE_ONE) R.drawable.ic_repeat_one else R.drawable.ic_repeat)
        style(repeat, player.repeatMode != Player.REPEAT_MODE_OFF, when (player.repeatMode) {
            Player.REPEAT_MODE_ONE -> "Repeat one"
            Player.REPEAT_MODE_ALL -> "Repeat all"
            else -> "Repeat off"
        })
        detail.text = when {
            player.playerError != null -> "Can’t play file  ·  Try the next song"
            player.playbackState == Player.STATE_BUFFERING -> "Loading…"
            else -> "On this phone   ·   " + (player.currentMediaItemIndex + 1) + " of " + player.mediaItemCount
        }
        stop()
        tick.run()
    }

    private fun position() {
        if (editing) return
        val total = player.duration
        val now = player.currentPosition.coerceAtLeast(0)
        slider.isEnabled = total > 0 && player.isCurrentMediaItemSeekable
        slider.progress = if (total > 0) (slider.max * minOf(now, total) / total).toInt() else 0
        elapsed.text = duration(now)
        val known = if (total > 0) total else player.currentMediaItem?.mediaMetadata?.durationMs ?: 0L
        length.text = if (known > 0) duration(known) else "–:––"
    }

    fun stop() = main.removeCallbacks(tick)
}
