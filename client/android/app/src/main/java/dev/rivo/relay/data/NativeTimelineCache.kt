package dev.rivo.relay.data

/** These lookups depend on row membership and turn settings, not on streamed output. */
class NativeTimelineIndex(
    messages: List<NativeMessage>,
    rows: List<NativeTimelineRow>,
    settings: List<NativeTurnSettings>,
) {
    // Avoid loading every page to recover timing and pagination anchors.
    val rowTurns = rows.map { it.turnId }
    val rowPositions = rows.withIndex().associate { it.value.key to it.index }
    val agents = nativeAgentDetailsByMessage(messages.filter { it.activity?.kind == "collaboration" })
    val resources = nativeResourceRows(rows)
    val lastReplyIds = buildMap {
        for (message in messages) when (message.type) {
            "agentMessage", "agent_message", "exitedReviewMode" -> put(message.turnId, message.id)
        }
    }
    val turns = buildMap { for (turn in settings) putIfAbsent(turn.turnId, turn) }
    val forkableTurns = buildSet {
        for (turn in settings) when (turn.status) {
            "completed", "interrupted", "failed" -> add(turn.turnId)
        }
    }
    val modelChangeRows = buildMap {
        val changes = nativeModelChanges(settings).toMutableMap()
        for (row in rows) {
            if (changes.isEmpty()) break
            changes.remove(row.turnId)?.let { put(row.key, it) }
        }
    }
}

val NativeTimelineRow.turnId: String get() = when (this) {
    is NativeTimelineRow.Message -> message.turnId
    is NativeTimelineRow.Activities -> messages.first().turnId
    is NativeTimelineRow.Notice -> turn.turnId
}

class NativeTimelineProjection(val rows: List<NativeTimelineRow>, val index: NativeTimelineIndex)

/** Owned by one session. Snapshots replace messages and never mutate published lists. */
class NativeTimelineCache {
    private var previous = emptyList<NativeMessage>()
    private var settings = emptyList<NativeTurnSettings>()
    private var active: String? = null
    private var projection: NativeTimelineProjection? = null

    fun project(messages: List<NativeMessage>, activeTurnId: String?, turnSettings: List<NativeTurnSettings>): NativeTimelineProjection {
        val cached = projection
        val old = previous.lastOrNull()
        val next = messages.lastOrNull()
        val updated = if (cached != null && old != null && next != null &&
            messages.size == previous.size && active == activeTurnId && settings == turnSettings &&
            old.id == next.id && old.turnId == next.turnId && old.type == next.type &&
            old.activity?.kind == next.activity?.kind &&
            (0 until messages.lastIndex).all { messages[it] === previous[it] }
        ) cached.replaceOutput(old, next) else null

        val result = updated ?: nativeTimelineRows(messages, activeTurnId, turnSettings).let { rows ->
            val index = NativeTimelineIndex(messages, rows, turnSettings)
            val visible = if (rows.size > NativeTimelineWindow.PAGE_SIZE * NativeTimelineWindow.PAGE_COUNT)
                NativeTimelineWindow(messages, rows) else rows
            NativeTimelineProjection(visible, index)
        }
        previous = messages
        settings = turnSettings
        active = activeTurnId
        projection = result
        return result
    }

    // Only output-only item types are eligible. Tool resources, agent updates and image
    // generation can change the index even with the same item ID and must be reprojected.
    private fun NativeTimelineProjection.replaceOutput(old: NativeMessage, next: NativeMessage): NativeTimelineProjection? {
        if (old === next || next.type == "reasoning") return this
        val last = rows.lastOrNull()
        val replacement = when (next.type) {
            "agentMessage", "agent_message" -> {
                if (last !is NativeTimelineRow.Message || last.message !== old) return null
                NativeTimelineRow.Message(next)
            }
            "commandExecution", "fileChange", "plan" -> {
                if (last !is NativeTimelineRow.Activities || last.messages.last() !== old) return null
                NativeTimelineRow.Activities(last.messages.toMutableList().apply { this[lastIndex] = next })
            }
            else -> return null
        }
        val source = (rows as? RevisedTail)?.source ?: rows
        return NativeTimelineProjection(RevisedTail(source, replacement), index)
    }

    private class RevisedTail(val source: List<NativeTimelineRow>, val tail: NativeTimelineRow) :
        AbstractList<NativeTimelineRow>(), RandomAccess {
        override val size get() = source.size
        override fun get(index: Int) = if (index == lastIndex) tail else source[index]
    }
}
