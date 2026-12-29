package com.jcjohnson9.musicvault

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.view.Gravity
import android.view.View
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.core.widget.doAfterTextChanged
import androidx.media3.common.MediaItem
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.session.MediaController
import androidx.media3.session.SessionToken
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.google.common.util.concurrent.ListenableFuture
import java.util.concurrent.Executors

/** Fit before measuring rows. Window insets, the IME and the mini-player all
 * change the actual viewport independently of Configuration.screenHeightDp.
 * Keep the same list and editor so resizing cannot discard focus or a query. */
private class LibraryColumn(context: Context) : LinearLayout(context) {
    init { orientation = VERTICAL }

    var fit: (heightDp: Int) -> Unit = {}

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val available = MeasureSpec.getSize(heightMeasureSpec) - paddingTop - paddingBottom
        fit((available / resources.displayMetrics.density).toInt())
        super.onMeasure(widthMeasureSpec, heightMeasureSpec)
    }
}

@UnstableApi
class LibraryActivity : ComponentActivity() {
    private val disk = Executors.newSingleThreadExecutor()
    private val files by lazy { LibraryStore(this) }
    private lateinit var page: FrameLayout
    private lateinit var playerBar: LinearLayout
    private var fullPlayer: PlayerPanel? = null
    private var shelfKey: String? = null
    private var showPlayer = false
    private var query = ""
    private var data: Catalog? = null
    private var isStarted = false
    private var loading = 0
    private var controller: MediaController? = null
    private var connecting: ListenableFuture<MediaController>? = null
    private var afterConnect: ((MediaController) -> Unit)? = null
    private var listAdapter: TrackRows? = null
    private var trackScroll = 0
    private var libraryScroll = 0
    private var listView: RecyclerView? = null

    private val listener = object : Player.Listener {
        override fun onEvents(player: Player, events: Player.Events) {
            if (events.contains(Player.EVENT_PLAYER_ERROR)) {
                toast("Couldn’t play this file. Try another track or sync this playlist again.")
            }
            updatePlayback()
        }
    }

