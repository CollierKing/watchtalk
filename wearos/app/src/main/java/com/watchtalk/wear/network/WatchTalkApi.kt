package com.watchtalk.wear.network

import com.watchtalk.wear.protocol.VoiceCatalog
import com.watchtalk.wear.protocol.VoiceOption
import com.watchtalk.wear.settings.ServerConfiguration
import java.io.IOException
import java.time.Instant
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import okhttp3.CacheControl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody

@Serializable
data class EluvixCapabilities(
    val enabled: Boolean = false,
    val tier: String = "auto",
    val tiers: List<String> = emptyList(),
)

@Serializable
data class VoiceList(
    val voices: List<VoiceOption>,
    val voice: String? = null,
    val samples: Boolean = false,
    val eluvix: EluvixCapabilities? = null,
) {
    val catalog: VoiceCatalog?
        get() = if (voices.isEmpty()) null else VoiceCatalog(voices, voice ?: voices.first().id)
}

@Serializable
data class Voicemail(
    val id: String,
    val transcript: String,
    @SerialName("created_at") val createdAtRaw: String? = null,
    @SerialName("has_audio") val hasAudio: Boolean = false,
    @SerialName("duration_s") val durationSeconds: Double? = null,
) {
    val createdAt: Instant?
        get() = createdAtRaw?.let {
            try {
                Instant.parse(it)
            } catch (_: Exception) {
                null
            }
        }
}

@Serializable
data class PairingRedeemRequest(
    val code: String,
    val platform: String = "wearOS",
    @SerialName("device_model") val deviceModel: String = "",
)

@Serializable
data class PairingRedeemResponse(
    @SerialName("user_id") val userId: String,
    @SerialName("display_name") val displayName: String = "",
    @SerialName("device_id") val deviceId: String = "",
    val token: String,
    @SerialName("tailnet_url") val tailnetUrl: String? = null,
    @SerialName("tunnel_url") val tunnelUrl: String? = null,
    @SerialName("access_client_id") val accessClientId: String? = null,
    @SerialName("access_client_secret") val accessClientSecret: String? = null,
)

@Serializable
private data class WaitingVoicemailsResponse(
    val voicemails: List<Voicemail>,
)

sealed class ApiRequestException(message: String) : Exception(message) {
    class Rejected(val status: Int) : ApiRequestException("Server rejected the token (HTTP $status)")
    class PairingRejected(val status: Int) : ApiRequestException("Pairing rejected (HTTP $status)")
    class NotFound : ApiRequestException("Not found (HTTP 404)")
    class ServerError(val status: Int) : ApiRequestException("Server error (HTTP $status)")
    class Unreachable(val reason: String) : ApiRequestException("Server unreachable")
    class InvalidResponse : ApiRequestException("Unexpected server response")

    fun userMessage(loadingList: Boolean = true): String = when (this) {
        is Rejected -> if (status == 429) "Too many attempts (HTTP 429)" else "Server rejected the token"
        is PairingRejected -> if (status == 429) "Too many pairing attempts" else "Invalid or expired code"
        is NotFound -> if (loadingList) "Voices unavailable (HTTP 404)" else "No sample available"
        is ServerError -> "Server error (HTTP $status)"
        is Unreachable -> "Server unreachable"
        is InvalidResponse -> "Invalid server response"
    }
}

sealed interface AcknowledgmentDownload {
    data class Clip(val wav: ByteArray, val etag: String) : AcknowledgmentDownload
    data object Unchanged : AcknowledgmentDownload
}

sealed interface OpeningSource {
    data class Ring(val callId: String) : OpeningSource
    data class VoicemailCallback(val voicemailId: String) : OpeningSource
}

sealed interface OpeningDownload {
    data class Clip(val wav: ByteArray) : OpeningDownload
    data object Preparing : OpeningDownload
}

