package com.watchtalk.wear.audio

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFocusRequest
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.os.Build
import android.os.Process
import com.watchtalk.wear.protocol.WavParser
import com.watchtalk.wear.protocol.WireAudioFormat
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

interface AudioEngining {
    var onUplinkFrame: ((ByteArray) -> Unit)?
    var onFailure: (() -> Unit)?
    val isRunning: Boolean
    var isMuted: Boolean

    fun start(): Boolean
    fun stop()
    fun enqueueDownlinkPcm(pcm24kMono: ByteArray)
    fun enqueueWavClip(wavBytes: ByteArray): Boolean
    fun clearPlayback()
}

/**
 * Full-duplex voice communication audio engine on Wear OS (SPEC §5):
 * - 16 kHz mono PCM16LE uplink via `VOICE_COMMUNICATION` + hardware AEC/NS/AGC for barge-in
 * - 24 kHz mono PCM16LE downlink via `USAGE_VOICE_COMMUNICATION` with instant `flush()` on `playback.clear`
 */
class AndroidCallAudioEngine(
    context: Context,
) : AudioEngining {
    private val appContext = context.applicationContext
    private val audioManager = appContext.getSystemService(AudioManager::class.java)

    @Volatile
    override var onUplinkFrame: ((ByteArray) -> Unit)? = null

    @Volatile
    override var onFailure: (() -> Unit)? = null

    private val running = AtomicBoolean(false)
    override val isRunning: Boolean get() = running.get()

    @Volatile
    override var isMuted: Boolean = false

    private val playbackQueue = LinkedBlockingQueue<ByteArray>()
    private var audioRecord: AudioRecord? = null
    private var audioTrack: AudioTrack? = null
    private var aec: AcousticEchoCanceler? = null
    private var ns: NoiseSuppressor? = null
    private var agc: AutomaticGainControl? = null
    private var focusRequest: AudioFocusRequest? = null
    private var previousAudioMode: Int = AudioManager.MODE_NORMAL
    private var captureThread: Thread? = null
    private var playbackThread: Thread? = null
    private val clearGeneration = java.util.concurrent.atomic.AtomicInteger(0)

    @SuppressLint("MissingPermission")
    override fun start(): Boolean {
        if (running.get()) return true
        try {
            requestVoiceAudioFocus()
            configureCommunicationRouting()

            val uplinkRate = WireAudioFormat.UPLINK.sampleRate
            val frameBytes = WireAudioFormat.UPLINK.byteCount(WireAudioFormat.DEFAULT_FRAME_MILLISECONDS) // 640 bytes (20 ms)
            val minRecordBuf = AudioRecord.getMinBufferSize(
                uplinkRate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
            )
            if (minRecordBuf <= 0) {
                stop()
                return false
            }

            val record = AudioRecord(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                uplinkRate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                maxOf(minRecordBuf * 2, frameBytes * 8),
            )
            if (record.state != AudioRecord.STATE_INITIALIZED) {
                record.release()
                stop()
                return false
            }

            attachVoiceEffects(record.audioSessionId)

            val downlinkRate = WireAudioFormat.DOWNLINK.sampleRate
            val minTrackBuf = AudioTrack.getMinBufferSize(
                downlinkRate,
                AudioFormat.CHANNEL_OUT_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
            )
            if (minTrackBuf <= 0) {
                record.release()
                stop()
                return false
            }

            val attrs = AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build()
            val format = AudioFormat.Builder()
                .setSampleRate(downlinkRate)
                .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .build()

            val track = AudioTrack.Builder()
                .setAudioAttributes(attrs)
                .setAudioFormat(format)
                .setTransferMode(AudioTrack.MODE_STREAM)
                .setBufferSizeInBytes(maxOf(minTrackBuf * 2, WireAudioFormat.DOWNLINK.byteCount(80)))
                .build()

            if (track.state != AudioTrack.STATE_INITIALIZED) {
                track.release()
                record.release()
                stop()
                return false
            }

            playbackQueue.clear()
            audioRecord = record
            audioTrack = track
            running.set(true)

            track.play()
            record.startRecording()

            captureThread = Thread({ runCaptureLoop(record, frameBytes) }, "WatchTalk-Mic").apply {
                isDaemon = true
                start()
            }
            playbackThread = Thread({ runPlaybackLoop(track) }, "WatchTalk-Play").apply {
                isDaemon = true
                start()
            }
            return true
        } catch (_: Exception) {
            stop()
            return false
        }
    }

    override fun enqueueDownlinkPcm(pcm24kMono: ByteArray) {
        if (!running.get() || pcm24kMono.isEmpty()) return
        playbackQueue.offer(pcm24kMono)
    }

    override fun enqueueWavClip(wavBytes: ByteArray): Boolean {
        if (!running.get()) return false
        val decoded = WavParser.parse(wavBytes) ?: return false
        val resampled = decoded.resampleTo(WireAudioFormat.DOWNLINK.sampleRate)
        val chunkBytes = WireAudioFormat.DOWNLINK.byteCount(20) // 960 bytes
        var offset = 0
        while (offset < resampled.size) {
            val end = minOf(offset + chunkBytes, resampled.size)
            playbackQueue.offer(resampled.copyOfRange(offset, end))
            offset = end
        }
        return true
    }

    override fun clearPlayback() {
        clearGeneration.incrementAndGet()
        playbackQueue.clear()
        val track = audioTrack ?: return
        synchronized(track) {
            try {
                if (track.playState == AudioTrack.PLAYSTATE_PLAYING) {
                    track.pause()
                    track.flush()
                    track.play()
                }
            } catch (_: Exception) {
                // Track may already be stopping.
            }
        }
    }

    override fun stop() {
        val wasRunning = running.getAndSet(false)
        playbackQueue.clear()

        captureThread?.interrupt()
        playbackThread?.interrupt()
        captureThread = null
        playbackThread = null

        try {
            aec?.release()
            ns?.release()
            agc?.release()
        } catch (_: Exception) {}
        aec = null
        ns = null
        agc = null

        audioRecord?.let { rec ->
            try {
                if (rec.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                    rec.stop()
                }
            } catch (_: Exception) {}
            try {
                rec.release()
            } catch (_: Exception) {}
        }
        audioRecord = null

        audioTrack?.let { trk ->
            synchronized(trk) {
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
        audioTrack = null

        if (wasRunning) {
            restoreRoutingAndFocus()
        }
    }

    private fun runCaptureLoop(record: AudioRecord, frameBytes: Int) {
        Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)
        val buffer = ByteArray(frameBytes)
        while (running.get() && !Thread.currentThread().isInterrupted) {
            var totalRead = 0
            while (totalRead < frameBytes && running.get()) {
                val n = record.read(buffer, totalRead, frameBytes - totalRead)
                if (n < 0) {
                    if (running.get()) {
                        onFailure?.invoke()
                    }
                    return
                }
                if (n == 0) break
                totalRead += n
            }
            if (totalRead > 0 && !isMuted && running.get()) {
                val frame = if (totalRead == frameBytes) buffer.copyOf() else buffer.copyOfRange(0, totalRead)
                onUplinkFrame?.invoke(frame)
            }
        }
    }

    private fun runPlaybackLoop(track: AudioTrack) {
        Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)
        while (running.get() && !Thread.currentThread().isInterrupted) {
            val frame = try {
                playbackQueue.poll(50, TimeUnit.MILLISECONDS)
            } catch (_: InterruptedException) {
                break
            } ?: continue

            val genBefore = clearGeneration.get()
            var written = 0
            while (written < frame.size && running.get() && clearGeneration.get() == genBefore) {
                val step = minOf(960, frame.size - written)
                val res = synchronized(track) {
                    if (!running.get() || clearGeneration.get() != genBefore) {
                        0
                    } else {
                        track.write(frame, written, step)
                    }
                }
                if (res <= 0) break
                written += res
            }
        }
    }

    private fun attachVoiceEffects(sessionId: Int) {
        try {
            if (AcousticEchoCanceler.isAvailable()) {
                aec = AcousticEchoCanceler.create(sessionId)?.apply { enabled = true }
            }
        } catch (_: Exception) {}
        try {
            if (NoiseSuppressor.isAvailable()) {
                ns = NoiseSuppressor.create(sessionId)?.apply { enabled = true }
            }
        } catch (_: Exception) {}
        try {
            if (AutomaticGainControl.isAvailable()) {
                agc = AutomaticGainControl.create(sessionId)?.apply { enabled = true }
            }
        } catch (_: Exception) {}
    }

    private fun requestVoiceAudioFocus() {
        val am = audioManager ?: return
        previousAudioMode = am.mode
        val attrs = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
            .build()
        val req = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT)
            .setAudioAttributes(attrs)
            .setAcceptsDelayedFocusGain(false)
            .setOnAudioFocusChangeListener { }
            .build()
        focusRequest = req
        am.requestAudioFocus(req)
        am.mode = AudioManager.MODE_IN_COMMUNICATION
    }

    private fun configureCommunicationRouting() {
        val am = audioManager ?: return
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            try {
                val devices = am.availableCommunicationDevices
                val preferred = devices.firstOrNull {
                    it.type == AudioDeviceInfo.TYPE_BLE_HEADSET ||
                        it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO ||
                        it.type == AudioDeviceInfo.TYPE_WIRED_HEADSET
                } ?: devices.firstOrNull {
                    it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER
                }
                if (preferred != null) {
                    am.setCommunicationDevice(preferred)
                }
            } catch (_: Exception) {}
        } else {
            @Suppress("DEPRECATION")
            am.isSpeakerphoneOn = true
        }
    }

    private fun restoreRoutingAndFocus() {
        val am = audioManager ?: return
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                am.clearCommunicationDevice()
            }
            am.mode = previousAudioMode
            focusRequest?.let { am.abandonAudioFocusRequest(it) }
            focusRequest = null
        } catch (_: Exception) {}
    }
}
