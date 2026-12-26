package dev.rivo.relay.codex

import dev.rivo.relay.data.*
import org.json.JSONArray
import org.json.JSONObject

/** One open session's acknowledged head. Permissions always come from the new response. */
internal class SessionHeadCache {
    data class Head(val json: JSONObject, val snapshot: SessionSnapshot)
    private var saved: Head? = null
    val revision: String? get() = saved?.takeIf { it.snapshot.nativeReady }?.json?.string("nativeHeadRevision")?.takeIf(String::isNotBlank)

    val itemPrefix: String? get() = saved?.takeIf { it.snapshot.historyView == "current" }
        ?.json?.string("itemPrefix")?.takeIf(String::isNotBlank)

    fun clear() { saved = null }

    fun remember(head: Head) {
        val count = head.json.getJSONObject("thread").optJSONArray("turns")?.length() ?: 0
        saved = head.takeIf { it.snapshot.nativeReady && count <= 2 ||
            it.snapshot.historyReady && it.snapshot.historyView == "current" && count == 1 && it.json.has("itemPrefix") }
    }

    fun resolve(response: JSONObject): Head {
        if (response.has("reusedItemPrefix")) return resolveSuffix(response)
        if (!response.optBoolean("historyUnchanged")) return Head(response, sessionSnapshot(response))
        val previous = saved
        if (previous == null || previous.snapshot.historyView != response.string("historyView") || revision == null || response.string("nativeHeadRevision") != revision ||
            response.string("nativeRevision") != previous.json.string("nativeRevision") ||
            response.optJSONObject("thread")?.string("id") != previous.snapshot.id ||
            response.optJSONObject("nativeSync")?.string("state") != "ready" ||
            response.getJSONObject("thread").has("turns")) {
            mismatch()
        }
        val turns = previous.json.getJSONObject("thread").getJSONArray("turns")
        // Containers are shallow copied: large immutable text remains shared, and
        // neither an in-flight shared response nor the acknowledged head is mutated.
        val thread = shallow(response.getJSONObject("thread")).put("turns", turns)
        val full = shallow(response).apply { remove("historyUnchanged"); put("thread", thread) }
        itemPrefix?.let { full.put("itemPrefix", it) }
        // Re-evaluate turn settings against fresh observations without reparsing items.
        val metadataTurns = JSONArray()
        for (index in 0 until turns.length()) metadataTurns.put(shallow(turns.getJSONObject(index)).put("items", JSONArray()))
        val metadata = shallow(full).put("thread", shallow(thread).put("turns", metadataTurns))
        return Head(full, sessionSnapshot(metadata).copy(messages = previous.snapshot.messages))
    }

    private fun mismatch(): Nothing {
        clear()
        throw ApiException(409, "head_mismatch", "历史版本已变化，正在重新读取完整消息")
    }

    private fun resolveSuffix(response: JSONObject): Head {
        val previous = saved ?: mismatch()
        val token = itemPrefix ?: mismatch()
        val count = token.substringBefore('.').toIntOrNull() ?: mismatch()
        val oldTurn = previous.json.getJSONObject("thread").objects("turns").singleOrNull() ?: mismatch()
        val oldItems = oldTurn.optJSONArray("items") ?: mismatch()
        val thread = response.optJSONObject("thread") ?: mismatch()
        val turn = thread.objects("turns").singleOrNull() ?: mismatch()
        val items = turn.optJSONArray("items") ?: mismatch()
        if (response.has("historyUnchanged") || response.string("reusedItemPrefix") != token ||
            response.string("historyView") != "current" || thread.string("id") != previous.snapshot.id ||
            previous.snapshot.nativeRevision != response.string("nativeRevision") ||
            oldTurn.string("id") != turn.string("id") || oldTurn.string("status") != turn.string("status") ||
            count < 1 || count != oldItems.length() - 1 || items.length() == 0 ||
            response.string("itemPrefix").substringBefore('.').toIntOrNull() != count + items.length() - 1) mismatch()

        // Parse only the suffix. Reassemble a complete, independent envelope for
        // notifications, offline storage and the next acknowledgement.
        val tail = sessionSnapshot(response)
        if (!tail.historyReady) mismatch()
        val merged = JSONArray()
        val ids = hashSetOf<String>()
        var visible = 0
        for (i in 0 until count) {
            val item = oldItems.optJSONObject(i) ?: mismatch()
            if (!ids.add(item.string("id"))) mismatch()
            if (!item.isHiddenMessage()) visible++
            merged.put(item)
        }
        for (i in 0 until items.length()) {
            val item = items.optJSONObject(i) ?: mismatch()
            if (!ids.add(item.string("id"))) mismatch()
            merged.put(item)
        }
        val turns = JSONArray().put(shallow(turn).put("items", merged))
        val full = shallow(response).apply {
            remove("reusedItemPrefix")
            put("thread", shallow(thread).put("turns", turns))
        }
        return Head(full, tail.copy(messages = previous.snapshot.messages.take(visible) + tail.messages))
    }

    private fun shallow(value: JSONObject) = JSONObject().also { copy ->
        value.keys().forEach { key -> copy.put(key, value.opt(key)) }
    }
}