interface WatchTalkApiClient {
    suspend fun voices(server: ServerConfiguration): VoiceList
    suspend fun voiceSample(voiceId: String, server: ServerConfiguration): ByteArray
    suspend fun acknowledgment(voiceId: String, etag: String?, server: ServerConfiguration): AcknowledgmentDownload
    suspend fun opening(source: OpeningSource, voiceId: String, server: ServerConfiguration): OpeningDownload
    suspend fun waitingVoicemails(server: ServerConfiguration): List<Voicemail>
    suspend fun voicemailAudio(voicemailId: String, server: ServerConfiguration): ByteArray
    suspend fun deleteVoicemail(voicemailId: String, server: ServerConfiguration)
    suspend fun reportMissedCall(callId: String, server: ServerConfiguration)
    suspend fun redeemPairing(gatewayHostOrUrl: String, code: String, deviceModel: String): PairingRedeemResponse
}

class OkHttpWatchTalkApi(
    private val client: OkHttpClient = defaultHttpClient(),
) : WatchTalkApiClient {
    private val json = Json { ignoreUnknownKeys = true }

    override suspend fun voices(server: ServerConfiguration): VoiceList {
        val req = server.authorizedRequestBuilder(listOf("voices")).get().build()
        val (bytes, status, _) = execute(req)
        if (status != 200) throw mapStatus(status)
        return try {
            json.decodeFromString<VoiceList>(String(bytes, Charsets.UTF_8))
        } catch (_: Exception) {
            throw ApiRequestException.InvalidResponse()
        }
    }

    override suspend fun voiceSample(voiceId: String, server: ServerConfiguration): ByteArray {
        val req = server.authorizedRequestBuilder(listOf("voices", voiceId, "sample")).get().build()
        val (bytes, status, _) = execute(req)
        if (status != 200) throw mapStatus(status)
        return bytes
    }

    override suspend fun acknowledgment(
        voiceId: String,
        etag: String?,
        server: ServerConfiguration,
    ): AcknowledgmentDownload {
        val builder = server.authorizedRequestBuilder(listOf("voices", voiceId, "acknowledgment"))
            .cacheControl(CacheControl.FORCE_NETWORK)
            .get()
        if (!etag.isNullOrBlank()) {
            builder.header("If-None-Match", etag)
        }
        val (bytes, status, headers) = execute(builder.build())
        return when (status) {
            200 -> {
                val tag = headers["etag"] ?: throw ApiRequestException.InvalidResponse()
                AcknowledgmentDownload.Clip(wav = bytes, etag = tag)
            }
            304 -> AcknowledgmentDownload.Unchanged
            else -> throw mapStatus(status)
        }
    }

    override suspend fun opening(
        source: OpeningSource,
        voiceId: String,
        server: ServerConfiguration,
    ): OpeningDownload {
        val query = when (source) {
            is OpeningSource.Ring -> mapOf("call_id" to source.callId)
            is OpeningSource.VoicemailCallback -> mapOf("voicemail_id" to source.voicemailId)
        }
        val req = server.authorizedRequestBuilder(listOf("voices", voiceId, "opening"), query)
            .cacheControl(CacheControl.FORCE_NETWORK)
            .get()
            .build()
        val (bytes, status, _) = execute(req)
        return when (status) {
            200 -> OpeningDownload.Clip(bytes)
            202 -> OpeningDownload.Preparing
            else -> throw mapStatus(status)
        }
    }

    override suspend fun waitingVoicemails(server: ServerConfiguration): List<Voicemail> {
        val req = server.authorizedRequestBuilder(listOf("voicemails"))
            .cacheControl(CacheControl.FORCE_NETWORK)
            .get()
            .build()
        val (bytes, status, _) = execute(req)
        return when (status) {
            200 -> try {
                json.decodeFromString<WaitingVoicemailsResponse>(String(bytes, Charsets.UTF_8)).voicemails
            } catch (_: Exception) {
                throw ApiRequestException.InvalidResponse()
            }
            404 -> newestSingleVoicemail(server)?.let { listOf(it) } ?: emptyList()
            else -> throw mapStatus(status)
        }
    }

    private suspend fun newestSingleVoicemail(server: ServerConfiguration): Voicemail? {
        val req = server.authorizedRequestBuilder(listOf("voicemail"))
            .cacheControl(CacheControl.FORCE_NETWORK)
            .get()
            .build()
        val (bytes, status, _) = execute(req)
        return when (status) {
            200 -> try {
                json.decodeFromString<Voicemail>(String(bytes, Charsets.UTF_8))
            } catch (_: Exception) {
                throw ApiRequestException.InvalidResponse()
            }
            404 -> null
            else -> throw mapStatus(status)
        }
    }

    override suspend fun voicemailAudio(voicemailId: String, server: ServerConfiguration): ByteArray {
        val req = server.authorizedRequestBuilder(listOf("voicemail", voicemailId, "audio"))
            .cacheControl(CacheControl.FORCE_NETWORK)
            .get()
            .build()
        val (bytes, status, _) = execute(req)
        if (status != 200) throw mapStatus(status)
        return bytes
    }

    override suspend fun deleteVoicemail(voicemailId: String, server: ServerConfiguration) {
        val req = server.authorizedRequestBuilder(listOf("voicemail", voicemailId))
            .delete()
            .build()
        val (_, status, _) = execute(req)
        if (status != 204 && status != 404) throw mapStatus(status)
    }

    override suspend fun reportMissedCall(callId: String, server: ServerConfiguration) {
        val req = server.authorizedRequestBuilder(listOf("calls", callId, "missed"))
            .post(ByteArray(0).toRequestBody("application/json".toMediaType()))
            .build()
        try {
            execute(req)
        } catch (_: Exception) {
            // Best-effort per SPEC §6.14.
        }
    }

    override suspend fun redeemPairing(
        gatewayHostOrUrl: String,
        code: String,
        deviceModel: String,
    ): PairingRedeemResponse {
        val url = ServerConfiguration.buildPairingUrl(gatewayHostOrUrl)
            ?: throw ApiRequestException.InvalidResponse()
        val payload = json.encodeToString(
            PairingRedeemRequest(
                code = code.trim(),
                platform = "wearOS",
                deviceModel = deviceModel,
            )
        )
        val req = Request.Builder()
            .url(url)
            .cacheControl(CacheControl.FORCE_NETWORK)
            .post(payload.toRequestBody("application/json".toMediaType()))
            .build()
        val (bytes, status, _) = execute(req)
        return when (status) {
            200 -> try {
                json.decodeFromString<PairingRedeemResponse>(String(bytes, Charsets.UTF_8))
            } catch (_: Exception) {
                throw ApiRequestException.InvalidResponse()
            }
            401, 403, 429 -> throw ApiRequestException.PairingRejected(status)
            else -> throw mapStatus(status)
        }
    }

    private suspend fun execute(request: Request): Triple<ByteArray, Int, Map<String, String>> =
        withContext(Dispatchers.IO) {
            try {
                client.newCall(request).execute().use { response ->
                    val bodyBytes = response.body?.bytes() ?: ByteArray(0)
                    val lowerHeaders = buildMap {
                        for (i in 0 until response.headers.size) {
                            put(response.headers.name(i).lowercase(), response.headers.value(i))
                        }
                    }
                    Triple(bodyBytes, response.code, lowerHeaders)
                }
            } catch (e: IOException) {
                throw ApiRequestException.Unreachable(e.javaClass.simpleName)
            }
        }

    private fun mapStatus(status: Int): ApiRequestException = when (status) {
        401, 403, 429 -> ApiRequestException.Rejected(status)
        404 -> ApiRequestException.NotFound()
        else -> ApiRequestException.ServerError(status)
    }

    companion object {
        fun defaultHttpClient(): OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .writeTimeout(15, TimeUnit.SECONDS)
            .build()
    }
}
