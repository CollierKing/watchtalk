"""Opus over the wire (SPEC section 5.6): one 20 ms packet per binary message.

PyAV's libopus (already installed with faster-whisper) encodes and decodes.
Its decoder always yields 48 kHz. A stream encoded at 16 or 24 kHz holds no
content above that rate's Nyquist frequency, so keeping every third or
second sample brings it back to the pipeline's rate exactly, with no
resampler delay. One encoder and one decoder per session; not thread-safe.
"""

import av
import numpy as np

from watchtalk_server import protocol

OPUS_DECODE_RATE = 48000
FRAME_SECONDS = 0.02


# MARK: - Decoder


class OpusDecoder:
    """Opus packets -> PCM16 mono at `sample_rate`."""

    def __init__(self, sample_rate: int):
        self.sample_rate = sample_rate
        self._codec = av.CodecContext.create("libopus", "r")
        self._codec.sample_rate = OPUS_DECODE_RATE
        self._codec.layout = "mono"
        self._codec.format = "s16"
        assert OPUS_DECODE_RATE % sample_rate == 0
        self._step = OPUS_DECODE_RATE // sample_rate
        self._phase = 0

    def decode(self, packet: bytes) -> bytes | None:
        """PCM for one packet; `None` if it does not decode."""
        try:
            frames = self._codec.decode(av.Packet(packet))
        except av.error.FFmpegError:
            return None
        if not frames:
            return None
        pcm = np.concatenate([f.to_ndarray().reshape(-1) for f in frames]).astype("<i2")
        kept = pcm[self._phase :: self._step]
        self._phase = (self._phase - len(pcm)) % self._step
        return kept.tobytes()


# MARK: - Encoder


class OpusEncoder:
    """PCM16 mono at `sample_rate` -> 20 ms Opus packets.

    Input whose length is not a whole number of 20 ms frames is padded with
    silence to the next frame, so a turn's last frame is sent at once rather
    than held back.
    """

    def __init__(self, sample_rate: int, bit_rate: int):
        self.sample_rate = sample_rate
        self.frame_samples = int(sample_rate * FRAME_SECONDS)
        self._codec = av.CodecContext.create("libopus", "w")
        self._codec.sample_rate = sample_rate
        self._codec.layout = "mono"
        self._codec.format = "s16"
        self._codec.bit_rate = bit_rate
        self._codec.options = {"frame_duration": "20", "application": "lowdelay"}
        self._codec.open()

    def encode(self, pcm: bytes) -> list[bytes]:
        samples = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype="<i2")
        remainder = len(samples) % self.frame_samples
        if remainder:
            samples = np.concatenate([samples, np.zeros(self.frame_samples - remainder, dtype="<i2")])
        packets: list[bytes] = []
        for start in range(0, len(samples), self.frame_samples):
            frame = av.AudioFrame.from_ndarray(
                samples[start : start + self.frame_samples].reshape(1, -1), format="s16", layout="mono"
            )
            frame.sample_rate = self.sample_rate
            packets.extend(bytes(p) for p in self._codec.encode(frame))
        return packets


# MARK: - Session codecs


def uplink_decoder() -> OpusDecoder:
    return OpusDecoder(protocol.UPLINK_SAMPLE_RATE)


def downlink_encoder() -> OpusEncoder:
    return OpusEncoder(protocol.DOWNLINK_SAMPLE_RATE, protocol.OPUS_DOWNLINK_BIT_RATE)
