package com.watchtalk.wear.call

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import com.watchtalk.wear.MainActivity
import com.watchtalk.wear.R
import com.watchtalk.wear.WatchTalkApplication
import com.watchtalk.wear.session.SessionController

/**
 * Keeps the microphone, CPU, and low-latency Wi-Fi radio awake while a WatchTalk call
 * is active, and surfaces an ongoing call notification with Mute and Hang Up controls.
 */
class CallForegroundService : Service() {
    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    override fun onCreate() {
        super.onCreate()
        ensureChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_TOGGLE_MUTE -> {
                (application as? WatchTalkApplication)?.container?.session?.toggleMute()
                return START_NOT_STICKY
            }
            ACTION_END_CALL -> {
                (application as? WatchTalkApplication)?.container?.session?.end()
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_STOP -> {
                releaseLocks()
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
                return START_NOT_STICKY
            }
        }

        val statusText = intent?.getStringExtra(EXTRA_STATUS) ?: "Voice call active"
        val isMuted = intent?.getBooleanExtra(EXTRA_MUTED, false) ?: false

        acquireLocksIfNeeded()
        val notification = buildNotification(statusText, isMuted)
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or
                        ServiceInfo.FOREGROUND_SERVICE_TYPE_PHONE_CALL,
                )
            } else {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE,
                )
            }
        } catch (_: Exception) {
            // In case phoneCall type is restricted without Telecom registration on an OEM build, fallback cleanly
            try {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE,
                )
            } catch (_: Exception) {}
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        releaseLocks()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun acquireLocksIfNeeded() {
        if (wakeLock == null) {
            val pm = getSystemService(PowerManager::class.java)
            wakeLock = pm?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "WatchTalk:ActiveCall")?.apply {
                setReferenceCounted(false)
                acquire(60 * 60 * 1000L) // Bounded at 1 hour safety limit
            }
        }
        if (wifiLock == null) {
            val wm = applicationContext.getSystemService(WifiManager::class.java)
            @Suppress("DEPRECATION")
            val lockMode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                WifiManager.WIFI_MODE_FULL_LOW_LATENCY
            } else {
                WifiManager.WIFI_MODE_FULL_HIGH_PERF
            }
            wifiLock = wm?.createWifiLock(lockMode, "WatchTalk:LowLatencyWifi")?.apply {
                setReferenceCounted(false)
                try {
                    acquire()
                } catch (_: Exception) {}
            }
        }
    }

    private fun releaseLocks() {
        try {
            if (wakeLock?.isHeld == true) wakeLock?.release()
        } catch (_: Exception) {}
        wakeLock = null

        try {
            if (wifiLock?.isHeld == true) wifiLock?.release()
        } catch (_: Exception) {}
        wifiLock = null
    }

    private fun ensureChannel() {
        val nm = getSystemService(NotificationManager::class.java) ?: return
        val channel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.notification_channel_call),
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "WatchTalk active voice conversation"
            setShowBadge(false)
        }
        nm.createNotificationChannel(channel)
    }

    private fun buildNotification(statusText: String, isMuted: Boolean): Notification {
        val openAppIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            },
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val muteIntent = PendingIntent.getService(
            this,
            1,
            Intent(this, CallForegroundService::class.java).setAction(ACTION_TOGGLE_MUTE),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val endIntent = PendingIntent.getService(
            this,
            2,
            Intent(this, CallForegroundService::class.java).setAction(ACTION_END_CALL),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_watchtalk)
            .setContentTitle(getString(R.string.app_name))
            .setContentText(if (isMuted) "$statusText · Muted" else statusText)
            .setContentIntent(openAppIntent)
            .setOngoing(true)
            .setCategory(NotificationCompat.CATEGORY_CALL)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .addAction(0, if (isMuted) "Unmute" else "Mute", muteIntent)
            .addAction(0, "End", endIntent)
            .build()
    }

    companion object {
        private const val CHANNEL_ID = "watchtalk_active_call"
        private const val NOTIFICATION_ID = 1001
        private const val ACTION_TOGGLE_MUTE = "com.watchtalk.wear.action.TOGGLE_MUTE"
        private const val ACTION_END_CALL = "com.watchtalk.wear.action.END_CALL"
        private const val ACTION_STOP = "com.watchtalk.wear.action.STOP"
        private const val EXTRA_STATUS = "status"
        private const val EXTRA_MUTED = "muted"

        fun syncWithPhase(context: Context, phase: SessionController.Phase, isMuted: Boolean) {
            val appCtx = context.applicationContext
            val statusText = when (phase) {
                SessionController.Phase.Starting -> "Starting…"
                SessionController.Phase.Connecting -> "Connecting…"
                is SessionController.Phase.Active -> when (phase.activity) {
                    SessionController.Activity.LISTENING -> "Listening"
                    SessionController.Activity.AGENT_SPEAKING -> "Agent speaking"
                    SessionController.Activity.RECONNECTING -> "Reconnecting…"
                }
                SessionController.Phase.Idle,
                SessionController.Phase.Ending,
                is SessionController.Phase.Failed -> null
            }

            try {
                if (statusText != null) {
                    val intent = Intent(appCtx, CallForegroundService::class.java)
                        .putExtra(EXTRA_STATUS, statusText)
                        .putExtra(EXTRA_MUTED, isMuted)
                    appCtx.startForegroundService(intent)
                } else {
                    appCtx.stopService(Intent(appCtx, CallForegroundService::class.java))
                }
            } catch (_: Exception) {}
        }
    }
}
