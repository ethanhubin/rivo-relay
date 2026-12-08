package dev.rivo.relay

import androidx.activity.ComponentActivity
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.geometry.Rect
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleOwner
import androidx.lifecycle.LifecycleRegistry
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.test.platform.app.InstrumentationRegistry
import dev.rivo.relay.codex.SessionState
import dev.rivo.relay.data.LocalRuntimeCapabilities
import dev.rivo.relay.data.RelayApi
import dev.rivo.relay.data.RuntimeCapabilities
import dev.rivo.relay.data.sessionSnapshot
import dev.rivo.relay.ui.chat.*
import dev.rivo.relay.ui.theme.RivoTheme
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okio.Buffer
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import java.io.File

class CodexVideoUiTest {
    @get:Rule val compose = createAndroidComposeRule<ComponentActivity>()

    @Test fun chatVideoLinkPlaysOnNodeWithMediaOnlyAccess() {
        val source = "https://media.example/demo.mp4?version=1"
        openChatVideoLink(source, source)
    }

    @Test fun projectedLocalMp4LinkPlaysWithoutNodeFileAccess() {
        val source = "https://dsh-attachment.invalid/v1/demo/2/0/0/video.mp4"
        openChatVideoLink(source, "<$source>")
    }

    @Test fun missingLocalMp4LinkOpensPreviewWithNodeError() {
        val source = "https://dsh-attachment.invalid/v1/demo/2/0/0/video.mp4"
        openChatVideoLink(source, "<$source>", missingMessage = "DSH 主机找不到链接指向的视频文件")
    }

