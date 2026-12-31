package dev.rivo.relay.ui.chat

/**
 * Freeze complete paragraphs at blank lines outside fences. The final line can still become
 * a table header, a directive or a fence, so it always belongs to the editable suffix.
 * Keep source slices verbatim (including CRLF) for corrections and selection.
 */
internal class StreamingMarkdown {
    private var previous = ""
    private var scanned = 0
    private var start = 0
    private var fence: MarkdownFence? = null
    private var reviewFence: MarkdownFence? = null
    private val settled = mutableListOf<String>()

    fun split(source: String): List<String> {
        if (!source.startsWith(previous)) {
            previous = ""
            scanned = 0
            start = 0
            fence = null
            reviewFence = null
            settled.clear()
        }
        var end = source.indexOf('\n', previous.length)
        while (end >= 0) {
            val line = source.substring(scanned, end).removeSuffix("\r")
            val opening = fence
            if (opening == null) fence = markdownFenceAt(line)
            else if (opening.closes(line)) fence = null
            // Review directives also accept indented fences. Split only when both parsers agree.
            reviewFence = reviewFenceAfter(reviewFence, line)
            if (line.isBlank() && fence == null && reviewFence == null) {
                val part = source.substring(start, end + 1)
                if (part.isNotBlank()) {
                    settled += part
                    start = end + 1
                }
            }
            scanned = end + 1
            end = source.indexOf('\n', scanned)
        }
        previous = source
        return if (start == source.length) settled.toList() else settled + source.substring(start)
    }
}
