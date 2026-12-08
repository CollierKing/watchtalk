package com.watchtalk.wear.ui

import android.app.RemoteInput
import android.os.Bundle
import android.view.inputmethod.EditorInfo
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Check
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.wear.compose.foundation.lazy.ScalingLazyColumn
import androidx.wear.compose.foundation.lazy.items
import androidx.wear.compose.foundation.lazy.rememberScalingLazyListState
import androidx.wear.compose.material.ButtonDefaults
import androidx.wear.compose.material.Chip
import androidx.wear.compose.material.ChipDefaults
import androidx.wear.compose.material.CircularProgressIndicator
import androidx.wear.compose.material.CompactButton
import androidx.wear.compose.material.Icon
import androidx.wear.compose.material.ListHeader
import androidx.wear.compose.material.PositionIndicator
import androidx.wear.compose.material.RadioButton
import androidx.wear.compose.material.Scaffold
import androidx.wear.compose.material.SplitToggleChip
import androidx.wear.compose.material.Text
import androidx.wear.compose.material.TimeText
import androidx.wear.compose.material.ToggleChip
import androidx.wear.input.RemoteInputIntentHelper
import com.watchtalk.wear.BuildConfig
import com.watchtalk.wear.audio.WavPlayer
import com.watchtalk.wear.network.ApiRequestException
import com.watchtalk.wear.network.VoiceList
import com.watchtalk.wear.network.WatchTalkApiClient
import com.watchtalk.wear.protocol.VoiceOption
import com.watchtalk.wear.session.AcknowledgmentStore
import com.watchtalk.wear.settings.RouteDetails
import com.watchtalk.wear.settings.ServerConfigResult
import com.watchtalk.wear.settings.ServerConfiguration
import com.watchtalk.wear.settings.ServerRoute
import com.watchtalk.wear.settings.ServerSettings
import com.watchtalk.wear.settings.VoiceSettings
import kotlinx.coroutines.launch

