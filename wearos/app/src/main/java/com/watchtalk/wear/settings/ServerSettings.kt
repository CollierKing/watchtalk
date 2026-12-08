package com.watchtalk.wear.settings

import android.content.Context
import android.content.SharedPreferences
import com.watchtalk.wear.network.EluvixCapabilities
import com.watchtalk.wear.network.PairingRedeemResponse
import com.watchtalk.wear.protocol.VoiceCatalog
import com.watchtalk.wear.protocol.VoiceOption
import java.security.MessageDigest
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json

interface PreferencesStore {
    fun getString(key: String): String?
    fun putString(key: String, value: String?)
}

class InMemoryPreferencesStore : PreferencesStore {
    private val map = mutableMapOf<String, String>()

    override fun getString(key: String): String? = map[key]

    override fun putString(key: String, value: String?) {
        if (value == null) map.remove(key) else map[key] = value
    }
}

class SharedPreferencesStore(context: Context) : PreferencesStore {
    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences("watchtalk_prefs", Context.MODE_PRIVATE)

    override fun getString(key: String): String? = prefs.getString(key, null)

    override fun putString(key: String, value: String?) {
        prefs.edit().apply {
            if (value == null) remove(key) else putString(key, value)
        }.apply()
    }
}

data class BuildPrefillValues(
    val serverUrl: String = "",
    val serverToken: String = "",
    val tunnelUrl: String = "",
    val accessClientId: String = "",
    val accessClientSecret: String = "",
)

/**
 * Active route and per-route details (SPEC §10.2), mirroring `ServerSettings.swift`.
 */
