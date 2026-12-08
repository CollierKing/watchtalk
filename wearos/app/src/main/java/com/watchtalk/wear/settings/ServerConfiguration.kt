package com.watchtalk.wear.settings

import java.net.URI
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.Request

enum class ServerRoute(val id: String, val title: String, val usesAccess: Boolean) {
    TAILNET("tailnet", "Tailscale", false),
    TUNNEL("tunnel", "Cloudflare Tunnel", true);

    companion object {
        fun fromId(id: String?): ServerRoute =
            entries.firstOrNull { it.id == id } ?: TAILNET
    }
}

data class AccessServiceToken(
    val clientId: String,
    val clientSecret: String,
) {
    override fun toString(): String = "AccessServiceToken(<redacted>)"
}

data class RouteDetails(
    val url: String = "",
    val token: String = "",
    val accessClientId: String = "",
    val accessClientSecret: String = "",
) {
    val isEmpty: Boolean
        get() = url.isBlank() && token.isBlank() && accessClientId.isBlank() && accessClientSecret.isBlank()

    fun configuration(route: ServerRoute): ServerConfigResult =
        ServerConfiguration.load(
            rawUrl = url,
            rawToken = token,
            rawAccessClientId = if (route.usesAccess) accessClientId else "",
            rawAccessClientSecret = if (route.usesAccess) accessClientSecret else "",
        )

    override fun toString(): String = "RouteDetails(<redacted>)"
}

sealed interface ServerConfigResult {
    data class Success(val config: ServerConfiguration) : ServerConfigResult
    data class Failure(val error: ServerConfiguration.LoadError) : ServerConfigResult
}

/**
 * Validated WebSocket URL, bearer token, and optional Cloudflare Access headers (SPEC §6.1, §7, §10.2).
 * Never logs or renders secrets in [toString].
 */