    private val back = object : OnBackPressedCallback(false) {
        override fun handleOnBackPressed() {
            when {
                showPlayer -> showPlayer = false
                query.isNotEmpty() -> { query = ""; trackScroll = 0 }
                else -> { shelfKey = null; trackScroll = 0 }
            }
            render()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        shelfKey = savedInstanceState?.getString("shelf")
        query = savedInstanceState?.getString("query").orEmpty()
        showPlayer = savedInstanceState?.getBoolean("player") == true
        trackScroll = savedInstanceState?.getInt("scroll") ?: 0
        libraryScroll = savedInstanceState?.getInt("libraryScroll") ?: 0
        val body = LibraryColumn(this)
        page = body.put(FrameLayout(this), MATCH, 0, 1f)
        playerBar = body.put(row())
        body.fit = { height ->
            playerBar.visibility = if (height >= 298 && playerBar.childCount > 0) View.VISIBLE else View.GONE
        }
        canvas(body)
        page.addView(label("Opening your library…", 16, Room.muted).apply { gravity = Gravity.CENTER })
        onBackPressedDispatcher.addCallback(this, back)
    }

    override fun onSaveInstanceState(outState: Bundle) {
        rememberScroll()
        outState.putString("shelf", shelfKey)
        outState.putString("query", query)
        outState.putBoolean("player", showPlayer)
        outState.putInt("scroll", trackScroll)
        outState.putInt("libraryScroll", libraryScroll)
        super.onSaveInstanceState(outState)
    }

    override fun onStart() {
        super.onStart()
        isStarted = true
        load()
        if (ListeningService.running) {
            connect()
        } else if (showPlayer) {
            showPlayer = false
            render()
        }
    }

    private fun load() {
        val request = ++loading
        disk.execute {
            val result = runCatching { files.read() }
            runOnUiThread {
                if (request != loading || !isStarted) return@runOnUiThread
                result.onSuccess { catalog ->
                    if (catalog == data && page.childCount > 0 && !showPlayer) {
                        updatePlayback()
                        return@onSuccess
                    }
                    data = catalog
                    render()
                }.onFailure {
                    data = null
                    fullPlayer?.stop()
                    page.removeAllViews()
                    page.addView(label("Your saved playlists couldn’t be opened. No files have been removed.",
                        18, Room.paper).apply { inset(24, 24) })
                }
            }
        }
    }

    private fun connect() {
        if (connecting != null || !isStarted) return
        val token = SessionToken(this, ComponentName(this, ListeningService::class.java))
        val future = MediaController.Builder(this, token).buildAsync()
        connecting = future
        future.addListener({
            if (!isStarted || future !== connecting) return@addListener
            val current = runCatching { future.get() }.getOrNull()
            if (current == null) {
                connecting = null
                afterConnect = null
                toast("Player unavailable. Tap a song to retry.")
                return@addListener
            }
            controller = current
            current.addListener(listener)
            afterConnect?.invoke(current)
            afterConnect = null
            if (showPlayer && data != null) render() else updatePlayback()
        }, androidx.core.content.ContextCompat.getMainExecutor(this))
    }

    override fun onStop() {
        isStarted = false
        rememberScroll()
        fullPlayer?.stop()
        controller?.removeListener(listener)
        connecting?.let { MediaController.releaseFuture(it) }
        connecting = null
        controller = null
        afterConnect = null
        super.onStop()
    }

    override fun onDestroy() {
        disk.shutdownNow()
        super.onDestroy()
    }

    private fun toast(message: String) = Toast.makeText(this, message, Toast.LENGTH_LONG).show()

    private fun sync() {
        startActivity(Intent(this, TransferActivity::class.java))
    }

    private fun rememberScroll() {
        val manager = listView?.layoutManager as? LinearLayoutManager ?: return
        val first = manager.findFirstVisibleItemPosition().coerceAtLeast(0)
        if (shelfKey == null) libraryScroll = first else trackScroll = first
    }

    private fun render() {
        val catalog = data ?: return
        val shelf = catalog.shelves.find { it.key == shelfKey }
        if (shelf == null) shelfKey = null
        fullPlayer?.stop()
        fullPlayer = null
        page.removeAllViews()
        listView = null
        listAdapter = null
        val current = controller
        if (current != null && current.currentMediaItem == null) showPlayer = false
        back.isEnabled = showPlayer || shelf != null
        when {
            showPlayer && current != null -> {
                fullPlayer = PlayerPanel(this, current) { back.handleOnBackPressed() }.also {
                    page.addView(it.view)
                }
            }
            shelf != null -> page.addView(detail(shelf))
            catalog.shelves.isEmpty() -> page.addView(welcome())
            else -> page.addView(home(catalog))
        }
        updatePlayback()
    }

    private fun welcome(): View {
        val outer = column().apply { inset(24, 20, 24, 28) }
        outer.put(brand())
        val compact = resources.configuration.screenHeightDp < 650
        outer.gap(if (compact) 28 else 52)
        outer.put(SleeveStack(this), MATCH, dp(if (compact) 144 else 208))
        outer.gap(if (compact) 22 else 38)
        outer.put(eyebrow("Offline library"))
        outer.gap(12)
        outer.put(label("Your music,\naway from home.", 36))
        outer.gap(14)
        outer.put(label("Choose playlists on your PC, then scan its code here. Once saved, they play without Wi-Fi.", 16, Room.muted))
        outer.gap(24)
        outer.put(button("Sync from PC", icon = R.drawable.ic_qr) { sync() })
        outer.gap(16)
        outer.put(label("Same home Wi-Fi  ·  No account needed", 13, Room.muted).apply { gravity = Gravity.CENTER })
        return scroll(outer)
    }

    private fun home(catalog: Catalog): View {
        val outer = LibraryColumn(this)
        val header = outer.put(row()).apply { inset(20, 12, 18, 8) }
        if (resources.configuration.screenWidthDp < 364 || resources.configuration.fontScale > 1.15f) {
            header.put(mark(), dp(31), dp(31))
            header.put(View(this), 0, 1, 1f)
        } else header.put(brand(), 0, FIT, 1f)
        header.put(button("Sync from PC", false, R.drawable.ic_sync) { sync() }, FIT)
        val heading = outer.put(label("Your library", 32).apply { inset(21, 10, 21, 4) })
        val unique = catalog.selections.flatMap { batch ->
            batch.tracks.keys.map { batch.library to it }
        }.toSet().size
        val count = outer.put(label(quantity(unique, "song") + " saved offline", 14, Room.mint).apply {
            inset(22, 0, 22, 15)
        })
        outer.fit = { height ->
            heading.visibility = if (height >= 290) View.VISIBLE else View.GONE
            count.visibility = if (height >= 240) View.VISIBLE else View.GONE
        }
        val shelves = catalog.shelves
        val entries = shelves.mapIndexed { i, shelf ->
            RowItem(shelf.playlist.name, quantity(shelf.songs.size, "song") + "   ·   " +
                if (shelf.playlist.id.startsWith('s')) "Source playlist" else "Playlist",
                shelf.songs.firstNotNullOfOrNull { it.art }, i, "", shelf.key)
        }
        val adapter = TrackRows(entries, true) { row ->
            rememberScroll()
            shelfKey = shelves[row.index].key
            query = ""
            trackScroll = 0
            render()
        }
        outer.put(list(adapter, libraryScroll), MATCH, 0, 1f)
        return outer
    }

    private fun list(adapter: TrackRows, position: Int) = RecyclerView(this).apply {
        layoutManager = LinearLayoutManager(this@LibraryActivity)
        this.adapter = adapter
        clipToPadding = false
        itemAnimator = null
        inset(10, 0, 10, 18)
        scrollToPosition(position.coerceIn(0, (adapter.itemCount - 1).coerceAtLeast(0)))
        listView = this
    }

    private fun detail(shelf: Shelf): View {
        val outer = LibraryColumn(this)
        val head = outer.put(row()).apply { inset(7, 8) }
        fun backButton() = iconButton("Back to playlists", R.drawable.ic_arrow) {
            query = ""; back.handleOnBackPressed()
        }
        head.put(backButton(), dp(48), dp(48))
        val caption = head.put(eyebrow("Saved offline").apply { gravity = Gravity.CENTER }, 0, FIT, 1f)
        val offline = caption.text
        head.put(iconButton("Remove from phone", R.drawable.ic_remove) { confirmRemove(shelf) }, dp(48), dp(48))
        val title = outer.put(row()).apply { inset(20, 4, 20, 12) }
        val art = title.put(art(14), dp(76), dp(76))
        Sleeves.show(art, shelf.songs.firstNotNullOfOrNull { it.art }, shelf.playlist.name)
        title.gap(15)
        val names = title.put(column(), 0, FIT, 1f)
        names.put(label(shelf.playlist.name, 24, Room.paper, true, 2))
        names.gap(5)
        val length = shelf.songs.sumOf { it.durationMs } / 60000
        names.put(label(quantity(shelf.songs.size, "song") +
            if (length > 0) "   ·   $length min" else "", 13, Room.muted, lines = 1))
        val toolbar = outer.put(row()).apply { inset(18, 6, 18, 12) }
        val inlineBack = toolbar.put(backButton(), dp(48), dp(48))
        val search = toolbar.put(EditText(this).apply {
            hint = "Find a song"
            setHintTextColor(Room.muted)
            setTextColor(Room.paper)
            setSingleLine()
            imeOptions = android.view.inputmethod.EditorInfo.IME_ACTION_DONE
            textSize = 15f
            background = shape(Room.panel, 14)
            minimumHeight = dp(48)
            inset(14, 8)
            setText(query)
            setSelection(query.length)
            val lens = getDrawable(R.drawable.ic_search)!!.mutate()
            lens.setBounds(0, 0, dp(19), dp(19))
            lens.setTint(Room.muted)
            setCompoundDrawablesRelative(lens, null, null, null)
            compoundDrawablePadding = dp(8)
        }, 0, FIT, 1f)
        toolbar.gap(8)
        val shuffle = toolbar.put(iconButton("Shuffle playlist", R.drawable.ic_shuffle, Room.panel) {
            play(shelf, shelf.songs.indices.random(), true)
        }, dp(48), dp(48))
        toolbar.gap(8)
        toolbar.put(iconButton("Play playlist", R.drawable.ic_play, Room.mint, Room.dark) {
            play(shelf, 0, false)
        }, dp(48), dp(48))
        val entries = shelf.songs.mapIndexed { i, track ->
            RowItem(track.title, track.artist.ifBlank { "Unknown artist" }, track.art,
                i, if (track.durationMs > 0) duration(track.durationMs) else "", shelf.itemId(i))
        }
        val rows = TrackRows(entries, false) { play(shelf, it.index, false) }
        listAdapter = rows
        val tracks = outer.put(list(rows, trackScroll), MATCH, 0, 1f)
        val empty = outer.put(label("No matching songs", 16, Room.muted).apply {
            gravity = Gravity.CENTER
            inset(16, 4)
        }, MATCH, 0, 1f)
        outer.fit = { height ->
            // Keep the editor and a tappable result even in a landscape IME viewport.
            val compact = height < 370
            val tiny = height < 210
            title.visibility = if (compact) View.GONE else View.VISIBLE
            head.visibility = if (tiny) View.GONE else View.VISIBLE
            inlineBack.visibility = if (tiny) View.VISIBLE else View.GONE
            shuffle.visibility = if (tiny) View.GONE else View.VISIBLE
            val text = if (compact) shelf.playlist.name else offline
            if (caption.text != text) caption.text = text
            if (tiny) toolbar.inset(10, 3, 18, 3) else toolbar.inset(18, 6, 18, 12)
            tracks.inset(10, 0, 10, if (height < 250) 0 else 18)
        }
        fun filter(text: String) {
            query = text
            val term = text.trim()
            rows.replace(if (term.isEmpty()) entries else entries.filter {
                it.title.contains(term, true) || it.subtitle.contains(term, true) ||
                    shelf.songs[it.index].album.contains(term, true)
            })
            empty.visibility = if (rows.itemCount == 0) View.VISIBLE else View.GONE
            tracks.visibility = if (rows.itemCount == 0) View.GONE else View.VISIBLE
        }
        filter(query)
        search.doAfterTextChanged { filter(it.toString()); tracks.scrollToPosition(0) }
        return outer
    }

    private fun confirmRemove(shelf: Shelf) {
        android.app.AlertDialog.Builder(this)
            .setTitle("Remove from this phone?")
            .setMessage("Remove “" + shelf.playlist.name + "” from your offline library. Other playlists and the files on your PC won’t change.")
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Remove") { _, _ ->
                val player = controller
                if (player?.currentMediaItem?.mediaId?.startsWith(shelf.key + ":") == true) {
                    player.clearMediaItems()
                }
                disk.execute {
                    val result = runCatching { files.remove(shelf) }
                    runOnUiThread {
                        if (!isStarted) return@runOnUiThread
                        result.onSuccess {
                            shelfKey = null
                            data = it
                            render()
                        }.onFailure { toast("Couldn’t remove this playlist. Try again.") }
                    }
                }
            }.show()
    }

