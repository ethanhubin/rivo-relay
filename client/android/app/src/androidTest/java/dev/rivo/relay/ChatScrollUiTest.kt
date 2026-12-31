package dev.rivo.relay

import android.graphics.Bitmap
import androidx.test.platform.app.InstrumentationRegistry
import java.io.File
import androidx.activity.ComponentActivity
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.layout.*
import androidx.compose.material3.Surface
import androidx.compose.runtime.*
import dev.rivo.relay.data.applyLiveDelta
import dev.rivo.relay.data.prepareHistory
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.test.ext.junit.runners.AndroidJUnit4
import dev.rivo.relay.codex.SessionSynchronization
import dev.rivo.relay.codex.SessionSyncEvent
import dev.rivo.relay.codex.control
import dev.rivo.relay.codex.SessionState
import dev.rivo.relay.data.sessionSnapshot
import dev.rivo.relay.ui.chat.ChatScreen
import dev.rivo.relay.ui.theme.RivoTheme
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith

@RunWith(AndroidJUnit4::class)
class ChatScrollUiTest {
    @get:Rule val compose = createAndroidComposeRule<ComponentActivity>()
    private fun snapshot(count: Int, tail: String = "最新消息", id: String = "scroll-test") = sessionSnapshot(
        JSONObject().put("thread", JSONObject().put("id", id).put("name", "滚动验证").put("turns", JSONArray().put(
            JSONObject().put("id", "turn").put("items", JSONArray().apply {
                repeat(count) { put(JSONObject().put("id", "message-$it").put("type", "agentMessage")
                    .put("text", if (it == count - 1) tail else "历史消息 $it\n\n这是用于检查滚动位置的正文。")) }
            })))).put("status", "idle"))
    private val current = mutableStateOf(SessionState(id = "scroll-test", synchronization = SessionSynchronization.opening()))
    private var pageCommits = 0
    private fun show(onEarlier: () -> Unit = {}) {
        compose.activityRule.scenario.onActivity { it.enableEdgeToEdge() }
        compose.setContent { RivoTheme { Surface(Modifier.fillMaxSize()) { Box(Modifier.systemBarsPadding()) {
            val base by remember { derivedStateOf(structuralEqualityPolicy()) { current.value.displayBase() } }
            SideEffect { pageCommits++ }
            ChatScreen(state = base, liveSession = current, busy = false, blocked = false, models = emptyList(),
                onBack = {}, onSend = { _, _, _, _ -> }, onStop = {}, onRespond = { _, _ -> },
                onRefresh = {}, onLoadModels = {}, onEarlier = onEarlier, readFile = { JSONObject() })
        } } } }
    }
    private fun evidence(name: String) {
        compose.waitForIdle()
        val ins = InstrumentationRegistry.getInstrumentation()
        ins.uiAutomation.waitForIdle(300, 5000)
        val dir = File(ins.targetContext.getExternalFilesDir(null), "verification").apply { mkdirs() }
        ins.uiAutomation.takeScreenshot()?.let { b -> File(dir, "$name.png").outputStream().use { b.compress(Bitmap.CompressFormat.PNG, 100, it) }; b.recycle() }
    }
    private fun atLatest() {
        compose.waitUntil(10000) { compose.onAllNodesWithTag("jump_to_latest").fetchSemanticsNodes().isEmpty() }
        compose.onNodeWithTag("latest_message_anchor").assertIsDisplayed()
    }
    @Test fun runningRevalidationPreservesViewportAndWriterHeight() {
        val ready = SessionState(id = "scroll-test", activityStatus = "running", snapshot = snapshot(30).copy(
            status = "running", activeTurnId = "turn", readOnly = true, writerOwner = "external"))
        current.value = ready.copy(lastConfirmedControl = ready.control())
        show(); atLatest()
        val history = compose.onNodeWithTag("chat_history")
        val beforeScroll = history.fetchSemanticsNode().config[SemanticsProperties.VerticalScrollAxisRange].value()
        val beforeWriter = compose.onNodeWithTag("writer_status").fetchSemanticsNode().boundsInRoot.height
        val beforeAnchor = compose.onNodeWithTag("latest_message_anchor").fetchSemanticsNode().boundsInRoot
        for (event in listOf(SessionSyncEvent.ReadSlow, SessionSyncEvent.StreamInterrupted,
            SessionSyncEvent.HistoryInvalidated, SessionSyncEvent.RouteUnavailable, SessionSyncEvent.Open(true))) {
            compose.runOnIdle { current.value = current.value.transition(event) }
            compose.waitForIdle()
            // A slow refresh alone keeps verified activity. Revalidation keeps the
            // last confirmed writer visible, but this fixture has no action handler.
            val stage = if (event == SessionSyncEvent.ReadSlow) "execution_stage_shimmer" else "execution_stage_pending"
            compose.onNodeWithTag(stage).assertIsDisplayed()
            compose.onNodeWithTag("ownership_takeover").assertIsDisplayed().assertIsNotEnabled()
            assertEquals(beforeScroll, history.fetchSemanticsNode().config[SemanticsProperties.VerticalScrollAxisRange].value(), 0.01f)
            assertEquals(beforeWriter, compose.onNodeWithTag("writer_status").fetchSemanticsNode().boundsInRoot.height, 0.01f)
            assertEquals(beforeAnchor, compose.onNodeWithTag("latest_message_anchor").fetchSemanticsNode().boundsInRoot)
            compose.runOnIdle { current.value = current.value.transition(SessionSyncEvent.ReadSucceeded) }
            compose.waitForIdle()
            assertEquals(beforeScroll, history.fetchSemanticsNode().config[SemanticsProperties.VerticalScrollAxisRange].value(), 0.01f)
        }
    }

