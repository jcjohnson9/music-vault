package com.jcjohnson9.musicvault

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.util.Base64
import java.io.BufferedInputStream
import java.io.Closeable
import java.io.IOException
import java.io.InputStream
import java.io.InterruptedIOException
import java.net.Inet4Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.concurrent.atomic.AtomicBoolean
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLSocket
import javax.net.ssl.X509TrustManager

/** No URLs, DNS, persisted tokens or data in toString(). */
internal class Invitation private constructor(
    val address: Inet4Address, val port: Int, val pin: ByteArray, val capability: String
) {
    companion object {
        private val syntax = Regex("mv1:([0-9.]{7,15}):([1-9][0-9]{3,4}):([0-9a-f]{64}):([A-Za-z0-9_-]{43})")

        fun parse(text: String): Invitation {
            val (_, host, port, hash, token) = requireNotNull(syntax.matchEntire(text)).groupValues
            val parts = host.split('.')
            require(parts.size == 4 && parts.all { it.toIntOrNull() in 0..255 && it.toInt().toString() == it })
            val address = InetAddress.getByAddress(parts.map { it.toInt().toByte() }.toByteArray()) as Inet4Address
            require(address.isSiteLocalAddress && port.toInt() in 1024..65535)
            return Invitation(address, port.toInt(), hash.chunked(2).map { it.toInt(16).toByte() }.toByteArray(), token)
        }
    }
}

/** The QR, not a system CA or a certificate received over the network,
 * is the trust anchor. Only the exact short-lived leaf can authenticate. */
internal class PinnedLeaf(private val expected: ByteArray) : X509TrustManager {
    override fun checkServerTrusted(chain: Array<out X509Certificate>?, type: String?) {
        val leaf = chain?.singleOrNull() ?: throw CertificateException("Missing private invitation")
        val fingerprint = MessageDigest.getInstance("SHA-256").digest(leaf.encoded)
        if (!MessageDigest.isEqual(fingerprint, expected)) throw CertificateException("Pairing code mismatch")
        leaf.checkValidity()
    }

    override fun checkClientTrusted(chain: Array<out X509Certificate>?, type: String?) {
        throw CertificateException("Not a server")
    }

    override fun getAcceptedIssuers() = emptyArray<X509Certificate>()
}

internal fun wifiSocket(context: Context, target: Inet4Address): Socket {
    val manager = context.getSystemService(ConnectivityManager::class.java)
    val network = manager.activeNetwork
    val capabilities = manager.getNetworkCapabilities(network)
    if (network == null || capabilities?.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) != true ||
        !capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)) {
        throw TransferError("Connect to the same home Wi-Fi as your PC and disconnect any VPN.")
    }
    val links = manager.getLinkProperties(network)
    val direct = links?.routes?.any {
        // RouteInfo.hasGateway was only added in API 29. Android exposes
        // null or an unspecified gateway address on connected routes.
        it.gateway?.isAnyLocalAddress != false && it.destination.prefixLength > 0 && it.matches(target)
    } == true
    if (!direct || links?.linkAddresses?.any { it.address == target } == true) {
        throw TransferError("This PC isn’t on your Wi-Fi network. Check the address selected on the PC.")
    }
    return network.socketFactory.createSocket()
}

internal class Pairing(
    private val offer: Invitation,
    private val makeSocket: (Inet4Address) -> Socket
) : TransferSource, Closeable {
    private val client = Base64.encodeToString(ByteArray(32).also { SecureRandom().nextBytes(it) },
        Base64.NO_WRAP or Base64.URL_SAFE or Base64.NO_PADDING)
    private val tls = SSLContext.getInstance("TLS").apply {
        init(null, arrayOf(PinnedLeaf(offer.pin)), null)
    }
    private val cancelled = AtomicBoolean(false)
    @Volatile private var raw: Socket? = null
    private var encrypted: SSLSocket? = null
    private var stream: BufferedInputStream? = null

    fun check() {
        if (cancelled.get() || Thread.currentThread().isInterrupted) throw InterruptedIOException()
    }

    private fun open() {
        check()
        val socket = makeSocket(offer.address)
        raw = socket
        if (cancelled.get()) {
            socket.close()
            throw InterruptedIOException()
        }
        socket.soTimeout = 15000
        socket.connect(InetSocketAddress(offer.address, offer.port), 8000)
        val ssl = tls.socketFactory.createSocket(socket, offer.address.hostAddress, offer.port, true) as SSLSocket
        encrypted = ssl
        ssl.enabledProtocols = ssl.supportedProtocols.filter { it == "TLSv1.3" || it == "TLSv1.2" }.toTypedArray()
        ssl.sslParameters = ssl.sslParameters.apply { endpointIdentificationAlgorithm = "HTTPS" }
        ssl.startHandshake()
        check()
        stream = BufferedInputStream(ssl.inputStream, 65536)
    }

    private fun send(key: String): Long {
        check()
        if (encrypted == null) open()
        val request = "MV1 " + offer.capability + " " + client + " " + key + "\n"
        encrypted!!.outputStream.apply {
            write(request.toByteArray(Charsets.US_ASCII))
            flush()
        }
        return readLength(stream!!)
    }

    fun preview(): Selection {
        try {
            val length = send("manifest")
            if (length !in 1..MAX_MANIFEST.toLong()) throw IOException()
            val bytes = ByteArray(length.toInt())
            java.io.DataInputStream(stream!!).readFully(bytes)
            check()
            return try {
                CatalogCodec.decode(bytes)
            } catch (_: Exception) {
                throw TransferError("This playlist description isn’t supported. Update Music Vault on both devices.")
            }
        } finally {
            disconnect()
        }
    }

    override fun request(hash: String, length: Long): InputStream {
        require(hash.matches(DIGEST) && length > 0)
        val resuming = stream != null
        val response = try {
            send(hash)
        } catch (error: IOException) {
            // The PC can close an idle connection while this phone verifies
            // shared files. Retry only the request header, never partial bytes.
            if (!resuming || error is javax.net.ssl.SSLHandshakeException ||
                error is javax.net.ssl.SSLPeerUnverifiedException) throw error
            disconnect()
            check()
            send(hash)
        }
        if (response != length) throw TransferError("A file changed. Start a new sync on your PC.")
        return stream!!
    }

    fun acknowledge() {
        // The catalog has already committed. A missing final receipt must
        // never turn a successful save into an apparent loss of playlists.
        try {
            disconnect()
            send("done")
        } catch (_: Exception) {
            // The PC window also expires on its own.
        } finally {
            close()
        }
    }

    private fun disconnect() {
        runCatching { encrypted?.close() }
        runCatching { raw?.close() }
        encrypted = null
        raw = null
        stream = null
    }

    /** Safe from a UI thread, including while a background connect is pending. */
    fun cancel() {
        cancelled.set(true)
        runCatching { raw?.close() }
    }

    override fun close() {
        cancelled.set(true)
        disconnect()
    }
}

internal fun readLength(input: InputStream): Long {
    val header = StringBuilder()
    while (header.length <= 14) {
        when (val b = input.read()) {
            10 -> {
                if (!header.matches(Regex("MV1 (0|[1-9][0-9]{0,9})"))) throw IOException()
                return header.substring(4).toLong()
            }
            in 32..126 -> header.append(b.toChar())
            else -> throw IOException()
        }
    }
    throw IOException()
}
