package com.watchtalk.wear.ui

import android.text.format.DateUtils
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Call
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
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
import androidx.wear.compose.material.Button
import androidx.wear.compose.material.ButtonDefaults
import androidx.wear.compose.material.Chip
import androidx.wear.compose.material.ChipDefaults
import androidx.wear.compose.material.CircularProgressIndicator
import androidx.wear.compose.material.CompactButton
import androidx.wear.compose.material.Icon
import androidx.wear.compose.material.ListHeader
import androidx.wear.compose.material.PositionIndicator
import androidx.wear.compose.material.Scaffold
import androidx.wear.compose.material.Text
import androidx.wear.compose.material.TimeText
import com.watchtalk.wear.network.Voicemail
import com.watchtalk.wear.session.VoicemailController
import kotlin.math.roundToInt

@Composable
fun VoicemailListScreen(
    controller: VoicemailController,
    onSelectVoicemail: (String) -> Unit,
) {
    val voicemails by controller.voicemails.collectAsState()
    val listState = rememberScalingLazyListState()

    Scaffold(
        timeText = { TimeText() },
        positionIndicator = { PositionIndicator(scalingLazyListState = listState) },
    ) {
        ScalingLazyColumn(
            modifier = Modifier.fillMaxSize(),
            state = listState,
        ) {
            item {
                ListHeader { Text("Voicemails") }
            }
            if (voicemails.isEmpty()) {
                item {
                    Text(
                        text = "No voicemails",
                        color = Color(0xFF8E8E93),
                        textAlign = TextAlign.Center,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            } else {
                items(voicemails) { vm ->
                    Chip(
                        onClick = { onSelectVoicemail(vm.id) },
                        colors = ChipDefaults.secondaryChipColors(),
                        label = {
                            Text(
                                text = vm.transcript.ifBlank { "Voicemail" },
                                maxLines = 2,
                                overflow = TextOverflow.Ellipsis,
                            )
                        },
                        secondaryLabel = formatRelativeTime(vm)?.let { rel ->
                            { Text(rel, maxLines = 1) }
                        },
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
        }
    }
}

@Composable
fun VoicemailDetailScreen(
    voicemailId: String,
    controller: VoicemailController,
    onCallBack: (String) -> Unit,
    onDeleted: () -> Unit,
) {
    val voicemails by controller.voicemails.collectAsState()
    val isLoadingAudio by controller.isLoadingAudio.collectAsState()
    val errorMessage by controller.errorMessage.collectAsState()
    val isPlaying by controller.player.isPlaying.collectAsState()
    val progress by controller.player.progress.collectAsState()
    val listState = rememberScalingLazyListState()

    val vm = voicemails.firstOrNull { it.id == voicemailId } ?: voicemails.firstOrNull()

    LaunchedEffect(voicemailId) {
        controller.selectAndPlay(voicemailId)
    }

    DisposableEffect(Unit) {
        onDispose { controller.stopPlayback() }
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
                ListHeader { Text("Voicemail") }
            }

            if (vm == null) {
                item {
                    Text(
                        text = "No voicemail",
                        color = Color(0xFF8E8E93),
                        textAlign = TextAlign.Center,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            } else {
                if (vm.hasAudio) {
                    item {
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            if (isLoadingAudio) {
                                CircularProgressIndicator(modifier = Modifier.size(24.dp), strokeWidth = 2.dp)
                            } else {
                                CompactButton(
                                    onClick = { controller.player.togglePause() },
                                    colors = ButtonDefaults.secondaryButtonColors(),
                                ) {
                                    if (isPlaying) {
                                        Text("||", fontSize = 11.sp)
                                    } else {
                                        Icon(
                                            imageVector = Icons.Default.PlayArrow,
                                            contentDescription = "Play",
                                            modifier = Modifier.size(16.dp),
                                        )
                                    }
                                }
                            }
                            val pct = (progress * 100).roundToInt()
                            val durText = vm.durationSeconds?.let { formatMinutesSeconds(it) }
                            Text(
                                text = if (durText != null) "$pct% · $durText" else "$pct%",
                                fontSize = 11.sp,
                                color = Color(0xFF8E8E93),
                            )
                        }
                    }
                }

                formatRelativeTime(vm)?.let { rel ->
                    item {
                        Text(
                            text = rel,
                            fontSize = 11.sp,
                            color = Color(0xFF8E8E93),
                            modifier = Modifier.fillMaxWidth(),
                        )
                    }
                }

                item {
                    Text(
                        text = vm.transcript,
                        fontSize = 13.sp,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(vertical = 4.dp),
                    )
                }

                if (!errorMessage.isNullOrBlank()) {
                    item {
                        Text(
                            text = errorMessage!!,
                            color = Color(0xFFFF3B30),
                            fontSize = 11.sp,
                            textAlign = TextAlign.Center,
                            modifier = Modifier.fillMaxWidth(),
                        )
                    }
                }

                item {
                    Row(
                        horizontalArrangement = Arrangement.spacedBy(16.dp, Alignment.CenterHorizontally),
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(top = 6.dp),
                    ) {
                        Button(
                            onClick = { controller.deleteCurrent(onDeleted) },
                            colors = ButtonDefaults.secondaryButtonColors(),
                            modifier = Modifier.size(44.dp),
                        ) {
                            Icon(
                                imageVector = Icons.Default.Delete,
                                contentDescription = "Delete voicemail",
                                tint = Color(0xFFFF3B30),
                            )
                        }
                        Button(
                            onClick = {
                                controller.stopPlayback()
                                onCallBack(vm.id)
                            },
                            colors = ButtonDefaults.primaryButtonColors(
                                backgroundColor = Color(0xFF34C759),
                                contentColor = Color.Black,
                            ),
                            modifier = Modifier.size(44.dp),
                        ) {
                            Icon(
                                imageVector = Icons.Default.Call,
                                contentDescription = "Call back",
                                tint = Color.Black,
                            )
                        }
                    }
                }
            }
        }
    }
}

private fun formatRelativeTime(vm: Voicemail): String? {
    val instant = vm.createdAt ?: return null
    return DateUtils.getRelativeTimeSpanString(
        instant.toEpochMilli(),
        System.currentTimeMillis(),
        DateUtils.MINUTE_IN_MILLIS,
        DateUtils.FORMAT_ABBREV_RELATIVE,
    ).toString()
}

private fun formatMinutesSeconds(seconds: Double): String {
    val total = seconds.roundToInt().coerceAtLeast(0)
    val m = total / 60
    val s = total % 60
    return "%d:%02d".format(m, s)
}
