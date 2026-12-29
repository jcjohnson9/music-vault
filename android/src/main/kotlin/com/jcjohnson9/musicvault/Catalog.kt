package com.jcjohnson9.musicvault

import android.util.JsonReader
import android.util.JsonToken
import android.util.JsonWriter
import java.io.InputStream
import java.io.OutputStream
import java.nio.charset.CodingErrorAction

internal const val MAX_MANIFEST = 8 * 1024 * 1024
internal const val MAX_CATALOG = 32 * 1024 * 1024
internal const val MAX_ITEMS = 50_000
internal val DIGEST = Regex("[a-f0-9]{64}")

internal class TransferError(val messageForUser: String) : Exception(messageForUser)

internal data class Blob(val kind: String, val format: String, val size: Long)
internal data class Track(
    val title: String, val artist: String, val album: String, val durationMs: Long,
    val audio: String, val art: String?
)
internal data class Playlist(val id: String, val name: String, val order: List<String>, val skipped: Int)

/** Different imports can share the same bytes without silently updating
 * the metadata of a playlist the listener didn't choose to sync. */
internal data class Selection(
    val library: String,
    val lists: List<Playlist>,
    val tracks: Map<String, Track>,
    val blobs: Map<String, Blob>
) {
    fun without(replaced: Set<String>): Selection? {
        val keep = lists.filterNot { it.id in replaced }
        if (keep.isEmpty()) return null
        if (keep.size == lists.size) return this
        val keys = keep.flatMap { it.order }.toSet()
        val kept = tracks.filterKeys(keys::contains)
        val used = kept.values.flatMap { listOfNotNull(it.audio, it.art) }.toSet()
        return Selection(library, keep, kept, blobs.filterKeys(used::contains))
    }
}

internal data class Shelf(val library: String, val playlist: Playlist, val songs: List<Track>) {
    val key get() = library + ":" + playlist.id
}

internal data class Catalog(val selections: List<Selection> = emptyList()) {
    val shelves by lazy {
        selections.flatMap { batch ->
            batch.lists.map { list ->
                Shelf(batch.library, list, list.order.map(batch.tracks::getValue))
            }
        }
    }

    val files by lazy { selections.flatMap { it.blobs.keys }.toSet() }

    fun removing(library: String, replaced: Set<String>) = Catalog(selections.mapNotNull {
        if (it.library == library) it.without(replaced) else it
    })

    fun withSelection(selection: Selection): Catalog {
        val previous = removing(selection.library, selection.lists.map { it.id }.toSet())
        return Catalog(listOf(selection) + previous.selections)
    }
}

/** The on-disk and wire schemas share invariants. No dynamic URIs or file
 * names, unknown fields, implicit type coercion or unreferenced objects. */
internal object CatalogCodec {
    private val number = Regex("[1-9][0-9]{0,18}")
    private val playlistKey = Regex("[ps][1-9][0-9]{0,18}")
    private val libraryId = Regex("[0-9a-f]{32}")
    private val audio = setOf("mp3", "m4a", "flac", "wav", "ogg", "opus", "aac", "webm")
    private val art = setOf("png", "jpg", "webp")

    private fun reader(input: InputStream) = JsonReader(
        java.io.InputStreamReader(input, Charsets.UTF_8.newDecoder()
            .onMalformedInput(CodingErrorAction.REPORT).onUnmappableCharacter(CodingErrorAction.REPORT))
    )

    private inline fun JsonReader.fields(vararg names: String, read: (String) -> Unit) {
        val missing = names.toMutableSet()
        beginObject()
        while (hasNext()) {
            val name = nextName()
            require(missing.remove(name))
            read(name)
        }
        endObject()
        require(missing.isEmpty())
    }

    private inline fun <T> JsonReader.array(max: Int, read: () -> T): List<T> {
        beginArray()
        val result = mutableListOf<T>()
        while (hasNext()) {
            require(result.size < max)
            result.add(read())
        }
        endArray()
        return result
    }

    private inline fun <T> JsonReader.map(max: Int, keyShape: Regex, read: () -> T): Map<String, T> {
        beginObject()
        val result = linkedMapOf<String, T>()
        while (hasNext()) {
            val key = nextName()
            require(result.size < max && key.matches(keyShape) && key !in result)
            result[key] = read()
        }
        endObject()
        return result
    }

    private fun JsonReader.count(max: Long): Long {
        require(peek() == JsonToken.NUMBER)
        val value = nextString()
        require(value == "0" || value.matches(number))
        return value.toLong().also { require(it <= max) }
    }

    private fun JsonReader.text(shape: Regex? = null): String {
        require(peek() == JsonToken.STRING)
        val value = nextString()
        require(value.length <= 512 && value.none { it.isISOControl() })
        require(shape == null || value.matches(shape))
        return value
    }

