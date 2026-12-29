package com.jcjohnson9.musicvault

import android.content.Context
import android.view.View
import androidx.camera.core.ImageProxy
import androidx.camera.view.CameraController
import androidx.camera.view.LifecycleCameraController
import androidx.camera.view.PreviewView
import androidx.core.content.ContextCompat
import androidx.lifecycle.LifecycleOwner
import com.google.zxing.BarcodeFormat
import com.google.zxing.BinaryBitmap
import com.google.zxing.DecodeHintType
import com.google.zxing.PlanarYUVLuminanceSource
import com.google.zxing.ReaderException
import com.google.zxing.common.HybridBinarizer
import com.google.zxing.qrcode.QRCodeReader
import java.nio.ByteBuffer
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/** Decode luminance on this device. No saved frames or Internet lookup. */
internal fun scanLuma(pixels: ByteArray, width: Int, height: Int): Invitation? {
    val source = PlanarYUVLuminanceSource(pixels, width, height, 0, 0, width, height, false)
    val decoded = try {
        QRCodeReader().decode(BinaryBitmap(HybridBinarizer(source)),
            mapOf(DecodeHintType.POSSIBLE_FORMATS to listOf(BarcodeFormat.QR_CODE)))
    } catch (_: ReaderException) {
        return null
    }
    return runCatching { Invitation.parse(decoded.text) }.getOrNull()
}

internal fun luminance(buffer: ByteBuffer, width: Int, height: Int, stride: Int, pixel: Int): ByteArray {
    require(width in 1..4096 && height in 1..4096 && pixel > 0 && stride >= (width - 1) * pixel + 1)
    val packed = ByteArray(width * height)
    val first = buffer.position()
    for (y in 0 until height) {
        val start = first + y * stride
        if (pixel == 1) {
            buffer.position(start)
            buffer.get(packed, y * width, width)
        } else {
            for (x in 0 until width) packed[y * width + x] = buffer.get(start + x * pixel)
        }
    }
    return packed
}

internal class ScanCode(
    private val context: Context,
    lifecycle: LifecycleOwner,
    private val result: (Invitation?) -> Unit
) {
    private val executor = Executors.newSingleThreadExecutor()
    private val main = ContextCompat.getMainExecutor(context)
    private val camera = LifecycleCameraController(context)
    private val accepted = AtomicBoolean()
    @Volatile private var closed = false
    private var last = 0L
    val view = PreviewView(context).apply {
        implementationMode = PreviewView.ImplementationMode.COMPATIBLE
        importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO
    }

    init {
        try {
            camera.setEnabledUseCases(CameraController.IMAGE_ANALYSIS)
            camera.setImageAnalysisAnalyzer(executor) { image -> scan(image) }
            view.controller = camera
            camera.bindToLifecycle(lifecycle)
            val ready = camera.initializationFuture
            ready.addListener({
                if (!closed && runCatching { ready.get() }.isFailure) result(null)
            }, main)
        } catch (error: Exception) {
            stop()
            throw error
        }
    }

    private fun scan(frame: ImageProxy) {
        try {
            if (accepted.get() || closed || System.nanoTime() - last < 160_000_000L) return
            last = System.nanoTime()
            val y = frame.planes[0]
            val data = luminance(y.buffer.duplicate(), frame.width, frame.height, y.rowStride, y.pixelStride)
            val invite = scanLuma(data, frame.width, frame.height) ?: return
            if (accepted.compareAndSet(false, true)) main.execute { if (!closed) result(invite) }
        } catch (_: RuntimeException) {
            // A transient camera format error must not retain an image.
        } finally {
            frame.close()
        }
    }

    fun stop() {
        closed = true
        camera.clearImageAnalysisAnalyzer()
        view.controller = null
        camera.unbind()
        executor.shutdownNow()
    }
}
