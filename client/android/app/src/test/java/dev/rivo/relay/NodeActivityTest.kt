package dev.rivo.relay
import dev.rivo.relay.codex.*
import org.junit.Assert.*
import org.junit.Test

class NodeActivityTest {
    @Test fun staleOrMalformedActivityCannotReplaceConfirmedExecution() {
        val snapshot = org.json.JSONObject("""{"complete":true,"generation":"g","version":2,"revision":7,
            "knownThreadIds":["t"],"unknownThreadIds":[],"tasks":[{"threadId":"t","status":"running"}]}""")
        val current = NodeActivity().accept(snapshot)
        val rows = snapshot.getJSONArray("tasks")
        snapshot.put("version", 3).put("revision", 6).put("tasks", org.json.JSONArray())
        assertSame(current, current.accept(snapshot, allowSameVersionReconfirmation = true))
        snapshot.put("revision", 8)
        for (bad in listOf(org.json.JSONArray("[null]"), org.json.JSONArray("[{}]"), rows.put(rows.get(0)))) {
            assertTrue(runCatching { current.accept(snapshot.put("tasks", bad)) }.isFailure)
        }
    }

    @Test fun localAnswerInvalidatesOwningThread() {
        val event = dev.rivo.relay.data.RelayEvent("native", org.json.JSONObject("""{"method":"relay/interactionAnswered","params":{"threadId":"t"}}"""))
        assertTrue(catalogLifecycleEvent(event))
        assertEquals(setOf("t"), activityInvalidatedThreads(event))
    }

    @Test fun runningAndIdleQuestionsKeepTheirExecutionState() {
        for (status in listOf("running", "idle")) {
            val json = org.json.JSONObject("""{"complete":true,"generation":"g","version":1,
                "knownThreadIds":["t"],"unknownThreadIds":[],"tasks":[{"threadId":"t","status":"$status",
                "nativeExecution":"$status","responseKinds":["question"],"hasOutstandingWork":false}]}""")
            val activity = NodeActivity().accept(json)
            val row = activity.execution("t")
            val projected = CatalogState(threads = listOf(row)).withNodeActivity(activity).threads.single()
            assertEquals(status, projected.status)
            assertEquals(setOf("question"), projected.responseKinds)
            assertEquals(status == "running", threadIsExecuting(projected))
            assertFalse(projected.hasOutstandingWork)
        }
    }

    @Test fun asyncQuestionAndAnswerItemsInvalidateButTokenDeltasDoNot() {
        for (item in listOf("""{"type":"agentMessage","questions":[{"title":"Q"}]}""",
            """{"type":"steeringUserMessage","status":"accepted"}""", """{"type":"userMessage"}""")) {
            val event = dev.rivo.relay.data.RelayEvent("native", org.json.JSONObject("""{
                "method":"item/completed","params":{"threadId":"t","item":$item}}"""))
            assertEquals(setOf("t"), activityInvalidatedThreads(event))
        }
        val delta = dev.rivo.relay.data.RelayEvent("native", org.json.JSONObject("""{
            "method":"item/agentMessage/delta","params":{"threadId":"t"}}"""))
        assertFalse(catalogLifecycleEvent(delta))
    }

    @Test fun responseHintsClearOnCompletionAndUncertainty() {
        val thread = dev.rivo.relay.data.threadSummary(org.json.JSONObject("""{"id":"t","status":"waiting","responseKinds":["question","approval","future"]}"""))
        assertEquals(setOf("question", "approval"), thread.responseKinds)
        val catalog = CatalogState(threads = listOf(thread))
        val activity = NodeActivity(tasks = mapOf("t" to thread), confirmed = true, known = setOf("t"))
        assertEquals(thread.responseKinds, catalog.withNodeActivity(activity).threads.single().responseKinds)
        for (cleared in listOf(activity.copy(tasks = emptyMap()), activity.copy(confirmed = false),
            activity.copy(unknown = setOf("t")), activity.copy(known = emptySet()))) {
            assertTrue(catalog.withNodeActivity(cleared).threads.single().responseKinds.isEmpty())
        }
        val approvalOnly = activity.copy(tasks = mapOf("t" to thread.copy(responseKinds = setOf("approval"))))
        assertEquals(setOf("approval"), catalog.withNodeActivity(approvalOnly).threads.single().responseKinds)
    }