    private fun JsonReader.track(): Track {
        var title = ""
        var artist = ""
        var album = ""
        var length = 0L
        var song = ""
        var cover: String? = null
        fields("title", "artist", "album", "duration_ms", "audio", "art") {
            when (it) {
                "title" -> title = text()
                "artist" -> artist = text()
                "album" -> album = text()
                "duration_ms" -> length = count(604_800_000)
                "audio" -> song = text(DIGEST)
                "art" -> if (peek() == JsonToken.NULL) nextNull() else cover = text(DIGEST)
            }
        }
        require(title.isNotBlank())
        return Track(title, artist, album, length, song, cover)
    }

    private fun JsonReader.blob(): Blob {
        var kind = ""
        var format = ""
        var size = 0L
        fields("kind", "format", "size") {
            when (it) {
                "kind" -> kind = text()
                "format" -> format = text()
                "size" -> size = count(2_147_483_648L)
            }
        }
        require(size >= 12)
        require(kind == "audio" && format in audio ||
            kind == "art" && format in art && size <= 16L * 1024 * 1024)
        return Blob(kind, format, size)
    }

    private fun JsonReader.playlist(): Playlist {
        var key = ""
        var name = ""
        var skipped = 0
        var order = emptyList<String>()
        fields("id", "name", "skipped", "tracks") {
            when (it) {
                "id" -> key = text(playlistKey)
                "name" -> name = text()
                "skipped" -> skipped = count(MAX_ITEMS.toLong()).toInt()
                "tracks" -> order = array(10_000) { text(number) }
            }
        }
        require(name.isNotBlank() && order.isNotEmpty() && order.distinct().size == order.size)
        return Playlist(key, name, order, skipped)
    }

    private fun JsonReader.selection(): Selection {
        var library = ""
        var lists = emptyList<Playlist>()
        var tracks = emptyMap<String, Track>()
        var blobs = emptyMap<String, Blob>()
        var entries = 0
        fields("version", "library", "playlists", "tracks", "blobs") {
            when (it) {
                "version" -> require(count(1) == 1L)
                "library" -> library = text(libraryId)
                "playlists" -> lists = array(100) {
                    playlist().also { list ->
                        entries += list.order.size + list.skipped
                        require(entries <= MAX_ITEMS)
                    }
                }
                "tracks" -> tracks = map(10_000, number) { track() }
                "blobs" -> blobs = map(20_000, DIGEST) { blob() }
            }
        }
        require(lists.isNotEmpty() && lists.distinctBy { it.id }.size == lists.size)
        require(lists.flatMap { it.order }.toSet() == tracks.keys)
        val used = mutableSetOf<String>()
        tracks.values.forEach { song ->
            require(blobs[song.audio]?.kind == "audio")
            used.add(song.audio)
            song.art?.let {
                require(blobs[it]?.kind == "art")
                used.add(it)
            }
        }
        require(used == blobs.keys)
        return Selection(library, lists, tracks, blobs)
    }

    fun decode(bytes: ByteArray): Selection {
        require(bytes.size in 1..MAX_MANIFEST)
        return reader(bytes.inputStream()).use { json ->
            val result = json.selection()
            require(json.peek() == JsonToken.END_DOCUMENT)
            result
        }
    }

    fun read(input: InputStream): Catalog = reader(input).use { json ->
        val result = Catalog(json.array(500) { json.selection() })
        require(json.peek() == JsonToken.END_DOCUMENT)
        require(result.shelves.distinctBy { it.key }.size == result.shelves.size)
        result
    }

    fun write(catalog: Catalog, output: OutputStream) {
        require(catalog.selections.size <= 500)
        val json = JsonWriter(output.writer(Charsets.UTF_8))
        json.beginArray()
        for (batch in catalog.selections) {
            json.beginObject().name("version").value(1L).name("library").value(batch.library)
            json.name("playlists").beginArray()
            for (list in batch.lists) {
                json.beginObject().name("name").value(list.name).name("id").value(list.id)
                json.name("skipped").value(list.skipped.toLong()).name("tracks").beginArray()
                list.order.forEach { json.value(it) }
                json.endArray().endObject()
            }
            json.endArray().name("tracks").beginObject()
            batch.tracks.forEach { (id, song) ->
                json.name(id).beginObject().name("title").value(song.title)
                    .name("artist").value(song.artist).name("album").value(song.album)
                    .name("audio").value(song.audio).name("art").value(song.art)
                    .name("duration_ms").value(song.durationMs).endObject()
            }
            json.endObject().name("blobs").beginObject()
            batch.blobs.forEach { (id, file) ->
                json.name(id).beginObject().name("kind").value(file.kind)
                    .name("size").value(file.size).name("format").value(file.format).endObject()
            }
            json.endObject().endObject()
        }
        json.endArray()
        json.flush()
    }
}