    private fun openChatVideoLink(source: String, destination: String, missingMessage: String? = null) {
        val bytes = InstrumentationRegistry.getInstrumentation().context.assets.open("media-fixture.mp4").use { it.readBytes() }
        val capabilities = RuntimeCapabilities.from(JSONObject(
            """{"schemaVersion":1,"operations":{"media.read":{"supported":true,"available":true}}}"""
        ))
        val snapshot = sessionSnapshot(JSONObject(
            """{"thread":{"id":"media-only","turns":[{"id":"turn","items":[{"id":"reply","type":"agentMessage","text":"[打开视频]($destination)"}]}]}}"""
        ))
        MockWebServer().use { server ->
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    val url = request.requestUrl
                    if (url?.encodedPath != "/v1/media/content" || url.queryParameter("source") != source) {
                        return MockResponse().setResponseCode(404)
                    }
                    if (missingMessage != null) return MockResponse().setResponseCode(404)
                        .setHeader("Content-Type", "application/json")
                        .setBody(JSONObject().put("error", JSONObject().put("code", "media_not_found")
                            .put("message", missingMessage)).toString())
                    return MockResponse().setHeader("Content-Type", "video/mp4").setBody(Buffer().write(bytes))
                }
            }
            server.start()
            val api = RelayApi(server.url("/").toString(), "media-only-test")
            compose.setContent { RivoTheme { CompositionLocalProvider(LocalRuntimeCapabilities provides capabilities) {
                ChatScreen(SessionState(id = snapshot.id, snapshot = snapshot), false, false, emptyList(), {},
                    onSend = { _, _, _, _ -> }, onStop = {}, onRespond = { _, _ -> }, onRefresh = {}, onLoadModels = {},
                    onEarlier = {}, readFile = { error("Expected the media endpoint") }, mediaApi = api)
            } } }
            compose.onNodeWithText("打开视频").performTouchInput { click() }
            if (missingMessage != null) {
                compose.waitUntil(10_000) { compose.onAllNodesWithText(missingMessage).fetchSemanticsNodes().isNotEmpty() }
                return@use
            }
            compose.waitUntil(10_000) {
                compose.onAllNodesWithTag("fullscreen_video_player").fetchSemanticsNodes().isNotEmpty() &&
                    compose.onAllNodesWithTag("fullscreen_video_preview").fetchSemanticsNodes().isEmpty()
            }
            compose.onNodeWithTag("fullscreen_video_error_title").assertDoesNotExist()
        }
    }

    @Test fun stoppedLifecycleDoesNotAutoplayAndStopsRequestedPlayback() {
        val target = File(compose.activity.cacheDir, "video-lifecycle-fixture.mp4")
        InstrumentationRegistry.getInstrumentation().context.assets.open("media-fixture.mp4").use { input -> target.outputStream().use { input.copyTo(it) } }
        val owner = object : LifecycleOwner {
            val registry = LifecycleRegistry(this)
            override val lifecycle: Lifecycle get() = registry
        }
        compose.runOnUiThread { owner.registry.currentState = Lifecycle.State.CREATED }
        val video = VideoViewerSource(listOf(VideoViewerItem(null, target.toURI().toString(), mimeType = "video/mp4")), 0, Rect.Zero)
        compose.mainClock.autoAdvance = false
        compose.setContent { RivoTheme { CompositionLocalProvider(LocalLifecycleOwner provides owner) {
            FullScreenVideo(video, {}, {})
        } } }
        compose.mainClock.advanceTimeBy(250)
        compose.onNodeWithTag("fullscreen_video_play_pause").assertContentDescriptionEquals("播放视频")
        compose.runOnUiThread { owner.registry.currentState = Lifecycle.State.STARTED }
        compose.onNodeWithTag("fullscreen_video_play_pause").performClick()
        compose.mainClock.advanceTimeBy(100)
        compose.onNodeWithTag("fullscreen_video_play_pause").assertContentDescriptionEquals("暂停视频")
        compose.runOnUiThread { owner.registry.currentState = Lifecycle.State.CREATED }
        compose.mainClock.advanceTimeBy(100)
        compose.onNodeWithTag("fullscreen_video_play_pause").assertContentDescriptionEquals("播放视频")
    }

    @Test fun nativeSourceSurvivesCachedPlaybackAndSpeedMenu() {
        val target = File(compose.activity.cacheDir, "video-fixture.mp4")
        InstrumentationRegistry.getInstrumentation().context.assets.open("media-fixture.mp4").use { input -> target.outputStream().use { input.copyTo(it) } }
        var forwarded: CodexLinkAttachment? = null
        val video = VideoViewerSource(listOf(VideoViewerItem(null, target.toURI().toString(), source = "/native/demo.mp4", displayName = "demo.mp4", mimeType = "video/mp4")), 0, Rect.Zero)
        compose.mainClock.autoAdvance = false
        compose.setContent { RivoTheme { CompositionLocalProvider(LocalCodexLinkForwarder provides { forwarded = it }) {
            FullScreenVideo(video, {}, {}, onShare = {})
        } } }
        compose.mainClock.advanceTimeBy(250)
        compose.onNodeWithTag("fullscreen_video_player").assertExists()
        compose.onNodeWithTag("fullscreen_video_more").performClick()
        compose.mainClock.advanceTimeBy(100)
        compose.onNodeWithTag("fullscreen_video_speed").performClick()
        compose.mainClock.advanceTimeBy(100)
        compose.onNodeWithTag("fullscreen_video_speed_menu").assertExists()
        compose.onNodeWithTag("fullscreen_video_speed_2.0").performClick()
        compose.mainClock.advanceTimeBy(100)
        compose.onNodeWithTag("fullscreen_video_more").performClick()
        compose.mainClock.advanceTimeBy(100)
        compose.mainClock.advanceTimeBy(300)
        android.os.SystemClock.sleep(250)
        val folder = File(compose.activity.getExternalFilesDir(null), "verification").apply { mkdirs() }
        InstrumentationRegistry.getInstrumentation().uiAutomation.takeScreenshot()?.let { image ->
            File(folder, "codex-video-controls.png").outputStream().use { image.compress(android.graphics.Bitmap.CompressFormat.PNG, 100, it) }; image.recycle()
        }
        compose.onNodeWithTag("fullscreen_video_forward_codex").performClick()
        compose.runOnIdle { assertEquals("/native/demo.mp4", forwarded?.source) }
    }
}
