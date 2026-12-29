package com.jcjohnson9.musicvault

import android.app.PendingIntent
import android.content.Intent
import android.net.Uri
import android.os.Process
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.MediaMetadata
import androidx.media3.common.Player
import androidx.media3.common.Timeline
import androidx.media3.common.util.UnstableApi
import androidx.media3.datasource.FileDataSource
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import androidx.media3.session.MediaSession
import androidx.media3.session.MediaSessionService
import com.google.common.util.concurrent.Futures
import com.google.common.util.concurrent.ListenableFuture
import java.util.concurrent.Callable
import java.util.concurrent.Executors

/** Only an opaque shelf/position/content reference crosses the controller
 * boundary. No controller-supplied paths, media sources or tags are used. */
internal fun Shelf.itemId(index: Int) = key + ":" + index + ":" + songs[index].audio

internal fun resolvePlaylist(library: LibraryStore, reference: String): Pair<List<MediaItem>, Int> {
    val parts = reference.split(":")
    require(parts.size == 4)
    val index = parts[2].toInt()
    val shelf = library.read().shelves.single { it.library == parts[0] && it.playlist.id == parts[1] }
    require(index in shelf.songs.indices && reference == shelf.itemId(index))
    val items = shelf.songs.mapIndexed { position, track ->
        val info = MediaMetadata.Builder()
            .setTitle(track.title).setArtist(track.artist).setAlbumTitle(track.album)
            .setSubtitle(shelf.playlist.name).setTrackNumber(position + 1)
            .setTotalTrackCount(shelf.songs.size)
        track.art?.let { info.setArtworkUri(Uri.fromParts("mvart", it, null)) }
        if (track.durationMs > 0) info.setDurationMs(track.durationMs)
        MediaItem.Builder().setMediaId(shelf.itemId(position))
            .setUri(Uri.fromFile(library.file(track.audio)))
            .setMediaMetadata(info.build()).build()
    }
    return items to index
}

@UnstableApi
class ListeningService : MediaSessionService() {
    companion object {
        // Same-process service. Browsing alone should not spin up ExoPlayer.
        @Volatile var running = false
            private set
    }

    private val files by lazy { LibraryStore(this) }
    private val disk = Executors.newSingleThreadExecutor()
    private lateinit var session: MediaSession

    override fun onCreate() {
        super.onCreate()
        val player = ExoPlayer.Builder(this)
            .setMediaSourceFactory(DefaultMediaSourceFactory(FileDataSource.Factory()))
            .setAudioAttributes(AudioAttributes.Builder().setUsage(C.USAGE_MEDIA)
                .setContentType(C.AUDIO_CONTENT_TYPE_MUSIC).build(), true)
            .setHandleAudioBecomingNoisy(true)
            .setWakeMode(C.WAKE_MODE_LOCAL)
            .build()
        val open = PendingIntent.getActivity(this, 0, Intent(this, LibraryActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        session = MediaSession.Builder(this, player)
            .setSessionActivity(open)
            .setBitmapLoader(PrivateArtwork(files, disk))
            .setCallback(Controls())
            .build()
        running = true
        player.addListener(object : Player.Listener {
            override fun onTimelineChanged(timeline: Timeline, reason: Int) {
                if (reason != Player.TIMELINE_CHANGE_REASON_PLAYLIST_CHANGED) return
                val playing = mutableSetOf<String>()
                for (i in 0 until player.mediaItemCount) {
                    val item = player.getMediaItemAt(i)
                    playing.add(item.mediaId.substringAfterLast(':'))
                    item.mediaMetadata.artworkUri?.schemeSpecificPart?.let { playing.add(it) }
                }
                LibraryStore.keepPlaying(playing)
            }
        })
    }

    private inner class Controls : MediaSession.Callback {
        override fun onConnect(session: MediaSession, controller: MediaSession.ControllerInfo): MediaSession.ConnectionResult {
            if (controller.uid == Process.myUid()) return super.onConnect(session, controller)
            if (!controller.isTrusted) return MediaSession.ConnectionResult.reject()
            val transport = MediaSession.ConnectionResult.DEFAULT_PLAYER_COMMANDS.buildUpon()
                .remove(Player.COMMAND_CHANGE_MEDIA_ITEMS)
                .remove(Player.COMMAND_SET_MEDIA_ITEM)
                .build()
            return MediaSession.ConnectionResult.AcceptedResultBuilder(session, controller)
                .setAvailablePlayerCommands(transport).build()
        }

        override fun onSetMediaItems(
            session: MediaSession, controller: MediaSession.ControllerInfo, mediaItems: List<MediaItem>,
            startIndex: Int, startPositionMs: Long
        ): ListenableFuture<MediaSession.MediaItemsWithStartPosition> = Futures.submit(Callable {
            require(controller.uid == Process.myUid())
            val (queue, index) = resolvePlaylist(files, mediaItems.single().mediaId)
            MediaSession.MediaItemsWithStartPosition(queue, index, startPositionMs.coerceAtLeast(0L))
        }, disk)

        override fun onAddMediaItems(
            session: MediaSession, controller: MediaSession.ControllerInfo, mediaItems: List<MediaItem>
        ): ListenableFuture<List<MediaItem>> = Futures.immediateFailedFuture(UnsupportedOperationException())
    }

    override fun onGetSession(controllerInfo: MediaSession.ControllerInfo) = session

    override fun onDestroy() {
        running = false
        if (::session.isInitialized) {
            session.player.release()
            session.release()
        }
        LibraryStore.keepPlaying(emptySet())
        disk.shutdownNow()
        super.onDestroy()
    }
}
