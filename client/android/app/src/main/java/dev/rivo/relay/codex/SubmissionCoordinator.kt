package dev.rivo.relay.codex

import dev.rivo.relay.connection.CredentialStorage
import dev.rivo.relay.data.*
import kotlinx.coroutines.*
import kotlinx.coroutines.flow.*
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap
import java.util.UUID

private fun pathThread(path: String) = Regex("^/v1/threads/([^/]+)/").find(path)?.groupValues?.get(1)
    ?.let { java.net.URLDecoder.decode(it, "UTF-8") }

data class PendingSubmission(
    val id: String, val path: String, val label: String, val threadId: String? = null,
    val interaction: InteractionIdentity? = null, val draftId: String? = null,
    val affectedThreads: Set<String> = emptySet(),
) {
    // A provisional receipt (e.g. fork) must never replace the frozen source.
    private val source = pathThread(path) ?: interaction?.sessionId
    val targets = affectedThreads + setOfNotNull(source, threadId.takeIf { source == null || path.endsWith("/fork") })

    fun conflicts(other: PendingSubmission): Boolean {
        if (id == other.id || targets.any { it in other.targets }) return true
        if (draftId != null && draftId == other.draftId) return true
        if (path != other.path) return false
        // Legacy creates have no local draft identity. Fence creation only.
        if (path == "/v1/threads") return draftId == null || other.draftId == null
        return targets.isEmpty() || other.targets.isEmpty() || path.startsWith("/v1/todos/")
    }

    fun encode(): JSONObject = JSONObject().put("id", id).put("path", path).put("label", label)
        .put("threadId", threadId).put("interaction", interaction?.responseBody(JSONObject()))
        .put("draftId", draftId).put("affectedThreads", JSONArray(affectedThreads.toList()))
}

data class SubmissionState(
    val records: List<PendingSubmission> = emptyList(),
    val sending: Set<String> = emptySet(), val checking: Set<String> = emptySet(),
    val notice: String? = null, val resetNotice: String? = null, val resolvedRevision: Long = 0,
) {
    val busy get() = sending.isNotEmpty() || checking.isNotEmpty()
    val pending get() = records.firstOrNull()
    fun owns(id: String) = records.any { it.id == id }
    fun forThread(id: String?) = records.firstOrNull { id != null && id in it.targets }
    fun forDraft(id: String?) = records.firstOrNull {
        it.path == "/v1/threads" && it.draftId == null || id != null && it.draftId == id
    }
    fun forPath(path: String) = records.firstOrNull { it.path == path }
}

private fun restoreSubmissions(raw: String?): List<PendingSubmission> {
    if (raw == null) return emptyList()
    try {
        val root = JSONObject(raw)
        val entries = if (root.has("submissions")) root.getJSONArray("submissions") else JSONArray().put(root)
        val records = List(entries.length()) { index ->
            val j = entries.getJSONObject(index)
            val id = j.getString("id"); val path = j.getString("path")
            require(id.isNotBlank() && path.startsWith("/v1/"))
            val affected = if (j.has("affectedThreads")) j.getJSONArray("affectedThreads") else JSONArray()
            PendingSubmission(id, path, j.getString("label"), j.string("threadId").takeIf(String::isNotBlank),
                j.optJSONObject("interaction")?.let(::interactionIdentity), j.string("draftId").takeIf(String::isNotBlank),
                List(affected.length()) { affected.getString(it) }.toSet())
        }
        require(records.isNotEmpty() && records.distinctBy { it.id }.size == records.size)
        return records
    } catch (e: Exception) {
        throw IllegalArgumentException("无法读取未确认提交记录，已保留原记录，未允许重新提交", e)
    }
}

data class BatchSubmission(val path: String, val body: JSONObject, val label: String)

/** Retain and retry orphaned durable checkpoints after temporary read/save failures. */
internal suspend fun recoverPendingCheckpoints(
    read: suspend () -> Set<String>, resolve: suspend (String) -> Unit,
    failure: (Throwable) -> Unit, intervalMillis: Long = 10_000,
) {
    while (currentCoroutineContext().isActive) {
        try {
            val ids = read()
            if (ids.isEmpty()) return
            for (id in ids) try { resolve(id) }
            catch (e: CancellationException) { throw e }
            catch (e: Exception) { failure(e) }
        } catch (e: CancellationException) { throw e }
        catch (e: Exception) { failure(e) }
        delay(intervalMillis)
    }
}

/** Never retire the durable submission ID when recording its outcome failed. */
internal suspend fun recordSubmissionFailure(cause: Throwable, definitive: Boolean,
    record: suspend () -> Unit, clear: suspend () -> Unit): Throwable {
    return try {
        record()
        if (definitive) clear()
        cause
    } catch (recoveryError: Exception) {
        if (recoveryError !== cause) recoveryError.addSuppressed(cause)
        recoveryError
    }
}

