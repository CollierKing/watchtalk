"""Opus codec round trips and interoperability with the Watch (SPEC section 5.6)."""

from pathlib import Path

import numpy as np

from watchtalk_server import codec, protocol


def tone(rate: int, seconds: float) -> bytes:
    t = np.arange(int(rate * seconds)) / rate
    return (8000 * np.sin(2 * np.pi * 440 * t)).astype("<i2").tobytes()


def rms(pcm: bytes) -> float:
    samples = np.frombuffer(pcm, dtype="<i2").astype(float)
    return float(np.sqrt(np.mean(samples**2)))


def test_downlink_round_trip_keeps_length_and_level():
    encoder = codec.downlink_encoder()
    decoder = codec.OpusDecoder(protocol.DOWNLINK_SAMPLE_RATE)
    pcm = tone(protocol.DOWNLINK_SAMPLE_RATE, 1.0)
    packets = encoder.encode(pcm)
    assert len(packets) == 50 and all(0 < len(p) < 200 for p in packets)
    decoded = b"".join(decoder.decode(p) or b"" for p in packets)
    # Only the decoder's 6.5 ms start-up skip is missing.
    assert 0 <= len(pcm) - len(decoded) <= 2 * protocol.DOWNLINK_SAMPLE_RATE * 0.007
    assert abs(rms(decoded[len(decoded) // 2 :]) - rms(pcm)) / rms(pcm) < 0.3


def test_partial_frame_is_padded_to_one_packet():
    encoder = codec.downlink_encoder()
    assert len(encoder.encode(bytes(2 * 100))) == 1


def test_uplink_decoder_outputs_16_khz_and_rejects_garbage():
    encoder = codec.OpusEncoder(protocol.UPLINK_SAMPLE_RATE, 24000)
    decoder = codec.uplink_decoder()
    packets = encoder.encode(tone(protocol.UPLINK_SAMPLE_RATE, 0.2))
    decoded = b"".join(decoder.decode(p) or b"" for p in packets)
    assert 0 <= 2 * 3200 - len(decoded) <= 2 * protocol.UPLINK_SAMPLE_RATE * 0.007
    assert decoder.decode(b"") is None


def read_packets(name: str) -> list[bytes]:
    """Length-prefixed packets: a little-endian UInt16 size before each."""
    data = (Path(__file__).parent / "fixtures" / name).read_bytes()
    packets, index = [], 0
    while index + 2 <= len(data):
        size = int.from_bytes(data[index : index + 2], "little")
        packets.append(data[index + 2 : index + 2 + size])
        index += 2 + size
    return packets


def test_decodes_the_watchs_packets():
    # One second of a 440 Hz tone, encoded at 16 kHz by the Watch's
    # AVAudioConverter (WatchTalkTests/OpusCodecTests.swift writes it).
    packets = read_packets("opus-16k-tone-apple.bin")
    assert len(packets) == 50
    decoder = codec.uplink_decoder()
    decoded = b"".join(decoder.decode(p) or b"" for p in packets)
    expected = tone(protocol.UPLINK_SAMPLE_RATE, 1.0)
    assert 0 <= len(expected) - len(decoded) <= 2 * protocol.UPLINK_SAMPLE_RATE * 0.007
    assert abs(rms(decoded[len(decoded) // 2 :]) - rms(expected)) / rms(expected) < 0.3
