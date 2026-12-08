package com.watchtalk.wear.complication

import android.app.PendingIntent
import android.content.Intent
import android.graphics.drawable.Icon
import androidx.wear.watchface.complications.data.ComplicationData
import androidx.wear.watchface.complications.data.ComplicationType
import androidx.wear.watchface.complications.data.MonochromaticImage
import androidx.wear.watchface.complications.data.MonochromaticImageComplicationData
import androidx.wear.watchface.complications.data.PlainComplicationText
import androidx.wear.watchface.complications.data.ShortTextComplicationData
import androidx.wear.watchface.complications.data.SmallImage
import androidx.wear.watchface.complications.data.SmallImageComplicationData
import androidx.wear.watchface.complications.data.SmallImageType
import androidx.wear.watchface.complications.datasource.ComplicationRequest
import androidx.wear.watchface.complications.datasource.SuspendingComplicationDataSourceService
import com.watchtalk.wear.MainActivity
import com.watchtalk.wear.R

/**
 * Watch-face complication that opens WatchTalk on its Start screen without
 * auto-starting a call (SPEC §4.6).
 */
class WatchTalkComplicationService : SuspendingComplicationDataSourceService() {

    override fun getPreviewData(type: ComplicationType): ComplicationData? =
        buildComplicationData(type, tapIntent = null)

    override suspend fun onComplicationRequest(request: ComplicationRequest): ComplicationData? {
        val openIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
            },
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        return buildComplicationData(request.complicationType, openIntent)
    }

    private fun buildComplicationData(
        type: ComplicationType,
        tapIntent: PendingIntent?,
    ): ComplicationData? {
        val icon = Icon.createWithResource(this, R.drawable.ic_watchtalk)
        val monoImage = MonochromaticImage.Builder(icon).build()
        val description = PlainComplicationText.Builder(getString(R.string.app_name)).build()

        return when (type) {
            ComplicationType.SHORT_TEXT -> ShortTextComplicationData.Builder(
                text = PlainComplicationText.Builder("Talk").build(),
                contentDescription = description,
            )
                .setMonochromaticImage(monoImage)
                .setTapAction(tapIntent)
                .build()

            ComplicationType.MONOCHROMATIC_IMAGE -> MonochromaticImageComplicationData.Builder(
                monochromaticImage = monoImage,
                contentDescription = description,
            )
                .setTapAction(tapIntent)
                .build()

            ComplicationType.SMALL_IMAGE -> SmallImageComplicationData.Builder(
                smallImage = SmallImage.Builder(icon, SmallImageType.ICON).build(),
                contentDescription = description,
            )
                .setTapAction(tapIntent)
                .build()

            else -> null
        }
    }
}
