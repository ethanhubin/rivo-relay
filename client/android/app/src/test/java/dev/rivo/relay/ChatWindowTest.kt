package dev.rivo.relay

import dev.rivo.relay.codex.SessionState
import dev.rivo.relay.data.*
import dev.rivo.relay.ui.chat.*
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class ChatWindowTest {
    private fun message(id: Int, text: String = "") = NativeMessage("$id", "turn", "agentMessage", text,
        JSONObject().put("type", "agentMessage").put("text", text))

    private fun delta(id: Int, offset: Int, value: String) = JSONObject().put("method", "item/agentMessage/delta")
        .put("params", JSONObject().put("threadId", "thread").put("turnId", "turn")
            .put("itemId", "$id").put("relayOffset", offset).put("delta", value))

    private fun snapshot(messages: List<NativeMessage>) =
        SessionSnapshot("thread", "", "running", "turn", messages, emptyList(), JSONObject())

    @Test fun liveTailWorkIsIndependentOfHistoryAndSnapshotsRemainImmutable() {
        val counts = mutableSetOf<Int>()
        for (size in listOf(100, 1000, 10000)) {
            val records = List(size) { message(it) }
            var reads = 0
            val base = object : AbstractList<NativeMessage>() {
                override val size get() = records.size
                override fun get(index: Int): NativeMessage {
                    assertEquals("Only the tail should be read", lastIndex, index)
                    reads++
                    return records[index]
                }
            }
            val first = snapshot(base)
            val initial = SessionState(id = first.id, snapshot = first)
            val row = NativeTimelineRow.Message(records.last())
            var current = first
            repeat(64) { offset ->
                val next = current.applyLiveDelta(delta(size - 1, offset, "字"))!!
                val live = next.messages as LiveMessages
                assertSame(base, live.base)
                assertEquals(1, live.replacements.size)
                assertSame(records.first(), live.resolve(records.first()))
                assertEquals("字".repeat(offset + 1), (row.withOutput(live) as NativeTimelineRow.Message).message.text)
                assertEquals(offset, current.messages.last().text.length)
                assertEquals(initial, initial.copy(snapshot = next).displayBase())
                if (offset > 0) assertNotEquals(current, next)
                current = next
            }
            println("size=$size base reads for 64 streamed batches=$reads")
            counts += reads
            assertEquals("", first.messages.last().text)
        }
        assertEquals("Work must not grow with history", 1, counts.size)
    }

    @Test fun conflatedRevisionsPreserveMultipleRowsAndOnlyUpdateTheirGalleryEntries() {
        val first = message(0, "![a](/a.png)")
        val second = message(1)
        val third = message(2, "![z](/z.png)")
        val initial = snapshot(listOf(first, second, third))
        val cache = NativeGalleryCache()
        assertEquals(listOf("/a.png", "/z.png"), cache.sources(initial.messages, "/", emptyMap()))
        val one = initial.applyLiveDelta(delta(1, 0, "![b](/b.png)"))!!
        val two = one.applyLiveDelta(delta(0, first.text.length, " ![b](/b.png)"))!!
        val live = two.messages as LiveMessages
        assertEquals(listOf("/a.png", "/b.png", "/z.png"), cache.update(live))
        assertEquals(listOf("/a.png", "/b.png", "/z.png"), cache.update(one.messages as LiveMessages))
        assertEquals(listOf("/a.png", "/z.png"), cache.update(null))
        val other = message(1)
        assertSame(other, live.resolve(other))
        assertSame(third, live.resolve(third))
        assertEquals("![b](/b.png)", live.resolve(second).text)
        assertEquals(two.messages.toList(), live)
        assertEquals(two.messages.toList().hashCode(), live.hashCode())
        val corrected = initial.copy(messages = listOf(first, other, third))
        cache.sources(corrected.messages, "/", emptyMap())
        assertEquals(listOf("/a.png", "/z.png"), cache.update(live))
    }

    @Test fun evictedRowsRebuildWithTheirOriginalKeysAndActivityGroups() {
        val messages = buildList {
            repeat(1000) { index ->
                add(message(index))
                if (index % 20 == 0) {
                    val tool = NativeActivity("command", "", "test", "", "completed")
                    add(message(index).copy(id = "command-$index", type = "commandExecution", activity = tool))
                    add(message(index).copy(id = "hidden-$index", type = "reasoning"))
                    add(message(index).copy(id = "command2-$index", type = "commandExecution", activity = tool))
                }
            }
        }
        val turns = listOf(NativeTurnSettings("turn", status = "failed"))
        val expected = nativeTimelineRows(messages, "turn", turns)
        val projection = NativeTimelineCache().project(messages, "turn", turns)
        val rows = projection.rows as NativeTimelineWindow
        assertEquals(0, rows.retainedRows)
        for (i in expected.indices.reversed() + expected.indices) {
            assertEquals(expected[i], rows[i])
            assertEquals(i, projection.index.rowPositions[rows[i].key])
            assertTrue(rows.retainedRows <= 144)
        }
        assertEquals(nativeHistoricalTimingRows(expected, turns, null),
            historicalTimingByTurn(projection.index.rowTurns, turns, null))
    }

    @Test fun preparedHistoryReusesUnchangedReadsAndKeepsLiveOutputAcrossPagination() {
        val first = snapshot(List(1000) { message(it) }).prepareHistory()
        val prepared = first.messages as PreparedHistory
        assertEquals("999", prepared.timeline.index.lastReplyIds["turn"])
        assertSame(prepared, first.copy(messages = first.messages.toList()).prepareHistory(first).messages)
        val live = first.applyLiveDelta(delta(999, 0, "first"))!!
        assertNotEquals(first, live)
        assertNotEquals(live, first)
        val session = SessionState(id = first.id, snapshot = live)
        assertSame(prepared, session.displayBase().snapshot!!.messages)
        val paged = live.copy(messages = listOf(message(-1)) + live.messages).prepareHistory()
        val after = paged.applyLiveDelta(delta(999, 5, " second"))!!
        assertEquals("first second", after.messages.last().text)
        assertFalse((after.messages as LiveMessages).appliesTo(prepared))
        assertTrue((live.messages as LiveMessages).appliesTo(prepared.toList()))
        val current = (paged.messages as PreparedHistory).timeline.rows.last()
        assertEquals("first second", (current.withOutput(after.messages as LiveMessages) as NativeTimelineRow.Message).message.text)
        assertEquals("first", (current as NativeTimelineRow.Message).message.text)
        val ended = first.copy(activeTurnId = "").prepareHistory(first)
        assertNotSame(prepared, ended.messages)
    }

    @Test fun streamingFreezesOnlyClosedParagraphsAndResetsOnCorrection() {
        val parser = StreamingMarkdown()
        val sources = listOf("开始\r\n\r\n", "~~~kotlin\n\n::code-comment{title=x body=y file=z}\n\n",
            "~~~\n\n", "A | B\n---|---\nx | y\n\n", "未结束的 [链接](https://example.com)")
        var value = ""
        var first: String? = null
        for (c in sources.joinToString("")) {
            value += c
            val parts = parser.split(value)
            assertEquals(value, parts.joinToString(""))
            if (first != null) assertSame(first, parts.first())
            if (value == sources.first()) first = parts.first()
        }
        val parsed = parser.split(value)
        assertEquals(4, parsed.size)
        assertTrue(splitChatMarkdownBlocks(parsed[1]).single() is ChatMarkdownBlock.Code)
        assertTrue(splitChatMarkdownBlocks(parsed[2]).single() is ChatMarkdownBlock.Table)
        assertEquals(listOf("修正"), parser.split("修正"))
        assertEquals(listOf("修正\n\n", "实际内容"), parser.split("修正\n\n实际内容"))
    }
}
