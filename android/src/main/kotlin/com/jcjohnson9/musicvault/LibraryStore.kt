package com.jcjohnson9.musicvault

import android.content.Context
import java.io.File
import java.io.FileOutputStream
import java.io.InputStream
import java.nio.file.Files
import java.nio.file.LinkOption
import java.nio.file.StandardCopyOption
import java.nio.file.attribute.BasicFileAttributes
import java.nio.file.attribute.FileTime
import java.security.MessageDigest

internal fun ByteArray.hex(): String {
    val digits = "0123456789abcdef"
    return buildString(size * 2) {
        for (byte in this@hex) {
            append(digits[(byte.toInt() ushr 4) and 15])
            append(digits[byte.toInt() and 15])
        }
    }
}

internal fun interface TransferSource {
    fun request(hash: String, length: Long): InputStream
}

internal data class Review(
    val selection: Selection, val changed: Int, val required: Long, val reused: Int, val free: Long,
    val checked: Map<String, Stamp>, val prior: Catalog
) {
    val fits: Boolean get() = required + LibraryStore.RESERVE <= free
}

/** In-memory only, scoped to this review. A later sync always rechecks the
 * bytes. Without reliable file identity we rehash before commit as well. */
internal data class Stamp(val identity: Any, val modified: FileTime, val length: Long)

/** App-private, non-backed-up storage. A single writer stages files by
 * digest. Readers see the old complete catalog or a verified new one. */
internal class LibraryStore(private val root: File) {
    constructor(context: Context) : this(File(context.noBackupFilesDir, "library"))

    companion object {
        const val RESERVE = 40L * 1024 * 1024
        private val writer = Any()
        @Volatile private var activeMedia: Set<String> = emptySet()
        fun keepPlaying(ids: Set<String>) { activeMedia = ids }
    }

    private val objects = File(root, "objects")
    private val index = File(root, "library.json")
    private val partial = File(root, "incoming.part")

    fun file(digest: String): File {
        require(digest.matches(DIGEST))
        return File(objects, digest)
    }

    fun read(): Catalog {
        if (!index.exists()) return Catalog()
        return try {
            require(index.isFile && index.length() in 1..MAX_CATALOG.toLong())
            index.inputStream().buffered().use { CatalogCodec.read(it) }
        } catch (_: Exception) {
            throw TransferError("Couldn’t open your offline library. It hasn’t been replaced.")
        }
    }

    private fun prepare() {
        if (!objects.isDirectory && !objects.mkdirs()) throw TransferError("Check phone storage and try again.")
    }

    private fun stamp(key: String): Stamp? = runCatching {
        val attributes = Files.readAttributes(file(key).toPath(), BasicFileAttributes::class.java,
            LinkOption.NOFOLLOW_LINKS)
        if (!attributes.isRegularFile) return null
        Stamp(attributes.fileKey() ?: return null, attributes.lastModifiedTime(), attributes.size())
    }.getOrNull()

    private fun available(key: String, blob: Blob, check: () -> Unit): Boolean {
        val current = file(key)
        if (!current.isFile || current.length() != blob.size) return false
        return current.inputStream().use { verify(it, key, blob.size, check, null) {} }
    }

    fun review(selection: Selection, check: () -> Unit = {},
               progress: (Int, Int) -> Unit = { _, _ -> }): Review = synchronized(writer) {
        prepare()
        val previous = read()
        val retained = previous.shelves.filter { it.library == selection.library }.map { it.playlist.id }.toSet()
        var required = 0L
        var reused = 0
        val checked = mutableMapOf<String, Stamp>()
        var count = 0
        for ((key, item) in selection.blobs) {
            check()
            val before = stamp(key)
            if (available(key, item, check)) {
                reused++
                if (before != null && before == stamp(key)) checked[key] = before
            } else required += item.size
            progress(++count, selection.blobs.size)
        }
        Review(selection, selection.lists.count { it.id in retained }, required, reused,
            root.usableSpace, checked, previous)
    }

    fun save(review: Review, source: TransferSource, check: () -> Unit, progress: (Long) -> Unit): Catalog =
        synchronized(writer) {
            check()
            prepare()
            val previous = read()
            if (review.prior != previous) throw TransferError("Your library changed. Review this selection again.")
            val next = previous.withSelection(review.selection)
            var received = 0L
            try {
                for ((key, item) in review.selection.blobs) {
                    check()
                    val verified = review.checked[key]
                    if (verified != null && stamp(key) == verified) continue
                    if (available(key, item, check)) continue
                    if (verified != null) throw TransferError("A saved file changed. Review the transfer again.")
                    if (item.size + RESERVE > root.usableSpace) {
                        throw TransferError("Not enough space. Free more storage and sync again.")
                    }
                    val input = source.request(key, item.size)
                    val ok = FileOutputStream(partial).use { output ->
                        val valid = verify(input, key, item.size, check, output) { n ->
                            received += n
                            progress(received)
                        }
                        if (valid) output.fd.sync()
                        valid
                    }
                    if (!ok) throw TransferError("A file didn’t match the PC. Start a new sync; your playlists are safe.")
                    check()
                    move(partial, file(key))
                }
                check()
                commit(next, check)
                next
            } finally {
                partial.delete()
            }
        }

    fun remove(shelf: Shelf): Catalog = synchronized(writer) {
        val current = read()
        if (current.shelves.none { it == shelf }) {
            throw TransferError("This playlist changed. Reopen it and try again.")
        }
        current.removing(shelf.library, setOf(shelf.playlist.id)).also { commit(it) {} }
    }

    fun unusedBytes(): Long = synchronized(writer) {
        val used = read().files + activeMedia
        partial.length() + (objects.listFiles()?.filter {
            it.isFile && it.name.matches(DIGEST) && it.name !in used
        }?.sumOf { it.length() } ?: 0L)
    }

    fun clearUnused() = synchronized(writer) {
        prepare()
        collect(read())
        partial.delete()
    }

    private fun verify(
        source: InputStream, expected: String, size: Long, check: () -> Unit,
        output: FileOutputStream?, progress: (Long) -> Unit
    ): Boolean {
        val buffer = ByteArray(128 * 1024)
        val digest = MessageDigest.getInstance("SHA-256")
        var left = size
        while (left > 0) {
            check()
            val read = source.read(buffer, 0, minOf(buffer.size.toLong(), left).toInt())
            if (read <= 0) return false
            digest.update(buffer, 0, read)
            output?.write(buffer, 0, read)
            progress(read.toLong())
            left -= read
        }
        return digest.digest().hex() == expected
    }

    private fun move(from: File, to: File) {
        Files.move(from.toPath(), to.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    }

    private fun commit(next: Catalog, check: () -> Unit) {
        val temp = File(root, "library.new")
        try {
            FileOutputStream(temp).use { stream ->
                CatalogCodec.write(next, stream)
                stream.fd.sync()
            }
            if (temp.length() > MAX_CATALOG || next.shelves.size > 500) {
                throw TransferError("This library is too large. Remove some offline playlists first.")
            }
            check()
            move(temp, index)
            collect(next)
        } finally {
            temp.delete()
        }
    }

    private fun collect(catalog: Catalog) {
        val used = catalog.files + activeMedia
        objects.listFiles()?.forEach {
            if (it.name.matches(DIGEST) && it.name !in used) it.delete()
        }
    }
}