class ServerSettings(
    private val prefs: PreferencesStore,
    private val secrets: SecretStoring,
) {
    private val _activeRoute = MutableStateFlow(
        ServerRoute.fromId(prefs.getString(KEY_ACTIVE_ROUTE))
    )
    val activeRoute: StateFlow<ServerRoute> = _activeRoute.asStateFlow()

    private val _revision = MutableStateFlow(0)
    val revision: StateFlow<Int> = _revision.asStateFlow()

    private val _pairedUser = MutableStateFlow(prefs.getString(KEY_PAIRED_USER))
    val pairedUser: StateFlow<String?> = _pairedUser.asStateFlow()

    private val _gatewayHost = MutableStateFlow(prefs.getString(KEY_GATEWAY_HOST).orEmpty())
    val gatewayHost: StateFlow<String> = _gatewayHost.asStateFlow()

    fun details(route: ServerRoute): RouteDetails = RouteDetails(
        url = prefs.getString(urlKey(route)).orEmpty(),
        token = secrets.secret(tokenKey(route)).orEmpty(),
        accessClientId = if (route.usesAccess) secrets.secret(accessIdKey(route)).orEmpty() else "",
        accessClientSecret = if (route.usesAccess) secrets.secret(accessSecretKey(route)).orEmpty() else "",
    )

    fun isConfigured(route: ServerRoute): Boolean =
        details(route).configuration(route) is ServerConfigResult.Success

    fun configuration(): ServerConfigResult =
        details(_activeRoute.value).configuration(_activeRoute.value)

    fun setActiveRoute(route: ServerRoute) {
        _activeRoute.value = route
        prefs.putString(KEY_ACTIVE_ROUTE, route.id)
        _revision.value += 1
    }

    fun save(details: RouteDetails, route: ServerRoute): ServerConfiguration.LoadError? {
        if (!details.isEmpty) {
            val result = details.configuration(route)
            if (result is ServerConfigResult.Failure) {
                return result.error
            }
        }
        store(details, route)
        return null
    }

    /**
     * Provisions Headscale Mesh (`TAILNET`) and/or Axonwall WAN Edge (`TUNNEL`) routes
     * from a 1-step VoxNexus pairing redemption response into Keystore + preferences.
     */
    fun applyPairing(resp: PairingRedeemResponse, rawHost: String = ""): ServerConfiguration.LoadError? {
        val tailnetDetails = resp.tailnetUrl?.trim()?.takeIf { it.isNotEmpty() }?.let { url ->
            RouteDetails(url = url, token = resp.token)
        }
        val tunnelDetails = resp.tunnelUrl?.trim()?.takeIf { it.isNotEmpty() }?.let { url ->
            RouteDetails(
                url = url,
                token = resp.token,
                accessClientId = resp.accessClientId.orEmpty(),
                accessClientSecret = resp.accessClientSecret.orEmpty(),
            )
        }
        if (tailnetDetails == null && tunnelDetails == null) {
            return ServerConfiguration.LoadError.MISSING_URL
        }
        if (tailnetDetails != null) {
            val res = tailnetDetails.configuration(ServerRoute.TAILNET)
            if (res is ServerConfigResult.Failure) return res.error
        }
        if (tunnelDetails != null) {
            val res = tunnelDetails.configuration(ServerRoute.TUNNEL)
            if (res is ServerConfigResult.Failure) return res.error
        }
        if (tailnetDetails != null) {
            store(tailnetDetails, ServerRoute.TAILNET)
        }
        if (tunnelDetails != null) {
            store(tunnelDetails, ServerRoute.TUNNEL)
        }
        setActiveRoute(if (tailnetDetails != null) ServerRoute.TAILNET else ServerRoute.TUNNEL)
        val cleanUser = resp.userId.trim().ifEmpty { null }
        _pairedUser.value = cleanUser
        prefs.putString(KEY_PAIRED_USER, cleanUser)
        val cleanHost = rawHost.trim()
        if (cleanHost.isNotEmpty()) {
            _gatewayHost.value = cleanHost
            prefs.putString(KEY_GATEWAY_HOST, cleanHost)
        }
        _revision.value += 1
        return null
    }

    private fun store(details: RouteDetails, route: ServerRoute) {
        val trimmedUrl = details.url.trim()
        prefs.putString(urlKey(route), trimmedUrl.ifEmpty { null })
        secrets.setSecret(details.token.trim().ifEmpty { null }, tokenKey(route))
        if (route.usesAccess) {
            secrets.setSecret(details.accessClientId.trim().ifEmpty { null }, accessIdKey(route))
            secrets.setSecret(details.accessClientSecret.trim().ifEmpty { null }, accessSecretKey(route))
        }
        _revision.value += 1
    }

    /**
     * Imports compiled-in build prefill values (`server.local.properties`) once per unique
     * SHA-256 fingerprint while the target route is empty, matching `ServerSettings.swift`.
     */
    fun importBuildValuesIfNeeded(prefill: BuildPrefillValues) {
        val tunnelUrl = prefill.tunnelUrl.trim()
        val candidates = mutableListOf<Pair<ServerRoute, ServerConfigResult>>()
        if (tunnelUrl.isEmpty()) {
            val hasAccess = prefill.accessClientId.isNotBlank() || prefill.accessClientSecret.isNotBlank()
            val route = if (hasAccess) ServerRoute.TUNNEL else ServerRoute.TAILNET
            candidates += route to ServerConfiguration.load(
                rawUrl = prefill.serverUrl,
                rawToken = prefill.serverToken,
                rawAccessClientId = if (hasAccess) prefill.accessClientId else null,
                rawAccessClientSecret = if (hasAccess) prefill.accessClientSecret else null,
            )
        } else {
            candidates += ServerRoute.TAILNET to ServerConfiguration.load(
                rawUrl = prefill.serverUrl,
                rawToken = prefill.serverToken,
            )
            candidates += ServerRoute.TUNNEL to ServerConfiguration.load(
                rawUrl = tunnelUrl,
                rawToken = prefill.serverToken,
                rawAccessClientId = prefill.accessClientId,
                rawAccessClientSecret = prefill.accessClientSecret,
            )
        }

        for ((route, result) in candidates) {
            val config = (result as? ServerConfigResult.Success)?.config ?: continue
            if (route != ServerRoute.TUNNEL && config.access != null) continue
            importOnce(config, route)
        }
    }

    private fun importOnce(config: ServerConfiguration, route: ServerRoute) {
        val raw = listOf(
            config.wsUri.toString(),
            config.token,
            config.access?.clientId.orEmpty(),
            config.access?.clientSecret.orEmpty(),
        ).joinToString("\n")
        val fingerprint = MessageDigest.getInstance("SHA-256")
            .digest(raw.toByteArray(Charsets.UTF_8))
            .joinToString("") { "%02x".format(it) }

        val fpKey = fingerprintKey(route)
        if (prefs.getString(fpKey) == fingerprint) return
        prefs.putString(fpKey, fingerprint)
        if (!details(route).isEmpty) return

        store(
            RouteDetails(
                url = config.wsUri.toString(),
                token = config.token,
                accessClientId = config.access?.clientId.orEmpty(),
                accessClientSecret = config.access?.clientSecret.orEmpty(),
            ),
            route,
        )
        if (!isConfigured(_activeRoute.value)) {
            setActiveRoute(route)
        }
    }

    companion object {
        private const val KEY_ACTIVE_ROUTE = "server.activeRoute"
        private const val KEY_PAIRED_USER = "server.pairedUser"
        private const val KEY_GATEWAY_HOST = "server.pairingHost"
        private fun fingerprintKey(route: ServerRoute) = "server.${route.id}.importedBuildFingerprint"
        private fun urlKey(route: ServerRoute) = "server.${route.id}.url"
        private fun tokenKey(route: ServerRoute) = "${route.id}.token"
        private fun accessIdKey(route: ServerRoute) = "${route.id}.accessClientID"
        private fun accessSecretKey(route: ServerRoute) = "${route.id}.accessClientSecret"
    }
}

