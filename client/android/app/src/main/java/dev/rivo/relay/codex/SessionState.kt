package dev.rivo.relay.codex

import dev.rivo.relay.data.*

/** Content and execution belong to snapshot; synchronization never rewrites either. */
data class SessionState(
    val id: String? = null,
    val activityStatus: String? = null,
    val snapshot: SessionSnapshot? = null,
    val synchronization: SessionSynchronization = SessionSynchronization.confirmed(),
    val historyCursor: String? = null, val loadingEarlier: Boolean = false, val earlierLoaded: Boolean = false,
    val historyError: String? = null, val historyRequested: Boolean = false,
    val pendingMessages: List<PendingNativeMessage> = emptyList(), val overlayRevision: Long = 0L,
    val lastConfirmedControl: SessionControl? = null, val mediaValidationEpoch: Long = 0,
) {
    // Read-only compatibility projections. There is no independently writable stale/loading flag.
    val stale get() = synchronization.verification != SessionVerification.CONFIRMED
    val loading get() = synchronization.read == SessionRead.OPENING
    val readError get() = synchronization.error
    val controlNotice get() = synchronization.notice
    val offline get() = synchronization.connection == SessionConnection.OFFLINE

    // Keep metadata and permissions current without invalidating the whole app on output deltas.
    internal fun displayBase(): SessionState {
        val live = snapshot?.messages as? LiveMessages ?: return this
        return copy(snapshot = snapshot.copy(messages = live.base))
    }

    fun transition(event: SessionSyncEvent) = copy(synchronization = synchronization.reduce(event))
}

enum class SessionConnection { ONLINE, RECONNECTING, OFFLINE }
enum class SessionVerification { REQUIRED, CONFIRMED }
enum class SessionRead { IDLE, OPENING, REFRESHING, SLOW, FAILED }

sealed interface SessionSyncEvent {
    data class Open(val online: Boolean) : SessionSyncEvent
    data object ReadStarted : SessionSyncEvent
    data object ReadSlow : SessionSyncEvent
    data object ReadSucceeded : SessionSyncEvent
    data class ReadFailed(val message: String?) : SessionSyncEvent
    data class Revalidate(val notice: String) : SessionSyncEvent
    data object StreamInterrupted : SessionSyncEvent
    data object HistoryInvalidated : SessionSyncEvent
    data object RouteUnavailable : SessionSyncEvent
    data object Pause : SessionSyncEvent
    data object DismissError : SessionSyncEvent
}

/** All synchronization transitions live here; callers fence obsolete async results before reducing. */
data class SessionSynchronization private constructor(
    val connection: SessionConnection,
    val verification: SessionVerification,
    val read: SessionRead,
    val error: String? = null,
    val notice: String? = null,
) {
    companion object {
        // Explicit snapshots supplied by callers are confirmed; controller opens always reduce Open first.
        fun confirmed() = SessionSynchronization(SessionConnection.ONLINE, SessionVerification.CONFIRMED, SessionRead.IDLE)
        fun opening(online: Boolean = true) = confirmed().reduce(SessionSyncEvent.Open(online))
        fun pending() = confirmed().reduce(SessionSyncEvent.Revalidate("正在重新确认会话权限"))
    }

    fun reduce(event: SessionSyncEvent): SessionSynchronization = when (event) {
        is SessionSyncEvent.Open -> if (event.online) SessionSynchronization(
            SessionConnection.RECONNECTING, SessionVerification.REQUIRED, SessionRead.OPENING)
            else reduce(SessionSyncEvent.RouteUnavailable)
        SessionSyncEvent.RouteUnavailable -> SessionSynchronization(SessionConnection.OFFLINE,
            SessionVerification.REQUIRED, SessionRead.IDLE, notice = "网络不可用，恢复连接并同步后才能操作")
        SessionSyncEvent.ReadStarted -> copy(read = if (read == SessionRead.OPENING) read else SessionRead.REFRESHING)
        SessionSyncEvent.ReadSlow -> copy(read = SessionRead.SLOW,
            notice = if (verification == SessionVerification.REQUIRED) "服务器响应较慢，等待同步确认" else notice)
        SessionSyncEvent.ReadSucceeded -> confirmed()
        is SessionSyncEvent.ReadFailed -> copy(read = SessionRead.FAILED,
            error = event.message, notice = if (verification == SessionVerification.REQUIRED)
                "当前会话同步失败，暂时禁止操作，请重试或切换会话" else notice)
        is SessionSyncEvent.Revalidate -> copy(verification = SessionVerification.REQUIRED, notice = event.notice)
        SessionSyncEvent.StreamInterrupted -> copy(connection = SessionConnection.RECONNECTING,
            verification = SessionVerification.REQUIRED, notice = "连接已中断，正在重新确认操作权限")
        SessionSyncEvent.HistoryInvalidated -> copy(verification = SessionVerification.REQUIRED, read = SessionRead.OPENING)
        SessionSyncEvent.Pause -> copy(verification = SessionVerification.REQUIRED, read = SessionRead.IDLE)
        SessionSyncEvent.DismissError -> copy(error = null)
    }
}

fun SessionState.syncStatusLabel(): String? = when {
    offline -> if (snapshot != null) "离线缓存" else "连接中断"
    readError != null -> "同步失败，正在重试"
    loading || stale -> when {
        synchronization.read !in setOf(SessionRead.OPENING, SessionRead.SLOW) -> "同步中"
        activityStatus == "running" -> "执行中 · 同步中"
        activityStatus == "waiting" -> "等待回应 · 同步中"
        else -> "同步中"
    }
    activityStatus == "running" -> "执行中"
    activityStatus == "waiting" -> "等待回应"
    activityStatus == "unknown" -> "运行状态待核验"
    else -> null
}

/** Execution indicators are a projection of the node table, never of cached history. */
internal fun SessionState.withNodeActivity(activity: NodeActivity): SessionState =
    copy(activityStatus = id?.let { activity.execution(it).status } ?: "unknown")

val SessionState.executionActive: Boolean get() = activityStatus == "running"

/** Event-driven idle is safe only after both native state and control have settled. */
internal fun SessionState.needsReadFallback(): Boolean {
    val snapshot = snapshot ?: return true
    return stale || synchronization.read == SessionRead.FAILED || !snapshot.nativeReady ||
        snapshot.isOngoing || snapshot.nativeExecution == "unknown" || snapshot.status == "unknown" ||
        control().state in setOf(ControlState.UNKNOWN, ControlState.UNVERIFIED, ControlState.RELEASE_PENDING) ||
        snapshot.deliveryState == "dispatching" || snapshot.queue.any { it.status == "dispatching" } ||
        (!snapshot.recoveryRequired && (snapshot.queueDepth > 0 || snapshot.queue.any { it.status == "waiting" }))
}
