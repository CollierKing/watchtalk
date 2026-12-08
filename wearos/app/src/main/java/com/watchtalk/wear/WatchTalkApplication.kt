package com.watchtalk.wear

import android.Manifest
import android.app.Application
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.content.ContextCompat
import com.watchtalk.wear.audio.AndroidCallAudioEngine
import com.watchtalk.wear.audio.WavPlayer
import com.watchtalk.wear.call.CallForegroundService
import com.watchtalk.wear.network.OkHttpAgentSocket
import com.watchtalk.wear.network.OkHttpWatchTalkApi
import com.watchtalk.wear.protocol.ClientInfo
import com.watchtalk.wear.session.AcknowledgmentStore
import com.watchtalk.wear.session.ServerStatusController
import com.watchtalk.wear.session.SessionController
import com.watchtalk.wear.session.VoicemailController
import com.watchtalk.wear.settings.BuildPrefillValues
import com.watchtalk.wear.settings.KeystoreSecretStore
import com.watchtalk.wear.settings.ServerSettings
import com.watchtalk.wear.settings.SharedPreferencesStore
import com.watchtalk.wear.settings.VoiceSettings
import java.io.File
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob

class AppContainer(context: Context) {
    private val appContext = context.applicationContext
    val appScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)

    val prefs = SharedPreferencesStore(appContext)
    val secrets = KeystoreSecretStore(appContext)
    val settings = ServerSettings(prefs, secrets).apply {
        importBuildValuesIfNeeded(
            BuildPrefillValues(
                serverUrl = BuildConfig.PREFILL_SERVER_URL,
                serverToken = BuildConfig.PREFILL_SERVER_TOKEN,
                tunnelUrl = BuildConfig.PREFILL_TUNNEL_URL,
                accessClientId = BuildConfig.PREFILL_ACCESS_CLIENT_ID,
                accessClientSecret = BuildConfig.PREFILL_ACCESS_CLIENT_SECRET,
            )
        )
    }

    val voices = VoiceSettings(prefs)
    val api = OkHttpWatchTalkApi()
    val acknowledgments = AcknowledgmentStore(File(appContext.cacheDir, "acknowledgments"))
    val previewPlayer = WavPlayer()

    val clientInfo = ClientInfo(
        app = "WatchTalk",
        appVersion = BuildConfig.VERSION_NAME,
        platform = "wearOS",
        osVersion = Build.VERSION.RELEASE ?: Build.VERSION.SDK_INT.toString(),
        deviceModel = listOfNotNull(Build.MANUFACTURER, Build.MODEL)
            .joinToString(" ")
            .trim()
            .ifEmpty { "Wear OS Watch" },
    )

    val voicemails = VoicemailController(
        scope = appScope,
        api = api,
        configurationProvider = { settings.configuration() },
    )

    val session: SessionController = SessionController(
        scope = appScope,
        socket = OkHttpAgentSocket(appContext),
        audio = AndroidCallAudioEngine(appContext),
        api = api,
        clientInfo = clientInfo,
        voices = voices,
        acknowledgments = acknowledgments,
        configurationProvider = { settings.configuration() },
        hasMicPermission = {
            ContextCompat.checkSelfPermission(appContext, Manifest.permission.RECORD_AUDIO) ==
                PackageManager.PERMISSION_GRANTED
        },
        onCallServiceState = { phase, isMuted ->
            CallForegroundService.syncWithPhase(appContext, phase, isMuted)
            if (phase == SessionController.Phase.Idle) {
                voicemails.refresh()
            }
        },
    )

    val serverStatus = ServerStatusController(
        scope = appScope,
        api = api,
        voices = voices,
        acknowledgments = acknowledgments,
        configurationProvider = { settings.configuration() },
        onServerLive = {
            session.clearTransientServerFailure()
            voicemails.refresh()
        },
    )
}

class WatchTalkApplication : Application() {
    lateinit var container: AppContainer
        private set

    override fun onCreate() {
        super.onCreate()
        container = AppContainer(this)
    }
}
