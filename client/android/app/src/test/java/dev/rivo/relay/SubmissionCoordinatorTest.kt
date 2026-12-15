package dev.rivo.relay

import dev.rivo.relay.codex.recoverPendingCheckpoints
import dev.rivo.relay.codex.SubmissionCoordinator
import dev.rivo.relay.connection.CredentialStorage
import dev.rivo.relay.data.*
import kotlinx.coroutines.*
import kotlinx.coroutines.flow.first
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.io.IOException

class SubmissionCoordinatorTest {
    @Test fun unverifiedHostExplainsFailedCreationWithoutReplayingIt() = runBlocking {
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        try { MockWebServer().use { server ->
            server.enqueue(MockResponse().setBody("""{"submissionId":"new","status":"failed","errorCode":"native_host_unverified"}"""))
            val errors = mutableListOf<Throwable>()
            val coordinator = SubmissionCoordinator(api(server), scope, MemoryVault(), "key", failure = { errors += it })
            coordinator.submit("/v1/threads", JSONObject(), "新建会话", submissionId = "new") { fail() }
            idle(coordinator)
            assertTrue(errors.single().message.orEmpty().contains("Codex"))
            assertNull(coordinator.state.value.pending)
            assertEquals(1, server.requestCount)
        } } finally { scope.cancel() }
    }

