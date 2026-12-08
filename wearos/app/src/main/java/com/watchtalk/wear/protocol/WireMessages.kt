package com.watchtalk.wear.protocol

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.decodeFromJsonElement
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonPrimitive

@Serializable
data class AudioFormatDescriptor(
    val encoding: String,
    @SerialName("sample_rate") val sampleRate: Int,
    val channels: Int,
    @SerialName("frame_duration_ms") val frameDurationMs: Int? = null,
) {
    companion object {
        fun pcm(format: WireAudioFormat) = AudioFormatDescriptor(
            encoding = WireAudioFormat.ENCODING,
            sampleRate = format.sampleRate,
            channels = format.channelCount,
            frameDurationMs = null,
        )

        fun opus(format: WireAudioFormat) = AudioFormatDescriptor(
            encoding = WireCodec.OPUS,
            sampleRate = format.sampleRate,
            channels = format.channelCount,
            frameDurationMs = 20,
        )
    }
}

@Serializable
data class AudioFormats(
    val uplink: AudioFormatDescriptor,
    val downlink: AudioFormatDescriptor,
) {
    companion object {
        val VERSION_1 = AudioFormats(
            uplink = AudioFormatDescriptor.pcm(WireAudioFormat.UPLINK),
            downlink = AudioFormatDescriptor.pcm(WireAudioFormat.DOWNLINK),
        )

        val OPUS = AudioFormats(
            uplink = AudioFormatDescriptor.opus(WireAudioFormat.UPLINK),
            downlink = AudioFormatDescriptor.opus(WireAudioFormat.DOWNLINK),
        )
    }
}

@Serializable
data class ClientInfo(
    val app: String,
    @SerialName("app_version") val appVersion: String,
    val platform: String,
    @SerialName("os_version") val osVersion: String,
    @SerialName("device_model") val deviceModel: String,
)

@Serializable
data class ResumeInfo(
    @SerialName("session_id") val sessionId: String,
    val token: String,
)

@Serializable
data class VoiceOption(
    val id: String,
    val name: String,
)

data class VoiceCatalog(
    val voices: List<VoiceOption>,
    val current: String,
)

/**
 * Content-free counters sent in `session.end` (SPEC §6.5, §8.4).
 * Never contains audio, transcripts, tokens, or server URLs.
 */
@Serializable
data class CallStats(
    @SerialName("ready_ms") val readyMs: Int? = null,
    @SerialName("downlink_packets") val downlinkPackets: Int = 0,
    @SerialName("downlink_bytes") val downlinkBytes: Int = 0,
    @SerialName("decode_failures") val decodeFailures: Int = 0,
    @SerialName("dropped_inactive") val droppedInactive: Int = 0,
    @SerialName("dropped_discarding") val droppedDiscarding: Int = 0,
    @SerialName("dropped_invalid") val droppedInvalid: Int = 0,
    @SerialName("frames_enqueued") val framesEnqueued: Int = 0,
    @SerialName("agent_turns") val agentTurns: Int = 0,
    val clears: Int = 0,
    @SerialName("acknowledgment_ms") val acknowledgmentMs: Int? = null,
    @SerialName("net_direct") val netDirect: Boolean = false,
)

sealed interface ClientMessage {
    fun encoded(): String

    data class SessionStart(
        val client: ClientInfo,
        val transcripts: Boolean = true,
        val resume: ResumeInfo? = null,
        val audioCodecs: List<String> = emptyList(),
        val voice: String? = null,
        val callId: String? = null,
        val voicemailId: String? = null,
        val acknowledged: Boolean = false,
        val openingPlayed: Boolean = false,
        val tier: String? = null,
    ) : ClientMessage {
        override fun encoded(): String {
            val body = SessionStartEnvelope(
                type = "session.start",
                protocolVersion = WireProtocol.VERSION,
                audio = AudioFormats.VERSION_1,
                client = client,
                options = SessionStartOptions(
                    transcripts = transcripts,
                    audioCodecs = audioCodecs.takeIf { it.isNotEmpty() },
                    voice = voice,
                    callId = callId,
                    voicemailId = voicemailId,
                    acknowledged = if (acknowledged) true else null,
                    openingPlayed = if (openingPlayed) true else null,
                    tier = tier,
                ),
                resume = resume,
            )
            return wireJson.encodeToString(body)
        }
    }

