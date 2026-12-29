package com.jcjohnson9.musicvault

import android.graphics.Color
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import androidx.recyclerview.widget.RecyclerView

internal data class RowItem(
    val title: String, val subtitle: String, val art: String?, val index: Int, val time: String, val key: String
)

internal class TrackRows(
    private var items: List<RowItem>, private val playlists: Boolean, private val open: (RowItem) -> Unit
) : RecyclerView.Adapter<TrackRows.Holder>() {
    private var current: String? = null

    inner class Holder(parent: ViewGroup) : RecyclerView.ViewHolder(parent.context.row()) {
        private val row = itemView as android.widget.LinearLayout
        private val edge = row.context.dp(if (playlists) 70 else 51)
        private val image = row.put(row.context.art(if (playlists) 13 else 9), edge, edge)
        private val text = row.put(row.context.column(), 0, FIT, 1f)
        private val title = text.put(row.context.label("", if (playlists) 18 else 16, strong = true, lines = 1))
        private val subtitle = text.put(row.context.label("", 13, Room.muted, lines = 1))
        private val time = row.put(row.context.label("", 12, Room.muted, lines = 1), FIT)
        init {
            row.inset(10, 9)
            text.inset(14, 0, 10, 0)
            title.inset(0, 0, 0, 4)
            row.isFocusable = true
            row.layoutParams = RecyclerView.LayoutParams(MATCH, FIT)
            time.gravity = Gravity.END
            if (playlists) time.setCompoundDrawablesWithIntrinsicBounds(0, 0, R.drawable.ic_forward, 0)
            row.setOnClickListener {
                val i = bindingAdapterPosition
                if (i in items.indices) open(items[i])
            }
        }

        fun bind(item: RowItem) {
            val active = item.key == current
            row.background = row.context.ripple(if (active) Room.groove else Color.TRANSPARENT)
            row.isSelected = active
            title.text = item.title
            title.setTextColor(if (active) Room.mint else Room.paper)
            subtitle.text = item.subtitle
            time.text = item.time
            Sleeves.show(image, item.art, item.title)
        }
    }

    override fun getItemCount() = items.size
    override fun onCreateViewHolder(parent: ViewGroup, viewType: Int) = Holder(parent)
    override fun onBindViewHolder(holder: Holder, position: Int) = holder.bind(items[position])

    fun select(id: String?) {
        if (id == current) return
        val prior = current
        current = id
        items.forEachIndexed { i, item -> if (item.key == prior || item.key == id) notifyItemChanged(i) }
    }

    @Suppress("NotifyDataSetChanged")
    fun replace(visible: List<RowItem>) {
        if (visible === items) return
        items = visible
        notifyDataSetChanged()
    }
}
