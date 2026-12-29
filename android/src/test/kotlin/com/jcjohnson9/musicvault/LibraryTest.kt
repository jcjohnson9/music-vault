package com.jcjohnson9.musicvault

import java.io.ByteArrayInputStream
import java.io.File
import java.io.IOException
import java.io.InterruptedIOException
import java.security.MessageDigest
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

internal fun ByteArray.sha() = MessageDigest.getInstance("SHA-256").digest(this).hex()

internal fun synthetic(title: String = "Velvet room", salt: Int = 0): Pair<Selection, Map<String, ByteArray>> {
    val signal = ByteArray(270000) { (it + salt).toByte() }
    val art = ByteArray(320) { it.toByte() }
    val a = signal.sha()
    val b = art.sha()
    return Selection(
        "a".repeat(32),
        listOf(Playlist("s7", "Night drive", listOf("2", "1"), 0), Playlist("p2", "Sunday", listOf("1"), 0)),
        mapOf("1" to Track(title, "Synthetic", "Test pressing", 85000, a, b),
              "2" to Track("After glow", "Studio", "", 192000, a, null)),
        mapOf(a to Blob("audio", "wav", signal.size.toLong()), b to Blob("art", "png", art.size.toLong()))
    ) to mapOf(a to signal, b to art)
}

