"""Makes the benchmark's speech fixtures with macOS `say`. Run on a Mac:

    uv run python tests/fixtures/benchmark/make_fixtures.py

Writes 16 kHz mono PCM16 WAVs next to this file. The quiet question and the
barge-in fixture use `tests/fixtures/question.wav` as it is.

- `what-time.wav`: a question the agent answers with the `current_time` tool.
- `background-voices.wav`: `question.wav`, then two other voices talking
  nearby in short lines with pauses, as in the background-voices calls, where nearby
  speech started again just after each reply began and cancelled it.
"""

import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
QUESTION = HERE.parent / "question.wav"
RATE = 16000

TOOL_QUESTION = ("Samantha", "What time is it right now?")
# Neutral read text, no names or personal details: a nearby conversation in
# short lines with pauses, as in the background-voices calls. Each pause is long enough for
# the VAD to end the user's turn and the agent to start a reply, and the next
# line comes before the reply plays, so a server that treats nearby speech as
# barge-in cancels it.
BACKGROUND = [
    ("Daniel", "So the train was late again this morning."),
    ("Karen", "Again? That is the third time this week."),
    ("Daniel", "They said it was a signal problem near the bridge."),
    ("Karen", "Did you see the new place on the corner?"),
    ("Daniel", "The one with the long tables? I walked past it."),
    ("Karen", "The coffee is good, but it gets busy at lunch."),
]
QUESTION_AT_S = 1.0
FIRST_LINE_AFTER_S = 1.25  # After the question ends.
PAUSE_S = 1.25  # Between background lines.
BACKGROUND_GAIN_DB = -6.0  # Relative to the question's level.
TAIL_S = 2.0


def say(voice: str, text: str) -> np.ndarray:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "say.wav"
        subprocess.run(
            ["say", "-v", voice, "-o", str(out), "--file-format=WAVE", f"--data-format=LEI16@{RATE}", text],
            check=True,
        )
        return read(out)


def read(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == RATE and w.getnchannels() == 1 and w.getsampwidth() == 2, path
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32)


def write(path: Path, samples: np.ndarray):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(np.clip(samples, -32768, 32767).astype("<i2").tobytes())


def trimmed(samples: np.ndarray) -> np.ndarray:
    """Without `say`'s leading and trailing silence, so the pauses are what they say."""
    voiced = np.flatnonzero(np.abs(samples) > 300)
    return samples[voiced[0] : voiced[-1] + 1] if voiced.size else samples


def rms(samples: np.ndarray) -> float:
    voiced = samples[np.abs(samples) > 300]
    return float(np.sqrt(np.mean(voiced**2))) if voiced.size else 1.0


def background_voices() -> np.ndarray:
    question = read(QUESTION)
    gain = rms(question) * 10 ** (BACKGROUND_GAIN_DB / 20)
    lines = [trimmed(say(voice, text)) for voice, text in BACKGROUND]
    starts, at = [], QUESTION_AT_S + len(question) / RATE + FIRST_LINE_AFTER_S
    for line in lines:
        starts.append(at)
        at += len(line) / RATE + PAUSE_S
    mix = np.zeros(int((at - PAUSE_S + TAIL_S) * RATE), dtype=np.float32)
    start = int(QUESTION_AT_S * RATE)
    mix[start : start + len(question)] += question
    for line, at in zip(lines, starts, strict=True):
        start = int(at * RATE)
        mix[start : start + len(line)] += line / rms(line) * gain
    return mix


if __name__ == "__main__":
    write(HERE / "what-time.wav", np.concatenate([say(*TOOL_QUESTION), np.zeros(RATE // 2, np.float32)]))
    write(HERE / "background-voices.wav", background_voices())
    for path in sorted(HERE.glob("*.wav")):
        with wave.open(str(path), "rb") as w:
            print(f"{path.name}: {w.getnframes() / RATE:.1f} s")
