package dev.rivo.relay

import dev.rivo.relay.connection.indicatorState

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.layout.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.saveable.Saver
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.repeatOnLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import dev.rivo.relay.data.*
import dev.rivo.relay.codex.BatchSubmission
import dev.rivo.relay.codex.SessionSynchronization
import dev.rivo.relay.codex.SessionSyncEvent
import dev.rivo.relay.codex.SessionState
import dev.rivo.relay.codex.control
import dev.rivo.relay.codex.catalogCacheNoticeVisible
import dev.rivo.relay.codex.canQueueOperation
import dev.rivo.relay.codex.canContinueTask
import dev.rivo.relay.codex.canCompose
import dev.rivo.relay.codex.pinnedThreadsToObserve
import dev.rivo.relay.ui.TransientNotice
import dev.rivo.relay.ui.login.LoginScreen
import dev.rivo.relay.ui.projects.*
import dev.rivo.relay.ui.sessions.SessionsScreen
import dev.rivo.relay.ui.chat.ChatScreen
import dev.rivo.relay.ui.todos.TodosScreen
import dev.rivo.relay.ui.todos.stageTodoAttachments
import dev.rivo.relay.ui.settings.SettingsScreen
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.launch
import org.json.JSONObject

internal val pendingProjectSaver = Saver<ProjectSummary?, ArrayList<String>>(
    save = { project -> project?.let { arrayListOf(it.id, it.name, it.path) } ?: arrayListOf() },
    restore = { values -> if (values.size == 3 || values.size == 5) ProjectSummary(values[0], values[1], values[2]) else null })

