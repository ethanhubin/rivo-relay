package dev.rivo.relay.data

/**
 * A full, immutable read view for the controller, with a sparse set of live item replacements.
 * A batch always starts from the same native head, never a chain of previous revisions.
 * Pagination, native corrections and new items establish a new base.
 */
internal class LiveMessages private constructor(
    val base: List<NativeMessage>,
    val index: NativeMessageIndex,
    val replacements: Map<Int, NativeMessage>,
) : AbstractList<NativeMessage>(), RandomAccess {
    override val size get() = base.size
    override fun get(index: Int): NativeMessage = replacements[index] ?: base[index]

    // StateFlow compares consecutive snapshots. Equal bases let us skip the unchanged prefix.
    override fun equals(other: Any?): Boolean = when {
        this === other -> true
        other is LiveMessages && base === other.base -> replacements == other.replacements
        else -> super.equals(other)
    }

    override fun hashCode(): Int = super.hashCode()

    private val byOriginal = java.util.IdentityHashMap<NativeMessage, NativeMessage>(replacements.size).apply {
        for ((position, message) in replacements) put(base[position], message)
    }

    // A refresh can recreate a list with the same immutable records. Only apply replacements
    // whose exact originals are still in the displayed slots, even across conflated emissions.
    fun appliesTo(records: List<NativeMessage>?): Boolean = records === base ||
        (records != null && records.size == size && replacements.keys.all { records[it] === base[it] })

    fun resolve(message: NativeMessage): NativeMessage = byOriginal[message] ?: message

    companion object {
        fun replace(messages: List<NativeMessage>, index: NativeMessageIndex, changes: Map<Int, NativeMessage>): LiveMessages {
            val previous = messages as? LiveMessages
            val merged = previous?.replacements.orEmpty() + changes
            return LiveMessages(previous?.base ?: messages, index, merged)
        }
    }
}