    @Test fun initialLoadAndStreamingLongLastMessageFollowActualBottom() {
        show()
        compose.runOnIdle { current.value = SessionState(id="scroll-test", snapshot=snapshot(30, (1..40).joinToString("\n\n") { "长消息第 $it 段" })) }
        atLatest()
        compose.runOnIdle { current.value = current.value.copy(snapshot=snapshot(30, (1..60).joinToString("\n\n") { "长消息第 $it 段" })) }
        atLatest()
        compose.onNodeWithText("长消息第 60 段", substring = true).assertIsDisplayed()
        evidence("chat-scroll-long-message-0.1.5")
    }
    @Test fun bufferedReplyFollowsBottomAndFlushesOnCompletionWithLongHistory() {
        val initial = snapshot(1000, "开头").copy(status = "running", activeTurnId = "turn")
        current.value = SessionState(id = initial.id, snapshot = initial)
        show()
        atLatest()
        val text = "新段落\n\n".repeat(20) + "流式末尾"
        val before = compose.runOnIdle { pageCommits }
        val event = JSONObject().put("method", "item/agentMessage/delta").put("params", JSONObject()
            .put("threadId", initial.id).put("turnId", "turn").put("itemId", "message-999")
            .put("relayOffset", 2).put("delta", text))
        compose.runOnIdle { current.value = current.value.copy(snapshot = initial.applyLiveDelta(event)!!) }
        compose.waitUntil(10000) {
            compose.onAllNodesWithText("流式末尾", substring = true).fetchSemanticsNodes().isNotEmpty()
        }
        compose.onNodeWithText("流式末尾", substring = true).assertIsDisplayed()
        atLatest()
        compose.runOnIdle {
            assertEquals("Output delta must not invalidate the page", before, pageCommits)
            current.value = current.value.copy(snapshot = initial.copy(status = "idle", activeTurnId = "",
                messages = initial.messages.dropLast(1) + initial.messages.last().copy(text = "修正后的完整正文")))
        }
        compose.onNodeWithText("修正后的完整正文").assertIsDisplayed()
        compose.onNodeWithText("流式末尾", substring = true).assertDoesNotExist()
        atLatest()
    }

