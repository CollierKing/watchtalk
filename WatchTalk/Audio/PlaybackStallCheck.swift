// MARK: - PlaybackStallCheck

/// Spots a player that has audio scheduled but stopped playing it. Some
/// calls' engines run with the player "playing" and never render a buffer,
/// so the agent is silent for the whole call. Checked once a second;
/// a fresh check starts with each player.
struct PlaybackStallCheck {
    private var lastPlayed = 0
    private var wasWaiting = false

    /// `scheduled` and `played` count this player's buffers. True when
    /// audio was waiting at the last check and nothing has played since.
    mutating func isStalled(scheduled: Int, played: Int) -> Bool {
        let stalled = wasWaiting && played == lastPlayed
        lastPlayed = played
        wasWaiting = scheduled > played
        return stalled
    }
}
