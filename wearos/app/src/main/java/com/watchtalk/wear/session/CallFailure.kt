package com.watchtalk.wear.session

enum class CallFailure(val message: String) {
    NOT_CONFIGURED("Server not configured"),
    MIC_PERMISSION_REQUIRED("Microphone permission needed"),
    AUDIO_UNAVAILABLE("Audio unavailable"),
    SERVER_UNREACHABLE("Server unreachable"),
    TOKEN_REJECTED("Server rejected the token"),
    AGENT_UNAVAILABLE("Agent unavailable"),
    CONNECTION_LOST("Connection lost"),
}
