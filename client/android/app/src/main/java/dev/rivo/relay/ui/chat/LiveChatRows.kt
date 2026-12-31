package dev.rivo.relay.ui.chat

import androidx.compose.runtime.*
import dev.rivo.relay.codex.SessionState
import dev.rivo.relay.data.*

/** Both session identity and the original message references must match, including after a page prepend. */
@Composable
internal fun rememberLiveMessages(snapshot: SessionSnapshot?, session: State<SessionState>?): State<LiveMessages?> {
    val base = snapshot?.messages
    return remember(session, snapshot?.id, base) {
        derivedStateOf(structuralEqualityPolicy()) {
            val current = session?.value?.snapshot
            (current?.messages as? LiveMessages)?.takeIf { current.id == snapshot?.id && it.appliesTo(base) }
        }
    }
}

internal fun NativeTimelineRow.withOutput(live: LiveMessages?): NativeTimelineRow {
    if (live == null) return this
    return when (this) {
        is NativeTimelineRow.Notice -> this
        is NativeTimelineRow.Message -> {
            val current = live.resolve(message)
            if (current === message) this else NativeTimelineRow.Message(current)
        }
        is NativeTimelineRow.Activities -> {
            // A collapsed command group may contain thousands of items. Assistant text
            // and hidden reasoning cannot change any of them.
            if (live.replacements.values.none { it.type == "commandExecution" || it.type == "fileChange" || it.type == "plan" } ||
                messages.none { live.resolve(it) !== it }) this
            else NativeTimelineRow.Activities(messages.map(live::resolve))
        }
    }
}

/** Lazy items own their subscriptions. Output in a different row leaves this scope unchanged. */
@Composable
internal fun rememberLiveRow(row: NativeTimelineRow, live: State<LiveMessages?>): State<NativeTimelineRow> =
    remember(row, live) { derivedStateOf(structuralEqualityPolicy()) { row.withOutput(live.value) } }
