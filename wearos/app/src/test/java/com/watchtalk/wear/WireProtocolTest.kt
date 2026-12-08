package com.watchtalk.wear

import com.watchtalk.wear.audio.WireOpusDecoder
import com.watchtalk.wear.audio.WireOpusEncoder
import com.watchtalk.wear.protocol.AudioFormats
import com.watchtalk.wear.protocol.CallStats
import com.watchtalk.wear.protocol.ClientInfo
import com.watchtalk.wear.protocol.ClientMessage
import com.watchtalk.wear.protocol.ResumeInfo
import com.watchtalk.wear.protocol.ServerMessage
import com.watchtalk.wear.protocol.WavParser
import com.watchtalk.wear.protocol.WireAudioFormat
import com.watchtalk.wear.protocol.WireCodec
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.PI
import kotlin.math.sin
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class WireProtocolTest {

    private val clientInfo = ClientInfo(
        app = "WatchTalk",
        appVersion = "0.1.0",
        platform = "wearOS",
        osVersion = "14",
        deviceModel = "Pixel Watch 3",
    )

    @Test
    fun sessionStartEncodesSnakeCaseWireContract() {
        val msg = ClientMessage.SessionStart(
            client = clientInfo,
            transcripts = true,
            resume = ResumeInfo(sessionId = "sess-1", token = "tok-9"),
            audioCodecs = listOf(WireCodec.OPUS),
            voice = "alloy",
            voicemailId = "vm-42",
            acknowledged = true,
            openingPlayed = false,
            tier = "eluvix/fast-local",
        )
        val root = Json.parseToJsonElement(msg.encoded()).jsonObject
        assertEquals("session.start", root["type"]?.jsonPrimitive?.content)
        assertEquals(1, root["protocol_version"]?.jsonPrimitive?.content?.toInt())
        assertEquals(
            16000,
            root["audio"]?.jsonObject?.get("uplink")?.jsonObject?.get("sample_rate")?.jsonPrimitive?.content?.toInt()
        )
        assertEquals(
            24000,
            root["audio"]?.jsonObject?.get("downlink")?.jsonObject?.get("sample_rate")?.jsonPrimitive?.content?.toInt()
        )
        assertEquals("wearOS", root["client"]?.jsonObject?.get("platform")?.jsonPrimitive?.content)

        val options = root["options"]!!.jsonObject
        assertEquals("opus", options["audio_codecs"]!!.jsonArray[0].jsonPrimitive.content)
        assertEquals("alloy", options["voice"]?.jsonPrimitive?.content)
        assertEquals("vm-42", options["voicemail_id"]?.jsonPrimitive?.content)
        assertEquals("true", options["acknowledged"]?.jsonPrimitive?.content)
        assertNull(options["opening_played"])
        assertEquals("eluvix/fast-local", options["tier"]?.jsonPrimitive?.content)
        assertEquals("sess-1", root["resume"]?.jsonObject?.get("session_id")?.jsonPrimitive?.content)

        val defaultMsg = ClientMessage.SessionStart(client = clientInfo)
        val defaultOptions = Json.parseToJsonElement(defaultMsg.encoded()).jsonObject["options"]!!.jsonObject
        assertNull(defaultOptions["tier"])
    }

    @Test
    fun sessionEndEncodesStatsAndReason() {
        val end = ClientMessage.SessionEnd(
            reason = ClientMessage.EndReason.USER_HANGUP,
            stats = CallStats(readyMs = 240, downlinkPackets = 12, agentTurns = 2, clears = 1),
        )
        val root = Json.parseToJsonElement(end.encoded()).jsonObject
        assertEquals("session.end", root["type"]?.jsonPrimitive?.content)
        assertEquals("user_hangup", root["reason"]?.jsonPrimitive?.content)
        assertEquals(240, root["stats"]?.jsonObject?.get("ready_ms")?.jsonPrimitive?.content?.toInt())
    }

    @Test
    fun decodesServerControlMessagesAndIgnoresUnknown() {
        val readyJson = """
            {
              "type": "session.ready",
              "protocol_version": 1,
              "session_id": "s-123",
              "audio": {
                "uplink": {"encoding": "opus", "sample_rate": 16000, "channels": 1, "frame_duration_ms": 20},
                "downlink": {"encoding": "opus", "sample_rate": 24000, "channels": 1, "frame_duration_ms": 20}
              },
              "transcripts": true,
              "resume_token": "r-abc",
              "resumed": false,
              "voices": [{"id": "af_heart", "name": "Heart"}],
              "voice": "af_heart"
            }
        """.trimIndent()
        val ready = ServerMessage.decode(readyJson) as ServerMessage.SessionReady
        assertEquals("s-123", ready.sessionId)
        assertEquals(AudioFormats.OPUS, ready.audio)
        assertEquals("r-abc", ready.resumeToken)
        assertEquals("af_heart", ready.voices?.current)

        assertEquals(
            ServerMessage.PlaybackClear,
            ServerMessage.decode("""{"type":"playback.clear","protocol_version":1}""")
        )
        assertEquals(
            ServerMessage.AgentSpeakingStarted,
            ServerMessage.decode("""{"type":"agent.speaking.started","protocol_version":1}""")
        )
        assertEquals(
            ServerMessage.AgentRoute(
                upstream = "lemonade",
                model = "Qwen3-8B",
                tier = "eluvix/fast-local",
                local = true,
                costUsd = 0.0,
            ),
            ServerMessage.decode(
                """{"type":"agent.route","protocol_version":1,"upstream":"lemonade","model":"Qwen3-8B","tier":"eluvix/fast-local","local":true,"cost_usd":0.0}"""
            )
        )
        assertEquals(
            ServerMessage.Unknown("future.feature"),
            ServerMessage.decode("""{"type":"future.feature","protocol_version":1,"extra":true}""")
        )
    }

    @Test(expected = ServerMessage.DecodingException.TooLarge::class)
    fun rejectsOversizedTextFrame() {
        val huge = "x".repeat(17_000)
        ServerMessage.decode("""{"type":"transcript","protocol_version":1,"role":"agent","text":"$huge","final":true}""")
    }

    @Test
    fun wavParserAndResamplerConvertMono16kTo24k() {
        val sampleCount = 160 // 10 ms @ 16 kHz
        val pcmBytes = ByteArray(sampleCount * 2)
        val shortBuf = ByteBuffer.wrap(pcmBytes).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
        for (i in 0 until sampleCount) {
            shortBuf.put(i, (i * 50).toShort())
        }

        val header = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN).apply {
            put("RIFF".toByteArray())
            putInt(36 + pcmBytes.size)
            put("WAVE".toByteArray())
            put("fmt ".toByteArray())
            putInt(16)
            putShort(1) // PCM
            putShort(1) // Mono
            putInt(16_000)
            putInt(32_000)
            putShort(2)
            putShort(16)
            put("data".toByteArray())
            putInt(pcmBytes.size)
        }.array()

        val decoded = WavParser.parse(header + pcmBytes)
        assertNotNull(decoded)
        assertEquals(16_000, decoded!!.sampleRate)
        assertEquals(pcmBytes.size, decoded.pcmS16LeMono.size)

        val resampled = decoded.resampleTo(24_000)
        assertEquals(240 * 2, resampled.size)
    }

    @Test
    fun opusCodecRoundTrips20MsFrames() {
        val encoder = WireOpusEncoder(WireAudioFormat.UPLINK.sampleRate)
        val decoder = WireOpusDecoder(WireAudioFormat.DOWNLINK.sampleRate)

        val samples16k = 320 // 20 ms @ 16 kHz
        val pcm = ByteArray(samples16k * 2)
        val sb = ByteBuffer.wrap(pcm).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
        for (i in 0 until samples16k) {
            val v = (sin(2.0 * PI * 440.0 * i / 16_000.0) * 10_000).toInt().toShort()
            sb.put(i, v)
        }

        val packets = encoder.encode(pcm)
        assertEquals(1, packets.size)
        assertTrue(packets.first().isNotEmpty())

        val decoded24k = decoder.decode(packets.first())
        assertNotNull(decoded24k)
        assertEquals(480 * 2, decoded24k!!.size) // 20 ms @ 24 kHz mono PCM16LE
    }
}