@Composable
fun SettingsScreen(
    settings: ServerSettings,
    voices: VoiceSettings,
    onEditRoute: (ServerRoute) -> Unit,
    onOpenVoicePicker: () -> Unit,
    onOpenTierPicker: () -> Unit = {},
    onOpenPairWatch: () -> Unit = {},
) {
    val activeRoute by settings.activeRoute.collectAsState()
    val revision by settings.revision.collectAsState()
    val pairedUser by settings.pairedUser.collectAsState()
    val selectedVoiceId by voices.selectedVoiceId.collectAsState()
    val catalog by voices.catalog.collectAsState()
    val selectedTier by voices.selectedTier.collectAsState()
    val eluvixCaps by voices.eluvixCapabilities.collectAsState()
    val listState = rememberScalingLazyListState()

    val selectedVoiceName = remember(selectedVoiceId, catalog) {
        voices.selectedOption?.name ?: "Server default"
    }
    val selectedTierName = remember(selectedTier, eluvixCaps) {
        selectedTier?.let { VoiceSettings.tierDisplayName(it) }
            ?: eluvixCaps?.tier?.let { "Default (${VoiceSettings.tierDisplayName(it)})" }
            ?: "Server default"
    }

    Scaffold(
        timeText = { TimeText() },
        positionIndicator = { PositionIndicator(scalingLazyListState = listState) },
    ) {
        ScalingLazyColumn(
            modifier = Modifier.fillMaxSize(),
            state = listState,
        ) {
            item {
                ListHeader { Text("Pair Watch") }
            }
            item {
                Chip(
                    onClick = onOpenPairWatch,
                    colors = ChipDefaults.primaryChipColors(
                        backgroundColor = Color(0xFF0A84FF),
                        contentColor = Color.White,
                    ),
                    label = { Text("Pair with Code") },
                    secondaryLabel = {
                        Text(
                            text = pairedUser?.let { "Paired: @$it" } ?: "Enter 6-char VoxNexus code",
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                    },
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            item {
                ListHeader { Text("Route") }
            }
            items(ServerRoute.entries) { route ->
                ToggleChip(
                    checked = activeRoute == route,
                    onCheckedChange = { if (it) settings.setActiveRoute(route) },
                    label = { Text(route.title, maxLines = 1, overflow = TextOverflow.Ellipsis) },
                    toggleControl = { RadioButton(selected = activeRoute == route) },
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            item {
                ListHeader { Text("Servers") }
            }
            items(ServerRoute.entries) { route ->
                val configured = remember(route, revision) { settings.isConfigured(route) }
                Chip(
                    onClick = { onEditRoute(route) },
                    colors = ChipDefaults.secondaryChipColors(),
                    label = { Text(route.title, maxLines = 1, overflow = TextOverflow.Ellipsis) },
                    secondaryLabel = { Text(if (configured) "Set" else "Not set") },
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            item {
                ListHeader { Text("Agent") }
            }
            item {
                Chip(
                    onClick = onOpenVoicePicker,
                    colors = ChipDefaults.secondaryChipColors(),
                    label = { Text("Voice") },
                    secondaryLabel = { Text(selectedVoiceName, maxLines = 1, overflow = TextOverflow.Ellipsis) },
                    modifier = Modifier.fillMaxWidth(),
                )
            }
            item {
                Chip(
                    onClick = onOpenTierPicker,
                    colors = ChipDefaults.secondaryChipColors(),
                    label = { Text("Routing Tier") },
                    secondaryLabel = { Text(selectedTierName, maxLines = 1, overflow = TextOverflow.Ellipsis) },
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            item {
                ListHeader { Text("About") }
            }
            item {
                Text(
                    text = "Version ${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})",
                    fontSize = 12.sp,
                    color = Color(0xFF8E8E93),
                    textAlign = TextAlign.Center,
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(vertical = 6.dp),
                )
            }
        }
    }
}

@Composable
fun RouteEditorScreen(
    route: ServerRoute,
    settings: ServerSettings,
    onSaved: () -> Unit,
) {
    var details by remember(route) { mutableStateOf(settings.details(route)) }
    var validationError by remember { mutableStateOf<ServerConfiguration.LoadError?>(null) }
    var pendingField by remember { mutableStateOf<String?>(null) }
    val listState = rememberScalingLazyListState()

    val remoteInputLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.StartActivityForResult(),
    ) { result ->
        val data = result.data ?: return@rememberLauncherForActivityResult
        val results: Bundle = RemoteInput.getResultsFromIntent(data) ?: return@rememberLauncherForActivityResult
        val key = pendingField ?: return@rememberLauncherForActivityResult
        val entered = results.getCharSequence(key)?.toString()?.trim().orEmpty()
        details = when (key) {
            FIELD_URL -> details.copy(url = entered)
            FIELD_TOKEN -> details.copy(token = entered)
            FIELD_ACCESS_ID -> details.copy(accessClientId = entered)
            FIELD_ACCESS_SECRET -> details.copy(accessClientSecret = entered)
            else -> details
        }
        validationError = null
    }

    fun launchTextInput(fieldKey: String, label: String) {
        pendingField = fieldKey
        val extras = Bundle().apply {
            putBoolean("android.support.wearable.input.extra.DISALLOW_EMOJI", true)
            putInt("android.support.wearable.input.extra.INPUT_ACTION_TYPE", EditorInfo.IME_ACTION_DONE)
        }
        val remoteInput = RemoteInput.Builder(fieldKey)
            .setLabel(label)
            .setAllowFreeFormInput(true)
            .addExtras(extras)
            .build()
        val intent = RemoteInputIntentHelper.createActionRemoteInputIntent()
        RemoteInputIntentHelper.putTitleExtra(intent, label)
        RemoteInputIntentHelper.putRemoteInputsExtra(intent, listOf(remoteInput))
        remoteInputLauncher.launch(intent)
    }

    Scaffold(
        timeText = { TimeText() },
        positionIndicator = { PositionIndicator(scalingLazyListState = listState) },
    ) {
        ScalingLazyColumn(
            modifier = Modifier.fillMaxSize(),
            state = listState,
        ) {
            item {
                ListHeader { Text(route.title) }
            }
            item {
                Chip(
                    onClick = { launchTextInput(FIELD_URL, "Server URL (wss://...)") },
                    colors = ChipDefaults.secondaryChipColors(),
                    label = { Text("Server URL") },
                    secondaryLabel = {
                        Text(
                            text = details.url.ifBlank { "Tap to enter" },
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                    },
                    modifier = Modifier.fillMaxWidth(),
                )
            }
            item {
                Chip(
                    onClick = { launchTextInput(FIELD_TOKEN, "Bearer Token") },
                    colors = ChipDefaults.secondaryChipColors(),
                    label = { Text("Token") },
                    secondaryLabel = {
                        Text(if (details.token.isBlank()) "Tap to enter" else "••••••••")
                    },
                    modifier = Modifier.fillMaxWidth(),
                )
            }
            if (route.usesAccess) {
                item {
                    Chip(
                        onClick = { launchTextInput(FIELD_ACCESS_ID, "Access client ID") },
                        colors = ChipDefaults.secondaryChipColors(),
                        label = { Text("Access client ID") },
                        secondaryLabel = {
                            Text(if (details.accessClientId.isBlank()) "Optional" else "••••••••")
                        },
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
                item {
                    Chip(
                        onClick = { launchTextInput(FIELD_ACCESS_SECRET, "Access client secret") },
                        colors = ChipDefaults.secondaryChipColors(),
                        label = { Text("Access client secret") },
                        secondaryLabel = {
                            Text(if (details.accessClientSecret.isBlank()) "Optional" else "••••••••")
                        },
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }

            if (validationError != null) {
                item {
                    Text(
                        text = validationError!!.message,
                        color = Color(0xFFFF3B30),
                        fontSize = 12.sp,
                        textAlign = TextAlign.Center,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 8.dp, vertical = 4.dp),
                    )
                }
            }

            item {
                Chip(
                    onClick = {
                        val err = settings.save(details, route)
                        validationError = err
                        if (err == null) onSaved()
                    },
                    colors = ChipDefaults.primaryChipColors(
                        backgroundColor = Color(0xFF34C759),
                        contentColor = Color.Black,
                    ),
                    icon = {
                        Icon(
                            imageVector = Icons.Default.Check,
                            contentDescription = null,
                            tint = Color.Black,
                        )
                    },
                    label = { Text("Save", color = Color.Black) },
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            if (!details.isEmpty) {
                item {
                    Chip(
                        onClick = {
                            details = RouteDetails()
                            settings.save(RouteDetails(), route)
                            onSaved()
                        },
                        colors = ChipDefaults.secondaryChipColors(),
                        label = { Text("Clear route") },
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
        }
    }
}

private const val FIELD_URL = "server_url"
private const val FIELD_TOKEN = "server_token"
private const val FIELD_ACCESS_ID = "access_client_id"
private const val FIELD_ACCESS_SECRET = "access_client_secret"

@Composable
fun VoicePickerScreen(
    settings: ServerSettings,
    voices: VoiceSettings,
    api: WatchTalkApiClient,
    acknowledgments: AcknowledgmentStore,
    previewPlayer: WavPlayer,
) {
    val selectedVoiceId by voices.selectedVoiceId.collectAsState()
    val cachedCatalog by voices.catalog.collectAsState()
    var isLoading by remember { mutableStateOf(false) }
    var supportsSamples by remember { mutableStateOf(false) }
    var statusMessage by remember { mutableStateOf<String?>(null) }
    var loadingSampleId by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()
    val listState = rememberScalingLazyListState()

    DisposableEffect(Unit) {
        onDispose { previewPlayer.stop() }
    }

    LaunchedEffect(Unit) {
        val server = (settings.configuration() as? ServerConfigResult.Success)?.config ?: run {
            statusMessage = "Server not configured"
            return@LaunchedEffect
        }
        isLoading = true
        statusMessage = null
        try {
            val list: VoiceList = api.voices(server)
            supportsSamples = list.samples
            list.catalog?.let { voices.updateCatalog(it) }
            voices.updateEluvix(list.eluvix)
            if (list.voices.isEmpty()) {
                statusMessage = "Server offers no voice selection"
            }
        } catch (e: ApiRequestException) {
            statusMessage = e.userMessage(loadingList = true)
        } catch (_: Exception) {
            statusMessage = "Server unreachable"
        } finally {
            isLoading = false
        }
    }

    val offeredVoices: List<VoiceOption> = cachedCatalog?.voices.orEmpty()
    val defaultSubtitle = cachedCatalog?.let { cat ->
        cat.voices.firstOrNull { it.id == cat.current }?.name
    }

    fun chooseVoice(voiceId: String?) {
        voices.selectVoice(voiceId)
        val server = (settings.configuration() as? ServerConfigResult.Success)?.config ?: return
        scope.launch {
            acknowledgments.refresh(api, server, voices.effectiveVoiceId())
        }
    }

    fun playSample(voiceId: String) {
        val server = (settings.configuration() as? ServerConfigResult.Success)?.config ?: return
        loadingSampleId = voiceId
        scope.launch {
            try {
                val wav = api.voiceSample(voiceId, server)
                previewPlayer.play(wav)
            } catch (e: ApiRequestException) {
                statusMessage = e.userMessage(loadingList = false)
            } finally {
                loadingSampleId = null
            }
        }
    }

    Scaffold(
        timeText = { TimeText() },
        positionIndicator = { PositionIndicator(scalingLazyListState = listState) },
    ) {
        ScalingLazyColumn(
            modifier = Modifier.fillMaxSize(),
            state = listState,
        ) {
            item {
                ListHeader { Text("Voice") }
            }

            if (isLoading) {
                item {
                    Row(
                        horizontalArrangement = Arrangement.Center,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(vertical = 8.dp),
                    ) {
                        CircularProgressIndicator(modifier = Modifier.size(20.dp), strokeWidth = 2.dp)
                    }
                }
            }

            if (statusMessage != null) {
                item {
                    Text(
                        text = statusMessage!!,
                        color = Color(0xFF8E8E93),
                        fontSize = 12.sp,
                        textAlign = TextAlign.Center,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 8.dp, vertical = 4.dp),
                    )
                }
            }

            item {
                ToggleChip(
                    checked = selectedVoiceId == null,
                    onCheckedChange = { if (it) chooseVoice(null) },
                    label = { Text("Server default") },
                    secondaryLabel = defaultSubtitle?.let { name -> { Text(name) } },
                    toggleControl = { RadioButton(selected = selectedVoiceId == null) },
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            items(offeredVoices) { option ->
                if (supportsSamples) {
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(4.dp),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        SplitToggleChip(
                            checked = selectedVoiceId == option.id,
                            onCheckedChange = { chooseVoice(option.id) },
                            onClick = { chooseVoice(option.id) },
                            label = { Text(option.name, maxLines = 1, overflow = TextOverflow.Ellipsis) },
                            toggleControl = { RadioButton(selected = selectedVoiceId == option.id) },
                            modifier = Modifier.weight(1f),
                        )
                        CompactButton(
                            onClick = { playSample(option.id) },
                            colors = ButtonDefaults.secondaryButtonColors(),
                        ) {
                            if (loadingSampleId == option.id) {
                                CircularProgressIndicator(modifier = Modifier.size(14.dp), strokeWidth = 2.dp)
                            } else {
                                Icon(
                                    imageVector = Icons.Default.PlayArrow,
                                    contentDescription = "Preview ${option.name}",
                                    modifier = Modifier.size(16.dp),
                                )
                            }
                        }
                    }
                } else {
                    ToggleChip(
                        checked = selectedVoiceId == option.id,
                        onCheckedChange = { if (it) chooseVoice(option.id) },
                        label = { Text(option.name, maxLines = 1, overflow = TextOverflow.Ellipsis) },
                        toggleControl = { RadioButton(selected = selectedVoiceId == option.id) },
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
        }
    }
}

@Composable
fun TierPickerScreen(
    settings: ServerSettings,
    voices: VoiceSettings,
    api: WatchTalkApiClient,
) {
    val selectedTier by voices.selectedTier.collectAsState()
    val eluvixCaps by voices.eluvixCapabilities.collectAsState()
    var statusMessage by remember { mutableStateOf<String?>(null) }
    val listState = rememberScalingLazyListState()

    LaunchedEffect(Unit) {
        val server = (settings.configuration() as? ServerConfigResult.Success)?.config ?: return@LaunchedEffect
        try {
            val list = api.voices(server)
            list.catalog?.let { voices.updateCatalog(it) }
            voices.updateEluvix(list.eluvix)
            if (list.eluvix != null && !list.eluvix.enabled) {
                statusMessage = "Eluvix gateway not enabled on active profile"
            }
        } catch (e: ApiRequestException) {
            statusMessage = e.userMessage(loadingList = true)
        } catch (_: Exception) {
            statusMessage = "Server unreachable"
        }
    }

    val offeredTiers = eluvixCaps?.tiers?.takeIf { it.isNotEmpty() } ?: VoiceSettings.DEFAULT_TIERS
    val defaultSubtitle = eluvixCaps?.tier?.let { VoiceSettings.tierDisplayName(it) }

    Scaffold(
        timeText = { TimeText() },
        positionIndicator = { PositionIndicator(scalingLazyListState = listState) },
    ) {
        ScalingLazyColumn(
            modifier = Modifier.fillMaxSize(),
            state = listState,
        ) {
            item {
                ListHeader { Text("Routing Tier") }
            }

            if (statusMessage != null) {
                item {
                    Text(
                        text = statusMessage!!,
                        color = Color(0xFF8E8E93),
                        fontSize = 11.sp,
                        textAlign = TextAlign.Center,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 8.dp, vertical = 4.dp),
                    )
                }
            }

            item {
                ToggleChip(
                    checked = selectedTier == null,
                    onCheckedChange = { if (it) voices.selectTier(null) },
                    label = { Text("Server default") },
                    secondaryLabel = defaultSubtitle?.let { name -> { Text(name) } },
                    toggleControl = { RadioButton(selected = selectedTier == null) },
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            items(offeredTiers) { tierId ->
                ToggleChip(
                    checked = selectedTier == tierId,
                    onCheckedChange = { if (it) voices.selectTier(tierId) },
                    label = {
                        Text(
                            text = VoiceSettings.tierDisplayName(tierId),
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                    },
                    secondaryLabel = {
                        Text(
                            text = tierId,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                    },
                    toggleControl = { RadioButton(selected = selectedTier == tierId) },
                    modifier = Modifier.fillMaxWidth(),
                )
            }
        }
    }
}

@Composable
fun PairWatchScreen(
    settings: ServerSettings,
    api: WatchTalkApiClient,
    onPaired: () -> Unit,
) {
    var gateway by remember { mutableStateOf(settings.gatewayHost.value.ifBlank { "watch.axonwall.com" }) }
    var code by remember { mutableStateOf("") }
    var pairing by remember { mutableStateOf(false) }
    var errorMessage by remember { mutableStateOf<String?>(null) }
    var pendingField by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()
    val listState = rememberScalingLazyListState()

    val remoteInputLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.StartActivityForResult(),
    ) { result ->
        val data = result.data ?: return@rememberLauncherForActivityResult
        val results: Bundle = RemoteInput.getResultsFromIntent(data) ?: return@rememberLauncherForActivityResult
        val key = pendingField ?: return@rememberLauncherForActivityResult
        val entered = results.getCharSequence(key)?.toString()?.trim().orEmpty()
        when (key) {
            FIELD_PAIR_GATEWAY -> gateway = entered
            FIELD_PAIR_CODE -> code = entered.uppercase()
        }
        errorMessage = null
    }

    fun launchInput(fieldKey: String, label: String) {
        pendingField = fieldKey
        val extras = Bundle().apply {
            putBoolean("android.support.wearable.input.extra.DISALLOW_EMOJI", true)
            putInt("android.support.wearable.input.extra.INPUT_ACTION_TYPE", EditorInfo.IME_ACTION_DONE)
        }
        val remoteInput = RemoteInput.Builder(fieldKey)
            .setLabel(label)
            .setAllowFreeFormInput(true)
            .addExtras(extras)
            .build()
        val intent = RemoteInputIntentHelper.createActionRemoteInputIntent()
        RemoteInputIntentHelper.putTitleExtra(intent, label)
        RemoteInputIntentHelper.putRemoteInputsExtra(intent, listOf(remoteInput))
        remoteInputLauncher.launch(intent)
    }

    Scaffold(
        timeText = { TimeText() },
        positionIndicator = { PositionIndicator(scalingLazyListState = listState) },
    ) {
        ScalingLazyColumn(
            modifier = Modifier.fillMaxSize(),
            state = listState,
        ) {
            item {
                ListHeader { Text("Pair Watch") }
            }
            item {
                Chip(
                    onClick = { launchInput(FIELD_PAIR_GATEWAY, "Gateway (watch.example.com)") },
                    colors = ChipDefaults.secondaryChipColors(),
                    label = { Text("Gateway") },
                    secondaryLabel = {
                        Text(
                            text = gateway.ifBlank { "watch.example.com" },
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                    },
                    modifier = Modifier.fillMaxWidth(),
                )
            }
            item {
                Chip(
                    onClick = { launchInput(FIELD_PAIR_CODE, "6-char Pairing Code") },
                    colors = ChipDefaults.secondaryChipColors(),
                    label = { Text("Code") },
                    secondaryLabel = {
                        Text(
                            text = code.ifBlank { "XXX-XXX" },
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                    },
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            if (errorMessage != null) {
                item {
                    Text(
                        text = errorMessage!!,
                        color = Color(0xFFFF3B30),
                        fontSize = 11.sp,
                        textAlign = TextAlign.Center,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 8.dp, vertical = 4.dp),
                    )
                }
            }

            item {
                Chip(
                    enabled = !pairing,
                    onClick = {
                        if (gateway.isBlank() || code.isBlank()) {
                            errorMessage = "Enter gateway and code"
                            return@Chip
                        }
                        pairing = true
                        errorMessage = null
                        scope.launch {
                            try {
                                val resp = api.redeemPairing(
                                    gatewayHostOrUrl = gateway,
                                    code = code,
                                    deviceModel = android.os.Build.MODEL ?: "Wear OS Watch",
                                )
                                val err = settings.applyPairing(resp, gateway)
                                if (err != null) {
                                    errorMessage = err.message
                                } else {
                                    onPaired()
                                }
                            } catch (e: ApiRequestException) {
                                errorMessage = e.userMessage(loadingList = false)
                            } catch (_: Exception) {
                                errorMessage = "Pairing failed"
                            } finally {
                                pairing = false
                            }
                        }
                    },
                    colors = ChipDefaults.primaryChipColors(
                        backgroundColor = Color(0xFF34C759),
                        contentColor = Color.Black,
                    ),
                    icon = {
                        if (pairing) {
                            CircularProgressIndicator(modifier = Modifier.size(16.dp), strokeWidth = 2.dp)
                        } else {
                            Icon(
                                imageVector = Icons.Default.Check,
                                contentDescription = null,
                                tint = Color.Black,
                            )
                        }
                    },
                    label = { Text(if (pairing) "Pairing…" else "Pair Watch", color = Color.Black) },
                    modifier = Modifier.fillMaxWidth(),
                )
            }
        }
    }
}

private const val FIELD_PAIR_GATEWAY = "pair_gateway"
private const val FIELD_PAIR_CODE = "pair_code"
