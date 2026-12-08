package dev.rivo.relay

import android.graphics.Bitmap
import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.systemBarsPadding
import androidx.compose.material3.Surface
import androidx.compose.ui.Modifier
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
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
import java.io.File
import java.util.Base64

@RunWith(AndroidJUnit4::class)
class ModelPickerUiTest {
    @get:Rule val compose = createAndroidComposeRule<ComponentActivity>()

    private fun model(provider: String, id: String, name: String, source: String): JSONObject {
        val identity = JSONArray(listOf(provider, id)).toString().toByteArray(Charsets.UTF_8)
        return JSONObject()
            .put("model", "dsh-model:" + Base64.getUrlEncoder().withoutPadding().encodeToString(identity))
            .put("displayName", "$name · $source")
    }

    @Test fun currentModelStaysVisibleAndSearchPreservesProviderIdentity() {
        val api = model("deepseek-api", "flash", "DeepSeek-V4.1-Flash", "DeepSeek API")
        val account = model("deepseek-account", "flash", "DeepSeek-V4.1-Flash", "DeepSeek Account")
        val qwen = model("qwen", "qwen6", "Qwen4 35B A3B · UD-Q6_K · 512K", "Qwen4 35B")
        val options = listOf(
            api,
            model("deepseek-api", "pro", "DeepSeek-V4-Pro", "DeepSeek API"),
            account,
            model("deepseek-account", "pro", "DeepSeek-V4-Pro", "DeepSeek Account"),
            model("qwen-flash", "flash", "Qwen3.8 Flash Next · IQ3_S · 262K · 均衡", "Qwen3.8 Flash Next"),
            qwen,
            model("qwen", "qwen4", "Qwen4 35B A3B · IQ4_XS · 512K", "Qwen4 35B"),
            model("qwen", "qwen4-open", "Qwen4 35B A3B OpenUncensored · IQ4_XS · 256K · 预留 10 GiB", "Qwen4 35B"),
        )
        val snapshot = sessionSnapshot(JSONObject()
            .put("thread", JSONObject().put("id", "fixture").put("name", "新会话"))
            .put("settings", JSONObject().put("model", api.getString("model")))
            .put("status", "idle"))
        var submittedModel: String? = null
        compose.setContent {
            RivoTheme {
                Surface(Modifier.fillMaxSize().systemBarsPadding()) {
                    ChatScreen(
                        SessionState(id = snapshot.id, snapshot = snapshot), false, false, options, {},
                        onSend = { _, _, _, _ -> }, onStop = {}, onRespond = { _, _ -> },
                        onRefresh = {}, onLoadModels = {}, onEarlier = {}, readFile = { JSONObject() },
                        onSettingsChange = { submittedModel = it.getString("model") },
                    )
                }
            }
        }

        compose.onNodeWithTag("conversation_configuration", useUnmergedTree = true)
            .assertTextEquals("DeepSeek-V4.1-Flash · DeepSeek API")
        compose.onNodeWithTag("conversation_status").performClick()
        compose.onNodeWithTag("composer_model").assertTextContains("当前模型").performClick()
        compose.onNode(hasText("DeepSeek API") and hasAnyAncestor(hasTestTag("model_picker_current"))).assertIsDisplayed()
        compose.onNodeWithTag("composer_model_${api.getString("model")}").assertIsSelected()
        evidence("model-picker")

        compose.onNodeWithTag("model_picker_list")
            .performScrollToNode(hasText("Qwen4 35B A3B OpenUncensored"))
        compose.onNode(hasText("DeepSeek API") and hasAnyAncestor(hasTestTag("model_picker_current"))).assertIsDisplayed()

        val search = compose.onNodeWithTag("model_picker_search")
        search.performClick().performTextInput("512k ud-q6_k")
        compose.onNodeWithTag("composer_model_${qwen.getString("model")}").assertIsDisplayed()
        compose.onNodeWithTag("composer_model_${api.getString("model")}").assertDoesNotExist()
        compose.onNode(hasText("DeepSeek API") and hasAnyAncestor(hasTestTag("model_picker_current"))).assertIsDisplayed()

        search.performTextReplacement("deepseek account flash")
        compose.onNodeWithTag("composer_model_${account.getString("model")}").performClick()
        compose.onNodeWithTag("model_picker").assertDoesNotExist()
        compose.onNodeWithTag("composer_model").assertTextContains("DeepSeek-V4.1-Flash · DeepSeek Account")
        compose.runOnIdle { assertEquals(account.getString("model"), submittedModel) }
    }

    private fun evidence(name: String) {
        compose.waitForIdle()
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val directory = File(instrumentation.targetContext.getExternalFilesDir(null), "verification").apply { mkdirs() }
        instrumentation.uiAutomation.takeScreenshot()?.let { bitmap ->
            try { File(directory, "$name.png").outputStream().use { bitmap.compress(Bitmap.CompressFormat.PNG, 100, it) } }
            finally { bitmap.recycle() }
        }
    }
}