    @Test fun evictedHistoryPagesKeepReadingPositionDuringLiveOutput() {
        val initial = snapshot(1000, "开始").copy(status = "running", activeTurnId = "turn").prepareHistory()
        current.value = SessionState(id = initial.id, snapshot = initial)
        show()
        atLatest()
        val history = compose.onNodeWithTag("chat_history")
        history.performTouchInput { swipeDown() }
        for (index in listOf(250, 600, 20, 250)) {
            history.performScrollToIndex(index)
            compose.onNodeWithText("历史消息 $index\n", substring = true).assertIsDisplayed()
        }
        val anchor = compose.onNodeWithText("历史消息 250\n", substring = true)
        val before = anchor.fetchSemanticsNode().boundsInRoot.top
        val event = JSONObject().put("method", "item/agentMessage/delta").put("params", JSONObject()
            .put("threadId", initial.id).put("turnId", "turn").put("itemId", "message-999")
            .put("relayOffset", 2).put("delta", "最新输出"))
        compose.runOnIdle { current.value = current.value.copy(snapshot = initial.applyLiveDelta(event)!!) }
        compose.waitForIdle()
        assertEquals(before, anchor.fetchSemanticsNode().boundsInRoot.top, 1f)
        compose.onNodeWithTag("jump_to_latest").performClick()
        compose.waitUntil(10000) { compose.onAllNodesWithText("开始最新输出").fetchSemanticsNodes().isNotEmpty() }
        atLatest()
    }

    @Test fun readingHistoryStaysPutUntilFloatingButtonRestoresFollowing() {
        current.value = SessionState(id="scroll-test", snapshot=snapshot(30)); show(); atLatest()
        compose.onNodeWithTag("chat_history").performTouchInput { swipeDown() }
        compose.onNodeWithTag("jump_to_latest").assertIsDisplayed()
        evidence("chat-scroll-button-0.1.5")
        val before = compose.onNodeWithTag("chat_history").fetchSemanticsNode().config[SemanticsProperties.VerticalScrollAxisRange].value()
        compose.runOnIdle { current.value = current.value.copy(snapshot=snapshot(31, "追加的新消息")) }
        compose.waitForIdle()
        val after = compose.onNodeWithTag("chat_history").fetchSemanticsNode().config[SemanticsProperties.VerticalScrollAxisRange].value()
        assertEquals(before, after, 0.01f)
        compose.onNodeWithTag("jump_to_latest").performClick(); atLatest()
        compose.onNodeWithText("追加的新消息").assertIsDisplayed()
        compose.runOnIdle { current.value = current.value.copy(snapshot=snapshot(32, "恢复自动跟随")) }
        atLatest(); compose.onNodeWithText("恢复自动跟随").assertIsDisplayed()
        evidence("chat-scroll-latest-0.1.5")
    }
    @Test fun loadingEarlierKeepsVisibleMessagePosition() = checkEarlierPosition("more")
    @Test fun loadingFinalPageKeepsVisibleMessagePosition() = checkEarlierPosition(null)

    private fun checkEarlierPosition(nextCursor: String?) {
        val initial = snapshot(30)
        current.value = SessionState(id = "scroll-test", snapshot = initial, historyCursor = "older")
        show { current.value = current.value.copy(loadingEarlier = true) }
        atLatest()
        compose.onNodeWithTag("chat_history").performTouchInput { swipeDown() }
        compose.onNodeWithTag("chat_history").performScrollToIndex(0)
        val message = compose.onNodeWithText("历史消息 0", substring = true)
        val before = message.fetchSemanticsNode().boundsInRoot.top
        compose.onNodeWithTag("load_earlier").performClick()
        compose.runOnIdle {
            val older = initial.messages.take(10).mapIndexed { index, item ->
                item.copy(id = "older-$index", text = "更早消息 $index")
            }
            current.value = current.value.copy(
                snapshot = initial.copy(messages = older + initial.messages),
                loadingEarlier = false, historyCursor = nextCursor)
        }
        compose.waitForIdle()
        message.assertIsDisplayed()
        assertEquals(before, message.fetchSemanticsNode().boundsInRoot.top, 1f)
    }

    @Test fun switchingThreadsResetsHistoryReadingPosition() {
        current.value = SessionState(id="scroll-test", snapshot=snapshot(30)); show(); atLatest()
        compose.onNodeWithTag("chat_history").performTouchInput { swipeDown() }
        compose.onNodeWithTag("jump_to_latest").assertIsDisplayed()
        compose.runOnIdle { current.value = SessionState(id="other", snapshot=snapshot(40, "另一会话最新消息", "other")) }
        atLatest(); compose.onNodeWithText("另一会话最新消息").assertIsDisplayed()
    }
}