    enum class EndReason(val wireValue: String) {
        USER_HANGUP("user_hangup"),
        CLIENT_ERROR("client_error"),
    }

    data class SessionEnd(
        val reason: EndReason,
        val stats: CallStats? = null,
    ) : ClientMessage {
        override fun encoded(): String {
            val body = SessionEndEnvelope(
                type = "session.end",
                protocolVersion = WireProtocol.VERSION,
                reason = reason.wireValue,
                stats = stats,
            )
            return wireJson.encodeToString(body)
        }
    }
}

@Serializable
private data class SessionStartOptions(
    val transcripts: Boolean,
    @SerialName("audio_codecs") val audioCodecs: List<String>? = null,
    val voice: String? = null,
    @SerialName("call_id") val callId: String? = null,
    @SerialName("voicemail_id") val voicemailId: String? = null,
    val acknowledged: Boolean? = null,
    @SerialName("opening_played") val openingPlayed: Boolean? = null,
    val tier: String? = null,
)

@Serializable
private data class SessionStartEnvelope(
    val type: String,
    @SerialName("protocol_version") val protocolVersion: Int,
    val audio: AudioFormats,
    val client: ClientInfo,
    val options: SessionStartOptions,
    val resume: ResumeInfo? = null,
)

@Serializable
private data class SessionEndEnvelope(
    val type: String,
    @SerialName("protocol_version") val protocolVersion: Int,
    val reason: String,
    val stats: CallStats? = null,
)

sealed interface ServerMessage {
    data class SessionReady(
        val sessionId: String,
        val audio: AudioFormats,
        val transcripts: Boolean = false,
        val resumeToken: String? = null,
        val resumed: Boolean = false,
        val voices: VoiceCatalog? = null,
    ) : ServerMessage

    data object AgentSpeakingStarted : ServerMessage
    data class AgentSpeakingStopped(val reason: String) : ServerMessage
    data object PlaybackClear : ServerMessage
    data class Transcript(val role: String, val text: String, val isFinal: Boolean) : ServerMessage
    data class AgentRoute(
        val upstream: String,
        val model: String,
        val tier: String,
        val local: Boolean,
        val costUsd: Double,
    ) : ServerMessage
    data class SessionEnd(val reason: EndReason) : ServerMessage
    data class ErrorMessage(val code: String, val message: String, val fatal: Boolean) : ServerMessage
    data class Unknown(val type: String) : ServerMessage

    sealed interface EndReason {
        data object ClientRequested : EndReason
        data object AgentEnded : EndReason
        data object MaxDuration : EndReason
        data object ServerShutdown : EndReason
        data object Error : EndReason
        data class Other(val raw: String) : EndReason

        companion object {
            fun fromWire(value: String): EndReason = when (value) {
                "client_requested" -> ClientRequested
                "agent_ended" -> AgentEnded
                "max_duration" -> MaxDuration
                "server_shutdown" -> ServerShutdown
                "error" -> Error
                else -> Other(value)
            }
        }
    }

    sealed class DecodingException(message: String) : Exception(message) {
        class TooLarge(val byteCount: Int) : DecodingException("Message too large: $byteCount bytes")
        class InvalidEnvelope : DecodingException("Invalid JSON envelope")
        class VersionMismatch(val version: Int) : DecodingException("Protocol version mismatch: $version")
        class InvalidFields(val messageType: String) : DecodingException("Invalid fields for $messageType")
    }

