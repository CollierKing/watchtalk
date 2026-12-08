package com.watchtalk.wear.audio

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioTrack
import com.watchtalk.wear.protocol.WavParser
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

/**
 * Plays short WAV files (Settings voice samples and Voicemail audio) on Wear OS
 * with real-time progress reporting.
 */
class WavPlayer {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var playJob: Job? = null
    private var activeTrack: AudioTrack? = null

    private val _isPlaying = MutableStateFlow(false)
    val isPlaying: StateFlow<Boolean> = _isPlaying.asStateFlow()

    private val _progress = MutableStateFlow(0f)
    val progress: StateFlow<Float> = _progress.asStateFlow()

    private val _durationSeconds = MutableStateFlow<Double?>(null)
    val durationSeconds: StateFlow<Double?> = _durationSeconds.asStateFlow()

    @Volatile
    private var paused = false
    private var cachedWav: ByteArray? = null

    fun play(wavBytes: ByteArray, onFinished: (() -> Unit)? = null) {
        val decoded = WavParser.parse(wavBytes) ?: return
        cachedWav = wavBytes
        _durationSeconds.value = decoded.durationSeconds
        paused = false

        val prev = playJob
        playJob = scope.launch {
            prev?.cancelAndJoin()
            stopTrackInternal()

            val minBuf = AudioTrack.getMinBufferSize(
                decoded.sampleRate,
                AudioFormat.CHANNEL_OUT_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
            )
            if (minBuf <= 0) return@launch

            val track = AudioTrack.Builder()
                .setAudioAttributes(
                    AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                        .build()
                )
                .setAudioFormat(
                    AudioFormat.Builder()
                        .setSampleRate(decoded.sampleRate)
                        .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .build()
                )
                .setTransferMode(AudioTrack.MODE_STREAM)
                .setBufferSizeInBytes(maxOf(minBuf * 2, 4096))
                .build()

            if (track.state != AudioTrack.STATE_INITIALIZED) {
                track.release()
                return@launch
            }

            activeTrack = track
            _progress.value = 0f
            _isPlaying.value = true
            track.play()

            val pcm = decoded.pcmS16LeMono
            var offset = 0
            val chunk = maxOf(decoded.sampleRate * 2 / 25, 512) // ~40 ms steps

            try {
                while (isActive && offset < pcm.size) {
                    if (paused) {
                        _isPlaying.value = false
                        kotlinx.coroutines.delay(50)
                        continue
                    }
                    if (!_isPlaying.value) {
                        _isPlaying.value = true
                    }
                    val toWrite = minOf(chunk, pcm.size - offset)
                    val written = track.write(pcm, offset, toWrite)
                    if (written <= 0) break
                    offset += written
                    _progress.value = (offset.toFloat() / pcm.size.toFloat()).coerceIn(0f, 1f)
                }
                if (isActive && offset >= pcm.size) {
                    _progress.value = 1f
                    onFinished?.invoke()
                }
            } finally {
                _isPlaying.value = false
                stopTrackInternal()
            }
        }
    }

    fun togglePause() {
        val current = cachedWav ?: return
        if (playJob?.isActive == true) {
            paused = !paused
            try {
                if (paused) activeTrack?.pause() else activeTrack?.play()
            } catch (_: Exception) {}
            _isPlaying.value = !paused
        } else {
            play(current)
        }
    }

    fun stop() {
        paused = false
        playJob?.cancel()
        playJob = null
        _isPlaying.value = false
        _progress.value = 0f
        stopTrackInternal()
    }

    private fun stopTrackInternal() {
        val trk = activeTrack
        activeTrack = null
        if (trk != null) {
            try {
                if (trk.playState != AudioTrack.PLAYSTATE_STOPPED) {
                    trk.pause()
                    trk.flush()
                    trk.stop()
                }
            } catch (_: Exception) {}
            try {
                trk.release()
            } catch (_: Exception) {}
        }
    }
}
