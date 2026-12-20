package dev.rivo.relay.data

import java.io.IOException
import java.security.MessageDigest
import javax.net.ssl.SSLException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import org.json.JSONObject

internal const val IMAGE_CHUNK_BYTES = 512 * 1024

internal suspend fun imageDigest(bytes: ByteArray): String = withContext(Dispatchers.Default) {
    MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }
}

/** Only the idempotent staging endpoint may be retried. Offset -1 probes the
 * node for a durable offset or a completed receipt, including after a lost ACK. */
internal suspend fun resumeImage(size: Int, digest: String,
    send: suspend (offset: Int, length: Int) -> JSONObject): JSONObject {
    require(size in 1..20 * 1024 * 1024)
    var offset = -1
    var failures = 0
    var highWater = 0
    while (true) {
        currentCoroutineContext().ensureActive()
        val length = if (offset < 0) 0 else minOf(IMAGE_CHUNK_BYTES, size - offset)
        try {
            val result = send(offset, length)
            if (result.optString("type") == "localImage") {
                require(result.optString("sha256") == digest && result.optLong("size") == size.toLong() &&
                    result.optString("path").isNotBlank()) { "节点返回的图片校验结果不一致" }
                return result
            }
            val next = result.optLong("offset", -1)
            require(next in 0 until size.toLong()) { "节点返回的续传位置无效" }
            if (offset >= 0 && next <= offset) throw IOException("节点尚未确认图片分片")
            offset = next.toInt()
            if (offset > highWater) {
                highWater = offset
                failures = 0
            }
        } catch (error: IOException) {
            currentCoroutineContext().ensureActive()
            if (error is SSLException ||
                error is ApiException && error.status !in setOf(408, 429, 502, 503, 504) ||
                failures >= 5) throw error
            delay(500L shl failures++)
            offset = -1
        }
    }
}
