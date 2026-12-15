package dev.rivo.relay

import dev.rivo.relay.data.ResumableDownload
import dev.rivo.relay.data.ApiException
import dev.rivo.relay.data.RelayApi
import kotlinx.coroutines.*
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.RecordedRequest
import okhttp3.mockwebserver.SocketPolicy
import org.junit.Assert.*
import org.junit.Test
import java.nio.file.Files
import java.util.concurrent.TimeUnit

class ResumableDownloadTest {
    private val client = OkHttpClient.Builder().retryOnConnectionFailure(false).build()

    @Test fun nodeRestartsBeforeFirstByteOnlyWithAStrongValidator() = runBlocking {
        val directory = Files.createTempDirectory("relay-download").toFile()
        try { for (etag in listOf("\"old\"", "W/\"old\"", "\"one\", \"two\"")) MockWebServer().use { server ->
            server.enqueue(MockResponse().setBody("").setHeader("Content-Length", "10").setHeader("ETag", etag)
                .setSocketPolicy(SocketPolicy.DISCONNECT_AT_END))
            server.enqueue(MockResponse().setBody("stable"))
            val api = RelayApi(server.url("/").toString())
            val result = withTimeout(5000) { runCatching { api.cachedFile(directory, "/sample") { _, _ -> } } }
            if (etag == "\"old\"") {
                assertEquals("stable", result.getOrThrow().readText())
                assertEquals(2, server.requestCount)
                server.takeRequest()
                assertNull(server.takeRequest().getHeader("Range"))
            } else {
                assertTrue(result.isFailure)
                assertEquals(1, server.requestCount)
            }
        } } finally { directory.deleteRecursively() }
    }

    @Test fun nodeErrorsAreShownWithoutRetryAndPublicErrorsStayGeneric() = runBlocking {
        val directory = Files.createTempDirectory("relay-download").toFile()
        try { MockWebServer().use { server ->
            val message = "文件仍在变化，请等生成完成后重试"
            repeat(2) { server.enqueue(MockResponse().setResponseCode(409)
                .setBody("""{"error":{"code":"file_changed","message":"$message"}}""")) }
            val api = RelayApi(server.url("/").toString())
            val node = runCatching { api.cachedFile(directory, "/sample") { _, _ -> } }.exceptionOrNull() as ApiException
            assertEquals(409, node.status)
            assertEquals("file_changed", node.code)
            assertEquals(message, node.message)
            assertEquals(1, server.requestCount)
            val request = Request.Builder().url(server.url("/public")).build()
            val public = runCatching { ResumableDownload.get(directory, "public", "sample", client, request) { _, _ -> } }
            assertEquals("下载失败：HTTP 409", public.exceptionOrNull()?.message)
            server.enqueue(MockResponse().setResponseCode(409)
                .setBody("""{"error":{"code":"native_host_unverified"}}"""))
            val unverified = runCatching { api.cachedFile(directory, "/sample") { _, _ -> } }.exceptionOrNull() as ApiException
            assertEquals("native_host_unverified", unverified.code)
            assertTrue(unverified.message.contains("Codex"))
            assertEquals(3, server.requestCount)
        } } finally { directory.deleteRecursively() }
    }