    private fun play(shelf: Shelf, index: Int, shuffle: Boolean) {
        val start = { current: MediaController ->
            current.shuffleModeEnabled = shuffle
            current.setMediaItem(MediaItem.Builder().setMediaId(shelf.itemId(index)).build())
            current.prepare()
            current.play()
        }
        val current = controller
        if (current == null) { afterConnect = start; connect() } else start(current)
    }

    private fun updatePlayback() {
        val current = controller
        val item = current?.currentMediaItem
        listAdapter?.select(item?.mediaId)
        if (showPlayer) fullPlayer?.update()
        playerBar.removeAllViews()
        if (current == null || item == null || showPlayer) return
        playerBar.inset(12, 6, 12, 12)
        val card = playerBar.put(row()).apply {
            inset(9, 9, 4, 9)
            background = ripple(Room.groove)
            isFocusable = true
            setOnClickListener { rememberScroll(); showPlayer = true; render() }
        }
        val sleeve = card.put(art(8), dp(48), dp(48))
        Sleeves.show(sleeve, item.mediaMetadata.artworkUri?.schemeSpecificPart, item.mediaMetadata.title?.toString().orEmpty())
        card.gap(12)
        val lines = card.put(column(), 0, FIT, 1f)
        lines.put(label(item.mediaMetadata.title ?: "Loading…", 15, strong = true, lines = 1))
        lines.gap(4)
        lines.put(label(item.mediaMetadata.artist ?: "", 13, Room.muted, lines = 1))
        val active = current.playWhenReady && current.playbackState != Player.STATE_ENDED && current.playerError == null
        card.put(iconButton(if (active) "Pause" else "Play",
            if (active) R.drawable.ic_pause else R.drawable.ic_play) { toggle(current) }, dp(48), dp(48))
        card.put(iconButton("Next song", R.drawable.ic_next) { current.seekToNextMediaItem() }, dp(48), dp(48))
            .apply {
                isEnabled = current.hasNextMediaItem()
                alpha = if (isEnabled) 1f else .35f
            }
    }
}
