package com.watchtalk.wear.audio

import com.watchtalk.wear.protocol.WireAudioFormat
import io.github.jaredmdobson.concentus.OpusApplication
import io.github.jaredmdobson.concentus.OpusDecoder
import io.github.jaredmdobson.concentus.OpusEncoder
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * 20 ms RFC 6716 Opus uplink encoder (16 kHz mono, 24 kbps) and
 * downlink decoder (24 kHz mono), matching SPEC §5.6 and `server/watchtalk_server/codec.py`.
 */
class WireOpusEncoder(
    val sampleRate: Int = WireAudioFormat.UPLINK.sampleRate,
    bitRate: Int = 24_000,
) {
    private val frameSamples = sampleRate * FRAME_DURATION_MS / 1000
    private val frameBytes = frameSamples * 2
    private val encoder = OpusEncoder(sampleRate, 1, OpusApplication.OPUS_APPLICATION_VOIP).apply {
        bitrate = bitRate
        complexity = 5
    }
    private val pcmShorts = ShortArray(frameSamples)
    private val packetBuffer = ByteArray(MAX_PACKET_BYTES)
    private var pendingBytes = ByteArray(0)

    /**
     * Buffers incoming PCM16LE mono samples and emits one raw Opus packet per 20 ms frame.
     */
    @Synchronized
    fun encode(pcmS16Le: ByteArray): List<ByteArray> {
        if (pcmS16Le.isEmpty()) return emptyList()
        val combined = if (pendingBytes.isEmpty()) pcmS16Le else pendingBytes + pcmS16Le
        val out = mutableListOf<ByteArray>()
        var offset = 0
        while (offset + frameBytes <= combined.size) {
            ByteBuffer.wrap(combined, offset, frameBytes)
                .order(ByteOrder.LITTLE_ENDIAN)
                .asShortBuffer()
                .get(pcmShorts)
            val encodedLen = encoder.encode(pcmShorts, 0, frameSamples, packetBuffer, 0, packetBuffer.size)
            if (encodedLen > 0) {
                out += packetBuffer.copyOfRange(0, encodedLen)
            }
            offset += frameBytes
        }
        pendingBytes = if (offset < combined.size) {
            combined.copyOfRange(offset, combined.size)
        } else {
            ByteArray(0)
        }
        return out
    }

    companion object {
        const val FRAME_DURATION_MS = 20
        private const val MAX_PACKET_BYTES = 1275
    }
}

class WireOpusDecoder(
    val sampleRate: Int = WireAudioFormat.DOWNLINK.sampleRate,
) {
    // Up to 120 ms per Opus packet per RFC 6716.
    private val maxFrameSamples = sampleRate * 120 / 1000
    private val decoder = OpusDecoder(sampleRate, 1)
    private val decodeShorts = ShortArray(maxFrameSamples)

    @Synchronized
    fun decode(packet: ByteArray): ByteArray? {
        if (packet.isEmpty()) return null
        return try {
            val decodedSamples = decoder.decode(packet, 0, packet.size, decodeShorts, 0, maxFrameSamples, false)
            if (decodedSamples <= 0) return null
            val out = ByteArray(decodedSamples * 2)
            ByteBuffer.wrap(out)
                .order(ByteOrder.LITTLE_ENDIAN)
                .asShortBuffer()
                .put(decodeShorts, 0, decodedSamples)
            out
        } catch (_: Exception) {
            null
        }
    }
}
