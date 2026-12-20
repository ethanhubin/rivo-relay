package dev.rivo.relay

import dev.rivo.relay.data.*
import dev.rivo.relay.ui.chat.*
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.MockResponse
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.IOException

class ImageUploadTest {
    @get:Rule val directory = TemporaryFolder()

    @Test fun fortyMiBTransportSendsOriginalsSeparatelyAndOnlyReferencesInTurn() = runBlocking {
        val server = MockWebServer()
        server.start()
        try {
            val api = RelayApi(server.url("/").toString())
            val images = List(10) { index -> DraftImage("$index", ByteArray(4 * 1024 * 1024) { index.toByte() }) }
            val paths = ImageUpload().stage(images, { mime, bytes ->
                val result = JSONObject().put("type", "localImage").put("path", "/node/${bytes.first()}")
                    .put("sha256", imageDigest(bytes)).put("size", bytes.size)
                server.enqueue(MockResponse().setBody(result.toString()))
                val receipt = api.uploadImage("thread", false, mime, bytes)
                val request = server.takeRequest()
                assertEquals("/v1/threads/thread/attachments?name=image&imageMime=image%2Fjpeg", request.path)
                assertEquals("application/octet-stream", request.getHeader("Content-Type"))
                assertArrayEquals(bytes, request.body.readByteArray())
                receipt
            }) {}
            server.enqueue(MockResponse().setBody("{}"))
            api.call("/v1/threads/thread/turns", "POST", JSONObject().put("input", nativeInputs("图", images, emptyList(), paths)))
            val turn = server.takeRequest()
            assertTrue(turn.bodySize < 1024)
            assertEquals(11, JSONObject(turn.body.readUtf8()).getJSONArray("input").length())
            assertEquals(11, server.requestCount)
        } finally { server.shutdown() }
    }

    @Test fun interruptedBatchReusesVerifiedImagesAndPreservesDuplicatesInOrder() = runBlocking {
        val stage = ImageUpload()
        val images = listOf(1, 2, 1, 3).map { DraftImage("draft", byteArrayOf(it.toByte())) }
        val calls = mutableListOf<Int>()
        suspend fun upload(mime: String, bytes: ByteArray): JSONObject {
            assertEquals("image/jpeg", mime)
            val n = bytes.first().toInt()
            calls.add(n)
            if (calls.size == 2) throw IOException("offline")
            return JSONObject().put("type", "localImage").put("path", "/node/$n")
                .put("sha256", imageDigest(bytes)).put("size", bytes.size)
        }
        try { stage.stage(images, ::upload) {}; fail() } catch (_: IOException) {}
        val paths = stage.stage(images, ::upload) {}
        assertEquals(listOf(1, 2, 2, 3), calls)
        val input = nativeInputs("海报", images, emptyList(), paths)
        assertFalse(input.toString().contains("base64"))
        assertEquals(listOf("/node/1", "/node/2", "/node/1", "/node/3"),
            (1..4).map { input.getJSONObject(it).getString("path") })
    }

    @Test fun corruptReceiptNeverBecomesAReference() = runBlocking {
        val stage = ImageUpload()
        val images = listOf(DraftImage("image", byteArrayOf(1)))
        var calls = 0
        repeat(2) {
            try {
                stage.stage(images, { _, _ ->
                    calls++
                    JSONObject().put("type","localImage").put("path","/x").put("size",1).put("sha256","wrong")
                }) {}
                fail()
            } catch (_: IllegalArgumentException) {}
        }
        assertEquals(2, calls)
        assertEquals(10, RuntimeCapabilities.Legacy.imageLimit)
        val operations = JSONObject()
        for (op in listOf("attachments.images","attachments.imageUpload","files.upload"))
            operations.put(op, JSONObject().put("supported",true).put("available",true))
        assertEquals(30, RuntimeCapabilities.from(JSONObject().put("schemaVersion",1).put("operations",operations)).imageLimit)
    }

    @Test fun originalsSurviveCheckpointAndLegacyJsonStillLoads() = runBlocking {
        val store = ConversationStore(directory.root)
        val images = List(30) { i -> StoredDraftImage("图$i", ByteArray(65536) { i.toByte() }) }
        val draft = ConversationDraft("原图", images)
        store.saveDraft("t", draft)
        val file = directory.root.listFiles()!!.single()
        assertTrue(file.length() < 30 * 65536 + 4096)
        store.checkpointSentDraft("s", "t", draft)
        file.delete()
        val restored = ConversationStore(directory.root).loadDraft("t")
        assertEquals(30, restored.images.size)
        images.forEachIndexed { i, image -> assertArrayEquals(image.bytes, restored.images[i].bytes) }
        file.writeText("""{"images":[{"id":"old","bytes":"AQID"}]}""")
        assertArrayEquals(byteArrayOf(1,2,3), ConversationStore(directory.root).loadDraft("t").images.single().bytes)
    }
}
