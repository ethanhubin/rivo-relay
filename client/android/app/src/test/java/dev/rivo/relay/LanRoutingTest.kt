package dev.rivo.relay

import dev.rivo.relay.connection.*
import okhttp3.*
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import java.io.IOException
import java.net.InetAddress

class LanRoutingTest {
    private val routes = NodeRoutes(direct = "https://desktop.example", relay = "https://vps.example/relay/test")
    private val address = LanAddress(4567, listOf(InetAddress.getByName("192.168.1.33")))
    private val node = LanNode("paired", "a".repeat(64)) {}
    private val probes = mutableListOf<String>()
    private val requests = mutableListOf<String>()
    private var rejectLanProbe = false
    private var failLanRequest = false

    private fun client(mode: ConnectionMode = ConnectionMode.AUTO): OkHttpClient {
        val probe = OkHttpClient.Builder().addInterceptor { chain ->
            val request = chain.request()
            probes.add(request.url.host)
            if (request.url.host == node.host && rejectLanProbe) throw IOException("LAN unavailable")
            response(request, 200, """{"id":"paired"}""")
        }.build()
        return OkHttpClient.Builder()
            .addInterceptor(NodeRouteInterceptor(routes.direct, routes.copy(mode = mode), probe, "test-token", "paired", node))
            .addInterceptor { chain ->
                val request = chain.request()
                requests.add(request.url.host)
                response(request, if (request.url.host == node.host && failLanRequest) 503 else 200)
            }.build()
    }

    private fun response(request: Request, code: Int, body: String = "") = Response.Builder().request(request)
        .protocol(Protocol.HTTP_1_1).code(code).message("test").body(body.toResponseBody()).build()

    private fun call(client: OkHttpClient, write: Boolean = false) = client.newCall(Request.Builder()
        .url(routes.direct + "/v1/threads").apply { if (write) post("{}".toRequestBody()) }.build()).execute()
        .use { it.request.url.host to it.code }

    @Test fun arrivingAndLeavingLanOverridesTheCachedVpsRoute() {
        val client = client()
        assertEquals("vps.example" to 200, call(client))
        node.discovered(address)
        assertEquals(node.host to 200, call(client))
        node.discovered(null)
        assertEquals("vps.example" to 200, call(client))
        assertEquals(listOf("vps.example", node.host, "vps.example"), probes)
    }

    @Test fun unreachableLanFallsBackToVpsAndReusesTheWorkingRoute() {
        node.discovered(address)
        rejectLanProbe = true
        val client = client()
        repeat(2) { assertEquals("vps.example" to 200, call(client)) }
        assertEquals(listOf(node.host, "vps.example"), probes)
    }

    @Test fun readRetriesOnVpsAndWriteIsSentOnlyOnce() {
        node.discovered(address)
        failLanRequest = true
        assertEquals("vps.example" to 200, call(client()))
        assertEquals(listOf(node.host, "vps.example"), requests)
        requests.clear()
        assertEquals(node.host to 503, call(client(), write = true))
        assertEquals(listOf(node.host), requests)
    }

    @Test fun discoveryRequiresAStoredOrAuthenticatedFingerprint() {
        var saved: String? = null
        val untrusted = LanNode("paired", null) { saved = it }
        untrusted.discovered(address)
        assertNull(untrusted.candidate.value)
        untrusted.acceptPin("bad fingerprint")
        assertNull(untrusted.candidate.value)
        untrusted.acceptPin("b".repeat(64))
        assertEquals("b".repeat(64), saved)
        assertEquals(address, untrusted.candidate.value)
    }

    @Test fun explicitVpsModeUsesOnlyVps() {
        node.discovered(address)
        assertEquals("vps.example" to 200, call(client(ConnectionMode.RELAY)))
        assertEquals(listOf("vps.example"), probes)
    }
}
