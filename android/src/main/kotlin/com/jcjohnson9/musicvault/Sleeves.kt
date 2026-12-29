package com.jcjohnson9.musicvault

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.ColorFilter
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.PixelFormat
import android.graphics.Shader
import android.graphics.drawable.Drawable
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.util.LruCache
import android.widget.ImageView
import androidx.media3.common.util.BitmapLoader
import androidx.media3.common.util.UnstableApi
import com.google.common.util.concurrent.Futures
import java.io.File
import java.io.FileNotFoundException
import java.util.concurrent.Executor
import java.util.concurrent.Executors
import java.util.Locale

/** Same local record-sleeve motif as the Windows Listening Room. A missing
 * cover is never presented as release evidence or saved as a real image. */
private class RecordSleeve(name: String) : Drawable() {
    private val ink = Paint(Paint.ANTI_ALIAS_FLAG)
    private val variant = name.lowercase(Locale.ROOT).foldIndexed(0) { i, n, ch ->
        (n + (i + 1) * ch.code) % 6
    }
    private val paper = intArrayOf(0xff8d74b5.toInt(), 0xff5881af.toInt(), 0xffc37a5c.toInt(),
        0xffb07994.toInt(), 0xff58947e.toInt(), 0xffc59954.toInt())[variant]
    private val wash = LinearGradient(28f, 0f, 90f, 160f, paper, Room.dark, Shader.TileMode.CLAMP)

    override fun getIntrinsicWidth() = 160
    override fun getIntrinsicHeight() = 160
    override fun draw(canvas: Canvas) {
        canvas.save()
        canvas.translate(bounds.left.toFloat(), bounds.top.toFloat())
        canvas.scale(bounds.width() / 160f, bounds.height() / 160f)
        ink.shader = wash
        canvas.drawRect(0f, 0f, 160f, 160f, ink)
        ink.shader = null
        ink.color = 0xde0c0e12.toInt()
        canvas.drawCircle(80f, 80f, 65f, ink)
        ink.style = Paint.Style.STROKE
        ink.strokeWidth = 1.1f
        ink.color = 0x20faecd8
        for (radius in 28..61 step 5) canvas.drawCircle(80f, 80f, radius.toFloat(), ink)
        ink.style = Paint.Style.FILL
        ink.color = paper
        canvas.drawCircle(80f, 80f, 23f, ink)
        ink.color = Room.ivory
        canvas.drawCircle(80f, 80f, 3f, ink)
        canvas.restore()
    }
    override fun setAlpha(alpha: Int) { ink.alpha = alpha }
    override fun setColorFilter(filter: ColorFilter?) { ink.colorFilter = filter }
    @Deprecated("Deprecated in Java")
    override fun getOpacity() = PixelFormat.OPAQUE
}

/** Decode only private, verified album art. Never use remote artwork or
 * fetch embedded URLs. Thumbnails and full-size views preserve aspect. */
internal object Sleeves {
    private val workers = Executors.newFixedThreadPool(2)
    private val main = Handler(Looper.getMainLooper())
    private val cache = object : LruCache<String, Bitmap>(12 * 1024 * 1024) {
        override fun sizeOf(key: String, value: Bitmap) = value.allocationByteCount
    }

    internal fun decode(file: File, edge: Int): Bitmap? {
        if (!file.isFile || file.length() !in 12..(16L * 1024 * 1024)) return null
        val options = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeFile(file.path, options)
        val large = maxOf(options.outWidth, options.outHeight)
        if (large !in 1..16384 || options.outWidth.toLong() * options.outHeight > 64_000_000 ||
            options.outMimeType !in setOf("image/png", "image/jpeg", "image/webp")) return null
        options.inJustDecodeBounds = false
        var sample = 1
        while (large / sample > edge * 3 / 2) sample *= 2
        options.inSampleSize = sample
        return BitmapFactory.decodeFile(file.path, options)
    }

    fun show(target: ImageView, key: String?, name: String, large: Boolean = false) {
        val edge = if (large) 1024 else 224
        val id = if (key?.matches(DIGEST) == true) key + ":" + edge else "record:" + name
        if (target.tag == id) return
        target.tag = id
        target.scaleType = ImageView.ScaleType.FIT_CENTER
        target.setImageDrawable(RecordSleeve(name))
        if (key?.matches(DIGEST) != true) return
        val reference = java.lang.ref.WeakReference(target)
        fun set(image: Bitmap) {
            val live = reference.get() ?: return
            if (live.tag != id) return
            live.setImageBitmap(image)
        }
        cache.get(id)?.let { set(it); return }
        val file = LibraryStore(target.context).file(key)
        workers.execute {
            if (reference.get() == null) return@execute
            val bitmap = cache.get(id) ?: runCatching { decode(file, edge) }.getOrNull() ?: return@execute
            cache.put(id, bitmap)
            main.post { set(bitmap) }
        }
    }
}

@UnstableApi
internal class PrivateArtwork(private val library: LibraryStore, private val executor: Executor) : BitmapLoader {
    override fun supportsMimeType(mimeType: String) = false

    override fun decodeBitmap(data: ByteArray) =
        Futures.immediateFailedFuture<Bitmap>(FileNotFoundException())

    override fun loadBitmap(uri: Uri) = Futures.submit(java.util.concurrent.Callable {
        val hash = uri.schemeSpecificPart
        if (uri.scheme != "mvart" || hash?.matches(DIGEST) != true) throw FileNotFoundException()
        Sleeves.decode(library.file(hash), 512) ?: throw FileNotFoundException()
    }, executor)
}
