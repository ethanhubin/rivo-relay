package dev.rivo.relay.ui.chat

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.security.MessageDigest

internal suspend fun imageDigest(bytes: ByteArray): String = withContext(Dispatchers.Default) {
    MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }
}

/** One composer and destination only. Never cache a failed upload or a turn submission. */
internal class ImageUpload {
    private val paths = mutableMapOf<String, String>()

    suspend fun stage(images: List<DraftImage>, upload: suspend (String, ByteArray) -> JSONObject,
                      progress: (Int) -> Unit): List<String> {
        require(images.size <= 30 && images.all { it.bytes.size in 1..20 * 1024 * 1024 } &&
            images.sumOf { it.bytes.size.toLong() } <= 40L * 1024 * 1024) {
            "最多 30 张图片，单张 20 MiB，总计 40 MiB"
        }
        return images.mapIndexed { index, image ->
            currentCoroutineContext().ensureActive()
            progress(index + 1)
            val digest = imageDigest(image.bytes)
            paths.getOrPut(digest) {
                val result = upload(image.mimeType, image.bytes)
                require(result.optString("type") == "localImage" && result.optString("sha256") == digest &&
                    result.optLong("size") == image.bytes.size.toLong() && result.optString("path").isNotBlank()) {
                    "节点返回的图片校验结果不一致"
                }
                result.getString("path")
            }
        }
    }
}