    @Test fun staleRunningCacheDoesNotKeepCompletedConversationProcessing() {
        val snapshot = dev.rivo.relay.data.sessionSnapshot(org.json.JSONObject("""{"thread":{"id":"t","turns":[{"id":"turn","status":"completed","items":[]}]},"status":"idle","nativeExecution":"idle"}"""))
        val task = dev.rivo.relay.data.threadSummary(org.json.JSONObject("""{"id":"t","status":"running"}"""))
        val state = SessionState(id = "t", snapshot = snapshot)
        assertFalse(state.copy(snapshot = snapshot.copy(status = "running", activeTurnId = "cached")).executionActive)
        assertNull(state.copy(snapshot = snapshot.copy(status = "running", activeTurnId = "cached")).syncStatusLabel())
        val running = NodeActivity(tasks = mapOf("t" to task), confirmed = true, known = setOf("t"))
        assertTrue(state.withNodeActivity(running).executionActive)
        assertFalse(state.withNodeActivity(running.copy(confirmed = false)).executionActive)
        assertFalse(state.withNodeActivity(running.copy(unknown = setOf("t"))).executionActive)
        assertFalse(state.withNodeActivity(running.copy(tasks = emptyMap())).executionActive)
        assertFalse(state.copy(snapshot = snapshot.copy(status = "running", activeTurnId = "next"))
            .withNodeActivity(running.copy(confirmed = false)).executionActive)
    }

    @Test fun staleActivityCannotRestartCompletedListOrProjectSpinner() {
        val completed = dev.rivo.relay.data.threadSummary(org.json.JSONObject("""{"id":"t","projectId":"p","status":"idle","nativeExecution":"idle"}"""))
        val running = completed.copy(status = "running", nativeExecution = "running")
        val project = dev.rivo.relay.ui.projects.ProjectSummary("p", "P", "/p")
        val catalog = CatalogState(threads = listOf(completed), projects = listOf(project), selectedProject = project)
        val activity = NodeActivity(tasks = mapOf("t" to running), confirmed = true, known = setOf("t"))
        for (stale in listOf(activity.copy(confirmed = false), activity.copy(unknown = setOf("t")), activity.copy(known = emptySet()))) {
            val result = catalog.withNodeActivity(stale)
            assertEquals("unknown", result.threads.single().status)
            assertFalse(threadIsExecuting(result.threads.single()))
            assertFalse(result.projects.single().isRunning)
            assertFalse(result.selectedProject!!.isRunning)
        }
        val next = catalog.withNodeActivity(activity)
        assertTrue(threadIsExecuting(next.threads.single()))
        assertTrue(next.projects.single().isRunning)
        val finished = next.withNodeActivity(activity.copy(tasks = emptyMap()))
        assertFalse(threadIsExecuting(finished.threads.single()))
        assertFalse(finished.projects.single().isRunning)
        assertEquals(completed, catalog.copy(archived = true).withNodeActivity(activity).threads.single())
    }

    @Test fun versionedGlobalStateIsSharedByAllViewsAndRejectsOldResponses() {
        fun response(version: Int, running: Boolean, generation: String = "g") = org.json.JSONObject("""{
            "complete":true,"generation":"$generation","version":$version,
            "tasks":${if (running) """[{"threadId":"t","projectId":"p","status":"running","nativeExecution":"running"}]""" else "[]"},
            "knownThreadIds":["t"],"unknownThreadIds":[]}""")
        val running = NodeActivity().accept(response(1, true))
        assertEquals(setOf("p"), running.runningProjectIds)
        assertEquals("running", running.execution("t").status)
        val completed = running.accept(response(3, false))
        assertEquals(emptySet<String>(), completed.runningProjectIds)
        assertEquals("idle", completed.execution("t").status)
        assertEquals(completed, completed.accept(response(2, true)))
        val next = completed.accept(response(4, true))
        assertEquals(setOf("p"), next.runningProjectIds)
        val reset = next.accept(response(1, false, "new"))
        assertEquals(reset, reset.accept(response(10, true)))
        val unknown = next.accept(response(5, true).put("unknownThreadIds", org.json.JSONArray().put("t")))
        assertTrue(unknown.tasks.isEmpty())
        assertEquals("unknown", unknown.execution("t").status)
        assertTrue(unknown.runningProjectIds.isEmpty())
    }

    @Test fun absenceMeansIdleOnlyWhenConfirmedAndKnown() {
        assertNull(NodeActivity().status("t"))
        assertEquals("idle", NodeActivity(confirmed = true, known = setOf("t")).status("t"))
        assertNull(NodeActivity(unknown = setOf("t"), confirmed = true).status("t"))
    }
    @Test fun onlyFreshAuthoritativeReadsCanReconfirmSameVersionAfterInvalidation() {
        fun response(version: Int) = org.json.JSONObject("""{"complete":true,"generation":"g","version":$version,
            "tasks":[],"knownThreadIds":["t"],"unknownThreadIds":[]}""")
        val invalidated = NodeActivity().accept(response(7)).copy(confirmed = false, unknown = setOf("t"))
        assertEquals(invalidated, invalidated.accept(response(7)))
        assertEquals(invalidated, invalidated.accept(response(6), allowSameVersionReconfirmation = true))
        val restored = invalidated.accept(response(7), allowSameVersionReconfirmation = true)
        assertTrue(restored.confirmed)
        assertEquals("idle", restored.status("t"))
        assertTrue(restored.unknown.isEmpty())
    }

}