data class ServerConfiguration(
    val wsUri: URI,
    val token: String,
    val access: AccessServiceToken? = null,
) {
    enum class LoadError(val message: String) {
        MISSING_URL("Enter the server URL"),
        INVALID_URL("The URL must start with wss://"),
        MISSING_TOKEN("Enter the token"),
        INCOMPLETE_ACCESS_TOKEN("Enter both Access values, or neither"),
    }

    /**
     * Converts `wss://host:port/ws` -> `https://host:port` (`ws://` -> `http://`)
     * so OkHttp can perform WebSocket upgrades and REST requests against the exact host.
     */
    fun upgradeHttpUrl(): HttpUrl {
        val httpScheme = if (wsUri.scheme.equals("ws", ignoreCase = true)) "http" else "https"
        val rebuilt = URI(
            httpScheme,
            wsUri.userInfo,
            wsUri.host,
            wsUri.port,
            wsUri.path.ifEmpty { "/ws" },
            wsUri.query,
            null,
        ).toString()
        return rebuilt.toHttpUrlOrNull()
            ?: throw IllegalStateException("Invalid validated URI")
    }

    fun upgradeRequest(): Request {
        val builder = Request.Builder()
            .url(upgradeHttpUrl())
            .header("Authorization", "Bearer $token")
        if (access != null) {
            builder.header("CF-Access-Client-Id", access.clientId)
            builder.header("CF-Access-Client-Secret", access.clientSecret)
        }
        return builder.build()
    }

    fun httpUrl(
        pathSegments: List<String>,
        queryParams: Map<String, String> = emptyMap(),
    ): HttpUrl {
        val base = upgradeHttpUrl()
        val builder = HttpUrl.Builder()
            .scheme(base.scheme)
            .host(base.host)
            .port(base.port)
        for (segment in pathSegments) {
            builder.addPathSegment(segment)
        }
        for ((k, v) in queryParams) {
            builder.addQueryParameter(k, v)
        }
        return builder.build()
    }

    fun authorizedRequestBuilder(
        pathSegments: List<String>,
        queryParams: Map<String, String> = emptyMap(),
    ): Request.Builder {
        val builder = Request.Builder()
            .url(httpUrl(pathSegments, queryParams))
            .header("Authorization", "Bearer $token")
        if (access != null) {
            builder.header("CF-Access-Client-Id", access.clientId)
            builder.header("CF-Access-Client-Secret", access.clientSecret)
        }
        return builder
    }

    override fun toString(): String = "ServerConfiguration(<redacted>)"

    val isMeshTarget: Boolean
        get() = isMeshHost(wsUri.host)

    companion object {
        private val ALLOWED_WS_LOOPBACKS = setOf("localhost", "127.0.0.1", "::1", "[::1]", "10.0.2.2")
        private val IPV4_RE = Regex("""^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$""")

        fun isMeshHost(rawHost: String?): Boolean {
            val host = rawHost?.trim()?.lowercase()?.removeSurrounding("[", "]")?.trimEnd('.') ?: return false
            if (host.endsWith(".ts.net") || host.endsWith(".mesh") || host.endsWith(".local")) return true
            val match = IPV4_RE.matchEntire(host) ?: return false
            val first = match.groupValues[1].toIntOrNull() ?: return false
            val second = match.groupValues[2].toIntOrNull() ?: return false
            return first == 100 && second in 64..127
        }

        fun load(
            rawUrl: String?,
            rawToken: String?,
            rawAccessClientId: String? = null,
            rawAccessClientSecret: String? = null,
        ): ServerConfigResult {
            val trimmedUrl = rawUrl?.trim().orEmpty()
            if (trimmedUrl.isEmpty()) {
                return ServerConfigResult.Failure(LoadError.MISSING_URL)
            }
            val uri = try {
                URI(trimmedUrl)
            } catch (_: Exception) {
                return ServerConfigResult.Failure(LoadError.INVALID_URL)
            }
            if (!isAllowed(uri)) {
                return ServerConfigResult.Failure(LoadError.INVALID_URL)
            }
            val trimmedToken = rawToken?.trim().orEmpty()
            if (trimmedToken.isEmpty()) {
                return ServerConfigResult.Failure(LoadError.MISSING_TOKEN)
            }
            val clientId = rawAccessClientId?.trim()?.takeIf { it.isNotEmpty() }
            val clientSecret = rawAccessClientSecret?.trim()?.takeIf { it.isNotEmpty() }
            val access = when {
                clientId == null && clientSecret == null -> null
                clientId != null && clientSecret != null -> AccessServiceToken(clientId, clientSecret)
                else -> return ServerConfigResult.Failure(LoadError.INCOMPLETE_ACCESS_TOKEN)
            }
            return ServerConfigResult.Success(
                ServerConfiguration(
                    wsUri = uri,
                    token = trimmedToken,
                    access = access,
                )
            )
        }

        fun isAllowed(uri: URI): Boolean {
            val host = uri.host?.takeIf { it.isNotBlank() } ?: return false
            return when (uri.scheme?.lowercase()) {
                "wss" -> true
                "ws" -> host.lowercase() in ALLOWED_WS_LOOPBACKS || isMeshHost(host)
                else -> false
            }
        }

        fun buildPairingUrl(rawHostOrUrl: String?): String? {
            val trimmed = rawHostOrUrl?.trim()?.trimEnd('/').orEmpty()
            if (trimmed.isEmpty()) return null
            val candidate = if ("://" in trimmed) {
                trimmed
                    .replaceFirst(Regex("^wss://", RegexOption.IGNORE_CASE), "https://")
                    .replaceFirst(Regex("^ws://", RegexOption.IGNORE_CASE), "http://")
            } else {
                val bareHost = trimmed.substringBefore('/').substringBefore(':').lowercase()
                val scheme = if (bareHost in ALLOWED_WS_LOOPBACKS) "http" else "https"
                "$scheme://$trimmed"
            }
            val parsed = candidate.toHttpUrlOrNull() ?: return null
            val scheme = parsed.scheme.lowercase()
            if (scheme == "http" && parsed.host.lowercase() !in ALLOWED_WS_LOOPBACKS) {
                return null
            }
            if (scheme != "https" && scheme != "http") {
                return null
            }
            var base = parsed.newBuilder().query(null).fragment(null).build().toString().trimEnd('/')
            for (suffix in listOf("/ws", "/pair")) {
                if (base.endsWith(suffix)) {
                    base = base.removeSuffix(suffix)
                    break
                }
            }
            return "$base/pair"
        }
    }
}
