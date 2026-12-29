package com.jcjohnson9.musicvault

import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.os.Build
import android.text.TextUtils
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowInsets
import android.widget.FrameLayout
import android.widget.ImageButton
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.enableEdgeToEdge
import java.util.Locale
import kotlin.math.roundToInt

internal const val MATCH = ViewGroup.LayoutParams.MATCH_PARENT
internal const val FIT = ViewGroup.LayoutParams.WRAP_CONTENT

internal object Room {
    val paper = Color.rgb(249, 246, 239)
    val muted = Color.rgb(191, 197, 188)
    val mint = Color.rgb(113, 235, 180)
    val warm = Color.rgb(247, 194, 145)
    val dark = Color.rgb(16, 21, 19)
    val panel = Color.rgb(34, 41, 38)
    val groove = Color.rgb(25, 53, 44)
    val ivory = Color.rgb(252, 232, 208)
    val hero = Color.rgb(66, 49, 42)
    val rose = Color.rgb(255, 177, 158)
}

internal fun Context.dp(value: Int) = (value * resources.displayMetrics.density).roundToInt()

internal fun Context.shape(fill: Int, radius: Int = 16, stroke: Int = Color.TRANSPARENT) =
    GradientDrawable().apply {
        setColor(fill)
        cornerRadius = dp(radius).toFloat()
        if (stroke != Color.TRANSPARENT) setStroke(dp(1), stroke)
    }

internal fun Context.ripple(fill: Int = Color.TRANSPARENT, radius: Int = 16) =
    RippleDrawable(ColorStateList.valueOf(0x30FFFFFF), shape(fill, radius), shape(Color.WHITE, radius))

internal fun View.inset(x: Int, y: Int, right: Int = x, bottom: Int = y) {
    setPadding(context.dp(x), context.dp(y), context.dp(right), context.dp(bottom))
}

internal fun ComponentActivity.canvas(body: LinearLayout = column()): LinearLayout {
    enableEdgeToEdge()
    body.apply {
        setBackgroundColor(Room.dark)
        setOnApplyWindowInsetsListener { view, insets ->
            if (Build.VERSION.SDK_INT >= 30) {
                val edge = insets.getInsets(WindowInsets.Type.systemBars() or
                    WindowInsets.Type.ime() or WindowInsets.Type.displayCutout())
                view.setPadding(edge.left, edge.top, edge.right, edge.bottom)
            } else {
                @Suppress("DEPRECATION")
                view.setPadding(insets.systemWindowInsetLeft, insets.systemWindowInsetTop,
                    insets.systemWindowInsetRight, insets.systemWindowInsetBottom)
            }
            insets
        }
    }
    setContentView(body)
    return body
}

internal fun Context.column() = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
internal fun Context.row() = LinearLayout(this).apply {
    orientation = LinearLayout.HORIZONTAL
    gravity = Gravity.CENTER_VERTICAL
}

internal fun <T : View> LinearLayout.put(child: T, width: Int = MATCH, height: Int = FIT,
                                         weight: Float = 0f, center: Boolean = false): T {
    val lp = LinearLayout.LayoutParams(width, height, weight)
    if (center) lp.gravity = Gravity.CENTER
    addView(child, lp)
    return child
}

internal fun LinearLayout.gap(amount: Int) {
    if (orientation == LinearLayout.VERTICAL) put(View(context), 1, context.dp(amount))
    else put(View(context), context.dp(amount), 1)
}

internal fun Context.label(content: CharSequence, size: Int, color: Int = Room.paper,
                           strong: Boolean = false, lines: Int = 0) = TextView(this).apply {
    text = content
    textSize = size.toFloat()
    setTextColor(color)
    includeFontPadding = false
    typeface = Typeface.create(if (strong) "sans-serif-medium" else "sans-serif", Typeface.NORMAL)
    if (size >= 24) {
        typeface = Typeface.create("sans-serif", Typeface.BOLD)
        letterSpacing = -0.03f
    }
    if (lines > 0) {
        maxLines = lines
        ellipsize = TextUtils.TruncateAt.END
    } else setLineSpacing(dp(2).toFloat(), 1.04f)
}

internal fun Context.eyebrow(content: String, color: Int = Room.mint) =
    label(content.uppercase(Locale.ROOT), 11, color, true, 1).apply { letterSpacing = .12f }

internal fun Context.mark() = ImageView(this).apply {
    setImageResource(R.drawable.sound_lock)
    importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO
}

internal fun Context.brand(title: String = "Music Vault"): LinearLayout = row().apply {
    put(mark(), dp(31), dp(31))
    gap(8)
    put(label(title, 18, Room.paper, true, 1), 0, FIT, 1f)
}

internal fun Context.iconButton(title: String, drawable: Int, fill: Int = Color.TRANSPARENT,
                                tint: Int = Room.paper, padding: Int = 12, action: () -> Unit) =
    ImageButton(this).apply {
        setImageResource(drawable)
        setColorFilter(tint)
        contentDescription = title
        tooltipText = title
        isFocusable = true
        background = ripple(fill, 64)
        scaleType = ImageView.ScaleType.FIT_CENTER
        inset(padding, padding)
        setOnClickListener { action() }
    }

internal fun Context.button(title: String, primary: Boolean = true, icon: Int? = null, action: () -> Unit) =
    label(title, 15, if (primary) Room.dark else Room.paper, true).apply {
        gravity = Gravity.CENTER
        minimumHeight = dp(50)
        isFocusable = true
        accessibilityDelegate = object : View.AccessibilityDelegate() {
            override fun onInitializeAccessibilityNodeInfo(host: View, info: android.view.accessibility.AccessibilityNodeInfo) {
                super.onInitializeAccessibilityNodeInfo(host, info)
                info.className = "android.widget.Button"
            }
        }
        background = ripple(if (primary) Room.mint else Room.panel, 32)
        inset(16, 11)
        if (icon != null) {
            val drawable = getDrawable(icon)?.mutate()
            drawable?.setTint(currentTextColor)
            drawable?.setBounds(0, 0, dp(20), dp(20))
            setCompoundDrawablesRelative(drawable, null, null, null)
            compoundDrawablePadding = dp(8)
        }
        setOnClickListener { action() }
    }

internal fun Context.art(radius: Int = 12) = ImageView(this).apply {
    background = shape(Room.groove, radius)
    clipToOutline = true
    importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO
}

internal fun Context.scroll(content: View) = ScrollView(this).apply {
    isFillViewport = true
    isVerticalScrollBarEnabled = false
    addView(content, FrameLayout.LayoutParams(MATCH, FIT))
}

internal fun duration(ms: Long): String {
    val seconds = ms.coerceAtLeast(0) / 1000
    return if (seconds >= 3600) String.format(Locale.ROOT, "%d:%02d:%02d", seconds / 3600, seconds / 60 % 60, seconds % 60)
    else String.format(Locale.ROOT, "%d:%02d", seconds / 60, seconds % 60)
}

internal fun quantity(n: Int, word: String) = n.toString() + " " + word + if (n == 1) "" else "s"

internal fun bytesAmount(n: Long): String = when {
    n >= 1024L * 1024 * 1024 -> String.format(Locale.getDefault(), "%.2f GB", n / 1073741824.0)
    n > 0 -> String.format(Locale.getDefault(), "%.1f MB", maxOf(n / 1048576.0, .1))
    else -> "0 MB"
}
