package dev.rivo.relay.ui.chat

import dev.rivo.relay.data.NativeMessage
import dev.rivo.relay.data.LiveMessages
import dev.rivo.relay.data.string
import org.json.JSONObject

internal data class NativeMediaIdentity(val turnId: String, val itemId: String)

internal fun nativeMediaIndex(assets: List<JSONObject>): Map<NativeMediaIdentity, JSONObject> = buildMap {
    assets.forEach { asset ->
        val key = NativeMediaIdentity(asset.string("turnId"), asset.string("itemId"))
        if (!containsKey(key) || get(key)?.string("status") != "ready") put(key, asset)
    }
}

internal fun nativeMediaSourceIndex(assets: List<JSONObject>): Map<String, JSONObject> = buildMap {
    assets.forEach { asset ->
        listOf(asset.string("source"), asset.string("originalUrl")).filter(String::isNotBlank).forEach { source ->
            if (!containsKey(source)) put(source, asset)
        }
    }
}

internal data class GeneratedMediaRequest(val identity: NativeMediaIdentity, val status: String, val source: String)
internal fun generatedMediaRequests(messages: List<NativeMessage>): List<GeneratedMediaRequest> = messages.mapNotNull { message ->
    if (message.type != "imageGeneration") null else
        (if (message.raw.optBoolean("mediaRef")) message.raw.string("result").takeIf(String::isNotBlank)
         else generatedImageSource(message, emptyMap()))?.let {
        GeneratedMediaRequest(NativeMediaIdentity(message.turnId, message.id), message.raw.string("status"), it)
    }
}

/** Scoped to a node/thread. Unchanged immutable messages retain their parsed references. */
internal class NativeGalleryCache(private val parseImages: ((String) -> List<String>)? = null) {
    private data class Entry(val message: NativeMessage, val text: String, val markdownSources: List<String>, val sources: List<String>)
    private val entries = mutableMapOf<NativeMediaIdentity, Entry>()
    private var directory: String? = null

    private val ordered = java.util.TreeMap<Int, List<String>>()
    private var base: List<NativeMessage>? = null
    private var applied = emptyMap<Int, NativeMessage>()
    private var gallery = emptyList<String>()

    private fun entry(message: NativeMessage, cwd: String, assets: Map<NativeMediaIdentity, JSONObject>,
        checkCancelled: (() -> Unit)?): List<String> {
        val identity = NativeMediaIdentity(message.turnId, message.id)
        val old = entries[identity]
        if (old?.message === message && message.type != "imageGeneration") return old.sources
        val markdown = if (old?.text == message.text) old.markdownSources else
            if ('[' in message.text) parseImages?.invoke(message.text) ?: parsedChatMarkdown(message.text, checkCancelled).imageSources else emptyList()
        val result = buildList {
            message.content.forEach { nativeImageSource(it, cwd)?.let(::add) }
            markdown.forEach { source ->
                (if (source.startsWith("data:image/") || isHttpWebLink(source)) source else nativeFilePath(source, cwd))?.let(::add)
            }
            if (message.type == "imageGeneration") generatedImageSource(message, assets)?.let(::add)
        }
        if (result.isEmpty()) entries.remove(identity)
        else entries[identity] = Entry(message, message.text, markdown, result)
        return result
    }

    @Synchronized
    fun sources(messages: List<NativeMessage>, cwd: String, assets: Map<NativeMediaIdentity, JSONObject>, checkCancelled: (() -> Unit)? = null): List<String> {
        if (directory != cwd) { entries.clear(); directory = cwd }
        base = null
        ordered.clear()
        val retained = hashSetOf<NativeMediaIdentity>()
        messages.forEachIndexed { position, message ->
            checkCancelled?.invoke()
            if (message.content.isEmpty() && message.type != "imageGeneration" && '[' !in message.text) return@forEachIndexed
            val sources = entry(message, cwd, assets, checkCancelled)
            if (sources.isNotEmpty()) {
                ordered[position] = sources
                retained += NativeMediaIdentity(message.turnId, message.id)
            }
        }
        entries.keys.retainAll(retained)
        base = messages
        applied = emptyMap()
        gallery = ordered.values.flatten().distinct()
        return gallery
    }

    // A conflated observer can skip any number of revisions. Each overlay includes all changes
    // since the structural head, so compare against the last successfully applied overlay.
    @Synchronized
    fun update(live: LiveMessages?, checkCancelled: (() -> Unit)? = null): List<String> {
        val messages = base ?: return emptyList()
        if (live != null && !live.appliesTo(messages)) return gallery
        val replacements = live?.replacements.orEmpty()
        var changed = false
        for (position in applied.keys + replacements.keys) {
            if (applied[position] === replacements[position]) continue
            val message = replacements[position] ?: messages[position]
            // SSE output cannot change generated media assets.
            val sources = entry(message, requireNotNull(directory), emptyMap(), checkCancelled)
            if (sources == ordered[position].orEmpty()) continue
            if (sources.isEmpty()) ordered.remove(position) else ordered[position] = sources
            changed = true
        }
        applied = replacements
        if (changed) gallery = ordered.values.flatten().distinct()
        return gallery
    }
}
