package com.jcjohnson9.musicvault

import android.Manifest
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.view.Gravity
import android.view.WindowManager
import android.widget.LinearLayout
import android.widget.ProgressBar
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import java.util.concurrent.Executors
import javax.net.ssl.SSLException

/** A short foreground-only session. We never save the invitation, store device
 * credentials or keep using the camera after a scan or leaving this screen. */
class TransferActivity : ComponentActivity() {
    private val disk = Executors.newSingleThreadExecutor()
    private val files by lazy { LibraryStore(this) }
    private lateinit var body: LinearLayout
    private var scanner: ScanCode? = null
    private var pair: Pairing? = null
    private var generation = 0
    private var finishedSaving = false
    private val permissions = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
        if (needed().all(::granted)) scan() else {
            failed("Allow camera access to scan the code and local network access to reach your PC. Offline playback needs neither.")
        }
    }

    private fun needed() = buildList {
        add(Manifest.permission.CAMERA)
        if (Build.VERSION.SDK_INT >= 37) add(Manifest.permission.ACCESS_LOCAL_NETWORK)
    }

    private fun granted(name: String) = checkSelfPermission(name) == PackageManager.PERMISSION_GRANTED

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        body = canvas()
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() = leave()
        })
        intro()
    }

    private fun leave() {
        cancel()
        finish()
    }

    private fun screen(heading: String): LinearLayout {
        body.removeAllViews()
        val top = body.put(row()).apply { inset(8, 8, 20, 8) }
        top.put(iconButton("Back to library", R.drawable.ic_close) { leave() }, dp(48), dp(48))
        top.put(eyebrow("Sync from PC").apply { gravity = Gravity.CENTER }, 0, FIT, 1f)
        top.gap(36)
        val content = column().apply { inset(23, 16, 23, 30) }
        body.put(scroll(content), MATCH, 0, 1f)
        content.put(label(heading, 30))
        content.gap(14)
        return content
    }

    private fun intro() {
        val page = screen("Bring a playlist")
        page.put(label("Connect both devices to the same home Wi-Fi. Your PC can also use Ethernet on that network.", 16, Room.muted))
        page.gap(26)
        fun step(number: String, title: String, copy: String) {
            val line = page.put(row())
            line.gravity = Gravity.TOP
            line.put(label(number, 15, Room.mint, true).apply {
                background = shape(Room.groove, 17)
                gravity = Gravity.CENTER
            }, dp(34), dp(34))
            line.gap(15)
            val info = line.put(column(), 0, FIT, 1f)
            info.put(label(title, 17, strong = true))
            info.gap(6)
            info.put(label(copy, 15, Room.muted))
            page.gap(22)
        }
        step("1", "Open Music Vault on your PC", "Choose Sync Center → Send to Android.")
        step("2", "Choose your playlists", "Review the selection, then choose Show pairing code.")
        step("3", "Scan here", "Keep the PC window open. You’ll review the size before anything is copied.")
        page.gap(6)
        page.put(button("Scan pairing code", icon = R.drawable.ic_qr) {
            val ask = needed().filterNot(::granted)
            if (ask.isEmpty()) scan() else permissions.launch(ask.toTypedArray())
        })
        page.gap(14)
        page.put(label("The camera reads the code on this phone. No photos are saved.", 13, Room.muted))
        page.gap(18)
        page.put(label("Open source notices", 13, Room.mint, true).apply {
            gravity = Gravity.CENTER
            minimumHeight = dp(48)
            isFocusable = true
            background = ripple()
            setOnClickListener {
                val notices = assets.open("NOTICES.txt").bufferedReader().use { it.readText() }
                android.app.AlertDialog.Builder(this@TransferActivity)
                    .setTitle("Music Vault  ·  Android preview")
                    .setMessage(notices)
                    .setPositiveButton("Done", null).show()
            }
        })
        val ticket = generation
        disk.execute {
            val unused = runCatching { files.unusedBytes() }.getOrDefault(0L)
            if (unused > 0) post(ticket) {
                page.gap(20)
                page.put(button("Clear unused files  ·  " + bytesAmount(unused), false) {
                    android.app.AlertDialog.Builder(this)
                        .setTitle("Clear unused files?")
                        .setMessage("Remove leftover transfers from this phone. Saved playlists, current playback and your PC won’t change.")
                        .setNegativeButton("Cancel", null)
                        .setPositiveButton("Clear") { _, _ -> clearUnused(ticket) }.show()
                })
            }
        }
    }

    private fun clearUnused(ticket: Int) {
        if (generation != ticket) return
        val request = ++generation
        screen("Clearing unused files…")
        disk.execute {
            val result = runCatching { files.clearUnused() }
            post(request) {
                if (result.isSuccess) intro() else failed("Couldn’t clear unused files. Check phone storage.")
            }
        }
    }

    private fun scan() {
        if (isFinishing || isDestroyed) return
        val page = screen("Point at the PC code")
        page.put(label("Only scan the code from your own Music Vault window. Keep the whole square in view.", 16, Room.muted))
        page.gap(22)
        try {
            val current = ScanCode(this, this) { invitation ->
                stopCamera()
                if (invitation == null) {
                    failed("Can’t use the camera. Check camera access and close other camera apps.")
                } else preview(invitation)
            }
            scanner = current
            page.put(current.view, MATCH, dp(minOf(360, resources.configuration.screenWidthDp - 46)))
            page.gap(12)
            page.put(label("Can’t scan? Increase the PC screen brightness or move back a little.", 14, Room.muted))
        } catch (_: Exception) {
            failed("Can’t open the camera. Check access and try again.")
        }
    }

    private fun stopCamera() {
        scanner?.stop()
        scanner = null
    }

    private fun preview(invitation: Invitation) {
        val ticket = ++generation
        val page = screen("Checking selection…")
        val note = page.put(label("Connecting privately and checking which files are already on your phone.", 16, Room.muted))
        page.gap(22)
        page.put(ProgressBar(this), dp(42), dp(42), center = true)
        page.gap(22)
        page.put(button("Cancel", false) { leave() })
        val link = try {
            Pairing(invitation) { address -> wifiSocket(applicationContext, address) }
        } catch (_: Exception) {
            failed("This device couldn’t open a private connection.")
            return
        }
        pair = link
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        disk.execute {
            try {
                val selection = link.preview()
                var last = 0L
                val review = files.review(selection, link::check) { count, total ->
                    val now = SystemClock.elapsedRealtime()
                    if (now - last >= 200) {
                        last = now
                        post(ticket) { note.text = "Checking saved files  ·  $count of $total" }
                    }
                }
                post(ticket) { showReview(link, review) }
            } catch (error: Exception) {
                link.close()
                post(ticket) { failed(explain(error)) }
            }
        }
    }

    private fun post(ticket: Int, action: () -> Unit) {
        runOnUiThread { if (generation == ticket && !isFinishing && !isDestroyed) action() }
    }

    private fun showReview(link: Pairing, review: Review) {
        val lists = review.selection.lists
        val page = screen(quantity(lists.size, "playlist"))
        val summary = page.put(column()).apply {
            inset(18, 18)
            background = shape(Room.groove, 16)
        }
        summary.put(eyebrow(if (review.required == 0L) "Already on this phone" else "To copy"))
        summary.gap(6)
        summary.put(label(bytesAmount(review.required), 30))
        summary.gap(6)
        summary.put(label(bytesAmount(review.free) + " free   ·   " +
            quantity(review.reused, "file") + " reusable", 14, Room.muted))
        page.gap(22)
        lists.forEach { list ->
            page.put(label(list.name, 17, strong = true, lines = 3))
            page.gap(5)
            val kind = if (list.id.startsWith("s")) "Source" else "Playlist"
            page.put(label(kind + "   ·   " + quantity(list.order.size, "song"), 14, Room.muted))
            if (list.skipped > 0) {
                page.put(label(quantity(list.skipped, "song") + " hidden or unavailable on the PC", 14, Room.warm))
            }
            page.gap(15)
        }
        if (review.changed > 0) {
            page.put(label("Updates " + quantity(review.changed, "playlist") +
                " on this phone. Songs no longer included leave those playlists. Other playlists won’t change.", 15, Room.warm))
            page.gap(14)
        }
        page.put(label("Original files, with embedded tags. Keep this screen open until saving finishes.", 14, Room.muted))
        page.gap(18)
        if (review.fits) page.put(button("Save offline", icon = R.drawable.ic_download) { save(link, review) })
        else page.put(label("Free more space on your phone before syncing.", 16, Room.rose))
        page.gap(10)
        page.put(button("Cancel", false) { leave() })
    }

    private fun save(link: Pairing, review: Review) {
        val ticket = ++generation
        val page = screen("Saving offline")
        page.put(label("Keep both devices connected. Your previous playlists stay available until every file checks out.", 16, Room.muted))
        page.gap(28)
        val bar = page.put(ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal), MATCH, dp(10))
        bar.max = 1000
        val progress = page.put(label("Checking files…", 15, Room.mint))
        page.gap(28)
        page.put(button("Stop transfer", false) { leave() })
        disk.execute {
            try {
                var last = 0L
                files.save(review, link, link::check) { sent ->
                    val time = SystemClock.elapsedRealtime()
                    if (time - last >= 170 || sent == review.required) {
                        last = time
                        post(ticket) {
                            bar.progress = ((sent * bar.max) / maxOf(1, review.required)).coerceAtMost(1000).toInt()
                            progress.text = getString(R.string.copy_progress, bytesAmount(sent), bytesAmount(review.required))
                        }
                    }
                }
                post(ticket) {
                    finishedSaving = true
                    pair = null
                    window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                    val done = screen("Ready offline")
                    done.put(label(quantity(review.selection.lists.size, "playlist") +
                        " saved. You can close the PC window and listen without Wi-Fi.", 17, Room.muted))
                    done.gap(26)
                    done.put(button("Open library", icon = R.drawable.ic_tick) { finish() })
                }
                link.acknowledge()
            } catch (error: Exception) {
                link.close()
                post(ticket) { failed(explain(error)) }
            }
        }
    }

    private fun explain(error: Exception): String = when (error) {
        is TransferError -> error.messageForUser
        is SSLException -> "The private connection didn’t verify. Check the date and time on both devices, then make a new code."
        is SecurityException -> "Allow local network access in Settings, then scan a new code."
        else -> "Keep the PC window open, use the same home Wi-Fi and check the PC firewall allows private networks. Create a fresh code, then try again."
    }

    private fun failed(note: String) {
        cancel()
        val page = screen("Let’s reconnect")
        page.put(label(note, 16, Room.muted))
        page.gap(28)
        page.put(button("Try again") { intro() })
        page.gap(12)
        page.put(button("Back to library", false) { leave() })
    }

    private fun cancel() {
        generation++
        stopCamera()
        pair?.cancel()
        pair = null
        window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    }

    override fun onStop() {
        if ((scanner != null || pair != null) && !finishedSaving && !isFinishing) {
            failed("Sync paused when you left. Make a new code to resume with already verified files.")
        }
        super.onStop()
    }

    override fun onDestroy() {
        cancel()
        disk.shutdown()
        super.onDestroy()
    }
}