    @Test fun neutralInteractionReceiptChecksIdentityIncludingAfterRestart() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val vault = MemoryVault()
        try {
            val receipt = JSONObject("""{"kind":"mutation-applied","submissionId":"submit","threadId":"s","interactionId":"i","runtimeGeneration":"g","revision":"wrong"}""")
            fun result() = JSONObject().put("status", "accepted").put("submissionId", "submit").put("receipt", receipt).toString()
            server.enqueue(MockResponse().setBody(result()))
            val coordinator = SubmissionCoordinator(api(server), scope, vault, "interaction", recoveryDelayMillis = 60000, failure = {})
            coordinator.submit("/v1/interactions/respond", InteractionIdentity("s", "g", "i", "r").responseBody(JSONObject().put("choiceId", "choice")), "respond", submissionId = "submit") {}
            idle(coordinator)
            assertNotNull(coordinator.state.value.pending)
            val restored = SubmissionCoordinator(api(server), scope, vault, "interaction", recoveryDelayMillis = 60000, failure = {})
            assertEquals(InteractionIdentity("s", "g", "i", "r"), restored.state.value.pending!!.interaction)
            receipt.put("revision", "r")
            server.enqueue(MockResponse().setBody(result()))
            restored.reconcile(); idle(restored)
            assertNull(restored.state.value.pending)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun disconnectedSendUsesPendingThenDefinitiveNoticeWithoutGlobalError() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val errors = mutableListOf<Throwable>()
        try {
            server.enqueue(MockResponse().setSocketPolicy(okhttp3.mockwebserver.SocketPolicy.DISCONNECT_AFTER_REQUEST))
            server.enqueue(MockResponse().setBody("""{"status":"failed","errorCode":"submission_not_received"}"""))
            val coordinator = SubmissionCoordinator(api(server), scope, MemoryVault(), "key", failure = { errors += it })
            coordinator.submit("/v1/threads", JSONObject(), "create") {}
            idle(coordinator)
            assertNotNull(coordinator.state.value.pending)
            assertTrue(errors.isEmpty())
            coordinator.reconcile(); idle(coordinator)
            assertNull(coordinator.state.value.pending)
            assertTrue(coordinator.state.value.notice.orEmpty().contains("节点未收到"))
            assertTrue(errors.isEmpty())
            assertEquals("POST", server.takeRequest().method)
            assertEquals("GET", server.takeRequest().method)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun rejectedDshImageReleasesSubmissionSlotForNewConversation() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val vault = MemoryVault()
        val statuses = mutableListOf<String>()
        val errors = mutableListOf<Throwable>()
        try {
            server.enqueue(MockResponse().setBody("""{"submissionId":"image","status":"failed","errorCode":"dsh_model_image_unsupported"}"""))
            server.enqueue(MockResponse().setBody("""{"submissionId":"new","status":"accepted","receipt":{"threadId":"new-session"}}"""))
            val coordinator = SubmissionCoordinator(api(server), scope, vault, "key",
                recoveryDelayMillis = 60_000, onResolved = { _, response -> statuses += response.string("status") },
                failure = { errors += it })
            coordinator.submit("/v1/threads/native/turns", JSONObject(), "发送消息", submissionId = "image")
            idle(coordinator)
            assertEquals(listOf("failed"), statuses)
            assertNull(coordinator.state.value.pending)
            assertNull(vault.value)
            assertTrue(errors.single().message.orEmpty().contains("当前模型不支持图片输入"))

            var created = false
            coordinator.submit("/v1/threads", JSONObject(), "新建会话", submissionId = "new") { created = true }
            idle(coordinator)
            assertNull(coordinator.state.value.pending)
            assertEquals(listOf("failed", "accepted"), statuses)
            assertTrue(created)
            assertEquals("/v1/threads/native/turns", server.takeRequest().path)
            assertEquals("/v1/threads", server.takeRequest().path)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun dshInboxAcceptanceRequiresExactRuntimeOperationAndSubmissionIdentity() = runBlocking {
        data class Case(val operation: String = "turns", val runtime: String? = "dsh",
            val requestId: Any = "send-id", val acceptance: String? = "input", val accepted: Boolean = false)
        val cases = listOf(
            Case(accepted = true), Case(runtime = "codex"), Case(runtime = null),
            Case(requestId = "other"), Case(requestId = 42), Case(acceptance = null),
            Case(operation = "continue"), Case(operation = "answers"))
        for (case in cases) {
            val server = MockWebServer(); server.start()
            val scope = CoroutineScope(coroutineContext + SupervisorJob())
            try {
                val receipt = JSONObject().put("threadId", "native").put("runtime", case.runtime)
                    .put("requestId", case.requestId).put("acceptance", case.acceptance)
                server.enqueue(MockResponse().setBody(JSONObject().put("status", "accepted")
                    .put("submissionId", "send-id").put("receipt", receipt).toString()))
                var callback = false
                val coordinator = SubmissionCoordinator(api(server), scope, MemoryVault(), "key",
                    recoveryDelayMillis = 60_000, failure = {})
                coordinator.submit("/v1/threads/native/${case.operation}", JSONObject(), "send", submissionId = "send-id") { callback = true }
                idle(coordinator)
                assertEquals(case.toString(), case.accepted, callback)
                assertEquals(case.toString(), !case.accepted, coordinator.state.value.pending != null)
                assertEquals(1, server.requestCount)
                assertEquals("POST", server.takeRequest().method)
            } finally { scope.cancel(); server.shutdown() }
        }
    }

    @Test fun neutralInputReceiptSettlesOnlySendAndPreservesExecutionRequirements() = runBlocking {
        for (operation in listOf("turns", "continue", "answers")) {
            val server = MockWebServer(); server.start()
            val scope = CoroutineScope(coroutineContext + SupervisorJob())
            try {
                server.enqueue(MockResponse().setBody("""{"status":"accepted","submissionId":"s","receipt":{"kind":"input-accepted","submissionId":"s","threadId":"native"}}"""))
                var accepted = false
                val coordinator = SubmissionCoordinator(api(server), scope, MemoryVault(), "key", recoveryDelayMillis = 60_000, failure = {})
                coordinator.submit("/v1/threads/native/$operation", JSONObject(), "send", submissionId = "s") { accepted = true }
                idle(coordinator)
                assertEquals(operation == "turns", accepted)
                assertEquals(operation != "turns", coordinator.state.value.pending != null)
            } finally { scope.cancel(); server.shutdown() }
        }
    }

    private class MemoryVault : CredentialStorage {
        var value: String? = null
        var failRemove = false
        override fun read(name: String) = value
        override fun save(name: String, plaintext: String) { value = plaintext }
        override fun remove(name: String) {
            if (failRemove) throw IOException("disk full")
            value = null
        }
    }
    private fun accepted() = MockResponse().setBody("""{"status":"accepted","receipt":{"threadId":"native","turnId":"turn"}}""")
    private fun api(server: MockWebServer) = RelayApi(server.url("/").newBuilder().host("127.0.0.1").build().toString())
    private suspend fun idle(coordinator: SubmissionCoordinator) = withTimeout(5000) { coordinator.state.first { !it.busy } }

    @Test fun stalledOwnershipPollAllowsNewDraftAndOtherContinueButFencesSameWriter() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val vault = MemoryVault().apply {
            value = """{"id":"release","path":"/v1/threads/blocked/ownership","label":"主动释放"}"""
        }
        val polling = CompletableDeferred<Unit>()
        val finish = CompletableDeferred<Unit>()
        val completed = mutableListOf<String>()
        try {
            server.enqueue(MockResponse().setBody("""{"status":"failed","errorCode":"handoff_release_failed"}"""))
            server.enqueue(accepted())
            server.enqueue(accepted())
            val c = SubmissionCoordinator(api(server), scope, vault, "key", recoveryDelayMillis = 60_000,
                onResolved = { pending, _ -> if (pending.id == "release") { polling.complete(Unit); finish.await() } },
                failure = { fail(it.message) })
            c.reconcile()
            withTimeout(5000) { polling.await() }
            c.submit("/v1/threads/blocked/continue", JSONObject(), "重复操作")
            c.submit("/v1/threads", JSONObject(), "新建", draftId = "d") { completed += "create" }
            withTimeout(5000) { c.state.first { it.sending.isEmpty() } }
            c.submit("/v1/threads/native/continue", JSONObject(), "继续") { completed += "continue" }
            withTimeout(5000) { c.state.first { it.sending.isEmpty() } }
            assertEquals(listOf("create", "continue"), completed)
            assertEquals("release", JSONObject(vault.value!!).getString("id"))
            assertEquals("release", c.state.value.forThread("blocked")?.id)
            assertEquals(3, server.requestCount)
            finish.complete(Unit); idle(c)
            assertNull(vault.value)
            assertTrue(c.state.value.notice.orEmpty().contains("释放会话未完成"))
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun multipleUncertainReceiptsRestoreAndResolveIndependentlyWithoutReplay() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val vault = MemoryVault()
        try {
            repeat(2) { server.enqueue(MockResponse().setBody("""{"status":"unknown"}""")) }
            val c = SubmissionCoordinator(api(server), scope, vault, "key", recoveryDelayMillis = 60_000,
                failure = { fail(it.message) })
            c.submit("/v1/threads/a/ownership", JSONObject(), "释放", "one", affectedThreads = setOf("a", "b"))
            c.submit("/v1/threads/b/turns", JSONObject(), "关联会话")
            c.submit("/v1/threads", JSONObject(), "新建", "two", draftId = "d")
            c.submit("/v1/threads", JSONObject(), "重复新建", draftId = "d")
            idle(c)
            assertEquals(2, server.requestCount)
            val restored = SubmissionCoordinator(api(server), scope, vault, "key", recoveryDelayMillis = 60_000,
                failure = { fail(it.message) })
            assertEquals("one", restored.state.value.forThread("b")?.id)
            assertEquals("two", restored.state.value.forDraft("d")?.id)
            assertNull(restored.state.value.forDraft("another"))
            assertTrue(restored.state.value.owns("one") && restored.state.value.owns("two"))
            repeat(2) { server.takeRequest() }
            server.dispatcher = object : okhttp3.mockwebserver.Dispatcher() {
                override fun dispatch(request: okhttp3.mockwebserver.RecordedRequest) =
                    if (request.path == "/v1/submissions/two") accepted()
                    else MockResponse().setBody("""{"status":"unknown"}""")
            }
            restored.reconcile(); idle(restored)
            assertEquals("one", JSONObject(vault.value!!).getString("id"))
            assertNull(restored.state.value.forDraft("d"))
            assertEquals(4, server.requestCount)
            repeat(2) { assertEquals("GET", server.takeRequest().method) }
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun resolvingAnotherRecordCannotPersistAnUnpreparedRequest() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val vault = MemoryVault().apply {
            value = """{"id":"old","path":"/v1/threads/native/ownership","label":"释放"}"""
        }
        val staged = CompletableDeferred<Unit>()
        val ready = CompletableDeferred<Unit>()
        try {
            server.enqueue(accepted())
            server.enqueue(MockResponse().setBody("""{"status":"unknown"}"""))
            val c = SubmissionCoordinator(api(server), scope, vault, "key", recoveryDelayMillis = 60_000,
                failure = { fail(it.message) })
            c.submit("/v1/threads/next/turns", JSONObject(), "发送", "new",
                prepareBody = { staged.complete(Unit); ready.await(); it })
            withTimeout(5000) { staged.await() }
            c.reconcile()
            withTimeout(5000) { c.state.first { it.checking.isEmpty() } }
            assertNull(vault.value)
            assertTrue(c.state.value.owns("new"))
            assertEquals(1, server.requestCount)
            ready.complete(Unit); idle(c)
            assertEquals("new", JSONObject(vault.value!!).getString("id"))
            assertEquals(2, server.requestCount)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun concurrentCallbacksStayBoundToTheirOriginalIds() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val vault = MemoryVault()
        val completed = mutableListOf<String>()
        try {
            server.dispatcher = object : okhttp3.mockwebserver.Dispatcher() {
                override fun dispatch(request: okhttp3.mockwebserver.RecordedRequest): MockResponse {
                    if (request.method == "POST") return MockResponse().setBody("""{"status":"unknown"}""")
                    val id = request.path!!.substringAfterLast('/')
                    return MockResponse().setBody("""{"status":"accepted","submissionId":"$id","receipt":{"threadId":"$id"}}""")
                }
            }
            val c = SubmissionCoordinator(api(server), scope, vault, "key", recoveryDelayMillis = 60_000,
                failure = { fail(it.message) })
            for (id in listOf("a", "b")) c.submit("/v1/threads/$id/pin", JSONObject(), "置顶", id) {
                completed += id + it.getString("threadId")
            }
            idle(c); c.reconcile(); idle(c)
            assertEquals(listOf("aa", "bb"), completed.sorted())
            assertNull(vault.value)
            assertEquals(4, server.requestCount)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun acceptedReceiptIsNeverDowngradedWhenLocalPersistenceFails() = runBlocking {
        for (failOutcome in listOf(true, false)) {
            val server = MockWebServer(); server.start()
            val scope = CoroutineScope(coroutineContext + SupervisorJob())
            val vault = MemoryVault()
            val statuses = mutableListOf<String>()
            val errors = mutableListOf<Throwable>()
            var callback = 0
            var rejectOutcome = failOutcome
            vault.failRemove = !failOutcome
            try {
                server.enqueue(accepted()); server.enqueue(accepted())
                val coordinator = SubmissionCoordinator(api(server), scope, vault, "key", onResolved = { _, response ->
                    statuses += response.string("status")
                    if (rejectOutcome) throw IOException("cannot persist outcome")
                }, failure = { errors += it })
                coordinator.submit("/v1/threads", JSONObject(), "create") { callback++ }
                idle(coordinator)
                assertEquals(listOf("accepted"), statuses)
                assertNotNull(coordinator.state.value.pending)
                assertNotNull(vault.value)
                assertEquals(0, callback)
                assertEquals(1, errors.size)
                rejectOutcome = false; vault.failRemove = false
                coordinator.reconcile(); idle(coordinator)
                assertEquals(listOf("accepted", "accepted"), statuses)
                assertNull(coordinator.state.value.pending)
                assertNull(vault.value)
                assertEquals(1, callback)
                assertEquals("POST", server.takeRequest().method)
                assertEquals("GET", server.takeRequest().method)
            } finally { scope.cancel(); server.shutdown() }
        }
    }

    @Test fun conflictPreservesOriginalClaimUntilReceiptIsKnown() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        try {
            server.enqueue(MockResponse().setResponseCode(409).setBody("""{"error":{"code":"submission_conflict","message":"claimed"}}"""))
            server.enqueue(accepted())
            val statuses = mutableListOf<String>()
            var callbacks = 0
            val coordinator = SubmissionCoordinator(api(server), scope, MemoryVault(), "key",
                onResolved = { _, response -> statuses += response.string("status") }, failure = {})
            coordinator.submit("/v1/threads", JSONObject(), "create") { callbacks++ }
            idle(coordinator)
            assertEquals(listOf("unknown"), statuses)
            assertNotNull(coordinator.state.value.pending)
            coordinator.reconcile(); idle(coordinator)
            assertEquals(listOf("unknown", "accepted"), statuses)
            assertNull(coordinator.state.value.pending)
            assertEquals(2, server.requestCount)
            assertEquals(0, callbacks)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun continuationErrorsAreReportedWithoutUndoingAcceptanceOrNextOwner() = runBlocking {
        for (recover in listOf(false, true)) {
            val server = MockWebServer(); server.start()
            val scope = CoroutineScope(coroutineContext + SupervisorJob())
            val vault = MemoryVault()
            val errors = mutableListOf<Throwable>()
            val outcomes = mutableListOf<Pair<String, String>>()
            try {
                if (recover) server.enqueue(MockResponse().setBody("""{"status":"unknown"}"""))
                server.enqueue(accepted())
                server.enqueue(MockResponse().setBody("""{"status":"unknown"}"""))
                val coordinator = SubmissionCoordinator(api(server), scope, vault, "key",
                    onResolved = { pending, response -> outcomes += pending.id to response.string("status") }, failure = { errors += it })
                coordinator.submit("/v1/threads", JSONObject(), "create", submissionId = "first") {
                    coordinator.submit("/v1/threads/native/turns", JSONObject(), "send", submissionId = "second")
                    throw IOException("continuation failed after starting next operation")
                }
                if (recover) { idle(coordinator); coordinator.reconcile() }
                withTimeout(5000) { coordinator.state.first { !it.busy && it.pending?.id == "second" } }
                assertEquals("second", JSONObject(vault.value!!).getString("id"))
                assertEquals(1, errors.size)
                assertEquals(listOf("accepted"), outcomes.filter { it.first == "first" }.map { it.second }.filter { it != "unknown" })
                assertEquals("second" to "unknown", outcomes.last())
                assertEquals(if (recover) 3 else 2, server.requestCount)
            } finally { scope.cancel(); server.shutdown() }
        }
    }

    @Test fun reconciliationStorageErrorsAreVisibleAndKeepTheWaitRecoverable() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val vault = MemoryVault()
        val errors = mutableListOf<Throwable>()
        try {
            server.enqueue(MockResponse().setBody("""{"status":"unknown"}"""))
            server.enqueue(accepted()); server.enqueue(accepted())
            var rejectReceipt = true
            var completed = 0
            val coordinator = SubmissionCoordinator(api(server), scope, vault, "key", onResolved = { _, response ->
                if (response.string("status") == "accepted" && rejectReceipt) throw IOException("cannot save receipt")
            }, failure = { errors += it })
            coordinator.submit("/v1/threads", JSONObject(), "create") { completed++ }
            idle(coordinator)
            coordinator.reconcile(); idle(coordinator)
            assertEquals(1, errors.size)
            assertNotNull(coordinator.state.value.pending)
            assertNotNull(vault.value)
            assertEquals(0, completed)
            rejectReceipt = false
            coordinator.reconcile(); idle(coordinator)
            assertNull(vault.value)
            assertEquals(1, completed)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun missingSubmissionReconciliationUnlocksWithoutReplayingCreate() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val vault = MemoryVault()
        try {
            server.enqueue(MockResponse().setResponseCode(503).setBody("""{"error":{"code":"unavailable","message":"lost"}}"""))
            server.enqueue(MockResponse().setResponseCode(404).setBody("""{"error":{"code":"submission_not_found","message":"missing"}}"""))
            server.enqueue(MockResponse().setBody("""{"status":"failed","errorCode":"submission_not_received"}"""))
            val statuses = mutableListOf<String>()
            var callbacks = 0
            val coordinator = SubmissionCoordinator(api(server), scope, vault, "key",
                onResolved = { _, response -> statuses += response.string("status") }, failure = {})
            coordinator.submit("/v1/threads", JSONObject(), "create", submissionId = "missing") { callbacks++ }
            idle(coordinator)
            assertNotNull(coordinator.state.value.pending)
            coordinator.reconcile(); idle(coordinator)
            assertEquals(listOf("unknown", "failed"), statuses)
            assertNull(coordinator.state.value.pending)
            assertNull(vault.value)
            assertEquals(0, callbacks)
            assertTrue(coordinator.state.value.notice.orEmpty().contains("草稿已保留"))
            assertEquals(listOf("/v1/threads", "/v1/submissions/missing", "/v1/submissions/missing/reconcile"),
                (1..3).map { server.takeRequest().path })
            assertEquals(3, server.requestCount)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun cancellationBeforeNetworkStillRetiresDurablePreparation() = runBlocking {
        val server = MockWebServer(); server.start()
        val job = SupervisorJob()
        val scope = CoroutineScope(coroutineContext + job)
        val vault = MemoryVault()
        val prepared = CompletableDeferred<Unit>()
        val statuses = mutableListOf<String>()
        try {
            val coordinator = SubmissionCoordinator(api(server), scope, vault, "key", onResolved = { _, response ->
                // Real recording yields to IO; it must survive cancellation of the node scope.
                withContext(Dispatchers.IO) { delay(10) }
                statuses += response.string("status")
            }, failure = { fail(it.message) })
            coordinator.submit("/v1/threads", JSONObject(), "create", beforeSend = {
                prepared.complete(Unit); awaitCancellation()
            })
            withTimeout(5000) { prepared.await() }
            job.cancelAndJoin()
            assertEquals(listOf("failed"), statuses)
            assertNull(vault.value)
            assertNull(coordinator.state.value.pending)
            assertFalse(coordinator.state.value.busy)
            assertEquals(0, server.requestCount)
        } finally { scope.cancel(); server.shutdown() }
    }
    @Test fun restoredSubmissionAutomaticallyRecoversWithoutResending() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val vault = MemoryVault().apply {
            value = """{"id":"persisted","path":"/v1/threads","label":"create"}"""
        }
        val statuses = mutableListOf<String>()
        try {
            server.enqueue(MockResponse().setBody("""{"status":"unknown"}"""))
            server.enqueue(accepted())
            val coordinator = SubmissionCoordinator(api(server), scope, vault, "key",
                onResolved = { _, response -> statuses += response.string("status") },
                recoveryDelayMillis = 10, recoveryIntervalMillis = 20, failure = { fail(it.message) })
            coordinator.submit("/v1/threads", JSONObject(), "must not replay")
            withTimeout(5000) { coordinator.state.first { it.pending == null } }
            assertNull(vault.value)
            assertEquals(listOf("unknown", "accepted"), statuses)
            assertEquals(2, server.requestCount)
            repeat(2) {
                val request = server.takeRequest()
                assertEquals("GET", request.method)
                assertEquals("/v1/submissions/persisted", request.path)
            }
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun automaticRecoveryRetriesTransientReadFailureAndRetiresDefinitiveFailure() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val vault = MemoryVault().apply {
            value = """{"id":"persisted","path":"/v1/threads","label":"create"}"""
        }
        try {
            server.enqueue(MockResponse().setResponseCode(503).setBody("""{"error":{"code":"unavailable","message":"restart"}}"""))
            server.enqueue(MockResponse().setBody("""{"status":"failed","errorCode":"submission_not_received"}"""))
            val coordinator = SubmissionCoordinator(api(server), scope, vault, "key",
                recoveryDelayMillis = 10, recoveryIntervalMillis = 20, failure = { fail(it.message) })
            withTimeout(5000) { coordinator.state.first { it.pending == null } }
            assertNull(vault.value)
            assertTrue(coordinator.state.value.notice.orEmpty().contains("草稿已保留"))
            assertEquals(2, server.requestCount)
            repeat(2) { assertEquals("GET", server.takeRequest().method) }
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun incompleteAcceptedReceiptRetainsWaitUntilValidReceiptArrives() = runBlocking {
        for (bad in listOf(
            """{"status":"accepted"}""",
            """{"status":"accepted","receipt":{"threadId":"native"}}""",
            """{"status":"accepted","receipt":{"threadId":"other","turnId":"turn"}}""",
            """{"submissionId":"another","status":"failed"}"""
        )) {
            val server = MockWebServer(); server.start()
            val scope = CoroutineScope(coroutineContext + SupervisorJob())
            val vault = MemoryVault()
            var completed = 0
            val outcomes = mutableListOf<String>()
            try {
                server.enqueue(MockResponse().setBody(bad))
                server.enqueue(MockResponse().setBody(bad))
                server.enqueue(accepted())
                val coordinator = SubmissionCoordinator(api(server), scope, vault, "key",
                    onResolved = { _, response -> outcomes += response.string("status") }, failure = {})
                coordinator.submit("/v1/threads/native/turns", JSONObject(), "send") { completed++ }
                idle(coordinator)
                coordinator.reconcile(); idle(coordinator)
                assertNotNull(coordinator.state.value.pending)
                assertNotNull(vault.value)
                assertEquals(0, completed)
                assertTrue(outcomes.isEmpty())
                coordinator.reconcile(); idle(coordinator)
                assertNull(coordinator.state.value.pending)
                assertEquals(1, completed)
                assertEquals(listOf("accepted"), outcomes)
                assertEquals(listOf("POST", "GET", "GET"), (1..3).map { server.takeRequest().method })
            } finally { scope.cancel(); server.shutdown() }
        }
    }

    @Test fun corruptDurableWaitCannotSilentlyBecomeAnUnlockedCoordinator() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        try {
            for (raw in listOf("broken", "{}", """{"id":"","path":"/v1/threads","label":"create"}""")) {
                val vault = MemoryVault().apply { value = raw }
                assertThrows(IllegalArgumentException::class.java) { SubmissionCoordinator(api(server), scope, vault, "key", failure = {}) }
                assertEquals(raw, vault.value)
            }
            assertEquals(0, server.requestCount)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun concurrentReconciliationHasOnlyOneInFlightOwner() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(Dispatchers.Default + SupervisorJob())
        val vault = MemoryVault().apply { value = """{"id":"persisted","path":"/v1/threads","label":"create"}""" }
        try {
            server.enqueue(accepted().setBodyDelay(200, java.util.concurrent.TimeUnit.MILLISECONDS))
            val coordinator = SubmissionCoordinator(api(server), scope, vault, "key", failure = {})
            coroutineScope { repeat(40) { launch(Dispatchers.Default) { coordinator.reconcile() } } }
            withTimeout(5000) { coordinator.state.first { it.pending == null && !it.busy } }
            assertEquals(1, server.requestCount)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun orphanedCheckpointsRetryReadAndPersistenceFailuresAutomatically() = runBlocking {
        val pending = mutableSetOf("orphan")
        var reads = 0
        var attempts = 0
        val errors = mutableListOf<Throwable>()
        withTimeout(5000) {
            recoverPendingCheckpoints(read = {
                if (++reads == 1) throw IOException("temporary storage read failure")
                pending.toSet()
            }, resolve = { id ->
                if (++attempts == 1) throw IOException("temporary receipt save failure")
                pending.remove(id)
            }, failure = { errors += it }, intervalMillis = 10)
        }
        assertEquals(2, errors.size)
        assertEquals(2, attempts)
        assertTrue(pending.isEmpty())
    }

    @Test fun restoredDisplayThreadCannotPoisonTheFrozenRequestTarget() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val vault = MemoryVault().apply {
            value = """{"id":"id","path":"/v1/threads/native/turns","label":"send","threadId":"wrong-display-thread"}"""
        }
        try {
            server.enqueue(accepted())
            val coordinator = SubmissionCoordinator(api(server), scope, vault, "key", failure = { fail(it.message) })
            coordinator.reconcile(); idle(coordinator)
            assertNull(coordinator.state.value.pending)
            assertEquals(1, server.requestCount)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun preparationOwnsIdBeforeOrphanRecoveryCanFenceIt() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val entered = CompletableDeferred<Unit>()
        val release = CompletableDeferred<Unit>()
        try {
            server.enqueue(accepted())
            val coordinator = SubmissionCoordinator(api(server), scope, MemoryVault(), "key", failure = { fail(it.message) })
            coordinator.submit("/v1/threads", JSONObject(), "create", submissionId = "preparing", prepareBody = {
                entered.complete(Unit)
                release.await()
                it
            })
            withTimeout(5000) { entered.await() }
            assertEquals("preparing", coordinator.state.value.pending?.id)
            coordinator.reconcile()
            assertEquals(0, server.requestCount)
            release.complete(Unit)
            idle(coordinator)
            assertNull(coordinator.state.value.pending)
            assertEquals(1, server.requestCount)
            assertEquals("/v1/threads", server.takeRequest().path)
        } finally { scope.cancel(); server.shutdown() }
    }

    @Test fun preparationFailureRetiresItsReservationWithoutNetworkSubmission() = runBlocking {
        val server = MockWebServer(); server.start()
        val scope = CoroutineScope(coroutineContext + SupervisorJob())
        val outcomes = mutableListOf<String>()
        val errors = mutableListOf<Throwable>()
        try {
            val coordinator = SubmissionCoordinator(api(server), scope, MemoryVault(), "key",
                onResolved = { _, response -> outcomes += response.string("status") }, failure = { errors += it })
            coordinator.submit("/v1/threads", JSONObject(), "create", prepared = { throw IOException("local staging failed") })
            idle(coordinator)
            assertNull(coordinator.state.value.pending)
            assertEquals(listOf("failed"), outcomes)
            assertEquals(1, errors.size)
            assertEquals(0, server.requestCount)
        } finally { scope.cancel(); server.shutdown() }
    }

}
