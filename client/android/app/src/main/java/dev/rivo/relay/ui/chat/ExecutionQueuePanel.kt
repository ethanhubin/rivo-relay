package dev.rivo.relay.ui.chat

import androidx.compose.animation.animateContentSize
import androidx.compose.foundation.gestures.detectDragGesturesAfterLongPress
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CornerSize
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.zIndex
import dev.rivo.relay.data.QueueTask
import dev.rivo.relay.data.string
import dev.rivo.relay.data.objects
import kotlin.math.roundToInt

/** QiGuang CodexQueuePanel: three-row summary, expand, edit/withdraw, steer and long-press reorder. */
@Composable
fun ExecutionQueuePanel(threadId: String, tasks: List<QueueTask>, enabled: Boolean, canSteer: Boolean,
    onEdit: (QueueTask) -> Unit, onWithdraw: (QueueTask) -> Unit, onSteer: (QueueTask) -> Unit,
    onReorder: (List<String>, List<String>) -> Unit, nativeQueue: Boolean = false, onView: (QueueTask) -> Unit = {}) {
    var expanded by rememberSaveable(threadId) { mutableStateOf(false) }
    var order by remember(tasks) { mutableStateOf(tasks) }
    var dragging by remember(threadId) { mutableStateOf<String?>(null) }
    var offset by remember(threadId) { mutableFloatStateOf(0f) }
    val threshold = with(LocalDensity.current) { 28.dp.toPx() }
    LaunchedEffect(tasks) { dragging = null; offset = 0f; if (tasks.size <= 3) expanded = false }
    CompositionLocalProvider(LocalMinimumInteractiveComponentSize provides 44.dp) {
    Surface(Modifier.fillMaxWidth()
        // Cross the composer's 8dp top gap, then overlap by 2dp.
        .offset(y = 8.dp + 2.dp)
        // Composer inset (12dp) + top corner radius (28dp).
        .padding(horizontal = 40.dp).testTag("execution_queue"),
        shape = MaterialTheme.shapes.small.copy(bottomStart = CornerSize(0.dp), bottomEnd = CornerSize(0.dp)),
        color = MaterialTheme.colorScheme.surfaceContainerLow,
        shadowElevation = 2.dp) {
        Column(Modifier.animateContentSize().padding(bottom = 2.dp)) {
            if (nativeQueue) Text("待发消息 · ${tasks.size}", modifier = Modifier.padding(horizontal = 16.dp, vertical = 6.dp),
                style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Column(Modifier.heightIn(max = 220.dp).verticalScroll(rememberScrollState()).padding(horizontal = 16.dp)) {
                val visibleTasks = if (nativeQueue || expanded) order else order.take(3)
                visibleTasks.forEachIndexed { itemIndex, task ->
                    key(task.id) {
                        Row(Modifier.fillMaxWidth().testTag("queue_item_${task.id}")
                            .offset { IntOffset(0, if (dragging == task.id) offset.roundToInt() else 0) }.zIndex(if (dragging == task.id) 1f else 0f)
                            .codexPanelSwipe(tasks.size, expanded, !nativeQueue && tasks.size > 3) { expanded = it }
                            .pointerInput(task.id, enabled, tasks, nativeQueue) {
                                if (enabled && !nativeQueue && task.status == "waiting") detectDragGesturesAfterLongPress(
                                    onDragStart = { dragging = task.id; offset = 0f },
                                    onDragCancel = { dragging = null; order = tasks; offset = 0f },
                                    onDragEnd = {
                                        val before = tasks.filter { it.status == "waiting" }.map { it.id }
                                        val after = order.filter { it.status == "waiting" }.map { it.id }
                                        dragging = null; offset = 0f
                                        if (before != after) onReorder(after, before)
                                    },
                                    onDrag = { change, amount ->
                                        change.consume(); offset += amount.y
                                        val index = order.indexOfFirst { it.id == task.id }
                                        val target = index + if (offset > threshold) 1 else if (offset < -threshold) -1 else 0
                                        if (target != index && target in (if (expanded) order.indices else 0 until minOf(3, order.size)) && order[target].status == "waiting") {
                                            order = order.toMutableList().apply { add(target, removeAt(index)) }; offset = 0f
                                        }
                                    })
                            }.heightIn(min = 44.dp), verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                            Text(if (task.status == "running") "●" else "○", modifier = Modifier.width(18.dp), color = MaterialTheme.colorScheme.primary)
                            Column(Modifier.weight(1f)) {
                                val sending = task.status in setOf("submitting", "pending_accepted", "dispatching")
                                val awaitingConfirmation = task.status in setOf("unknown", "pending_unknown")
                                val preview = task.text.ifBlank { if (nativeQueue) "附件消息" else "附件任务" }
                                if (awaitingConfirmation) ProvideTextStyle(MaterialTheme.typography.bodyMedium) {
                                    ShimmeringStageText(preview,
                                        modifier = Modifier.testTag("queue_pending_${task.id}"),
                                        maxLines = 1, overflow = TextOverflow.Ellipsis)
                                } else Text(preview, modifier = Modifier.pendingMessageShimmer(sending),
                                    maxLines = 1, overflow = TextOverflow.Ellipsis, style = MaterialTheme.typography.bodyMedium)
                                if (!sending && !awaitingConfirmation && task.status != "waiting") Text(
                                    if (task.status == "running") "执行中" else "执行未完成",
                                    style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                                if (nativeQueue && task.raw.string("placement") == "steering") Text("已移至当前轮次",
                                    style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                                if (nativeQueue && task.text.isNotBlank() && task.hasNativeAttachments) Text("含附件",
                                    style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                            }
                            if (nativeQueue) {
                                if (task.nativeRevision.isNotBlank()) NativeQueueActions(task, enabled, canSteer, onView, onEdit, onWithdraw, onSteer)
                            } else {
                                if (task.status == "waiting" && canSteer) TextButton(onClick = { onSteer(task) },
                                    enabled = enabled && dragging == null && task.raw.string("mode") != "plan" && task.raw.optJSONObject("review") == null,
                                    contentPadding = PaddingValues(vertical = 8.dp), modifier = Modifier.width(48.dp).testTag("queue_steer_${task.id}")) { Text("引导", Modifier.fillMaxWidth(), textAlign = TextAlign.End) }
                                if (task.status in setOf("waiting", "failed")) TextButton(onClick = { onEdit(task) }, enabled = enabled && dragging == null,
                                    contentPadding = PaddingValues(vertical = 8.dp), modifier = Modifier.width(48.dp).testTag("queue_edit_${task.id}")) { Text(if (canSteer) "编辑" else "撤回", Modifier.fillMaxWidth(), textAlign = TextAlign.End) }
                                else if (task.status == "unknown") TextButton(onClick = { onWithdraw(task) }, enabled = enabled && dragging == null,
                                    contentPadding = PaddingValues(vertical = 8.dp), modifier = Modifier.width(48.dp)) { Text("移除", Modifier.fillMaxWidth(), textAlign = TextAlign.End) }
                            }
                        }
                        if (itemIndex < visibleTasks.lastIndex) HorizontalDivider(Modifier.padding(start = 24.dp), color = MaterialTheme.colorScheme.outlineVariant)
                    }
                }
            }
        }
    }
    }
}

@Composable
private fun NativeQueueActions(task: QueueTask, enabled: Boolean, canSteer: Boolean,
    onView: (QueueTask) -> Unit, onEdit: (QueueTask) -> Unit, onWithdraw: (QueueTask) -> Unit, onSteer: (QueueTask) -> Unit) {
    var open by remember { mutableStateOf(false) }
    Box {
        TextButton(onClick = { open = true }, contentPadding = PaddingValues(vertical = 8.dp),
            modifier = Modifier.width(48.dp).testTag("native_queue_actions_${task.id}")) { Text("管理") }
        DropdownMenu(expanded = open, onDismissRequest = { open = false }) {
            DropdownMenuItem(text = { Text("查看消息") }, onClick = { open = false; onView(task) })
            if (task.canEditNativeText) DropdownMenuItem(text = { Text("编辑文字") }, enabled = enabled,
                onClick = { open = false; onEdit(task) })
            if (task.canSteerNative && canSteer) DropdownMenuItem(text = { Text("移至当前轮次") }, enabled = enabled,
                onClick = { open = false; onSteer(task) })
            DropdownMenuItem(text = { Text("撤回消息") }, enabled = enabled, onClick = { open = false; onWithdraw(task) })
        }
    }
}
