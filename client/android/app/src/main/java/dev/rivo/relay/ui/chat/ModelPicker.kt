package dev.rivo.relay.ui.chat

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import dev.rivo.relay.data.string
import org.json.JSONArray
import org.json.JSONObject
import java.util.Base64

internal const val DSH_MODEL_PREFIX = "dsh-model:"

internal fun JSONObject.catalogModelId(): String = string("model").ifBlank { string("id") }

internal data class ModelDisplay(val name: String, val provider: String = "", val specs: List<String> = emptyList()) {
    val identityLabel: String get() = listOf(name, provider).filter(String::isNotBlank).joinToString(" · ")
    val details: String get() = specs.joinToString(" · ")
}

internal fun modelDisplay(id: String, entry: JSONObject? = null): ModelDisplay {
    val label = entry?.string("displayName").orEmpty()
    if (!id.startsWith(DSH_MODEL_PREFIX)) return ModelDisplay(label.ifBlank { id })

    // DSH appends the provider to its native label, which may already contain specs.
    val parts = label.split(" · ").map(String::trim).filter(String::isNotBlank)
    if (parts.size >= 2) return ModelDisplay(parts.first(), parts.last(), parts.drop(1).dropLast(1))

    val identity = runCatching {
        JSONArray(String(Base64.getUrlDecoder().decode(id.removePrefix(DSH_MODEL_PREFIX)), Charsets.UTF_8))
    }.getOrNull()
    return ModelDisplay(
        label.ifBlank { identity?.optString(1).orEmpty().ifBlank { "模型名称暂不可用" } },
        identity?.optString(0).orEmpty(),
    )
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
internal fun ModelPickerField(
    models: List<JSONObject>,
    currentId: String?,
    fallback: String,
    enabled: Boolean,
    tag: String,
    onSelect: (String) -> Unit,
    catalogNotice: String? = null,
) {
    var open by remember { mutableStateOf(false) }
    LaunchedEffect(enabled) { if (!enabled) open = false }
    val options = remember(models) {
        models.mapNotNull { entry ->
            entry.catalogModelId().takeIf(String::isNotBlank)?.let { it to modelDisplay(it, entry) }
        }.distinctBy { it.first }
    }
    val current = options.firstOrNull { it.first == currentId }?.second
        ?: if (currentId.isNullOrBlank()) ModelDisplay(fallback) else modelDisplay(currentId)
    val colors = MaterialTheme.colorScheme

    Surface(
        onClick = { open = true }, enabled = enabled,
        modifier = Modifier.fillMaxWidth().testTag(tag),
        shape = MaterialTheme.shapes.small,
        color = colors.surfaceContainerHighest,
    ) {
        Row(
            Modifier.heightIn(min = 56.dp).padding(horizontal = 14.dp, vertical = 9.dp),
            horizontalArrangement = Arrangement.spacedBy(12.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text("模型", style = MaterialTheme.typography.labelSmall, color = colors.onSurfaceVariant)
                Text(
                    current.identityLabel, style = MaterialTheme.typography.bodyMedium,
                    maxLines = 2, overflow = TextOverflow.Ellipsis,
                    color = colors.onSurface.copy(alpha = if (enabled) 1f else .38f),
                )
            }
            SettingsRightArrow()
        }
    }

    if (open && enabled) {
        ModelPickerSheet(options, currentId, tag, catalogNotice, onDismiss = { open = false }) { id ->
            open = false
            onSelect(id)
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun ModelPickerSheet(
    options: List<Pair<String, ModelDisplay>>,
    currentId: String?,
    tag: String,
    catalogNotice: String?,
    onDismiss: () -> Unit,
    onSelect: (String) -> Unit,
) {
    val groups = remember(options) { options.groupBy { it.second.provider } }
    val colors = MaterialTheme.colorScheme
    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true),
        containerColor = colors.surfaceContainerLow,
        modifier = Modifier.testTag("model_picker"),
    ) {
        Column(Modifier.fillMaxWidth()) {
            Row(
                Modifier.fillMaxWidth().padding(start = 20.dp, end = 12.dp),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text("选择模型", Modifier.weight(1f).semantics { heading() }, style = MaterialTheme.typography.titleLarge)
                TextButton(onClick = onDismiss) { Text("关闭") }
            }
            if (groups.isEmpty()) {
                Text(
                    catalogNotice ?: "暂未取得可用模型",
                    Modifier.padding(horizontal = 20.dp, vertical = 24.dp),
                    style = MaterialTheme.typography.bodyMedium, color = colors.onSurfaceVariant,
                )
            } else {
                LazyColumn(
                    Modifier.fillMaxWidth().weight(1f, fill = false).selectableGroup().testTag("model_picker_list"),
                    contentPadding = PaddingValues(start = 20.dp, top = 4.dp, end = 20.dp, bottom = 16.dp),
                    verticalArrangement = Arrangement.spacedBy(2.dp),
                ) {
                    groups.forEach { (provider, entries) ->
                        if (provider.isNotBlank()) item(key = "provider:$provider") {
                            Text(
                                provider,
                                Modifier.padding(start = 12.dp, top = 12.dp, bottom = 5.dp).semantics { heading() },
                                style = MaterialTheme.typography.labelMedium, color = colors.onSurfaceVariant,
                            )
                        }
                        items(entries, key = { "model:${it.first}" }) { (id, model) ->
                            ModelPickerRow(model, id == currentId, "${tag}_$id") { onSelect(id) }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun ModelPickerRow(model: ModelDisplay, selected: Boolean, tag: String, onClick: () -> Unit) {
    val colors = MaterialTheme.colorScheme
    Surface(color = if (selected) colors.secondaryContainer else colors.surfaceContainerLow, shape = MaterialTheme.shapes.small) {
        Row(
            Modifier.fillMaxWidth().heightIn(min = 50.dp).clip(MaterialTheme.shapes.small)
                .selectable(selected = selected, role = Role.RadioButton, onClick = onClick)
                .testTag(tag).padding(horizontal = 12.dp, vertical = 8.dp),
            horizontalArrangement = Arrangement.spacedBy(12.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(model.name, style = MaterialTheme.typography.titleSmall)
                if (model.specs.isNotEmpty()) {
                    Text(model.details, style = MaterialTheme.typography.bodySmall, color = colors.onSurfaceVariant)
                }
            }
            if (selected) {
                Canvas(Modifier.size(20.dp)) {
                    val start = Offset(size.width * .25f, size.height * .52f)
                    val elbow = Offset(size.width * .44f, size.height * .70f)
                    val end = Offset(size.width * .77f, size.height * .34f)
                    drawCircle(colors.tertiary)
                    drawLine(colors.onTertiary, start, elbow, 1.7.dp.toPx(), StrokeCap.Round)
                    drawLine(colors.onTertiary, elbow, end, 1.7.dp.toPx(), StrokeCap.Round)
                }
            }
        }
    }
}
