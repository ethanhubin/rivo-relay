package dev.rivo.relay.codex

import dev.rivo.relay.data.SessionSnapshot
import dev.rivo.relay.data.applyLiveDeltas
import dev.rivo.relay.data.string
import org.json.JSONObject

/** One HTTP read only. Offset checks make overlap with the returned head idempotent. */
internal class InFlightDeltas {
    private val events = mutableListOf<JSONObject>()
    private var remainingChars = 256 * 1024
    private var overflow = false

    fun record(batch: List<JSONObject>) {
        if (overflow) return
        for (event in batch) {
            remainingChars -= event.optJSONObject("params")?.string("delta")?.length ?: 0
            if (events.size >= 512 || remainingChars < 0) {
                overflow = true
                events.clear()
                return
            }
            events += event
        }
    }

    /** A gap or overflow needs one fresh read. Never replay a partial buffer. */
    fun replay(head: SessionSnapshot): SessionSnapshot? = when {
        overflow -> null
        events.isEmpty() -> head
        else -> head.applyLiveDeltas(events)
    }
}
