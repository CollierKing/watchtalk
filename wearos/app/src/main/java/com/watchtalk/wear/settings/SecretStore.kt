package com.watchtalk.wear.settings

import android.content.Context
import android.content.SharedPreferences
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

interface SecretStoring {
    fun secret(key: String): String?
    fun setSecret(value: String?, key: String)
}

class InMemorySecretStore : SecretStoring {
    private val map = mutableMapOf<String, String>()

    override fun secret(key: String): String? = map[key]

    override fun setSecret(value: String?, key: String) {
        if (value.isNullOrEmpty()) {
            map.remove(key)
        } else {
            map[key] = value
        }
    }
}

/**
 * Hardware-backed AndroidKeyStore AES-256-GCM secret storage for bearer tokens
 * and Cloudflare Access service tokens on Wear OS 3+.
 */
class KeystoreSecretStore(context: Context) : SecretStoring {
    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    override fun secret(key: String): String? {
        val stored = prefs.getString(key, null) ?: return null
        val sep = stored.indexOf(':')
        if (sep <= 0) return null
        return try {
            val iv = Base64.decode(stored.substring(0, sep), Base64.NO_WRAP)
            val cipherText = Base64.decode(stored.substring(sep + 1), Base64.NO_WRAP)
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.DECRYPT_MODE, getOrCreateSecretKey(), GCMParameterSpec(GCM_TAG_BITS, iv))
            String(cipher.doFinal(cipherText), Charsets.UTF_8)
        } catch (_: Exception) {
            null
        }
    }

    override fun setSecret(value: String?, key: String) {
        if (value.isNullOrEmpty()) {
            prefs.edit().remove(key).apply()
            return
        }
        try {
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.ENCRYPT_MODE, getOrCreateSecretKey())
            val ivB64 = Base64.encodeToString(cipher.iv, Base64.NO_WRAP)
            val encB64 = Base64.encodeToString(cipher.doFinal(value.toByteArray(Charsets.UTF_8)), Base64.NO_WRAP)
            prefs.edit().putString(key, "$ivB64:$encB64").apply()
        } catch (_: Exception) {
            // Never log secret values.
        }
    }

    private fun getOrCreateSecretKey(): SecretKey {
        val keyStore = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        val existing = keyStore.getEntry(KEY_ALIAS, null) as? KeyStore.SecretKeyEntry
        if (existing != null) return existing.secretKey

        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        val spec = KeyGenParameterSpec.Builder(
            KEY_ALIAS,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build()
        generator.init(spec)
        return generator.generateKey()
    }

    companion object {
        private const val ANDROID_KEYSTORE = "AndroidKeyStore"
        private const val KEY_ALIAS = "watchtalk_secrets_aes256"
        private const val PREFS_NAME = "watchtalk_encrypted_secrets"
        private const val TRANSFORMATION = "AES/GCM/NoPadding"
        private const val GCM_TAG_BITS = 128
    }
}
