package com.watchtalk.wear

import android.os.Bundle
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.watchtalk.wear.session.SessionController
import com.watchtalk.wear.ui.WatchTalkWearApp
import kotlinx.coroutines.launch

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val appContainer = (application as WatchTalkApplication).container

        // Keep the watch display responsive during active conversations while allowing normal sleep when idle.
        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                appContainer.session.phase.collect { phase ->
                    val keepAwake = phase != SessionController.Phase.Idle &&
                        phase !is SessionController.Phase.Failed
                    if (keepAwake) {
                        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                    } else {
                        window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                    }
                }
            }
        }

        setContent {
            WatchTalkWearApp(container = appContainer)
        }
    }
}
