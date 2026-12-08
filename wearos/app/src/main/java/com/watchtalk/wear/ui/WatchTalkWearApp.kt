package com.watchtalk.wear.ui

import android.Manifest
import android.content.pm.PackageManager
import android.os.Build
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.wear.compose.material.MaterialTheme
import androidx.wear.compose.material.Scaffold
import androidx.wear.compose.material.TimeText
import androidx.wear.compose.material.Vignette
import androidx.wear.compose.material.VignettePosition
import androidx.wear.compose.navigation.SwipeDismissableNavHost
import androidx.wear.compose.navigation.composable
import androidx.wear.compose.navigation.rememberSwipeDismissableNavController
import com.watchtalk.wear.AppContainer
import com.watchtalk.wear.session.SessionController
import com.watchtalk.wear.settings.ServerRoute

@Composable
fun WatchTalkWearApp(container: AppContainer) {
    MaterialTheme {
        val navController = rememberSwipeDismissableNavController()
        val phase by container.session.phase.collectAsState()
        val isMuted by container.session.isMuted.collectAsState()
        val transcript by container.session.transcript.collectAsState()
        val routeInfo by container.session.routeInfo.collectAsState()
        val voicemails by container.voicemails.voicemails.collectAsState()
        val serverStatus by container.serverStatus.status.collectAsState()
        val activeRoute by container.settings.activeRoute.collectAsState()
        val settingsRevision by container.settings.revision.collectAsState()

        val context = LocalContext.current
        val lifecycleOwner = LocalLifecycleOwner.current
        var isResumed by remember { mutableStateOf(true) }
        var pendingVoicemailCallbackId by remember { mutableStateOf<String?>(null) }

        DisposableEffect(lifecycleOwner) {
            val observer = LifecycleEventObserver { _, event ->
                isResumed = event == Lifecycle.Event.ON_RESUME ||
                    lifecycleOwner.lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED)
            }
            lifecycleOwner.lifecycle.addObserver(observer)
            onDispose {
                lifecycleOwner.lifecycle.removeObserver(observer)
                container.serverStatus.stopMonitoring()
            }
        }

        val canMonitor = (phase == SessionController.Phase.Idle || phase is SessionController.Phase.Failed) && isResumed
        LaunchedEffect(canMonitor, activeRoute, settingsRevision) {
            if (canMonitor) {
                container.serverStatus.startMonitoring()
            } else {
                container.serverStatus.stopMonitoring()
            }
        }

        // If a call begins while navigating sub-screens, return to the main CallScreen immediately.
        LaunchedEffect(phase) {
            val inCall = phase != SessionController.Phase.Idle && phase !is SessionController.Phase.Failed
            if (inCall && navController.currentDestination?.route != ROUTE_CALL) {
                navController.popBackStack(ROUTE_CALL, inclusive = false)
            }
        }

        val notificationPermLauncher = rememberLauncherForActivityResult(
            contract = ActivityResultContracts.RequestPermission(),
        ) { }

        val micPermLauncher = rememberLauncherForActivityResult(
            contract = ActivityResultContracts.RequestPermission(),
        ) { granted ->
            val callbackId = pendingVoicemailCallbackId
            pendingVoicemailCallbackId = null
            if (granted) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
                    ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) !=
                    PackageManager.PERMISSION_GRANTED
                ) {
                    notificationPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
                }
                if (callbackId != null) {
                    container.session.callBack(callbackId)
                } else {
                    container.session.start()
                }
            } else {
                container.session.reportMissingMicPermission()
            }
        }

        fun startWithMicCheck(voicemailCallbackId: String? = null) {
            val hasMic = ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.RECORD_AUDIO,
            ) == PackageManager.PERMISSION_GRANTED
            if (hasMic) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
                    ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) !=
                    PackageManager.PERMISSION_GRANTED
                ) {
                    notificationPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
                }
                if (voicemailCallbackId != null) {
                    container.session.callBack(voicemailCallbackId)
                } else {
                    container.session.start()
                }
            } else {
                pendingVoicemailCallbackId = voicemailCallbackId
                micPermLauncher.launch(Manifest.permission.RECORD_AUDIO)
            }
        }

        SwipeDismissableNavHost(
            navController = navController,
            startDestination = ROUTE_CALL,
        ) {
            composable(ROUTE_CALL) {
                Scaffold(
                    timeText = { TimeText() },
                    vignette = { Vignette(vignettePosition = VignettePosition.TopAndBottom) },
                ) {
                    CallScreen(
                        phase = phase,
                        isMuted = isMuted,
                        transcript = transcript,
                        routeInfo = routeInfo,
                        voicemailCount = voicemails.size,
                        serverStatus = serverStatus,
                        onStart = { startWithMicCheck(null) },
                        onEnd = { container.session.end() },
                        onToggleMute = { container.session.toggleMute() },
                        onOpenSettings = { navController.navigate(ROUTE_SETTINGS) },
                        onOpenVoicemails = {
                            if (voicemails.size == 1) {
                                navController.navigate("voicemail/${voicemails.first().id}")
                            } else {
                                navController.navigate(ROUTE_VOICEMAIL_LIST)
                            }
                        },
                    )
                }
            }

            composable(ROUTE_SETTINGS) {
                SettingsScreen(
                    settings = container.settings,
                    voices = container.voices,
                    onEditRoute = { route -> navController.navigate("route/${route.id}") },
                    onOpenVoicePicker = { navController.navigate(ROUTE_VOICE_PICKER) },
                    onOpenTierPicker = { navController.navigate(ROUTE_TIER_PICKER) },
                    onOpenPairWatch = { navController.navigate(ROUTE_PAIR_WATCH) },
                )
            }

            composable(ROUTE_PAIR_WATCH) {
                PairWatchScreen(
                    settings = container.settings,
                    api = container.api,
                    onPaired = { navController.popBackStack() },
                )
            }

            composable(ROUTE_TIER_PICKER) {
                TierPickerScreen(
                    settings = container.settings,
                    voices = container.voices,
                    api = container.api,
                )
            }

            composable("route/{routeId}") { entry ->
                val route = ServerRoute.fromId(entry.arguments?.getString("routeId"))
                RouteEditorScreen(
                    route = route,
                    settings = container.settings,
                    onSaved = { navController.popBackStack() },
                )
            }

            composable(ROUTE_VOICE_PICKER) {
                VoicePickerScreen(
                    settings = container.settings,
                    voices = container.voices,
                    api = container.api,
                    acknowledgments = container.acknowledgments,
                    previewPlayer = container.previewPlayer,
                )
            }

            composable(ROUTE_VOICEMAIL_LIST) {
                VoicemailListScreen(
                    controller = container.voicemails,
                    onSelectVoicemail = { id -> navController.navigate("voicemail/$id") },
                )
            }

            composable("voicemail/{voicemailId}") { entry ->
                val vmId = entry.arguments?.getString("voicemailId").orEmpty()
                VoicemailDetailScreen(
                    voicemailId = vmId,
                    controller = container.voicemails,
                    onCallBack = { callbackId ->
                        navController.popBackStack(ROUTE_CALL, inclusive = false)
                        startWithMicCheck(callbackId)
                    },
                    onDeleted = {
                        navController.popBackStack()
                    },
                )
            }
        }
    }
}

private const val ROUTE_CALL = "call"
private const val ROUTE_SETTINGS = "settings"
private const val ROUTE_VOICE_PICKER = "voice_picker"
private const val ROUTE_TIER_PICKER = "tier_picker"
private const val ROUTE_PAIR_WATCH = "pair_watch"
private const val ROUTE_VOICEMAIL_LIST = "voicemail_list"