internal fun LibraryStore.send(fixture: Pair<Selection, Map<String, ByteArray>>) =
    save(review(fixture.first), TransferSource { hash, _ -> fixture.second.getValue(hash).inputStream() }, {}, {})

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class LibraryTest {
    @get:Rule val temp = TemporaryFolder()
    private val root get() = File(temp.root, "app")
    private val store get() = LibraryStore(root)

    @Test fun repeatTransfersReconcileByLibraryAndStableListIdOnly() {
        val first = synthetic()
        assertEquals(270320L, store.review(first.first).required)
        assertEquals(2, store.send(first).shelves.size)
        val again = store.review(first.first)
        assertEquals(2, again.changed)
        assertEquals(2, again.reused)
        assertEquals(0L, again.required)
        store.save(again, TransferSource { _, _ -> error("requested duplicate") }, {}, {})
        val before = store.read()
        assertEquals(listOf("After glow", "Velvet room"), before.shelves.first().songs.map { it.title })
        val second = synthetic("Revised", 1)
        val onTheGo = second.first.without(setOf("p2"))!!
        assertEquals(270000L, store.review(onTheGo).required)
        store.send(onTheGo to second.second)
        assertEquals(listOf("Revised", "Velvet room"), store.read().shelves.map { it.songs.last().title })
        store.send(onTheGo.copy(library = "b".repeat(32)) to second.second)
        assertEquals(3, store.read().shelves.size)
        assertEquals(3, store.read().files.size)
        assertThrows(TransferError::class.java) { store.remove(before.shelves.first()) }
    }

    @Test fun failedAndCancelledImportsDoNotReplaceCurrentLibrary() {
        val first = store.send(synthetic())
        val second = synthetic("Revised", 1)
        val review = store.review(second.first)
        for (problem in listOf(ByteArray(270000), ByteArray(18))) {
            assertThrows(TransferError::class.java) {
                store.save(review, TransferSource { _, _ -> problem.inputStream() }, {}, {})
            }
            assertEquals(first, store.read())
        }
        var cancel = false
        assertThrows(InterruptedIOException::class.java) {
            store.save(review, TransferSource { id, _ -> second.second.getValue(id).inputStream() },
                { if (cancel) throw InterruptedIOException() }, { cancel = true })
        }
        assertEquals(first, store.read())
        assertFalse(File(root, "incoming.part").exists())
        assertEquals(2, File(root, "objects").listFiles()!!.size)
    }

    @Test fun missingOrCorruptedBytesAreNotCountedAsReused() {
        val fixture = synthetic()
        store.send(fixture)
        val audio = fixture.first.tracks.getValue("1").audio
        store.file(audio).writeBytes(ByteArray(270000))
        assertEquals(270000L, store.review(fixture.first).required)
        store.send(fixture)
        assertEquals(audio, store.file(audio).readBytes().sha())
        val first = store.read().shelves.first()
        val only = store.remove(first)
        assertEquals(2, only.files.size)
        assertTrue(store.file(audio).exists())
        store.remove(only.shelves.single())
        assertTrue(store.read().shelves.isEmpty())
        assertFalse(store.file(audio).exists())
    }

    @Test fun approvalIsBoundToReviewedLibraryAndCannotReplaceANewerImport() {
        val old = synthetic()
        store.send(old)
        val approved = store.review(old.first)
        val latest = store.send(synthetic("Updated"))
        assertThrows(TransferError::class.java) {
            store.save(approved, TransferSource { _, _ -> error("must not request") }, {}, {})
        }
        assertEquals(latest, store.read())
    }

    @Test fun cachedBytesAreScopedToOneReviewAndDeletionInvalidatesThatReview() {
        val old = synthetic()
        store.send(old)
        val approved = store.review(old.first)
        val audio = old.first.tracks.getValue("1").audio
        assertTrue(store.file(audio).delete())
        if (audio in approved.checked) {
            assertThrows(TransferError::class.java) {
                store.save(approved, TransferSource { _, _ -> error("must review again") }, {}, {})
            }
        }
        assertEquals(270000L, store.review(old.first).required)
        assertEquals(2, store.send(old).shelves.size)
    }

    @Test fun clearUnusedNeverDiscardsReferencedOrCurrentlyPlayingFiles() {
        val catalog = store.send(synthetic())
        val orphans = listOf("9".repeat(64), "8".repeat(64))
        orphans.forEach { store.file(it).writeBytes(ByteArray(420)) }
        try {
            LibraryStore.keepPlaying(setOf(orphans.first()))
            assertEquals(420L, store.unusedBytes())
            store.clearUnused()
            assertEquals(0L, store.unusedBytes())
            assertTrue(store.file(orphans.first()).isFile)
            assertFalse(store.file(orphans.last()).exists())
        } finally {
            LibraryStore.keepPlaying(emptySet())
        }
        store.clearUnused()
        assertFalse(store.file(orphans.first()).exists())
        assertTrue(catalog.files.all { store.file(it).isFile })
    }

    @Test fun corruptedCatalogFailsClosed() {
        val fixture = synthetic()
        val initial = store.send(fixture)
        File(root, "library.json").writeText("[{}]")
        assertThrows(TransferError::class.java) { store.review(fixture.first) }
        assertThrows(TransferError::class.java) { store.clearUnused() }
        assertTrue(initial.files.all { store.file(it).isFile })
    }

    @Test fun strictWireSchemaRejectsMalformedOrOverbroadManifests() {
        val fixture = synthetic()
        store.send(fixture)
        val json = File(root, "library.json").readText().drop(1).dropLast(1)
        assertEquals(fixture.first, CatalogCodec.decode(json.toByteArray()))
        val audio = fixture.first.tracks.getValue("1").audio
        for (bad in listOf(
            json.replace("\"version\":1", "\"version\":2"),
            json.replace("\"version\":1", "\"version\":1,\"version\":1"),
            json.replace("\"version\":1", "\"version\":1,\"url\":\"external\""),
            json.replace("270000", "2147483649"),
            json.replace("270000", "\"270000\""),
            json.replace(audio, "../a.wav"),
            json.replace("wav", "apk"),
            json.replace("s7", "p2"),
            json.replace("[\"2\",\"1\"]", "[\"1\",\"1\"]"),
            json.replace("[\"2\",\"1\"]", "[\"2\",\"3\"]"),
            json + "[]", "", "{}"
        )) {
            assertNotEquals(bad, json)
            assertThrows(Exception::class.java) { CatalogCodec.decode(bad.toByteArray()) }
        }
        assertThrows(IllegalArgumentException::class.java) { store.file("../../elsewhere") }
    }

    @Test fun invitesAcceptOnlyExactPrivateIpv4AndFraming() {
        val suffix = ":55110:" + "4b".repeat(32) + ":" + "b".repeat(43)
        for (host in listOf("192.168.1.22", "172.16.0.1", "10.4.0.5")) {
            val invite = Invitation.parse("mv1:" + host + suffix)
            assertEquals(host, invite.address.hostAddress)
            assertEquals(32, invite.pin.size)
            assertFalse(invite.toString().contains(invite.capability))
        }
        for (host in listOf("example.org", "10.1.2.3:99", "127.0.0.1", "8.8.8.8", "10.0.01.1", "169.254.0.5", "172.32.1.2")) {
            assertThrows(IllegalArgumentException::class.java) { Invitation.parse("mv1:" + host + suffix) }
        }
        assertEquals(123L, readLength("MV1 123\nabc".byteInputStream()))
        for (header in listOf("MV1 10", "MV1 -1\n", "MV1 012\n", "HTTP 200\n", "MV1 21474836480\n")) {
            assertThrows(IOException::class.java) { readLength(ByteArrayInputStream(header.toByteArray())) }
        }
    }
}
