package dev.rivo.relay

import dev.rivo.relay.data.*
import java.io.IOException
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.test.runTest
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class ResumableImageUploadTest {
    @Test fun lostChunkAndFinalReplyAreReconciledWithoutReplayingBytesOrTurns() = runBlocking {
        val server = MockWebServer()
        server.start()
        try {
            val api = RelayApi(server.url("/").toString())
            val ops = JSONObject()
            for (op in listOf("attachments.images", "attachments.imageUpload", "attachments.imageResume", "files.upload"))
                ops.put(op, JSONObject().put("supported", true).put("available", true))
            server.enqueue(MockResponse().setBody(JSONObject().put("capabilities",
                JSONObject().put("schemaVersion", 1).put("operations", ops)).toString()))
            api.call("/v1/node")
            server.takeRequest()
            val bytes = ByteArray(IMAGE_CHUNK_BYTES + 120) { (it % 251).toByte() }
            val digest = imageDigest(bytes)
            val receipt = JSONObject().put("type", "localImage").put("path", "/node/image.jpg")
                .put("sha256", digest).put("size", bytes.size)
            server.enqueue(MockResponse().setBody("""{"offset":0}"""))
            server.enqueue(MockResponse().setResponseCode(502).setBody("Bad Gateway"))
            server.enqueue(MockResponse().setBody("""{"offset":$IMAGE_CHUNK_BYTES}"""))
            server.enqueue(MockResponse().setResponseCode(502).setBody("""{"error":{"code":"tunnel_unavailable"}}"""))
            server.enqueue(MockResponse().setBody(receipt.toString()))
            assertEquals("/node/image.jpg", api.uploadImage("t", false, "image/jpeg", bytes).getString("path"))
            assertEquals(6, server.requestCount)
            for (offset in listOf(-1, 0, -1, IMAGE_CHUNK_BYTES, -1)) {
                val req = server.takeRequest()
                assertEquals("/v1/threads/t/attachments/chunks", req.requestUrl!!.encodedPath)
                assertEquals(digest, req.requestUrl!!.queryParameter("sha256"))
                assertEquals("$offset", req.requestUrl!!.queryParameter("offset"))
                if (offset == -1) assertEquals("0", req.getHeader("Content-Length"))
                else assertArrayEquals(bytes.copyOfRange(offset, minOf(offset + IMAGE_CHUNK_BYTES, bytes.size)),
                    req.body.readByteArray())
            }
        } finally { server.shutdown() }
    }

    @Test fun transientFailuresAreBoundedEvenWithSuccessfulProbes() = runTest {
        var writes = 0
        try {
            resumeImage(100, "digest") { offset, _ ->
                if (offset == -1) JSONObject().put("offset", 10)
                else {
                    assertEquals(10, offset)
                    writes++
                    throw IOException("connection lost")
                }
            }
            fail()
        } catch (_: IOException) {}
        assertEquals(6, writes)
    }

    @Test fun permanentRejectionsCancellationAndBadReceiptsStopImmediately() = runTest {
        val failures = listOf(ApiException(401, "unauthorized", "auth"), ApiException(422, "checksum", "bad"),
            CancellationException("cancel"))
        for (error in failures) {
            var requests = 0
            try { resumeImage(1, "digest") { _, _ -> requests++; throw error }; fail() }
            catch (e: Exception) { assertSame(error, e) }
            assertEquals(1, requests)
        }
        for (invalid in listOf(JSONObject().put("offset", 2), JSONObject().put("type", "localImage")
                .put("size", 1).put("path", "/wrong").put("sha256", "wrong"))) {
            try { resumeImage(1, "digest") { _, _ -> invalid }; fail() }
            catch (_: IllegalArgumentException) {}
        }
        assertFalse(RuntimeCapabilities.Legacy.allows("attachments.imageResume"))
    }
}
