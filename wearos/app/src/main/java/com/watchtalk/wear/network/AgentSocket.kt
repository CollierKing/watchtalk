package com.watchtalk.wear.network

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import com.watchtalk.wear.protocol.ClientMessage
import com.watchtalk.wear.protocol.ServerMessage
import com.watchtalk.wear.protocol.WireProtocol
import com.watchtalk.wear.settings.ServerConfiguration
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import okhttp3.OkHttpClient
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString

sealed interface SocketEvent {
    data class Opened(val isDirectNetwork: Boolean) : SocketEvent
    data class Control(val message: ServerMessage) : SocketEvent
    data class Audio(val bytes: ByteArray) : SocketEvent
    data class Closed(val code: Int, val reason: String) : SocketEvent
    data class Failed(val httpStatus: Int?, val errorName: String) : SocketEvent
}

interface AgentSocketing {
    var onEvent: ((SocketEvent) -> Unit)?
    fun open(server: ServerConfiguration)
    fun send(message: ClientMessage): Boolean
    fun sendAudio(frame: ByteArray): Boolean
    fun close(code: Int = WireProtocol.CloseCode.NORMAL)
    fun cancel()
}

/**
 * WebSocket transport over OkHttp (SPEC §6), preferring direct Wi-Fi / Cellular
 * on the watch when available and falling back to the default network (including
 * Bluetooth companion proxy) seamlessly.
 */
class OkHttpAgentSocket(
    context: Context? = null,
    private val baseClient: OkHttpClient = defaultWebSocketClient(),
) : AgentSocketing {
    private val appContext = context?.applicationContext

    @Volatile
    override var onEvent: ((SocketEvent) -> Unit)? = null

    @Volatile
    private var activeSocket: WebSocket? = null

    @Volatile
    private var currentToken: Any? = null

    override fun open(server: ServerConfiguration) {
        cancel()
        val token = Any()
        currentToken = token

        val directNetwork = findDirectWatchNetwork()
        val client = if (directNetwork != null) {
            baseClient.newBuilder()
                .socketFactory(directNetwork.socketFactory)
                .dns(
                    object : okhttp3.Dns {
                        override fun lookup(hostname: String) =
                            directNetwork.getAllByName(hostname).toList()
                    }
                )
                .build()
        } else {
            baseClient
        }
        val isDirect = directNetwork != null
        val closedFlag = AtomicBoolean(false)

        val ws = client.newWebSocket(
            server.upgradeRequest(),
            object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    if (currentToken !== token) {
                        webSocket.cancel()
                        return
                    }
                    onEvent?.invoke(SocketEvent.Opened(isDirectNetwork = isDirect))
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    if (currentToken !== token) return
                    val decoded = try {
                        ServerMessage.decode(text)
                    } catch (e: ServerMessage.DecodingException) {
                        when (e) {
                            is ServerMessage.DecodingException.TooLarge -> {
                                webSocket.close(WireProtocol.CloseCode.MESSAGE_TOO_BIG, "message_too_big")
                                if (closedFlag.compareAndSet(false, true)) {
                                    onEvent?.invoke(
                                        SocketEvent.Closed(WireProtocol.CloseCode.MESSAGE_TOO_BIG, "message_too_big")
                                    )
                                }
                            }
                            else -> Unit // SPEC §6.9: ignore malformed or version-mismatched non-oversized frames
                        }
                        return
                    }
                    onEvent?.invoke(SocketEvent.Control(decoded))
                }

                override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                    if (currentToken !== token) return
                    onEvent?.invoke(SocketEvent.Audio(bytes.toByteArray()))
                }

                override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                    webSocket.close(code, null)
                }

                override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                    if (currentToken !== token) return
                    if (closedFlag.compareAndSet(false, true)) {
                        onEvent?.invoke(SocketEvent.Closed(code, reason))
                    }
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                    if (currentToken !== token) return
                    if (closedFlag.compareAndSet(false, true)) {
                        // If a bound direct network failed immediately before opening, retry once on system default
                        if (isDirect && response == null) {
                            openOnSystemDefault(server, token, closedFlag)
                            return
                        }
                        onEvent?.invoke(
                            SocketEvent.Failed(
                                httpStatus = response?.code,
                                errorName = t.javaClass.simpleName,
                            )
                        )
                    }
                }
            },
        )
        activeSocket = ws
    }

    private fun openOnSystemDefault(
        server: ServerConfiguration,
        token: Any,
        previousClosedFlag: AtomicBoolean,
    ) {
        if (currentToken !== token) return
        val fallbackClosed = AtomicBoolean(false)
        val ws = baseClient.newWebSocket(
            server.upgradeRequest(),
            object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    if (currentToken !== token) {
                        webSocket.cancel()
                        return
                    }
                    onEvent?.invoke(SocketEvent.Opened(isDirectNetwork = false))
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    if (currentToken !== token) return
                    val decoded = try {
                        ServerMessage.decode(text)
                    } catch (e: ServerMessage.DecodingException) {
                        if (e is ServerMessage.DecodingException.TooLarge) {
                            webSocket.close(WireProtocol.CloseCode.MESSAGE_TOO_BIG, "message_too_big")
                            if (fallbackClosed.compareAndSet(false, true)) {
                                onEvent?.invoke(
                                    SocketEvent.Closed(WireProtocol.CloseCode.MESSAGE_TOO_BIG, "message_too_big")
                                )
                            }
                        }
                        return
                    }
                    onEvent?.invoke(SocketEvent.Control(decoded))
                }

                override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                    if (currentToken !== token) return
                    onEvent?.invoke(SocketEvent.Audio(bytes.toByteArray()))
                }

                override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                    webSocket.close(code, null)
                }

                override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                    if (currentToken !== token) return
                    if (fallbackClosed.compareAndSet(false, true)) {
                        onEvent?.invoke(SocketEvent.Closed(code, reason))
                    }
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                    if (currentToken !== token || !previousClosedFlag.get()) return
                    if (fallbackClosed.compareAndSet(false, true)) {
                        onEvent?.invoke(
                            SocketEvent.Failed(
                                httpStatus = response?.code,
                                errorName = t.javaClass.simpleName,
                            )
                        )
                    }
                }
            },
        )
        activeSocket = ws
    }

    override fun send(message: ClientMessage): Boolean =
        activeSocket?.send(message.encoded()) == true

    override fun sendAudio(frame: ByteArray): Boolean =
        activeSocket?.send(frame.toByteString(0, frame.size)) == true

    override fun close(code: Int) {
        val ws = activeSocket
        activeSocket = null
        currentToken = null
        ws?.close(code, null)
    }

    override fun cancel() {
        val ws = activeSocket
        activeSocket = null
        currentToken = null
        ws?.cancel()
    }

    /**
     * Checks if Wear OS currently has an active validated Wi-Fi or Cellular network
     * so we can bypass Bluetooth phone-proxy latency when direct IP is up (SPEC §9.3).
     */
    private fun findDirectWatchNetwork(): Network? {
        val cm = appContext?.getSystemService(ConnectivityManager::class.java) ?: return null
        return try {
            @Suppress("DEPRECATION")
            cm.allNetworks.firstOrNull { net ->
                val caps = cm.getNetworkCapabilities(net) ?: return@firstOrNull false
                val validated = caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) &&
                    caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)
                val direct = caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) ||
                    caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)
                validated && direct
            }
        } catch (_: Exception) {
            null
        }
    }

    companion object {
        fun defaultWebSocketClient(): OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(0, TimeUnit.MILLISECONDS)
            .pingInterval(10, TimeUnit.SECONDS)
            .build()
    }
}