/** Stable identity and frozen target adapted from QiGuang submission coordinator, without replay/outbox/queue. */
class SubmissionCoordinator(private val api: RelayApi, private val scope: CoroutineScope, private val vault: CredentialStorage,
    private val storageKey: String,
    private val onResolved: suspend (PendingSubmission, JSONObject) -> Unit = { _, _ -> },
    private val recoveryDelayMillis: Long = 3_000,
    private val recoveryIntervalMillis: Long = 10_000,
    private val failure: (Throwable) -> Unit) {
    private val storageLock = Mutex()
    private var durable = restoreSubmissions(vault.read(storageKey))
    private val mutable = MutableStateFlow(SubmissionState(records = durable))
    val state = mutable.asStateFlow()
    init {
        require(recoveryDelayMillis >= 0 && recoveryIntervalMillis > 0)
        // Recovery belongs to the node scope, not the currently composed screen.
        // Only read/fence the original ID; never replay a mutation after uncertainty.
        scope.launch {
            state.map { it.records.isNotEmpty() }.distinctUntilChanged().collectLatest { hasPending ->
                if (hasPending) {
                    delay(recoveryDelayMillis)
                    while (isActive) {
                        reconcile()
                        delay(recoveryIntervalMillis)
                    }
                }
            }
        }
    }
    private val afterAccepted = ConcurrentHashMap<String, (JSONObject) -> Unit>()
    private fun validateResponse(pending: PendingSubmission, response: JSONObject) {
        val returnedId = response.string("submissionId")
        if (returnedId.isNotBlank() && returnedId != pending.id)
            throw IllegalArgumentException("提交回执身份不一致，将继续自动核对")
        if (pending.path == USAGE_RESET_PATH && response.string("status") == "accepted") {
            val receipt = response.optJSONObject("receipt")
            require(receipt?.string("requestId") == pending.id && receipt.string("resetOutcome") in usageResetOutcomes) {
                "额度重置回执不完整，将继续核对原操作"
            }
        }
        val expectedThread = pathThread(pending.path)
        val returnedThread = response.optJSONObject("receipt")?.string("threadId").orEmpty()
        if (expectedThread != null && !pending.path.endsWith("/fork") && returnedThread.isNotBlank() && returnedThread != expectedThread)
            throw IllegalArgumentException("回执对应其他会话，将继续自动核对")
        if (response.string("status") != "accepted") return
        val receipt = response.optJSONObject("receipt") ?: throw IllegalArgumentException("成功回执缺少身份信息，将继续自动核对")
        pending.interaction?.let { expected ->
            require(receipt.opt("kind") == "mutation-applied" && receipt.opt("submissionId") == pending.id &&
                receipt.opt("threadId") == expected.sessionId && receipt.opt("interactionId") == expected.id &&
                receipt.opt("runtimeGeneration") == expected.runtimeGeneration && receipt.opt("revision") == expected.revision) {
                "交互回执身份不一致，将继续自动核对"
            }
        }
        val threadOperation = pending.path == "/v1/threads" || pending.path.startsWith("/v1/threads/")
        if (receipt.length() == 0 || threadOperation && receipt.string("threadId").isBlank())
            throw IllegalArgumentException("成功回执缺少会话身份，将继续自动核对")
        if (pending.path.endsWith("/turns") || pending.path.endsWith("/continue") || pending.path.endsWith("/answers")) {
            val inputReceipt = decodeInputReceipt(receipt, pending.id, expectedThread)
            if (inputReceipt !is InputReceipt.Started && !(pending.path.endsWith("/turns") && inputReceipt is InputReceipt.Accepted))
                throw IllegalArgumentException("成功回执缺少任务身份，将继续自动核对")
        }
    }
    private fun failureMessage(response: JSONObject, label: String): String = when (response.string("errorCode")) {
        "native_host_unverified" -> NATIVE_HOST_UNVERIFIED_MESSAGE
        "submission_not_received" -> "节点未收到该操作，已解除等待；草稿已保留，请重新发送。"
        "dsh_model_image_unsupported" -> "当前模型不支持图片输入。请切换到支持图片的模型后重试。"
        "dsh_queue_changed" -> "待发消息已变化，请查看刷新后的队列。"
        "turn_changed" -> "当前轮次已变化，请刷新后重试。"
        "usage_reset_recovery_only" -> "已尝试核对原额度重置，请查看刷新后的额度再确认；本次未创建新的兑换"
        "usage_reset_unsupported" -> "此节点不支持额度重置，请更新节点"
        "usage_reset_account_unverified" -> "无法确认当前 ChatGPT 账户，未重置额度"
        "usage_reset_account_changed" -> "登录账户已变化，请核对原重置操作"
        "native_auth_required" -> "Codex 登录已失效，请在后台重新授权并检查独立后台登录状态。无需重新配对手机。"
        "handoff_release_failed" -> "释放会话未完成，请刷新后查看写锁状态，再选择恢复或重试。"
        "writer_still_held" -> "会话仍被进程持有，未确认释放成功"
        "handoff_changed", "handoff_confirmation_required" -> "持锁进程或关联会话已变化，请重新操作并确认"
        "handoff_acquire_failed" -> "原进程已结束，但新运行时尚未取得会话权限"
        "handoff_busy" -> "任务尚未确认停止，未执行交接"
        else -> response.optJSONObject("error")?.string("message").orEmpty().ifBlank { "$label 未完成" }
    }
    fun clearNotice() { mutable.update { it.copy(notice = null) } }
    // Serialize read-modify-write, including deletion. A second submission may
    // still be staging attachments and must not be persisted by another receipt.
    private suspend fun persist(record: PendingSubmission, remove: Boolean = false) {
        withContext(Dispatchers.IO + NonCancellable) {
            storageLock.withLock {
                val others = durable.filterNot { it.id == record.id }
                val next = if (remove) others else others + record
                when (next.size) {
                    0 -> vault.remove(storageKey)
                    1 -> vault.save(storageKey, next.single().encode().toString())
                    else -> vault.save(storageKey, JSONObject().put("submissions", JSONArray(next.map { it.encode() })).toString())
                }
                durable = next
            }
        }
    }
    private suspend fun retire(record: PendingSubmission, reconciled: JSONObject? = null): ((JSONObject) -> Unit)? {
        val message = reconciled?.takeIf { it.string("status") == "failed" }?.let { failureMessage(it, record.label) }
        persist(record, remove = true)
        // Publish the terminal notice and unlock together, after the durable write.
        mutable.update { state ->
            state.copy(records = state.records.filterNot { it.id == record.id },
                notice = message ?: state.notice,
                resetNotice = if (record.path == USAGE_RESET_PATH) null else state.resetNotice,
                resolvedRevision = if (reconciled == null) state.resolvedRevision else state.resolvedRevision + 1)
        }
        return afterAccepted.remove(record.id)
    }
    private suspend fun retainReceipt(pending: PendingSubmission, response: JSONObject) {
        val threadId = response.optJSONObject("receipt")?.string("threadId")?.takeIf(String::isNotBlank) ?: pending.threadId
        if (threadId == pending.threadId) return
        val updated = pending.copy(threadId = threadId)
        persist(updated)
        mutable.update { state -> state.copy(records = state.records.map { if (it.id == pending.id) updated else it }) }
    }
    fun submit(path: String, body: JSONObject, label: String, submissionId: String = UUID.randomUUID().toString(),
        draftId: String? = null, targetThread: String? = null, affectedThreads: Set<String> = emptySet(),
        prepared: (PendingSubmission) -> Unit = {}, beforeSend: suspend (PendingSubmission) -> Unit = {},
        prepareBody: suspend (JSONObject) -> JSONObject = { it }, accepted: (JSONObject) -> Unit = {}) {
        val originalThread = pathThread(path)
        val identity = if (path == "/v1/interactions/respond") interactionIdentity(body) else null
        val pending = PendingSubmission(submissionId, path, label, originalThread ?: identity?.sessionId ?: targetThread, identity, draftId, affectedThreads.toSet())
        val frozenBody = copyJsonObject(body).put("submissionId", pending.id)
        while (true) {
            val current = mutable.value
            if (pending.id in current.sending || pending.id in current.checking || current.records.any(pending::conflicts)) return
            // Publish ownership before prepared()/attachment staging can create
            // durable overlays. Orphan recovery must not fence this live ID.
            if (mutable.compareAndSet(current, current.copy(sending = current.sending + pending.id, records = current.records + pending, notice = null))) break
        }
        afterAccepted[pending.id] = accepted
        scope.launch {
            var completed: JSONObject? = null
            var requestStarted = false
            var terminalResponse = false
            try {
                prepared(pending)
                val requestBody = prepareBody(frozenBody)
                persist(pending)
                ensureActive()
                beforeSend(pending)
                requestStarted = true
                val response = api.call(path, "POST", requestBody)
                terminalResponse = response.string("status") in setOf("accepted", "failed")
                validateResponse(pending, response)
                when (response.string("status")) {
                    "accepted" -> { onResolved(pending, response); retire(pending); completed = response.optJSONObject("receipt") ?: JSONObject() }
                    "failed" -> { onResolved(pending, response); retire(pending); failure(ApiException(422, "submission_failed", failureMessage(response, label))) }
                    else -> { onResolved(pending, response); retainReceipt(pending, response) }
                }
            } catch (e: Exception) {
                // A local persistence error cannot undo an authoritative receipt.
                // Keep the durable ID/callback so reconciliation can finish the save.
                if (terminalResponse) {
                    if (e !is CancellationException) failure(e)
                } else {
                    // A conflicting ID belongs to the original request, not this continuation.
                    if (e is ApiException && e.code == "submission_conflict") afterAccepted.remove(pending.id)
                    val definitive = !requestStarted || e is ApiException && e.status in 400..499 &&
                        e.status != 408 && e.code != "submission_conflict"
                    val reported = withContext(NonCancellable) {
                        recordSubmissionFailure(e, definitive,
                            record = { onResolved(pending, JSONObject().put("status", if (definitive) "failed" else "unknown")) },
                            clear = { retire(pending) })
                    }
                    // An uncertain send is represented by the durable pending receipt.
                    // Do not stack a global transport error on top of that actionable state.
                    if (reported !is CancellationException && (definitive || reported !== e || e is ApiException || e !is java.io.IOException)) failure(reported)
                }
            } finally { mutable.update { it.copy(sending = it.sending - pending.id) } }
            completed?.let { complete(accepted, it) }
        }
    }
    private fun complete(callback: (JSONObject) -> Unit, receipt: JSONObject) {
        try { callback(receipt) }
        catch (e: CancellationException) { throw e }
        catch (e: Exception) { failure(e) }
        // A continuation can own the next submission already. Never reset its
        // state or rewrite the previous accepted result when the callback fails.
    }
    /** Each write has a durable ID. Stop the batch on failure or uncertainty. */
    fun submitBatch(operations: List<BatchSubmission>, onChanged: () -> Unit = {}) {
        val frozen = operations.map { it.copy(body = copyJsonObject(it.body)) }
        fun next(index: Int) {
            if (index >= frozen.size) return
            val item = frozen[index]
            submit(item.path, item.body, item.label) { onChanged(); next(index + 1) }
        }
        next(0)
    }
    fun reconcile() {
        for (record in mutable.value.records) reconcile(record)
    }

    private fun reconcile(pending: PendingSubmission) {
        while (true) {
            val current = mutable.value
            if (pending.id in current.sending || pending.id in current.checking || pending !in current.records) return
            if (mutable.compareAndSet(current, current.copy(checking = current.checking + pending.id))) break
        }
        scope.launch {
            var completed: Pair<(JSONObject) -> Unit, JSONObject>? = null
            var receivedResponse = false
            try {
                var response = api.reconcileSubmission(pending.id)
                if (pending.path == USAGE_RESET_PATH && response.string("status") == "unknown") {
                    // Only this native operation explicitly guarantees idempotent redemption.
                    // The node retains the original account binding and exact native key.
                    response = api.call("$USAGE_RESET_PATH/reconcile", "POST", JSONObject().put("submissionId", pending.id))
                }
                receivedResponse = true
                validateResponse(pending, response)
                when (response.string("status")) {
                    "accepted", "failed" -> {
                        onResolved(pending, response)
                        val completion = retire(pending, response)
                        if (response.string("status") == "accepted" && completion != null)
                            completed = completion to (response.optJSONObject("receipt") ?: JSONObject())
                    }
                    else -> {
                        onResolved(pending, response); retainReceipt(pending, response)
                        if (pending.path != USAGE_RESET_PATH) return@launch
                        val notice = when (response.string("recoveryErrorCode")) {
                            "usage_reset_account_changed" -> "登录账户已变化，请恢复原账户后核对；原重置结果仍未知"
                            "usage_reset_account_unverified", "native_auth_required" -> "请恢复原 ChatGPT 账户登录后核对；原重置结果仍未知"
                            "usage_reset_unsupported" -> "请更新节点后核对原重置操作，勿另行重复兑换"
                            else -> "额度重置结果待核对，正在使用原操作身份恢复"
                        }
                        mutable.update { it.copy(resetNotice = notice) }
                    }
                }
            } catch (e: Exception) {
                // Background receipt polling must not repeatedly raise global connection errors.
                // Retain the durable ID and try again; authentication errors still need attention.
                if (e !is CancellationException && (receivedResponse || e is ApiException && e.status == 401)) failure(e)
            }
            finally { mutable.update { it.copy(checking = it.checking - pending.id) } }
            // A continuation can synchronously reserve the next ID for this target.
            completed?.let { (completion, receipt) -> complete(completion, receipt) }
        }
    }
}
