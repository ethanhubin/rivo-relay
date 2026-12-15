package dev.rivo.relay.codex

import dev.rivo.relay.data.string
import org.json.JSONArray
import org.json.JSONObject

internal data class ActivityObservation(val response: JSONObject, val started: Long)

/** Called under NodeSessionSync's lock; shared by detail and activity reads. */
internal class ActivityReadFence {
    private data class Change(val sequence: Long, val generation: String, val revision: Long, val barrier: Long = 0) {
        fun coveredBy(response: JSONObject) = generation.isNotBlank() && revision >= 0 &&
            response.string("generation") == generation && response.optLong("revision", -1) >= revision
    }
    var sequence = 0L
        private set
    private var global: Change? = null
    private val threads = mutableMapOf<String, Change>()

    fun invalidate(ids: Set<String>?, watermark: JSONObject? = null) {
        if (ids?.isEmpty() == true) return
        val change = Change(++sequence, watermark?.string("generation").orEmpty(), watermark?.optLong("revision", -1) ?: -1)
        if (ids == null) { global = change.copy(generation = "", revision = -1); threads.clear() }
        else ids.forEach {
            // A delayed versioned notice cannot erase a newer unversioned
            // native completion that arrived while the request was in flight.
            val previous = threads[it]
            val versioned = change.generation.isNotBlank() && change.revision >= 0
            val newest = when {
                !versioned -> previous ?: change
                previous != null && previous.generation == change.generation && previous.revision > change.revision -> previous
                else -> change
            }
            threads[it] = newest.copy(sequence = sequence, barrier = if (versioned) previous?.barrier ?: 0 else sequence)
        }
    }

    fun filter(observation: ActivityObservation, requiredThread: String? = null): JSONObject? {
        val (response, started) = observation
        if (global?.let { it.sequence > started && !it.coveredBy(response) } == true) return null
        val generation = response.string("generation")
        val revision = response.optLong("revision", -1)
        val stale = threads.filterValues {
            it.barrier > started || (it.sequence > started && !it.coveredBy(response)) ||
                (it.generation == generation && revision >= 0 && it.revision > revision)
        }.keys
        if (requiredThread in stale) return null
        if (stale.isEmpty()) return response
        // One thread's event cannot discard another thread's authoritative detail.
        // Keep the full snapshot/version, but leave only affected rows unverified.
        // Same-thread completion and global reconnect still fence older evidence.
        val unknown = response.optJSONArray("unknownThreadIds") ?: return response
        val ids = (0 until unknown.length()).map { unknown.getString(it) }.toSet() + stale
        return JSONObject(response.toString()).put("unknownThreadIds", JSONArray(ids.toList()))
    }
}