    @Test fun nodeResumesBrokenBodyOnceAndReplacesBytesOnVersionChange() = runBlocking {
        val directory = Files.createTempDirectory("relay-download").toFile()
        val body = "0123456789".repeat(4000)
        try { for (mode in listOf("same", "changed", "broken")) MockWebServer().use { server ->
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    val range = request.getHeader("Range")
                    if (range == null) return MockResponse().setBody(body).setHeader("ETag", "\"old\"")
                        .setSocketPolicy(SocketPolicy.DISCONNECT_DURING_RESPONSE_BODY)
                    if (mode == "changed") return MockResponse().setBody("replacement").setHeader("ETag", "\"new\"")
                    val offset = range.removePrefix("bytes=").removeSuffix("-").toInt()
                    return MockResponse().setResponseCode(206).setBody(body.substring(offset))
                        .setHeader("Content-Range", "bytes $offset-${body.lastIndex}/${body.length}").setHeader("ETag", "\"old\"")
                        .apply { if (mode == "broken") setSocketPolicy(SocketPolicy.DISCONNECT_DURING_RESPONSE_BODY) }
                }
            }
            val api = RelayApi(server.url("/").toString())
            val result = runCatching { api.cachedFile(directory, "/$mode") { _, _ -> } }
            if (mode == "broken") assertTrue(result.isFailure)
            else assertEquals(if (mode == "changed") "replacement" else body, result.getOrThrow().readText())
            assertEquals(2, server.requestCount)
            assertNull(server.takeRequest().getHeader("Range"))
            val resumed = server.takeRequest()
            assertEquals("\"old\"", resumed.getHeader("If-Range"))
            assertTrue(resumed.getHeader("Range")!!.startsWith("bytes="))
        } } finally { directory.deleteRecursively() }
    }

    @Test fun interruptedBodyResumesOnlyWithMatchingStrongValidator() = runBlocking {
        val directory = Files.createTempDirectory("relay-download").toFile()
        try { MockWebServer().use { server ->
            val body = "abcdefghij".repeat(2000)
            server.enqueue(MockResponse().setBody(body).setHeader("ETag", "\"v1\"")
                .setSocketPolicy(SocketPolicy.DISCONNECT_DURING_RESPONSE_BODY))
            val request = Request.Builder().url(server.url("/file")).build()
            assertNotNull(runCatching { ResumableDownload.get(directory, "node-a", "file", client, request) { _, _ -> } }.exceptionOrNull())
            val offset = directory.listFiles()!!.single { it.extension == "part" }.length()
            assertTrue(offset in 1 until body.length.toLong())
            server.enqueue(MockResponse().setResponseCode(206).setBody(body.substring(offset.toInt()))
                .setHeader("ETag", "\"v1\"").setHeader("Content-Range", "bytes $offset-${body.length - 1}/${body.length}"))
            val file = ResumableDownload.get(directory, "node-a", "file", client, request) { _, _ -> }
            assertEquals(body, file.readText())
            server.takeRequest()
            val resumed = server.takeRequest()
            assertEquals("bytes=$offset-", resumed.getHeader("Range"))
            assertEquals("\"v1\"", resumed.getHeader("If-Range"))
            assertEquals("identity", resumed.getHeader("Accept-Encoding"))
        } } finally { directory.deleteRecursively() }
    }

    @Test fun changedFileOrServerIgnoringRangeReplacesThePartialFile() = runBlocking {
        val directory = Files.createTempDirectory("relay-download").toFile()
        try { MockWebServer().use { server ->
            val request = Request.Builder().url(server.url("/file")).build()
            server.enqueue(MockResponse().setBody("old content").setHeader("ETag", "\"old\""))
            val oldFile = ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> }
            server.enqueue(MockResponse().setBody("new").setHeader("ETag", "\"new\""))
            val file = ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> }
            assertEquals("new", file.readText())
            assertEquals("old content", oldFile.readText()) // Already published provider/player URI stays valid.
            assertNotEquals(oldFile, file)
            server.takeRequest()
            assertEquals("bytes=11-", server.takeRequest().getHeader("Range"))
        } } finally { directory.deleteRecursively() }
    }

    @Test fun completedCacheIsRevalidatedAndNodeScopesDoNotShareBytes() = runBlocking {
        val directory = Files.createTempDirectory("relay-download").toFile()
        try { MockWebServer().use { server ->
            val request = Request.Builder().url(server.url("/file")).build()
            server.enqueue(MockResponse().setBody("one").setHeader("ETag", "\"1\""))
            val first = ResumableDownload.get(directory, "node-a", "/same/path", client, request) { _, _ -> }
            server.enqueue(MockResponse().setResponseCode(416).setHeader("Content-Range", "bytes */3").setHeader("ETag", "\"1\""))
            assertEquals("one", ResumableDownload.get(directory, "node-a", "/same/path", client, request) { _, _ -> }.readText())
            server.enqueue(MockResponse().setBody("two").setHeader("ETag", "\"2\""))
            val second = ResumableDownload.get(directory, "node-b", "/same/path", client, request) { _, _ -> }
            assertNotEquals(first, second)
            assertEquals("two", second.readText())
            server.takeRequest(); server.takeRequest()
            assertNull(server.takeRequest().getHeader("Range"))
        } } finally { directory.deleteRecursively() }
    }

    @Test fun failedRevalidationKeepsPublishedFileAndResumesOnlyNewPartialVersion() = runBlocking {
        val directory = Files.createTempDirectory("relay-download").toFile()
        try { MockWebServer().use { server ->
            val request = Request.Builder().url(server.url("/file")).build()
            server.enqueue(MockResponse().setBody("old file").setHeader("ETag", "\"old\""))
            val published = ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> }
            val fresh = "new body".repeat(3000)
            server.enqueue(MockResponse().setBody(fresh).setHeader("ETag", "\"new\"")
                .setSocketPolicy(SocketPolicy.DISCONNECT_DURING_RESPONSE_BODY))
            assertNotNull(runCatching { ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> } }.exceptionOrNull())
            assertEquals("old file", published.readText())
            val offset = directory.listFiles()!!.single { it.extension == "part" }.length()
            assertTrue(offset in 1 until fresh.length.toLong())
            server.enqueue(MockResponse().setResponseCode(206).setBody(fresh.substring(offset.toInt()))
                .setHeader("ETag", "\"new\"").setHeader("Content-Range", "bytes $offset-${fresh.length - 1}/${fresh.length}"))
            assertEquals(fresh, ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> }.readText())
            server.takeRequest(); server.takeRequest()
            assertEquals("\"new\"", server.takeRequest().getHeader("If-Range"))
        } } finally { directory.deleteRecursively() }
    }

    @Test fun invalid206AndStale416NeverPublishMixedContent() = runBlocking {
        val directory = Files.createTempDirectory("relay-download").toFile()
        try { MockWebServer().use { server ->
            val request = Request.Builder().url(server.url("/file")).build()
            server.enqueue(MockResponse().setBody("abc").setHeader("ETag", "\"v1\""))
            ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> }
            server.enqueue(MockResponse().setResponseCode(206).setBody("wrong")
                .setHeader("ETag", "\"v1\"").setHeader("Content-Range", "bytes 1-5/9"))
            server.enqueue(MockResponse().setBody("fresh").setHeader("ETag", "\"v2\""))
            assertEquals("fresh", ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> }.readText())
            server.enqueue(MockResponse().setResponseCode(416).setHeader("Content-Range", "bytes */5").setHeader("ETag", "\"changed\""))
            server.enqueue(MockResponse().setBody("changed").setHeader("ETag", "\"changed\""))
            assertEquals("changed", ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> }.readText())
            val requests = (1..5).map { server.takeRequest() }
            assertNull(requests[2].getHeader("Range")); assertNull(requests[4].getHeader("Range"))
        } } finally { directory.deleteRecursively() }
    }

    @Test fun weakOrAbsentValidatorsForceFreshReadsAndOversizedBodiesAreRejected() = runBlocking {
        val directory = Files.createTempDirectory("relay-download").toFile()
        try { MockWebServer().use { server ->
            val request = Request.Builder().url(server.url("/file")).build()
            server.enqueue(MockResponse().setBody("one").setHeader("ETag", "W/\"1\""))
            ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> }
            server.enqueue(MockResponse().setBody("two"))
            assertEquals("two", ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> }.readText())
            server.takeRequest(); assertNull(server.takeRequest().getHeader("Range"))
            server.enqueue(MockResponse().setBody("x").setHeader("Content-Length", 1024L * 1024 * 1024 + 1))
            assertTrue(runCatching { ResumableDownload.get(directory, "node", "oversized", client, request) { _, _ -> } }
                .exceptionOrNull()!!.message.orEmpty().contains("1 GiB"))
        } } finally { directory.deleteRecursively() }
    }

    @Test fun cancellationClosesWriterBeforeTheSameKeyCanRetry() = runBlocking {
        val directory = Files.createTempDirectory("relay-download").toFile()
        try { MockWebServer().use { server ->
            val request = Request.Builder().url(server.url("/file")).build()
            server.enqueue(MockResponse().setSocketPolicy(SocketPolicy.NO_RESPONSE))
            val waiting = launch { ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> } }
            withContext(Dispatchers.IO) { assertNotNull(server.takeRequest(3, TimeUnit.SECONDS)) }
            withTimeout(3000) { waiting.cancelAndJoin() }
            server.enqueue(MockResponse().setBody("retry").setHeader("ETag", "\"v1\""))
            assertEquals("retry", withTimeout(3000) { ResumableDownload.get(directory, "node", "file", client, request) { _, _ -> } }.readText())
        } } finally { directory.deleteRecursively() }
    }
}
