package com.jcjohnson9.musicvault

import android.app.Activity
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.Canvas
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import androidx.media3.common.MediaItem
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.session.MediaController
import androidx.media3.session.MediaSessionService
import androidx.media3.session.SessionToken
import java.io.File
import java.util.concurrent.TimeUnit
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35], qualifiers = "w390dp-h824dp-xhdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@UnstableApi
class UiTest {
    private fun View.descendants(): Sequence<View> = sequence {
        yield(this@descendants)
        if (this@descendants is ViewGroup) for (i in 0 until childCount) yieldAll(getChildAt(i).descendants())
    }

    private fun Activity.awaitLabel(label: String): TextView {
        val root = window.decorView
        val until = System.nanoTime() + TimeUnit.SECONDS.toNanos(10)
        do {
            shadowOf(Looper.getMainLooper()).idle()
            val widget = root.descendants().filterIsInstance<TextView>().firstOrNull { it.text.toString() == label }
            if (widget != null) return widget
            Thread.sleep(15)
        } while (System.nanoTime() < until)
        error("Missing screen label: " + label)
    }

    private fun awaitPlayer(condition: () -> Boolean) {
        val until = System.nanoTime() + TimeUnit.SECONDS.toNanos(15)
        do {
            shadowOf(Looper.getMainLooper()).idle()
            if (condition()) return
            Thread.sleep(16)
        } while (System.nanoTime() < until)
        error("Offline media controller did not update")
    }

    private fun Activity.capture(name: String) {
        val folder = System.getenv("MV_ANDROID_REVIEW") ?: return
        val output = File(folder, name + ".png")
        require(output.parentFile!!.isDirectory && !output.exists())
        val page = findViewById<View>(android.R.id.content)
        fun exact(size: Int) = View.MeasureSpec.makeMeasureSpec(size, View.MeasureSpec.EXACTLY)
        page.measure(exact(dp(390)), exact(dp(824)))
        page.layout(0, 0, dp(390), dp(824))
        val bitmap = Bitmap.createBitmap(page.width, page.height, Bitmap.Config.ARGB_8888)
        page.draw(Canvas(bitmap))
        output.outputStream().use { assertTrue(bitmap.compress(Bitmap.CompressFormat.PNG, 100, it)) }
        bitmap.recycle()
    }

    @Test fun freshDeviceShowsOfflineSetupBeforeRequestingPermissions() {
        val activity = Robolectric.buildActivity(LibraryActivity::class.java).setup()
        try {
            val screen = activity.get()
            val sync = screen.awaitLabel("Sync from PC")
            assertTrue(sync.isEnabled)
            assertFalse(ListeningService.running)
            screen.capture("first")
            assertTrue(sync.performClick())
            assertEquals(TransferActivity::class.java.name, shadowOf(screen).nextStartedActivity.component?.className)
        } finally { activity.pause().stop().destroy() }
    }

    @Test fun importExplainsPairingBeforeCameraAccess() {
        val activity = Robolectric.buildActivity(TransferActivity::class.java).setup()
        try {
            val screen = activity.get()
            assertTrue(screen.awaitLabel("Scan pairing code").isEnabled)
            assertNotNull(screen.awaitLabel("Choose Sync Center → Send to Android."))
            val notices = screen.assets.open("NOTICES.txt").bufferedReader().use { it.readText() }
            assertTrue(notices.contains("LibYuv Project Authors"))
            assertTrue(notices.contains("com.google.zxing:core:3.6.0"))
            assertTrue(notices.contains("Checker Framework qualifiers"))
        } finally { activity.pause().stop().destroy() }
    }

    @Test fun browsePlaylistSearchOfflineAndReturnToLibrary() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = LibraryStore(context)
        store.send(synthetic())
        val activity = Robolectric.buildActivity(LibraryActivity::class.java).setup()
        try {
            val screen = activity.get()
            val name = screen.awaitLabel("Night drive")
            assertNotNull(screen.awaitLabel("2 songs saved offline"))
            screen.capture("home")
            val row = name.parent.parent as View
            assertTrue(row.performClick())
            assertNotNull(screen.awaitLabel("After glow"))
            screen.capture("playlist")
            val field = screen.window.decorView.descendants().filterIsInstance<android.widget.EditText>().single()
            field.setText("none of these songs")
            assertEquals(View.VISIBLE, screen.awaitLabel("No matching songs").visibility)
            field.setText("velvet")
            assertNotNull(screen.awaitLabel("Velvet room"))
            screen.onBackPressedDispatcher.onBackPressed()
            assertNotNull(screen.awaitLabel("After glow"))
            screen.onBackPressedDispatcher.onBackPressed()
            assertNotNull(screen.awaitLabel("Your library"))
            assertEquals(2, store.read().shelves.size)
        } finally { activity.pause().stop().destroy() }
    }

    @Test fun mediaSessionResolvesOfflinePlaylistAndExposesControlsWithoutStartingAudio() {
        val app = RuntimeEnvironment.getApplication()
        val shelf = LibraryStore(app).send(synthetic()).shelves.first()
        val component = ComponentName(app, ListeningService::class.java)
        val service = Robolectric.buildService(ListeningService::class.java).create()
        try {
            val binder = checkNotNull(service.get().onBind(Intent(MediaSessionService.SERVICE_INTERFACE)))
            shadowOf(app).setComponentNameAndServiceForBindService(component, binder)
            val future = MediaController.Builder(app, SessionToken(app, component)).buildAsync()
            try {
                awaitPlayer { future.isDone }
                val controller = future.get()
                controller.setMediaItem(MediaItem.Builder().setMediaId(shelf.itemId(1)).build())
                awaitPlayer { controller.mediaItemCount == 2 && controller.currentMediaItemIndex == 1 }
                assertEquals("Velvet room", controller.currentMediaItem!!.mediaMetadata.title)
                assertFalse(controller.playWhenReady)
                assertEquals(Player.STATE_IDLE, controller.playbackState)
                val activity = Robolectric.buildActivity(LibraryActivity::class.java).setup()
                try {
                    val screen = activity.get()
                    val current = screen.awaitLabel("Velvet room")
                    assertTrue((current.parent.parent as View).performClick())
                    assertNotNull(screen.awaitLabel("Test pressing"))
                    screen.capture("player")
                    controller.seekToPreviousMediaItem()
                    assertNotNull(screen.awaitLabel("After glow"))
                    assertFalse(controller.playWhenReady)
                } finally { activity.pause().stop().destroy() }
            } finally {
                MediaController.releaseFuture(future)
                shadowOf(Looper.getMainLooper()).idle()
            }
        } finally { service.destroy() }
        assertFalse(ListeningService.running)
    }
}
