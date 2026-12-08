package com.watchtalk.wear.session

import com.watchtalk.wear.network.AcknowledgmentDownload
import com.watchtalk.wear.network.WatchTalkApiClient
import com.watchtalk.wear.settings.ServerConfiguration
import java.io.File
import java.security.MessageDigest
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

/**
 * Caches the server's pre-rendered voice acknowledgment WAV + ETag per (serverUrl, voiceId)
 * so the watch can play it immediately at call start (SPEC §6.12).
 */
class AcknowledgmentStore(
    private val cacheDir: File? = null,
) {
    private data class Entry(val wav: ByteArray, val etag: String)

    private val memoryCache = mutableMapOf<String, Entry>()

    @Synchronized
    fun cachedWav(server: ServerConfiguration, voiceId: String?): ByteArray? {
        if (voiceId.isNullOrBlank()) return null
        val key = cacheKey(server, voiceId)
        memoryCache[key]?.let { return it.wav }
        val loaded = loadFromDisk(key) ?: return null
        memoryCache[key] = loaded
        return loaded.wav
    }

    suspend fun refresh(
        api: WatchTalkApiClient,
        server: ServerConfiguration,
        voiceId: String?,
    ) {
        if (voiceId.isNullOrBlank()) return
        val key = cacheKey(server, voiceId)
        val existingEtag = synchronized(this) {
            memoryCache[key]?.etag ?: loadFromDisk(key)?.also { memoryCache[key] = it }?.etag
        }
        try {
            when (val res = api.acknowledgment(voiceId, existingEtag, server)) {
                is AcknowledgmentDownload.Clip -> {
                    val entry = Entry(res.wav, res.etag)
                    synchronized(this) {
                        memoryCache[key] = entry
                    }
                    withContext(Dispatchers.IO) {
                        saveToDisk(key, entry)
                    }
                }
                AcknowledgmentDownload.Unchanged -> Unit
            }
        } catch (_: Exception) {
            // Optional optimization; never fails a call.
        }
    }

    private fun cacheKey(server: ServerConfiguration, voiceId: String): String {
        val raw = "${server.wsUri}|$voiceId"
        return MessageDigest.getInstance("SHA-256")
            .digest(raw.toByteArray(Charsets.UTF_8))
            .joinToString("") { "%02x".format(it) }
            .take(32)
    }

    private fun loadFromDisk(key: String): Entry? {
        val dir = cacheDir ?: return null
        val wavFile = File(dir, "$key.wav")
        val tagFile = File(dir, "$key.etag")
        if (!wavFile.isFile || !tagFile.isFile) return null
        return try {
            Entry(wavFile.readBytes(), tagFile.readText().trim())
        } catch (_: Exception) {
            null
        }
    }

    private fun saveToDisk(key: String, entry: Entry) {
        val dir = cacheDir ?: return
        try {
            dir.mkdirs()
            File(dir, "$key.wav").writeBytes(entry.wav)
            File(dir, "$key.etag").writeText(entry.etag)
        } catch (_: Exception) {}
    }
}
