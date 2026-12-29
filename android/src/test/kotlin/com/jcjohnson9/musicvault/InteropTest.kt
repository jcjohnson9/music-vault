package com.jcjohnson9.musicvault

import android.util.Base64
import java.io.File
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket
import java.net.SocketAddress
import java.nio.ByteBuffer
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLException
import kotlin.math.sqrt
import org.junit.Assert.*
import org.junit.Assume.assumeTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** Real QR decoder, pinned TLS client, production Python sender and on-disk
 * receiver. Socket routing is the only substituted Android network feature. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class InteropTest {
    @get:Rule val temp = TemporaryFolder()

    private fun localOnly() = object : Socket() {
        override fun connect(endpoint: SocketAddress, timeout: Int) {
            val target = endpoint as InetSocketAddress
            require(target.address.hostAddress == "192.168.251.201")
            super.connect(InetSocketAddress(InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1)), target.port), timeout)
        }
    }

    @Test fun actualQrToPrivateOfflineFiles() {
        val python = System.getenv("MV_ANDROID_INTEROP")
        assumeTrue(!python.isNullOrBlank())
        val script = File("../tools/dev/phone_interop.py").canonicalFile
        require(script.isFile && File(python!!).isFile)
        val child = ProcessBuilder(python, "-B", script.path, "--synthetic-pipe")
            .redirectError(ProcessBuilder.Redirect.INHERIT).start()
        try {
            val frame = child.inputStream.bufferedReader().readLine() ?: error("No synthetic code")
            val raw = Base64.decode(frame, Base64.NO_WRAP)
            val n = sqrt(raw.size.toDouble()).toInt()
            val invite = requireNotNull(scanLuma(raw, n, n))
            val originalPin = invite.pin.clone()
            invite.pin.fill(0)
            Pairing(invite) { localOnly() }.use { invalid ->
                assertThrows(SSLException::class.java) { invalid.preview() }
            }
            originalPin.copyInto(invite.pin)
            val dir = temp.newFolder("private")
            val store = LibraryStore(dir)
            Pairing(invite) { localOnly() }.use { session ->
                val batch = session.preview()
                assertEquals(listOf("Morning", "Evening · 日"), batch.lists.map { it.name })
                assertEquals(2, batch.tracks.size)
                assertEquals(3, batch.blobs.size)
                val review = store.review(batch)
                assertTrue(review.fits)
                assertEquals(0, review.reused)
                var received = 0L
                store.save(review, session, session::check) { received = it }
                assertEquals(review.required, received)
                session.acknowledge()
            }
            assertTrue(child.waitFor(12, TimeUnit.SECONDS))
            assertEquals(0, child.exitValue())
            val offline = LibraryStore(dir)
            val saved = offline.read()
            assertEquals(3, saved.files.size)
            assertEquals(listOf("Synthetic 2", "Synthetic 1"), saved.shelves[1].songs.map { it.title })
            assertEquals(0L, offline.review(saved.selections.single()).required)
            saved.files.forEach { hash -> assertEquals(hash, offline.file(hash).readBytes().sha()) }
            val (items, index) = resolvePlaylist(offline, saved.shelves[1].itemId(1))
            assertEquals(1, index)
            assertEquals(2, items.size)
            assertTrue(items.all { it.localConfiguration!!.uri.scheme == "file" })
            assertEquals("Ω", items[0].mediaMetadata.albumTitle)
        } finally {
            if (child.isAlive) child.destroy()
        }
    }

    @Test fun cameraOffsetsPixelStrideAndPadding() {
        val padded = ByteBuffer.wrap(byteArrayOf(0, 1, 0, 2, 0, 0, 3, 0, 4))
        padded.position(1)
        assertArrayEquals(byteArrayOf(1, 2, 3, 4), luminance(padded, 2, 2, 5, 2))
        assertNull(scanLuma(ByteArray(10000), 100, 100))
    }

    @Test fun onlyRealShelfItemsResolveToAppFiles() {
        val store = LibraryStore(temp.root)
        val shelf = store.send(synthetic()).shelves.first()
        val reference = shelf.itemId(0)
        val (items, index) = resolvePlaylist(store, reference)
        assertEquals(0, index)
        assertEquals(2, items.size)
        assertEquals("After glow", items[0].mediaMetadata.title)
        for (input in listOf("https://example.invalid/audio", "../media", reference + "b", reference + ":0")) {
            assertThrows(Exception::class.java) { resolvePlaylist(store, input) }
        }
        store.send(synthetic(salt = 1))
        assertThrows(Exception::class.java) { resolvePlaylist(store, reference) }
    }
}
