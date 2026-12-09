package dev.rivo.relay.connection

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.nsd.DiscoveryRequest
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.ext.SdkExtensions
import java.io.IOException
import java.net.Inet4Address
import java.net.InetAddress
import java.net.Proxy
import java.net.ProxySelector
import java.net.SocketAddress
import java.net.URI
import java.net.UnknownHostException
import kotlinx.coroutines.channels.awaitClose
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.callbackFlow
import okhttp3.Dns
import okhttp3.OkHttpClient

private const val SERVICE_TYPE = "_rivo-relay._tcp"
private val fingerprintPattern = Regex("[a-f0-9]{64}")

data class LanAddress(val port: Int, val addresses: List<InetAddress>)

/** The discovery result locates a previously paired node. Its identity comes from a trusted HTTPS route. */
class LanNode(nodeId: String, storedPin: String?, private val storePin: (String) -> Unit) {
    val serviceName = "rivo-$nodeId"
    val host = "$serviceName.invalid"
    @Volatile var pin = storedPin?.takeIf(fingerprintPattern::matches)
        private set
    private var discovered: LanAddress? = null
    private val available = MutableStateFlow<LanAddress?>(null)
    val candidate = available.asStateFlow()
    private val selectedLocal = MutableStateFlow<Boolean?>(null)
    val usingLan = selectedLocal.asStateFlow()

    internal fun select(local: Boolean) { selectedLocal.value = local }

    @Synchronized fun discovered(address: LanAddress?) {
        discovered = address
        available.value = address.takeIf { pin != null }
    }

    @Synchronized fun acceptPin(value: String) {
        if (value == pin || !fingerprintPattern.matches(value)) return
        pin = value
        available.value = discovered
        storePin(value)
    }

    fun url(address: LanAddress) = "https://$host:${address.port}"
    fun dns(fallback: Dns) = object : Dns {
        override fun lookup(hostname: String): List<InetAddress> = if (hostname != host) fallback.lookup(hostname)
            else candidate.value?.addresses ?: throw UnknownHostException(hostname)
    }

    fun noProxyForLan(builder: OkHttpClient.Builder) {
        val system = ProxySelector.getDefault()
        builder.proxySelector(object : ProxySelector() {
            override fun select(uri: URI): List<Proxy> = if (uri.host == host) listOf(Proxy.NO_PROXY)
                else system?.select(uri) ?: listOf(Proxy.NO_PROXY)
            override fun connectFailed(uri: URI, address: SocketAddress, error: IOException) {
                if (uri.host != host) system?.connectFailed(uri, address, error)
            }
        })
    }
}

@Suppress("DEPRECATION")
private fun NsdServiceInfo.lanAddress(connectivity: ConnectivityManager): LanAddress? {
    val resolved = if (Build.VERSION.SDK_INT >= 34) hostAddresses else listOfNotNull(host)
    // Legacy NSD reports one A record even when the node advertises several interfaces.
    val advertised = attributes["ipv4"]?.decodeToString().orEmpty().split(',').mapNotNull { literal ->
        val parts = literal.split('.')
        if (parts.size != 4) return@mapNotNull null
        val octets = parts.mapNotNull { it.toIntOrNull()?.takeIf { value -> value in 0..255 } }
        octets.takeIf { it.size == 4 }?.let { InetAddress.getByAddress(it.map(Int::toByte).toByteArray()) }
    }
    val networks = if (Build.VERSION.SDK_INT >= 34 && network != null) listOf(network) else connectivity.allNetworks.toList()
    val onLink = networks.flatMap { connectivity.getLinkProperties(it)?.routes.orEmpty() }
        .filter { !it.hasGateway() }.map { it.destination }
    val lan = (resolved + advertised).filter { it is Inet4Address && it.isSiteLocalAddress }.distinct()
        .sortedWith(compareBy<InetAddress> { address -> onLink.none { it.contains(address) } }.thenBy { it.hostAddress })
    return if (port in 1..65535 && lan.isNotEmpty()) LanAddress(port, lan) else null
}

@Suppress("DEPRECATION")
fun observeLanNode(context: Context, serviceName: String) = callbackFlow<LanAddress?> {
    val manager = context.getSystemService(NsdManager::class.java)
    val connectivity = context.getSystemService(ConnectivityManager::class.java)
    trySend(null)
    if (Build.VERSION.SDK_INT >= 34 && SdkExtensions.getExtensionVersion(Build.VERSION_CODES.TIRAMISU) >= 22) {
        val known = linkedMapOf<Network?, LanAddress>()
        val callback = object : NsdManager.ServiceInfoCallback {
            override fun onServiceUpdated(info: NsdServiceInfo) {
                if (info.serviceName != serviceName) return
                val address = info.lanAddress(connectivity)
                if (address == null) known.remove(info.network) else known[info.network] = address
                trySend(known.values.lastOrNull())
            }
            override fun onServiceLost(info: NsdServiceInfo) {
                if (info.serviceName == serviceName) {
                    known.remove(info.network)
                    trySend(known.values.lastOrNull())
                }
            }
            override fun onServiceLost() { known.clear(); trySend(null) }
            override fun onServiceInfoCallbackRegistrationFailed(errorCode: Int) { close() }
            override fun onServiceInfoCallbackUnregistered() { close() }
        }
        val request = DiscoveryRequest.Builder(SERVICE_TYPE).build()
        if (runCatching { manager.registerServiceInfoCallback(request, context.mainExecutor, callback) }.isFailure) {
            close(); return@callbackFlow
        }
        awaitClose { runCatching { manager.unregisterServiceInfoCallback(callback) } }
    } else {
        // Older Android Wi-Fi stacks filter mDNS unless discovery holds a multicast lock.
        val multicast = context.applicationContext.getSystemService(WifiManager::class.java)
            ?.createMulticastLock("rivo-lan")?.apply { setReferenceCounted(false) }
        val listener = object : NsdManager.DiscoveryListener {
            private var service: NsdServiceInfo? = null
            override fun onServiceFound(info: NsdServiceInfo) {
                if (info.serviceName != serviceName) return
                val discovery = this
                synchronized(discovery) { service = info }
                runCatching {
                    manager.resolveService(info, object : NsdManager.ResolveListener {
                        override fun onServiceResolved(resolved: NsdServiceInfo) {
                            synchronized(discovery) {
                                if (service === info) trySend(resolved.lanAddress(connectivity))
                            }
                        }
                        override fun onResolveFailed(info: NsdServiceInfo, errorCode: Int) = Unit
                    })
                }
            }
            override fun onServiceLost(info: NsdServiceInfo) {
                if (info.serviceName == serviceName) synchronized(this) { service = null; trySend(null) }
            }
            override fun onDiscoveryStarted(type: String) = Unit
            override fun onDiscoveryStopped(type: String) { close() }
            override fun onStartDiscoveryFailed(type: String, errorCode: Int) { close() }
            override fun onStopDiscoveryFailed(type: String, errorCode: Int) { close() }
        }
        if (runCatching { multicast?.acquire(); manager.discoverServices(SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, listener) }.isFailure) {
            if (multicast?.isHeld == true) multicast.release()
            close(); return@callbackFlow
        }
        awaitClose {
            runCatching { manager.stopServiceDiscovery(listener) }
            if (multicast?.isHeld == true) multicast.release()
        }
    }
}
