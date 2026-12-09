package dev.rivo.relay

import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import dev.rivo.relay.connection.LanAddress
import dev.rivo.relay.connection.observeLanNode
import java.util.UUID
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith

@RunWith(AndroidJUnit4::class)
class LanDiscoveryDeviceTest {
    @Test fun detectsThePairedNodeArrivingAndLeavingViaAndroidNsd(): Unit = runBlocking {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val manager = context.getSystemService(NsdManager::class.java)
        val name = "rivo-${UUID.randomUUID()}"
        val port = 38382
        val registration = CompletableDeferred<Unit>()
        val service = NsdServiceInfo().apply {
            serviceName = name
            serviceType = "_rivo-relay._tcp"
            setPort(port)
        }
        val listener = object : NsdManager.RegistrationListener {
            override fun onServiceRegistered(info: NsdServiceInfo) { registration.complete(Unit) }
            override fun onRegistrationFailed(info: NsdServiceInfo, errorCode: Int) {
                registration.completeExceptionally(IllegalStateException("Android NSD registration failed: $errorCode"))
            }
            override fun onUnregistrationFailed(info: NsdServiceInfo, errorCode: Int) = Unit
            override fun onServiceUnregistered(info: NsdServiceInfo) = Unit
        }
        val updates = Channel<LanAddress?>(Channel.UNLIMITED)
        val browse = launch { observeLanNode(context, name).collect { updates.send(it) } }
        var registered = false
        try {
            withTimeout(15_000) {
                assertEquals(null, updates.receive())
                manager.registerService(service, NsdManager.PROTOCOL_DNS_SD, listener)
                registered = true
                registration.await()
                val address = checkNotNull(updates.receive())
                assertEquals(port, address.port)
                assertTrue(address.addresses.isNotEmpty())
                manager.unregisterService(listener)
                registered = false
                var remaining: LanAddress?
                do { remaining = updates.receive() } while (remaining != null)
            }
        } finally {
            browse.cancel()
            if (registered) manager.unregisterService(listener)
        }
    }
}