@Composable
fun RelayApp(vm: AppViewModel = viewModel()) {
    val app by vm.state.collectAsStateWithLifecycle()
    val updates: dev.rivo.relay.ui.settings.UpdateViewModel = viewModel()
    val context = androidx.compose.ui.platform.LocalContext.current.applicationContext
    LaunchedEffect(app.node != null) {
        updates.onLogin(app.node != null, assess = { UpdateCompatibilityChecker.check(context, it) }) { NodeAppUpdates.configured(context).check(BuildConfig.VERSION_NAME) }
    }
    dev.rivo.relay.ui.settings.LoginUpdatePrompt(updates)
    Surface(Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
        Box(Modifier.fillMaxSize().windowInsetsPadding(WindowInsets.systemBars.only(WindowInsetsSides.Top + WindowInsetsSides.Horizontal))) {
            val node = app.node
            if (node == null) {
                Box(Modifier.fillMaxSize().navigationBarsPadding()) {
                    LoginScreen(app.pairing || app.reconnecting, app.error, vm::pair, vm::setError)
                }
            }
            else key(node) { ConnectedApp(node, app.error, vm::setError, app.pairing, vm::pair, app.savedNodes, vm::selectNode, vm::settingsConnection, vm::setNodeConnectionMode) }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun ConnectedApp(node: NodeRuntime, error: String?, setError: (String?) -> Unit, pairing: Boolean, pair: (String, String) -> Unit,
    savedNodes: List<dev.rivo.relay.connection.SavedNode>, selectNode: (String) -> Unit, settingsConnection: (String) -> dev.rivo.relay.connection.NodeConnection?,
    setNodeConnectionMode: (String, dev.rivo.relay.connection.ConnectionMode) -> dev.rivo.relay.connection.NodeConnection?) {
    val context = androidx.compose.ui.platform.LocalContext.current
    val compatibility by node.api.compatibilityState.collectAsStateWithLifecycle()
    val attachmentsSupported = compatibility?.supports("attachments") != false
    var route by rememberSaveable { mutableStateOf(node.conversations.getMetadata("lastRoute")?.let { if (it == "new") "sessions" else it }?.takeIf { it in setOf("projects", "sessions", "chat", "todos", "settings") } ?: "projects") }
    var threadId by rememberSaveable { mutableStateOf(node.conversations.getMetadata("lastThreadId")) }
    var agentParents by rememberSaveable { mutableStateOf(emptyList<String>()) }
    var chatParent by rememberSaveable { mutableStateOf("sessions") }
    var addProject by remember { mutableStateOf(false) }
    var addNode by rememberSaveable { mutableStateOf(false) }
    var pendingGeneration by rememberSaveable { mutableStateOf(0) }
    var pendingDraft by remember { mutableStateOf(ConversationDraft()) }
    var pendingProject by rememberSaveable(stateSaver = pendingProjectSaver) { mutableStateOf<ProjectSummary?>(null) }
    var pendingId by rememberSaveable { mutableStateOf<String?>(null) }
    var pendingRef by remember(pendingId) { mutableStateOf(pendingId?.let(node.conversations::pendingWorktreeRef)) }
    var createdThread by remember(pendingId) { mutableStateOf(pendingId?.let(node.conversations::pendingThreadId)) }
    var pendingReady by remember(pendingId) { mutableStateOf(pendingRef == null || createdThread != null) }
    var listedPending by remember { mutableStateOf(emptyList<PendingConversation>()) }
    val pendingRevision by node.pendingRevision.collectAsStateWithLifecycle()
    val handoffScope = rememberCoroutineScope()
    var draftReloadKey by remember(node) { mutableLongStateOf(0L) }
    var defaultSettings by remember(node) { mutableStateOf(node.conversations.defaultSettings()) }
    fun canOperateRuntime(operation: String): Boolean = node.capabilities.withOverrides(
        node.session.state.value.snapshot?.takeIf { route == "chat" && it.id == threadId }?.capabilities).allows(operation)
    fun allowedSettings(settings: JSONObject): JSONObject = node.capabilities.withOverrides(
        node.session.state.value.snapshot?.takeIf { route == "chat" && it.id == threadId }?.capabilities).filterSettings(settings)
    fun saveDefaults(settings: JSONObject) {
        if (!canOperateRuntime("session.settings")) return
        handoffScope.launch {
            try { kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) { node.conversations.saveDefaultSettings(allowedSettings(settings)) }; defaultSettings = node.conversations.defaultSettings() }
            catch (e: Exception) { if (e is kotlinx.coroutines.CancellationException) throw e; setError(e.message ?: "无法保存默认模型设置") }
        }
    }
    var todoAttachment by remember { mutableStateOf<String?>(null) }
    var handoffPrompt by remember { mutableStateOf<Triple<String, String, JSONObject>?>(null) }
    var previewingThreads by remember { mutableStateOf(emptySet<String>()) }
    val handoffLoading = route == "chat" && threadId in previewingThreads
    fun affectedThreads(preview: JSONObject): Set<String> {
        val ids = preview.optJSONArray("affectedThreadIds") ?: return emptySet()
        return List(ids.length()) { ids.getString(it) }.toSet()
    }
    fun executeHandoff(id: String, operation: String, preview: JSONObject, confirmed: Boolean) {
        if (!canOperateRuntime("session.ownership")) return
        if (route != "chat" || threadId != id || (operation != "takeover" && node.session.state.value.stale) || node.network.value == null || node.session.state.value.id != id || node.submissions.state.value.forThread(id) != null) return
        val affected = affectedThreads(preview)
        if (affected.any { node.submissions.state.value.forThread(it) != null }) {
            setError("关联会话仍有操作待核对，请稍后重试。")
            return
        }
        node.submissions.submit("/v1/threads/${encoded(id)}/ownership",
            JSONObject().put("operation", operation).put("ticket", preview.getString("ticket")).put("confirmed", confirmed).apply {
                preview.optJSONObject("workspaceRebind")?.string("path")?.takeIf(String::isNotBlank)?.let { put("rebindWorkspace", it) }
            },
            when (operation) { "takeover" -> "强制接管"; "resume" -> "恢复操作"; else -> "主动释放" }, affectedThreads = affected) { if (threadId == id) node.session.refresh() }
    }
    fun requestHandoff(operation: String) {
        if (!canOperateRuntime("session.ownership")) return
        val id = threadId ?: return
        val current = node.session.state.value
        if (route != "chat" || current.id != id || (operation != "takeover" && current.stale) || node.network.value == null || id in previewingThreads || node.submissions.state.value.forThread(id) != null) return
        previewingThreads += id
        handoffScope.launch {
            try {
                val preview = kotlinx.coroutines.withTimeout(30000) { node.api.call("/v1/threads/${encoded(id)}/ownership?operation=$operation") }
                if (route == "chat" && threadId == id && node.session.state.value.id == id && node.network.value != null && (operation == "takeover" || !node.session.state.value.stale)) {
                    if (operation == "takeover" || preview.getBoolean("requiresConfirmation") || preview.optJSONObject("workspaceRebind") != null) handoffPrompt = Triple(id, operation, preview)
                    else executeHandoff(id, operation, preview, false)
                }
            } catch (e: Exception) {
                if (e is kotlinx.coroutines.CancellationException && e !is kotlinx.coroutines.TimeoutCancellationException) throw e
                if (route == "chat" && threadId == id) setError(if (e is ApiException) e.message else node.api.describeFailure(e))
            } finally { previewingThreads -= id }
        }
    }
    fun openPending(project: ProjectSummary, resumeId: String? = null) {
        if (resumeId == null && !node.capabilities.allows("session.create")) return
        val generation = ++pendingGeneration
        val expectedRoute = route
        val expectedProject = node.catalog.state.value.selectedProject?.id
        val expectedThread = threadId
        handoffScope.launch {
            val id = try { resumeId ?: kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) { node.conversations.createPending(project.id) } }
            catch (e: Exception) { if (e is kotlinx.coroutines.CancellationException) throw e; setError(e.message ?: "无法保存待发送会话"); return@launch }
            if (pendingGeneration != generation || route != expectedRoute || threadId != expectedThread ||
                node.catalog.state.value.selectedProject?.id != expectedProject) return@launch
            pendingDraft = ConversationDraft()
            pendingProject = project
            pendingId = id
            pendingRef = node.conversations.pendingWorktreeRef(id)
            pendingReady = pendingRef == null
            createdThread = node.conversations.pendingThreadId(id)
            route = "new"
            setError(null)
        }
    }
    val catalog by node.catalog.state.collectAsStateWithLifecycle()
    val liveSession = node.session.state.collectAsStateWithLifecycle()
    val session by remember(liveSession) {
        derivedStateOf(structuralEqualityPolicy()) { liveSession.value.displayBase() }
    }
    val transportNetwork by node.network.collectAsStateWithLifecycle()
    val recovery by node.recovery.state.collectAsStateWithLifecycle()
    val connectionStatus by node.api.connectionStatus.collectAsStateWithLifecycle()
    val connectionIndicator = connectionStatus.indicatorState(recovery)
    val network = transportNetwork.takeIf { recovery == RecoveryState.CONNECTED }
    val todos by node.todos.state.collectAsStateWithLifecycle()
    val submission by node.submissions.state.collectAsStateWithLifecycle()
    val activeSubmission = when (route) {
        "chat" -> submission.forThread(threadId)
        "new" -> submission.forDraft(pendingId) ?: submission.forThread(createdThread)
        else -> null
    }
    val sending = activeSubmission != null && activeSubmission.id in submission.sending
    var recoveryToast by remember(node, activeSubmission?.id) { mutableStateOf<String?>(null) }
    LaunchedEffect(activeSubmission?.id, sending) {
        if (activeSubmission != null && !sending)
            recoveryToast = "正在核对“${activeSubmission.label}”的结果，其他会话可正常使用。"
    }
    val owner = LocalLifecycleOwner.current
    val writable = network != null && activeSubmission == null && !handoffLoading
    val projectSubmission = submission.forPath("/v1/projects")
    val projectsWritable = network != null && projectSubmission == null && catalog.projectsFresh
    val threadsWritable = network != null && catalog.threadsFresh
    val visiblePending = listedPending.filter { it.projectId == catalog.selectedProject?.id }
    // Use only the pinned IDs as the effect key: periodic timestamp refreshes retain tracker baselines.
    val pinnedThreads = pinnedThreadsToObserve(catalog)
    LaunchedEffect(node, catalog.selectedProject?.id, catalog.threadsFresh, catalog.threadsSummaryFresh, catalog.archived, pinnedThreads) {
        if ((catalog.threadsFresh || catalog.threadsSummaryFresh) && !catalog.archived) {
            catalog.selectedProject?.id?.let { node.notifications.updatePinned(it, pinnedThreads, complete = catalog.threadsFresh) }
        }
    }
    val currentError = error ?: if (route == "chat" && session.id == threadId) session.readError ?: session.historyError else null
    LaunchedEffect(route, threadId) { handoffPrompt = null }
    LaunchedEffect(node, network) {
        if (network != null) node.reconcilePendingReceipts()
    }
    fun openChat(id: String, parent: String) { agentParents = emptyList(); node.conversations.putMetadata("lastThreadId", id); threadId = id; chatParent = parent; route = "chat"; setError(null) }
    fun forwardLink(projectId: String, targetThreadId: String?, source: String, name: String) {
        val project = node.catalog.state.value.projects.firstOrNull { it.id == projectId }
        if (project == null) { setError("项目已变化，请重新选择目标"); return }
        val currentRoute = route
        val sourceThread = threadId
        handoffScope.launch {
            try {
                val newPendingId = if (targetThreadId == null) kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) { node.conversations.createPending(projectId) } else null
                val key = targetThreadId ?: "pending:$newPendingId"
                val old = node.conversations.loadDraft(key)
                val attachment = "链接附件：$name\n$source"
                val merged = old.copy(text = listOf(old.text, attachment).filter(String::isNotBlank).joinToString("\n\n"))
                node.conversations.saveDraftOrdered(key, merged)
                if (route == currentRoute && threadId == sourceThread) {
                    draftReloadKey++
                    node.catalog.project(project)
                    if (targetThreadId == null) openPending(project, newPendingId) else openChat(targetThreadId, "sessions")
                }
            } catch (e: kotlinx.coroutines.CancellationException) { throw e }
            catch (e: Exception) { if (route == currentRoute && threadId == sourceThread) setError(e.message ?: "无法转发链接到会话草稿") }
        }
    }
    fun back() {
        setError(null)
        if (route == "chat" && agentParents.isNotEmpty()) {
            val parent = agentParents.last()
            agentParents = agentParents.dropLast(1)
            node.conversations.putMetadata("lastThreadId", parent)
            threadId = parent
            return
        }
        if (route == "new" && activeSubmission == null) pendingId?.let { id ->
            val captured = node.conversations.captureDraftAsync("pending:$id")
            handoffScope.launch {
                try {
                    val draft = captured.await()
                    if (!draft.hasContent && node.conversations.pendingThreadId(id) == null)
                        kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) { node.conversations.finishPending(id) }
                } catch (e: Exception) { if (e is kotlinx.coroutines.CancellationException) throw e; setError(e.message ?: "无法清理空草稿") }
            }
        }
        route = if (route == "new") "sessions" else if (route == "chat") chatParent else "projects"
        if (route == "todos") node.todos.refresh()
    }
    BackHandler(route in setOf("chat", "sessions", "new"), ::back)
    val todoNavigation by node.todoNavigation.collectAsStateWithLifecycle()
    LaunchedEffect(todoNavigation) { if (todoNavigation) { route = "todos"; node.todos.refresh(); node.consumeTodoNavigation() } }
    val notificationThread by node.navigation.collectAsStateWithLifecycle()
    LaunchedEffect(notificationThread) { notificationThread?.let { openChat(it, "projects"); node.consumeNavigation() } }
    LaunchedEffect(route) { node.conversations.putMetadata("lastRoute", route); node.catalog.refreshUsage() }
    LaunchedEffect(node, route, threadId, session.snapshot, session.stale) {
        if (route == "chat" && !session.stale && session.snapshot?.id == threadId) session.snapshot?.let {
            node.catalog.reconcileSession(it)
            if (it.historyReady) node.catalog.markRead(it.id, it.updatedAt)
        }
    }

    LaunchedEffect(route, pendingId, pendingRevision) {
        val id = pendingId
        if (route == "new" && id != null) {
            if (node.conversations.pendingCompleted(id)) {
                node.conversations.completedPendingThreadId(id)?.let { openChat(it, "sessions") }
            } else {
                createdThread = node.conversations.pendingThreadId(id)
                if (createdThread != null) pendingReady = true
            }
        }
    }
    LaunchedEffect(route, catalog.selectedProject?.id, pendingRevision) {
        val projectId = catalog.selectedProject?.id
        if (route == "sessions" && projectId != null) {
            listedPending = node.conversations.listPending(projectId)
        } else listedPending = emptyList()
    }
    LaunchedEffect(route, catalog.selectedProject?.id, owner) {
        if (route == "sessions" && catalog.selectedProject != null) owner.lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
            node.catalog.observeThreads()
        }
    }
    LaunchedEffect(route, owner) {
        if (route == "todos") owner.lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) { node.todos.observe() }
    }
    LaunchedEffect(route, owner) {
        if (route == "projects") owner.lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
            node.catalog.observeProjects()
        }
    }
    LaunchedEffect(route, threadId, owner, network) {
        val id = threadId
        if (route == "chat" && id != null) owner.lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
            node.session.open(id, online = network != null)
            try { awaitCancellation() } finally { node.session.pause() }
        } else node.session.close()
    }
    val showBottomNavigation = route in setOf("projects", "todos", "settings")
    // NavigationBar draws behind the system gesture area and applies its own insets.
    Column(Modifier.fillMaxSize()
        .then(if (showBottomNavigation) Modifier else Modifier.navigationBarsPadding())
        .imePadding()) {
        CompositionLocalProvider(LocalRuntimeCapabilities provides node.capabilities) {
        Box(Modifier.weight(1f)) {
            when (route) {
                "settings" -> SettingsScreen(connection = node.connection, api = node.api,
                    resolveConnection = settingsConnection, setNodeConnectionMode = setNodeConnectionMode,
                    savedNodes = savedNodes,
                    activeNode = node,
                    onAddNode = { setError(null); addNode = true }, canAddNode = submission.sending.isEmpty() && previewingThreads.isEmpty())
                "projects" -> ProjectsScreen(catalog.projects, node.connection.name, catalog.loading, { project -> node.catalog.project(project); route = "sessions"; setError(null) },
                    { node.catalog.refreshProjects() }, { if (node.capabilities.allows("project.create") && node.catalog.state.value.projectsFresh) addProject = true },
                    usage = catalog.usage, canAdd = projectsWritable && node.capabilities.allows("project.create"),
                    savedNodes = savedNodes, currentBase = node.connection.base, nodeRuntime = node.connection.runtime,
                    pinnedProjectIds = catalog.pinnedProjectIds, onPinProject = node.catalog::setProjectPinned,
                    nodeConnected = when (connectionIndicator) {
                        RecoveryState.CONNECTED -> true
                        RecoveryState.CONNECTING -> null
                        RecoveryState.DISCONNECTED -> false
                    },
                    // A stalled request must not trap the user on this node; pending IDs are stored per node.
                    onSelectNode = selectNode,
                    onAddNode = { setError(null); addNode = true }, canAddNode = submission.sending.isEmpty() && previewingThreads.isEmpty())
                "sessions" -> SessionsScreen(catalog.selectedProject?.name ?: "会话", catalog.threads.filterNot { thread -> visiblePending.any { node.conversations.pendingThreadId(it.id) == thread.id } }, catalog.loading, writable && submission.forDraft(null) == null && node.capabilities.allows("session.create") && catalog.selectedProject != null && catalog.selectedProject?.id != "__rivo_recent__",
                    ::back, { openChat(it.id, "sessions") }, { if (writable) node.catalog.state.value.selectedProject?.let { openPending(it) } },
                    loadDraftText = { id -> node.conversations.loadDraft(id).text },
                    canManageThreads = threadsWritable, showCreate = catalog.selectedProject?.id != "__rivo_recent__", catalogComplete = catalog.threadsComplete,
                    onPin = { thread, pinned ->
                        node.submissions.submit("/v1/threads/${encoded(thread.id)}/pin", JSONObject().put("pinned", pinned), if (pinned) "置顶会话" else "取消置顶")
                    }, archived = catalog.archived, onArchivedChanged = node.catalog::setArchived,
                    onArchive = { threads, archived ->
                        if (node.catalog.state.value.threadsFresh) node.submissions.submitBatch(threads.map { BatchSubmission("/v1/threads/${encoded(it.id)}/archive", JSONObject().put("archived", archived), if (archived) "归档会话" else "恢复会话") })
                    }, onDelete = { threads ->
                        if (threadsWritable && node.catalog.state.value.threadsFresh) node.submissions.submitBatch(threads.map {
                            BatchSubmission("/v1/threads/${encoded(it.id)}/delete", JSONObject(), "永久删除会话")
                        })
                    }, unreadThreadIds = catalog.unreadThreadIds, usage = catalog.usage,
                    projectKey = catalog.selectedProject?.id.orEmpty(),
                    pendingConversations = visiblePending, canDiscardPending = writable,
                    threadBlocked = { submission.forThread(it) != null },
                    draftBlocked = { submission.forDraft(it) != null || submission.forThread(node.conversations.pendingThreadId(it)) != null },
                    onResumePending = { id -> node.catalog.state.value.selectedProject?.takeIf { selected -> visiblePending.any { it.id == id && it.projectId == selected.id } }?.let { openPending(it, id) } },
                    onDiscardPending = discard@{ id ->
                        val state = node.submissions.state.value
                        if (state.forDraft(id) != null || state.forThread(node.conversations.pendingThreadId(id)) != null ||
                            node.conversations.pendingHasUnresolvedSubmission(id)) {
                            setError("此草稿仍有操作待核对，暂时无法删除。")
                            return@discard
                        }
                        handoffScope.launch { try {
                            kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) { node.conversations.finishPending(id) }
                            node.session.pendingMessagesFor("pending:$id").forEach { message ->
                                node.session.resolveSubmission(message.submissionId, JSONObject().put("status", "failed"))
                            }
                            listedPending = listedPending.filterNot { it.id == id }
                        }
                        catch (e: Exception) { if (e is kotlinx.coroutines.CancellationException) throw e; setError(e.message ?: "无法删除待发送草稿") } }
                    })
                "new" -> pendingProject?.let { project ->
                    val localId = pendingId ?: return@let
                    val draftKey = "pending:$localId"
                    val generation = pendingGeneration
                    val pendingMessages = (node.session.pendingMessagesFor(draftKey) + createdThread?.let(node.session::pendingMessagesFor).orEmpty()).distinctBy { it.clientId }
                    ChatScreen(SessionState(id = draftKey, pendingMessages = pendingMessages, overlayRevision = session.overlayRevision), sending, !writable, catalog.models,
                        onBack = ::back, onDismissFailedMessage = { node.session.dismissFailedMessage(it) }, onSend = { _, _, _, _ -> }, onStop = {}, onRespond = { _, _ -> },
                        onRefresh = {}, onLoadModels = node.catalog::loadModels, onEarlier = {},
                        readFile = { path -> node.api.readFile(path) },
                        pendingTitle = project.name, pendingReady = pendingReady,
                        pendingGoalApplied = node.conversations.pendingAppliedGoal(localId) != null,
                        pendingFirstTurnSent = node.conversations.pendingGoalContinuation(localId) != null,
                        pendingReceiptUnresolved = node.conversations.pendingHasUnresolvedSubmission(localId),
                        onReconcilePending = node::reconcilePendingReceipts,
                        attachmentsEnabled = attachmentsSupported,
                        readGoalCapability = { node.api.supportsFeature("session.goals") && node.api.call("/v1/goals/capabilities").getBoolean("goalSupported") },
                        onOpenPendingThread = { node.conversations.pendingThreadId(localId)?.let { openChat(it, "sessions") } },
                        pendingPermissionsEditable = createdThread == null && node.conversations.pendingThreadId(localId) == null, draftStore = node.conversations, pendingCwd = project.path,
                        readDirectory = { path -> node.api.call("/v1/directories?path=" + encoded(path)) },
                        uploadImage = { _, mime, bytes -> node.api.uploadImage(project.id, true, mime, bytes) },
                        uploadFile = { _, name, file -> node.api.uploadProjectFile(project.id, name, file) },
                        defaultSettings = defaultSettings, onSaveDefaults = ::saveDefaults,
                        modelCatalogNotice = catalog.modelsError ?: if (catalog.modelsStale) "模型目录暂未更新，当前使用最近可用选项" else null,
                        onPersistDraft = { target, draft ->
                            if (target == draftKey && !node.conversations.pendingCompleted(localId)) {
                                if (pendingGeneration == generation) pendingDraft = draft
                                node.persistDraft(draftKey, draft)
                                node.conversations.pendingThreadId(localId)?.let { node.persistDraft(it, draft) }
                            }
                        },
                        mediaApi = node.api,
                        cachedFile = { path, progress -> node.api.cachedFile(context.cacheDir, path, progress) },
                        pendingWorkspace = { PendingWorkspaceSelector(project,
                            { node.api.call("/v1/projects/${encoded(project.id)}/git") },
                            writable && createdThread == null && node.conversations.pendingThreadId(localId) == null &&
                                !node.conversations.pendingHasUnresolvedSubmission(localId), initialRef = pendingRef) { ref, ready ->
                                if (createdThread == null) {
                                    pendingRef = ref; pendingReady = ready
                                    try { node.conversations.setPendingWorktreeRef(localId, ref) }
                                    catch (e: Exception) { setError(e.message ?: "无法保存工作区选择") }
                                } else pendingReady = true
                           } },
                        onConfiguredSend = sendPending@{ input, model, effort, mode, serviceTier, permissions, accepted ->
                            if (!node.capabilities.allows("session.send")) return@sendPending
                            if (node.conversations.pendingCompleted(localId)) {
                                node.conversations.completedPendingThreadId(localId)?.let { openChat(it, "sessions") }
                                return@sendPending
                            }
                            if (node.conversations.pendingHasUnresolvedSubmission(localId)) {
                                setError("此新建流程还有未确认的提交，请先核对结果，避免重复发送。")
                                node.reconcilePendingReceipts()
                                return@sendPending
                            }
                            val draftForSubmission = pendingDraft
                            val sendId = java.util.UUID.randomUUID().toString()
                            val body = JSONObject().put("input", input)
                            model?.let { body.put("model", it) }; effort?.let { body.put("effort", it) }; mode?.let { body.put("mode", it) }; serviceTier?.takeIf { canOperateRuntime("session.service_tier") }?.let { body.put("serviceTier", it) }
                            fun clearPreviousCreate() {
                                node.session.pendingMessagesFor(draftKey).filter { it.kind == "create" }.forEach { message ->
                                    node.session.resolveSubmission(message.submissionId, JSONObject().put("status", "failed"))
                                }
                            }
                            val goalAction = pendingGoalAction(permissions.optJSONObject("goal")?.toString(), node.conversations.pendingAppliedGoal(localId))
                            if (goalAction != null) body.put("requireGoalSupport", true)
                            fun finishGoal(id: String) {
                                val continuation = node.conversations.pendingGoalContinuation(localId) ?: return
                                val action = JSONObject(continuation.getString("goalAction"))
                                node.submissions.submit("/v1/threads/${encoded(id)}/goal", action, "启用新会话目标", draftId = localId,
                                    beforeSend = { pending ->
                                        kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) {
                                            node.conversations.checkpointPendingSubmission(localId, pending.id, "finishGoal", action.toString())
                                        }
                                    }) {
                                    accepted()
                                    if (route == "new" && pendingGeneration == generation) openChat(id, "sessions")
                                }
                            }
                            fun sendFirst(id: String) {
                                if (node.conversations.pendingGoalContinuation(localId) != null) {
                                    finishGoal(id)
                                    return
                                }
                                node.submissions.submit("/v1/threads/${encoded(id)}/turns", body, "发送任务",
                                    submissionId = sendId, draftId = localId,
                                    prepared = { pending ->
                                        clearPreviousCreate()
                                        node.session.beginSubmission(id, pending.id, input)
                                    },
                                    beforeSend = { pending ->
                                        kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) {
                                            node.conversations.checkpointPendingSubmission(localId, pending.id,
                                                if (goalAction == null) "send" else "sendWithGoal", goalAction?.toString())
                                        }
                                        node.conversations.checkpointSentDraft(pending.id, id, draftForSubmission)
                                        node.session.persistSubmission(pending.id)
                                    }) { receipt ->
                                    node.notifications.watch(id, requestPermission = true, turnId = receipt.string("turnId"))
                                    if (goalAction != null) finishGoal(id)
                                    else {
                                        accepted()
                                        if (route == "new" && pendingGeneration == generation) openChat(id, "sessions")
                                    }
                                }
                            }
                            setError(null)
                            val existing = createdThread ?: node.conversations.pendingThreadId(localId)
                            if (existing != null) sendFirst(existing)
                            else {
                                val create = allowedSettings(permissions).apply { remove("goal") }.put("projectId", project.id)
                                pendingRef?.let { create.put("worktreeRef", it) }
                                node.submissions.submit("/v1/threads", create, "新建会话", draftId = localId,
                                    prepared = { pending ->
                                        clearPreviousCreate()
                                        node.session.beginSubmission(draftKey, pending.id, input, "create", sendId)
                                    },
                                    beforeSend = { pending ->
                                        node.conversations.saveDraftOrdered(draftKey, node.conversations.captureDraftAsync(draftKey).await())
                                        kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) { node.conversations.checkpointPendingSubmission(localId, pending.id, "create") }
                                        node.session.persistSubmission(pending.id)
                                    }) { receipt ->
                                    val id = receipt.string("threadId")
                                    if (id.isNotBlank()) {
                                        // The submitted input stays frozen, but late attachment or
                                        // draft updates belong to the new chat's next composer.
                                        node.persistDraft(id, node.conversations.currentDraft(draftKey) ?: draftForSubmission)
                                        if (pendingGeneration == generation) createdThread = id
                                        sendFirst(id)
                                    }
                                    else setError("创建结果缺少会话 ID，请返回会话列表核对")
                                }
                            }
                        })
                }
                "chat" -> ChatScreen(session.takeIf { it.id == threadId }?.let { if (network == null) it.transition(SessionSyncEvent.RouteUnavailable) else it } ?: SessionState(id = threadId, synchronization = SessionSynchronization.opening()), sending, !writable, catalog.models, ::back,
                    liveSession = liveSession,
                    onOpenAgent = { child ->
                        threadId?.takeIf { it != child }?.let { parent ->
                            agentParents = agentParents + parent
                            node.conversations.putMetadata("lastThreadId", child)
                            threadId = child
                            setError(null)
                        }
                    },
                    onFork = { turn, ref ->
                        val id = threadId
                        if (id != null && writable && !session.stale) {
                            val body = JSONObject().put("lastTurnId", turn)
                            ref?.let { body.put("worktreeRef", it) }
                            node.submissions.submit("/v1/threads/${encoded(id)}/fork", body, "分叉会话") { receipt ->
                                if (threadId == id && route == "chat") openChat(receipt.string("threadId"), chatParent)
                            }
                        }
                    },
                    recoveryState = connectionIndicator, nodeName = node.connection.name, writerBusy = handoffLoading, onWriterAction = ::requestHandoff,
                    takeoverBlockedReason = when {
                        network == null -> "网络不可用，请恢复节点连接后接管"
                        handoffLoading -> "正在核验接管条件，请稍候"
                        sending -> "正在提交操作，请等待结果后接管"
                        activeSubmission != null -> "上一操作结果待核对，请先完成核对再接管"
                        else -> null
                    },
                    defaultSettings = defaultSettings, onSaveDefaults = ::saveDefaults, onForwardLink = ::forwardLink, draftReloadKey = draftReloadKey,
                    modelCatalogNotice = catalog.modelsError ?: if (catalog.modelsStale) "模型目录暂未更新，当前使用最近可用选项" else null,
                    onDismissFailedMessage = { node.session.dismissFailedMessage(it) }, onSend = { _, _, _, _ -> }, onConfiguredSend = { input, model, effort, mode, serviceTier, _, accepted ->
                        val currentState = node.session.state.value
                        val current = currentState.snapshot
                        val id = threadId
                        val nativeQueue = canOperateRuntime("session.queue.native")
                        if (current != null && id != null && currentState.id == id && current.id == id && !currentState.stale &&
                            (current.requests.isEmpty() || nativeQueue) && currentState.canCompose() && writable && canOperateRuntime("session.send") &&
                            (!current.shouldQueueInput || nativeQueue || canOperateRuntime("session.queue"))) {
                            val queued = currentState.control().canOperate && current.shouldQueueInput
                            val relayQueue = queued && !nativeQueue
                            val body = JSONObject().put("input", input)
                            if (relayQueue) body.put("operation", "enqueue")
                            model?.let { body.put("model", it) }; effort?.let { body.put("effort", it) }; mode?.let { body.put("mode", it) }; serviceTier?.takeIf { canOperateRuntime("session.service_tier") }?.let { body.put("serviceTier", it) }
                            setError(null)
                            val sentDraft = node.conversations.captureDraftAsync(id)
                            node.submissions.submit("/v1/threads/${encoded(id)}/" + if (relayQueue) "queue" else "turns", body, if (queued) "加入队列" else "发送任务",
                                prepared = { pending -> node.session.beginSubmission(id, pending.id, input, if (queued) "queue" else "turn") },
                                beforeSend = { pending ->
                                    node.conversations.checkpointSentDraft(pending.id, id, sentDraft.await())
                                    node.session.persistSubmission(pending.id)
                                }) { receipt ->
                                node.notifications.watch(id, requestPermission = true, turnId = receipt.string("turnId"))
                                if (threadId == id) { accepted(); node.session.refresh() }
                            }
                        }
                    }, onAnswerQuestions = { expectedTurn, input, accepted ->
                        val current = node.session.state.value
                        val id = threadId
                        if (canOperateRuntime("interaction.respond") && writable && id != null && current.id == id && !current.stale &&
                            current.snapshot?.runtimeSessionValid != false && current.snapshot?.canAnswerQuestions == true &&
                            current.snapshot.activeTurnId.ifBlank { current.snapshot.turnSettings.lastOrNull()?.turnId.orEmpty() } == expectedTurn &&
                            current.snapshot.requests.isEmpty()) {
                            val text = input.getJSONObject(0).getString("text")
                            val answers = org.json.JSONArray(text.substringAfter("<send_user_message_question_reply>")
                                .substringBeforeLast("</send_user_message_question_reply>"))
                            node.submissions.submit("/v1/threads/${encoded(id)}/answers",
                                JSONObject().put("expectedTurnId", expectedTurn).put("answers", answers), "回答 Codex") {
                                if (threadId == id) { accepted(); node.session.refresh() }
                            }
                        }
                    }, onSettingsChange = { settings ->
                        val current = node.session.state.value
                        val id = threadId
                        if (canOperateRuntime("session.settings") && id != null && current.id == id && current.snapshot?.id == id && !current.stale && current.control().canOperate && writable)
                            node.submissions.submit("/v1/threads/${encoded(id)}/settings", allowedSettings(settings), "更新会话设置") { if (threadId == id) node.session.refresh() }
                    }, onContinue = {
                        val current = node.session.state.value
                        if (canOperateRuntime("session.continue") && writable && current.id == threadId && current.canContinueTask()) {
                            node.submissions.submit("/v1/threads/${encoded(threadId!!)}/continue",
                                JSONObject().put("expectedTurnId", current.snapshot!!.resumeTurnId), "继续任务") { node.session.refresh() }
                        }
                    }, onStop = {
                        node.session.state.value.let { current -> current.snapshot?.takeIf { canOperateRuntime("session.interrupt") && writable && current.control().canOperate && it.id == threadId && current.id == threadId } }?.let { snapshot ->
                            node.submissions.submit("/v1/threads/${encoded(snapshot.id)}/interrupt", JSONObject().put("turnId", snapshot.activeTurnId), "停止任务") { node.session.refresh() }
                        }
                    }, onRespond = { request, response ->
                        val current = node.session.state.value
                        if (canOperateRuntime("interaction.respond") && writable && !current.stale && (current.control().canOperate || request.interaction?.kind == "questions" || request.method.endsWith("requestUserInput")) && current.id == threadId && current.snapshot?.id == threadId && current.snapshot?.requests?.any { it.samePendingIdentity(request) } == true) {
                            node.submissions.submit(if (request.interaction != null) "/v1/interactions/respond" else "/v1/requests/respond", request.interaction?.identity?.responseBody(response) ?: JSONObject().put("key", request.key).put("response", response), "回应请求", targetThread = threadId) { node.session.refresh() }
                        }
                    }, onRefresh = node.session::refresh, onLoadModels = { node.catalog.loadModels() }, onEarlier = node.session::loadEarlier,
                    predictMessage = { id, turn -> node.api.call("/v1/threads/${encoded(id)}/prediction", "POST", JSONObject().put("expectedTurnId", turn), background = true) },
                    attachmentsEnabled = attachmentsSupported,
                    readFile = { path -> node.api.readFile(path) },
                    readDirectory = { path -> node.api.call("/v1/directories?path=" + encoded(path)) },
                    uploadImage = { id, mime, bytes -> node.api.uploadImage(id, false, mime, bytes) },
                    uploadFile = { id, name, file -> node.api.uploadFile(id, name, file) },
                    downloadFile = { path, output, progress -> node.api.downloadFile(path, output, progress) },
                    mediaApi = node.api,
                    cachedFile = { path, progress -> node.api.cachedFile(context.cacheDir, path, progress) },
                    draftStore = node.conversations, onPersistDraft = node::persistDraft, usage = catalog.usage, onFillHistory = node.session::ensureVisibleHistory,
                    readTool = { path -> node.api.call(path) }, submitTool = submitTool@{ path, body, accepted ->
                        if (!writable || !node.session.state.value.control().canOperate) return@submitTool
                        val targetThreadId = threadId
                        node.submissions.submit(path, body, "更新会话", targetThread = targetThreadId) { receipt ->
                            targetThreadId?.let { node.notifications.watch(it, requestPermission = true, turnId = receipt.string("turnId")) }
                            if (threadId == targetThreadId && route == "chat") { accepted(); node.session.refresh() }
                            node.catalog.refreshChangedThreads()
                        }
                    }, pinned = catalog.threads.firstOrNull { it.id == threadId }?.pinned == true,
                    canManage = !session.stale && session.id == threadId && session.snapshot?.id == threadId && session.control().canOperate && writable,
                    onPin = { pinned ->
                        threadId?.let { id ->
                            node.submissions.submit("/v1/threads/${encoded(id)}/pin", JSONObject().put("pinned", pinned), if (pinned) "置顶会话" else "取消置顶")
                        }
                    }, onArchive = {
                        val current = node.session.state.value
                        val id = threadId
                        val snapshot = current.snapshot
                        if (id != null && !current.stale && current.id == id && snapshot?.id == id && writable && current.control().canOperate && snapshot.activeTurnId.isBlank() && snapshot.queue.isEmpty() && snapshot.requests.isEmpty())
                            node.submissions.submit("/v1/threads/${encoded(id)}/archive", JSONObject().put("archived", true), "归档会话") {
                                if (route == "chat" && threadId == id) back()
                            }
                    }, onDelete = {
                        val current = node.session.state.value
                        val id = threadId
                        val snapshot = current.snapshot
                        if (id != null && !current.stale && current.id == id && snapshot?.id == id && writable && current.control().canOperate && snapshot.activeTurnId.isBlank() && snapshot.queue.isEmpty() && snapshot.requests.isEmpty())
                            node.submissions.submit("/v1/threads/${encoded(id)}/delete", JSONObject(), "永久删除会话") {
                                if (route == "chat" && threadId == id) back()
                            }
                    }, onGoal = { body ->
                        val id = threadId
                        val current = node.session.state.value
                        if (id != null && current.id == id && !current.stale && writable && current.control().canOperate)
                            node.submissions.submit("/v1/threads/${encoded(id)}/goal", body, "更新目标") {
                                if (route == "chat" && threadId == id) node.session.refresh()
                            }
                    }, onQueue = { body, accepted ->
                        val id = threadId
                        val current = node.session.state.value
                        val nativeQueue = body.has("nativeRevision")
                        val capability = if (nativeQueue) "session.queue.native" else "session.queue"
                        if (canOperateRuntime(capability) && id != null && current.id == id && !current.stale && current.canQueueOperation(body.string("operation")) &&
                            (!nativeQueue || current.control().canOperate) && writable) node.submissions.submit("/v1/threads/${encoded(id)}/queue", body, "更新待发消息",
                            prepared = { pending ->
                                if (!nativeQueue && body.string("operation") == "steer") current.snapshot?.queue?.firstOrNull { it.id == body.string("itemId") }?.let { task ->
                                    task.raw.optJSONArray("input")?.let { input -> node.session.beginSubmission(id, pending.id, input, "guidance", task.id) }
                                }
                            }, beforeSend = { pending -> node.session.persistSubmission(pending.id) }) {
                            accepted()
                            if (route == "chat" && threadId == id) node.session.refresh()
                        }
                    })
                "todos" -> if (compatibility?.supports("todos") == false) {
                    Text("此节点不支持待办，请升级节点。普通聊天仍可使用。", Modifier.padding(24.dp))
                } else TodosScreen(todos, catalog.projects.filterNot { it.id == "__rivo_recent__" }, network != null && catalog.projectsFresh && node.capabilities.allows("todo.dispatch"), node.catalog::threadsFor,
                    node.todos::save, node.todos::toggle, node.todos::delete,
                    onDispatch = dispatch@{ todo, projectId, selectedThread, accepted ->
                        if (!node.capabilities.allows("todo.dispatch") || !node.catalog.state.value.projectsFresh) return@dispatch
                        val state = node.submissions.state.value
                        if (state.forThread(selectedThread) != null || state.forPath("/v1/todos/${encoded(todo.id)}/dispatch") != null) {
                            setError("此待办或目标会话仍有操作待核对，请稍后重试。")
                            return@dispatch
                        }
                        val body = JSONObject().put("projectId", projectId); selectedThread?.let { body.put("threadId", it) }
                        node.todos.prepareDispatch(todo.id) { fresh ->
                            node.submissions.submit("/v1/todos/${encoded(fresh.id)}/dispatch", body, "交付待办", targetThread = selectedThread,
                                prepareBody = { request -> stageTodoAttachments(context, node.api, fresh, request) }) { receipt ->
                                accepted(); val id = receipt.string("threadId")
                                if (id.isNotBlank()) { node.notifications.watch(id, requestPermission = true, turnId = receipt.string("turnId")); if (route == "todos") openChat(id, "todos") }
                            }
                        }
                    }, onOpenThread = { openChat(it.threadId, "todos") }, onRefresh = { node.todos.refresh(); node.catalog.refreshProjects() },
                    onSaveDetails = node.todos::saveDetails, onUpdateDetails = node.todos::updateDetails,
                    onSynchronize = node.todos::synchronizeNow, onDiscardLocal = node.todos::discardLocalChanges,
                    readDirectory = if (node.capabilities.allows("files.browse")) { { path -> node.api.call("/v1/directories?path=" + encoded(path)) } } else null,
                    onOpenAttachment = if (node.capabilities.allows("files.read")) { { todoAttachment = it } } else null)
            }
        }
        val cached = network != null && catalogCacheNoticeVisible(route, catalog, true)
        val resultNotice = submission.notice
        val toastMessage = currentError?.let { "${node.connection.name}：$it" }
            ?: recoveryToast
            ?: resultNotice
            ?: if (cached) "${node.connection.name}：暂未同步，显示上次内容" else null
        // Notices expire without changing connection verification or releasing a pending submission.
        toastMessage?.let { message ->
            TransientNotice(message, modifier = Modifier.testTag(
                if (currentError != null) "app_error" else if (recoveryToast != null || resultNotice != null) "submission_notice" else "catalog_cached_notice")) {
                if (currentError != null) {
                    if (error != null) setError(null) else node.session.dismissReadError()
                } else if (recoveryToast != null) recoveryToast = null
                else if (resultNotice != null) node.submissions.clearNotice()
            }
        }

        if (showBottomNavigation) NavigationBar(containerColor = MaterialTheme.colorScheme.surfaceContainer) {
            NavigationBarItem(selected = route == "projects", onClick = { route = "projects"; setError(null); node.catalog.refreshProjects() },
                icon = { Text("⌘") }, label = { Text("会话") }, modifier = Modifier.testTag("nav_codex"))
            NavigationBarItem(selected = route == "todos", onClick = { route = "todos"; setError(null); node.todos.refresh(); node.catalog.refreshProjects() },
                icon = { Text("✓") }, label = { Text("待办") }, modifier = Modifier.testTag("nav_todos"))
            NavigationBarItem(selected = route == "settings", onClick = { route = "settings"; setError(null) },
                icon = { Text("⚙") }, label = { Text("设置") }, modifier = Modifier.testTag("nav_settings"))
        }
    }
    } // Runtime capability provider
    handoffPrompt?.let { (id, operation, preview) ->
        ModalBottomSheet(onDismissRequest = { handoffPrompt = null }, sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)) {
            Column(Modifier.fillMaxWidth().padding(horizontal = 24.dp).navigationBarsPadding()) {
                val rebound = preview.optJSONObject("workspaceRebind")
                Text(if (rebound != null) "接管并恢复工作区？" else if (operation == "release") "释放权限？" else "强制接管？", style = MaterialTheme.typography.titleLarge)
                Text("节点：${node.connection.name}", style = MaterialTheme.typography.bodyMedium)
                if (rebound != null) Text("原目录已失效，将改用：${rebound.string("path")}",
                    modifier = Modifier.padding(vertical = 12.dp), color = MaterialTheme.colorScheme.error)
                Text("将结束相关进程，中断下列会话。未保存进度可能丢失，任务不会自动重发。", modifier = Modifier.padding(vertical = 12.dp))
                preview.optJSONArray("processIds")?.let { ids ->
                    Text("将结束进程：" + (0 until ids.length()).joinToString("、") { ids.get(it).toString() },
                        style = MaterialTheme.typography.bodySmall)
                }
                Column(Modifier.heightIn(max = 280.dp).verticalScroll(androidx.compose.foundation.rememberScrollState())) {
                    val affected = preview.getJSONArray("affectedThreads")
                    for (i in 0 until affected.length()) {
                        val item = affected.getJSONObject(i)
                        Text("• " + item.getString("title") + "\n" + item.getString("id"), style = MaterialTheme.typography.bodySmall, modifier = Modifier.padding(bottom = 10.dp))
                    }
                }
                Row(Modifier.fillMaxWidth().padding(vertical = 12.dp), horizontalArrangement = Arrangement.End) {
                    TextButton(onClick = { handoffPrompt = null }) { Text("取消") }
                    TextButton(onClick = { handoffPrompt = null; executeHandoff(id, operation, preview, true) },
                        enabled = network != null && submission.forThread(id) == null && affectedThreads(preview).none { submission.forThread(it) != null }, modifier = Modifier.testTag("confirm_shared_handoff")) { Text(if (operation == "takeover") "结束进程并接管" else "结束进程并释放") }
                }
            }
        }
    }
    todoAttachment?.let { path -> dev.rivo.relay.ui.chat.FilePreviewDialog(path,
        { p -> node.api.call("/v1/files?path=" + encoded(p)) }, { p, output, progress -> node.api.downloadFile(p, output, progress) }) { todoAttachment = null } }
    if (addNode) androidx.compose.ui.window.Dialog(
        onDismissRequest = { if (!pairing) { addNode = false; setError(null) } },
        properties = androidx.compose.ui.window.DialogProperties(usePlatformDefaultWidth = false),
    ) {
 dev.rivo.relay.ui.chat.ThemedTextContextMenu {

        Surface(Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
            LoginScreen(pairing, error, pair, setError,
                onBack = { addNode = false; setError(null) })
        }

}
}
    if (addProject && node.capabilities.allows("project.create") && node.capabilities.allows("project.browse")) ProjectDirectoryDialog(
        readDirectory = { path -> node.api.call("/v1/project-directories?path=" + encoded(path)) }, writable = projectsWritable,
        submissionError = error ?: submission.notice, nodeName = node.connection.name, busy = projectSubmission?.id in submission.sending,
        onDismiss = { addProject = false }, onAdd = { path, folderName ->
            val body = JSONObject().put("path", path).put("trustConfirmed", true); folderName?.let { body.put("folderName", it) }
            if (node.catalog.state.value.projectsFresh) node.submissions.submit("/v1/projects", body, "添加项目") { addProject = false }
        })
}
