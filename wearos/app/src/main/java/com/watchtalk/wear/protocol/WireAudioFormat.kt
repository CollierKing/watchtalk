package com.watchtalk.wear.protocol

import java.nio.ByteBuffer
import java.nio.ByteOrder

object WireProtocol {
    const val VERSION = 1
    const val MAX_TEXT_BYTE_COUNT = 16_384

    object CloseCode {
        const val NORMAL = 1000
        const val MESSAGE_TOO_BIG = 1009
    }
}

object WireCodec {
    const val PCM_S16LE = "pcm_s16le"
    const val OPUS = "opus"
}

/**
 * PCM format of binary audio frames on the wire (SPEC §6.4):
 * 16-bit signed little-endian integer samples, mono, no header.
 */
data class WireAudioFormat(
    val sampleRate: Int,
    val channelCount: Int,
) {
    val bytesPerSecond: Int
        get() = sampleRate * channelCount * BYTES_PER_SAMPLE

    fun byteCount(milliseconds: Int): Int =
        bytesPerSecond * milliseconds / 1000

    val maxFrameByteCount: Int
        get() = byteCount(MAX_FRAME_MILLISECONDS)

    fun isValidFrame(byteCount: Int): Boolean =
        byteCount > 0 &&
            byteCount % (BYTES_PER_SAMPLE * channelCount) == 0 &&
            byteCount <= maxFrameByteCount

    companion object {
        const val ENCODING = WireCodec.PCM_S16LE
        const val BYTES_PER_SAMPLE = 2
        const val MAX_FRAME_MILLISECONDS = 100
        const val DEFAULT_FRAME_MILLISECONDS = 20

        val UPLINK = WireAudioFormat(sampleRate = 16_000, channelCount = 1)
        val DOWNLINK = WireAudioFormat(sampleRate = 24_000, channelCount = 1)
    }
}

/**
 * Minimal RIFF WAV parser and PCM16LE resampler for `/voices/{id}/sample`,
 * `/voices/{id}/acknowledgment`, `/voices/{id}/opening`, and `/voicemail/{id}/audio`.
 */
data class DecodedWav(
    val pcmS16LeMono: ByteArray,
    val sampleRate: Int,
    val durationSeconds: Double,
) {
    fun resampleTo(targetRate: Int): ByteArray {
        if (sampleRate == targetRate || pcmS16LeMono.isEmpty()) return pcmS16LeMono
        val inSamples = pcmS16LeMono.size / 2
        if (inSamples <= 1) return pcmS16LeMono
        val inBuf = ByteBuffer.wrap(pcmS16LeMono).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
        val outSamples = ((inSamples.toLong() * targetRate) / sampleRate).toInt().coerceAtLeast(1)
        val outBytes = ByteArray(outSamples * 2)
        val outBuf = ByteBuffer.wrap(outBytes).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
        val ratio = sampleRate.toDouble() / targetRate.toDouble()
        for (i in 0 until outSamples) {
            val pos = i * ratio
            val idx = pos.toInt().coerceIn(0, inSamples - 1)
            val next = (idx + 1).coerceAtMost(inSamples - 1)
            val frac = pos - idx
            val s0 = inBuf.get(idx).toInt()
            val s1 = inBuf.get(next).toInt()
            val interpolated = (s0 + (s1 - s0) * frac).toInt().coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
            outBuf.put(i, interpolated.toShort())
        }
        return outBytes
    }
}

object WavParser {
    fun parse(wavBytes: ByteArray): DecodedWav? {
        if (wavBytes.size < 44) return null
        val buf = ByteBuffer.wrap(wavBytes).order(ByteOrder.LITTLE_ENDIAN)
        if (readFourCc(wavBytes, 0) != "RIFF" || readFourCc(wavBytes, 8) != "WAVE") {
            return null
        }
        var offset = 12
        var audioFormat = 0
        var channels = 0
        var sampleRate = 0
        var bitsPerSample = 0
        var dataOffset = -1
        var dataSize = 0

        while (offset + 8 <= wavBytes.size) {
            val chunkId = readFourCc(wavBytes, offset)
            val chunkSize = buf.getInt(offset + 4)
            if (chunkSize < 0) return null
            val bodyStart = offset + 8
            if (chunkId == "fmt " && chunkSize >= 16 && bodyStart + 16 <= wavBytes.size) {
                audioFormat = buf.getShort(bodyStart).toInt() and 0xFFFF
                channels = buf.getShort(bodyStart + 2).toInt() and 0xFFFF
                sampleRate = buf.getInt(bodyStart + 4)
                bitsPerSample = buf.getShort(bodyStart + 14).toInt() and 0xFFFF
            } else if (chunkId == "data") {
                dataOffset = bodyStart
                dataSize = chunkSize.coerceAtMost(wavBytes.size - bodyStart)
                break
            }
            val padded = chunkSize + (chunkSize and 1)
            if (bodyStart + padded < offset) return null
            offset = bodyStart + padded
        }

        if (audioFormat != 1 || channels < 1 || sampleRate <= 0 || bitsPerSample != 16 || dataOffset < 0 || dataSize <= 0) {
            return null
        }

        val frameSize = channels * 2
        val frameCount = dataSize / frameSize
        val monoBytes = if (channels == 1) {
            wavBytes.copyOfRange(dataOffset, dataOffset + frameCount * 2)
        } else {
            val out = ByteArray(frameCount * 2)
            val outShort = ByteBuffer.wrap(out).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
            for (f in 0 until frameCount) {
                var sum = 0
                for (c in 0 until channels) {
                    sum += buf.getShort(dataOffset + f * frameSize + c * 2).toInt()
                }
                outShort.put(f, (sum / channels).toShort())
            }
            out
        }
        val duration = frameCount.toDouble() / sampleRate.toDouble()
        return DecodedWav(
            pcmS16LeMono = monoBytes,
            sampleRate = sampleRate,
            durationSeconds = duration,
        )
    }

    private fun readFourCc(bytes: ByteArray, offset: Int): String =
        String(bytes, offset, 4, Charsets.US_ASCII)
}
