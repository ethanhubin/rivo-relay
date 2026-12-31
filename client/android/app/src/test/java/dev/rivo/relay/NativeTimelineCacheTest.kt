package dev.rivo.relay

import dev.rivo.relay.data.*
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class NativeTimelineCacheTest {
    @Test fun realDeltasThenStructuralTransitionsMatchFullProjection() {
        val initial = sessionSnapshot(JSONObject("""{"thread":{"id":"t","turns":[{"id":"turn","items":[{"id":"u","type":"userMessage","content":[]},{"id":"i","type":"agentMessage","text":"Hi"}]}]}}"""))
        val event = JSONObject("""{"method":"item/agentMessage/delta","params":{"threadId":"t","turnId":"turn","itemId":"i","relayOffset":0,"delta":"Hi there"}}""")
        val updated = initial.applyLiveDeltas(listOf(event))!!
        val command = sessionSnapshot(JSONObject("""{"thread":{"id":"t","turns":[{"id":"turn","items":[{"id":"c","type":"commandExecution","command":"pwd","status":"inProgress"}]}]}}""")).messages.single()
        val transitions = listOf(
            updated.messages.first().copy(id = "older").let { listOf(it) + updated.messages },
            listOf(updated.messages.first().copy(text = "changed"), updated.messages.last()),
            listOf(command, updated.messages.last()),
            updated.messages + command,
            emptyList()
        )
        for (messages in transitions) {
            val cache = NativeTimelineCache()
            val before = cache.project(initial.messages, "turn", initial.turnSettings)
            val after = cache.project(updated.messages, "turn", initial.turnSettings)
            assertSame(before.index, after.index)
            assertSame(before.rows.first(), after.rows.first())
            assertEquals(nativeTimelineRows(updated.messages, "turn", initial.turnSettings), after.rows)
            assertEquals(nativeTimelineRows(messages, "turn", initial.turnSettings),
                cache.project(messages, "turn", initial.turnSettings).rows)
        }
        val cache = NativeTimelineCache()
        cache.project(initial.messages, "turn", initial.turnSettings)
        cache.project(updated.messages, "turn", initial.turnSettings)
        val failed = listOf(NativeTurnSettings("turn", status = "failed"))
        assertEquals(nativeTimelineRows(updated.messages, null, failed), cache.project(updated.messages, null, failed).rows)
        assertEquals(nativeTimelineRows(updated.messages, "turn", initial.turnSettings),
            cache.project(updated.messages, "turn", initial.turnSettings).rows)
    }

    @Test fun revisionsAndStructuralChangesMatchFullProjection() {
        val cache = NativeTimelineCache()
        val first = NativeMessage("a", "t", "userMessage", "question", JSONObject())
        val reply = NativeMessage("b", "t", "agentMessage", "answer", JSONObject())
        val revision = reply.copy(text = "answer extended")
        val cases = listOf(
            listOf(first, reply), listOf(first, revision),
            listOf(first, revision.copy(text = "replacement")),
            listOf(first.copy(id = "older"), first, revision),
            listOf(first, revision.copy(type = "reasoning")),
            emptyList(), listOf(reply.copy(turnId = "other"))
        )
        for (active in listOf("t", null)) for (messages in cases) {
            for (settings in listOf(emptyList(), listOf(NativeTurnSettings("t", status = "failed")))) {
                assertEquals(nativeTimelineRows(messages, active, settings), cache.project(messages, active, settings).rows)
            }
        }
        cache.project(listOf(first, reply), "t", emptyList())
        val before = cache.project(listOf(first, reply), "t", emptyList()).rows
        val after = cache.project(listOf(first, revision), "t", emptyList()).rows
        assertSame(before.first(), after.first())
        assertEquals(nativeTimelineRows(listOf(first, revision), "t"), after)
    }

    @Test fun longHistoryReusesIndexesUntilAnOlderItemOrTurnChanges() {
        val turns = List(1000) { NativeTurnSettings("$it", model = if (it < 500) "a" else "b",
            status = if (it < 999) "completed" else "inProgress") }
        val messages = turns.flatMap { turn ->
            listOf(NativeMessage("u", turn.turnId, "userMessage", "question", JSONObject()),
                NativeMessage("a", turn.turnId, "agentMessage", "answer", JSONObject()))
        }
        val snapshot = SessionSnapshot("s", "", "running", "999", messages, emptyList(), JSONObject())
        assertSame(messages, projectedSessionMessages(snapshot, emptyList()))
        val cache = NativeTimelineCache()
        val initial = cache.project(messages, "999", turns)
        assertEquals("a", initial.index.lastReplyIds["999"])
        assertEquals(setOf("message:500:u"), initial.index.modelChangeRows.keys)
        assertEquals(999, initial.index.forkableTurns.size)
        assertSame(turns.first(), initial.index.turns["0"])
        repeat(16) { revision ->
            val next = messages.toMutableList().apply { this[lastIndex] = last().copy(text = "answer $revision") }
            val projected = cache.project(next, "999", turns)
            assertSame(initial.index, projected.index)
            assertSame(initial.rows.first(), projected.rows.first())
            assertSame(next.last(), (projected.rows.last() as NativeTimelineRow.Message).message)
        }
        assertSame(messages.last(), (initial.rows.last() as NativeTimelineRow.Message).message)
        val corrected = messages.toMutableList().apply { this[1] = this[1].copy(type = "exitedReviewMode", id = "review") }
        val refreshed = cache.project(corrected, "999", turns)
        assertEquals("review", refreshed.index.lastReplyIds["0"])
        val completed = turns.toMutableList().apply { this[lastIndex] = last().copy(status = "completed") }
        assertTrue("999" in cache.project(corrected, "999", completed).index.forkableTurns)
    }

    @Test fun outputOnlyActivityChangesReuseHistoryButResourceChangesRebuildIt() {
        fun item(type: String, id: String = "tail", title: String = "link"): NativeMessage {
            val raw = JSONObject("""{"id":"$id","type":"$type","status":"completed",
                "result":{"content":[{"type":"resource_link","uri":"https://a.example","title":"$title"}]}}""")
            return NativeMessage(id, "t", type, "", raw, activity = nativeActivity(raw))
        }
        val first = item("commandExecution", "first")
        val cache = NativeTimelineCache()
        for (type in listOf("commandExecution", "fileChange", "plan", "reasoning", "agentMessage")) {
            val tail = item(type)
            val initial = cache.project(listOf(first, tail), "t", emptyList())
            val next = listOf(first, tail.copy(text = "new output", activity = tail.activity?.copy(detail = "new output")))
            val updated = cache.project(next, "t", emptyList())
            assertSame(initial.index, updated.index)
            assertEquals(nativeTimelineRows(next, "t"), updated.rows)
        }
        val tool = cache.project(listOf(first, item("mcpToolCall")), "t", emptyList())
        val revised = cache.project(listOf(first, item("mcpToolCall", title = "updated")), "t", emptyList())
        assertEquals("link", tool.index.resources.values.single().single().title)
        assertEquals("updated", revised.index.resources.values.single().single().title)
    }
}