/**
 * Remembers the wearer's voice choice and the latest server catalog (SPEC §6.5, §6.12).
 */
class VoiceSettings(
    private val prefs: PreferencesStore,
) {
    private val json = Json { ignoreUnknownKeys = true }

    private val _selectedVoiceId = MutableStateFlow(prefs.getString(KEY_VOICE_ID))
    val selectedVoiceId: StateFlow<String?> = _selectedVoiceId.asStateFlow()

    private val _catalog = MutableStateFlow(loadCatalog())
    val catalog: StateFlow<VoiceCatalog?> = _catalog.asStateFlow()

    private val _selectedTier = MutableStateFlow(prefs.getString(KEY_ELUVIX_TIER))
    val selectedTier: StateFlow<String?> = _selectedTier.asStateFlow()

    private val _eluvixCapabilities = MutableStateFlow(loadEluvix())
    val eluvixCapabilities: StateFlow<EluvixCapabilities?> = _eluvixCapabilities.asStateFlow()

    val selectedOption: VoiceOption?
        get() {
            val id = _selectedVoiceId.value ?: return null
            return _catalog.value?.voices?.firstOrNull { it.id == id }
                ?: VoiceOption(id = id, name = id)
        }

    fun selectVoice(voiceId: String?) {
        _selectedVoiceId.value = voiceId
        prefs.putString(KEY_VOICE_ID, voiceId)
    }

    fun selectTier(tier: String?) {
        val cleaned = tier?.trim()?.ifEmpty { null }
        _selectedTier.value = cleaned
        prefs.putString(KEY_ELUVIX_TIER, cleaned)
    }

    fun updateEluvix(caps: EluvixCapabilities?) {
        _eluvixCapabilities.value = caps
        if (caps == null) {
            prefs.putString(KEY_ELUVIX_CAPS, null)
        } else {
            prefs.putString(KEY_ELUVIX_CAPS, json.encodeToString(caps))
        }
    }

    fun updateCatalog(newCatalog: VoiceCatalog?) {
        _catalog.value = newCatalog
        if (newCatalog == null) {
            prefs.putString(KEY_CATALOG_VOICES, null)
            prefs.putString(KEY_CATALOG_CURRENT, null)
        } else {
            prefs.putString(KEY_CATALOG_VOICES, json.encodeToString(newCatalog.voices))
            prefs.putString(KEY_CATALOG_CURRENT, newCatalog.current)
        }
    }

    fun effectiveVoiceId(): String? =
        _selectedVoiceId.value ?: _catalog.value?.current

    private fun loadCatalog(): VoiceCatalog? {
        val rawVoices = prefs.getString(KEY_CATALOG_VOICES) ?: return null
        val current = prefs.getString(KEY_CATALOG_CURRENT) ?: return null
        return try {
            val list = json.decodeFromString<List<VoiceOption>>(rawVoices)
            if (list.isNotEmpty()) VoiceCatalog(list, current) else null
        } catch (_: Exception) {
            null
        }
    }

    private fun loadEluvix(): EluvixCapabilities? {
        val raw = prefs.getString(KEY_ELUVIX_CAPS) ?: return null
        return try {
            json.decodeFromString<EluvixCapabilities>(raw)
        } catch (_: Exception) {
            null
        }
    }

    companion object {
        private const val KEY_VOICE_ID = "voice.selectedId"
        private const val KEY_CATALOG_VOICES = "voice.catalogVoices"
        private const val KEY_CATALOG_CURRENT = "voice.catalogCurrent"
        private const val KEY_ELUVIX_TIER = "eluvix.selectedTier"
        private const val KEY_ELUVIX_CAPS = "eluvix.capabilities"

        val DEFAULT_TIERS = listOf(
            "auto",
            "eluvix/fast-local",
            "eluvix/code-specialist",
            "eluvix/heavy-reasoning",
            "eluvix/frontier-verified",
        )

        fun tierDisplayName(tier: String): String = when (tier) {
            "auto" -> "Auto ($0 Local)"
            "eluvix/fast-local" -> "Fast Local"
            "eluvix/code-specialist" -> "Code Specialist"
            "eluvix/heavy-reasoning" -> "Heavy Reasoning"
            "eluvix/frontier-verified" -> "Frontier Verified"
            else -> tier
        }
    }
}