    companion object {
        fun decode(text: String): ServerMessage {
            val utf8Count = text.toByteArray(Charsets.UTF_8).size
            if (utf8Count > WireProtocol.MAX_TEXT_BYTE_COUNT) {
                throw DecodingException.TooLarge(utf8Count)
            }
            val root = try {
                wireJson.parseToJsonElement(text) as? JsonObject
            } catch (_: Exception) {
                null
            } ?: throw DecodingException.InvalidEnvelope()

            val type = try {
                val prim = root["type"]?.jsonPrimitive
                if (prim?.isString == true) prim.content else null
            } catch (_: Exception) {
                null
            } ?: throw DecodingException.InvalidEnvelope()

            val version = try {
                val prim = root["protocol_version"]?.jsonPrimitive
                if (prim != null && !prim.isString) prim.intOrNull else null
            } catch (_: Exception) {
                null
            } ?: throw DecodingException.InvalidEnvelope()

            if (version != WireProtocol.VERSION) {
                throw DecodingException.VersionMismatch(version)
            }

            return when (type) {
                "session.ready" -> {
                    val ready = decodeBody<SessionReadyBody>(root, type)
                    val catalog = if (!ready.voices.isNullOrEmpty() && !ready.voice.isNullOrBlank()) {
                        VoiceCatalog(voices = ready.voices, current = ready.voice)
                    } else {
                        null
                    }
                    SessionReady(
                        sessionId = ready.sessionId,
                        audio = ready.audio,
                        transcripts = ready.transcripts ?: false,
                        resumeToken = ready.resumeToken,
                        resumed = ready.resumed ?: false,
                        voices = catalog,
                    )
                }
                "agent.speaking.started" -> AgentSpeakingStarted
                "agent.speaking.stopped" -> AgentSpeakingStopped(decodeBody<ReasonBody>(root, type).reason)
                "playback.clear" -> PlaybackClear
                "transcript" -> {
                    val body = decodeBody<TranscriptBody>(root, type)
                    Transcript(role = body.role, text = body.text, isFinal = body.final)
                }
                "agent.route" -> {
                    val body = decodeBody<AgentRouteBody>(root, type)
                    AgentRoute(
                        upstream = body.upstream,
                        model = body.model,
                        tier = body.tier,
                        local = body.local,
                        costUsd = body.costUsd,
                    )
                }
                "session.end" -> SessionEnd(EndReason.fromWire(decodeBody<ReasonBody>(root, type).reason))
                "error" -> {
                    val body = decodeBody<ErrorBody>(root, type)
                    ErrorMessage(code = body.code, message = body.message, fatal = body.fatal)
                }
                else -> Unknown(type)
            }
        }

        private inline fun <reified T> decodeBody(root: JsonObject, type: String): T = try {
            wireJson.decodeFromJsonElement<T>(root)
        } catch (_: Exception) {
            throw DecodingException.InvalidFields(type)
        }
    }
}

@Serializable
private data class SessionReadyBody(
    @SerialName("session_id") val sessionId: String,
    val audio: AudioFormats,
    val transcripts: Boolean? = null,
    @SerialName("resume_token") val resumeToken: String? = null,
    val resumed: Boolean? = null,
    val voices: List<VoiceOption>? = null,
    val voice: String? = null,
)

@Serializable
private data class ReasonBody(val reason: String)

@Serializable
private data class TranscriptBody(
    val role: String,
    val text: String,
    val final: Boolean,
)

@Serializable
private data class AgentRouteBody(
    val upstream: String,
    val model: String = "",
    val tier: String = "auto",
    val local: Boolean = true,
    @SerialName("cost_usd") val costUsd: Double = 0.0,
)

@Serializable
private data class ErrorBody(
    val code: String,
    val message: String,
    val fatal: Boolean,
)

internal val wireJson = Json {
    ignoreUnknownKeys = true
    explicitNulls = false
    encodeDefaults = true
}
