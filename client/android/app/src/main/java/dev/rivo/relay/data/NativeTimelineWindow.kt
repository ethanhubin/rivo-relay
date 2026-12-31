package dev.rivo.relay.data

/**
 * The native snapshot owns the messages. Keep global positions (including hidden-item gaps
 * inside activity groups) so LazyColumn can jump in either direction without moving its anchor.
 * Only materialize rows for recently accessed pages. A page never cuts an activity group.
 */
internal class NativeTimelineWindow(
    private val messages: List<NativeMessage>,
    rows: List<NativeTimelineRow>,
) : AbstractList<NativeTimelineRow>(), RandomAccess {
    private val positions = IntArray(rows.size)
    private val groups = mutableMapOf<Int, IntArray>()
    private val notices = mutableMapOf<Int, NativeTurnSettings>()
    private val pages = LinkedHashMap<Int, List<NativeTimelineRow>>(4, 0.75f, true)
    override val size get() = positions.size
    internal val retainedRows get() = pages.values.sumOf { it.size }

    init {
        // Structural projection never reorders native items. Walk it once, without a second ID map.
        var cursor = 0
        fun position(message: NativeMessage): Int {
            while (messages[cursor] !== message) cursor++
            return cursor++
        }
        rows.forEachIndexed { index, row ->
            when (row) {
                is NativeTimelineRow.Message -> positions[index] = position(row.message)
                is NativeTimelineRow.Activities -> groups[index] = IntArray(row.messages.size) { position(row.messages[it]) }
                is NativeTimelineRow.Notice -> notices[index] = row.turn
            }
        }
    }

    private fun materialize(index: Int): NativeTimelineRow {
        notices[index]?.let { return NativeTimelineRow.Notice(it) }
        groups[index]?.let { group -> return NativeTimelineRow.Activities(group.map { messages[it] }) }
        return NativeTimelineRow.Message(messages[positions[index]])
    }

    @Synchronized
    override fun get(index: Int): NativeTimelineRow {
        if (index !in indices) throw IndexOutOfBoundsException("Row $index of $size")
        val start = index / PAGE_SIZE * PAGE_SIZE
        val page = pages.getOrPut(start) {
            if (pages.size == PAGE_COUNT) pages.remove(pages.keys.first())
            List(minOf(PAGE_SIZE, size - start)) { materialize(start + it) }
        }
        return page[index - start]
    }

    companion object {
        const val PAGE_SIZE = 48
        const val PAGE_COUNT = 3
    }
}

/** Prepare large structural reads in the controller's background work, before publication. */
internal class PreparedHistory(
    private val records: List<NativeMessage>,
    val activeTurnId: String,
    val turns: List<NativeTurnSettings>,
) : AbstractList<NativeMessage>(), RandomAccess {
    override val size get() = records.size
    override fun get(index: Int) = records[index]
    val timeline = NativeTimelineCache().project(records, activeTurnId, turns)

    // A nonempty output overlay always replaces at least one raw item.
    override fun equals(other: Any?): Boolean =
        if (other is LiveMessages && other.base === this) false else super.equals(other)

    override fun hashCode(): Int = super.hashCode()
}

internal fun SessionSnapshot.prepareHistory(previous: SessionSnapshot? = null): SessionSnapshot {
    if (messages.size <= NativeTimelineWindow.PAGE_SIZE * NativeTimelineWindow.PAGE_COUNT) return this
    val prior = previous?.messages as? PreparedHistory
    val prepared = if (prior != null && prior.activeTurnId == activeTurnId && prior.turns == turnSettings &&
        prior.size == messages.size && messages.indices.all { prior[it] === messages[it] }) prior
    else PreparedHistory(messages, activeTurnId, turnSettings)
    return copy(messages = prepared)
}
