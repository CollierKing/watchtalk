"""The pieces of a reply's opening may end at a clause (SPEC section 8.5)."""

import pytest
from pipecat.frames.frames import AggregatedTextFrame, LLMFullResponseEndFrame, LLMTextFrame
from pipecat.tests.utils import run_test

from watchtalk_server.clauses import OpeningAggregator
from watchtalk_server.config import load_profile
from watchtalk_server.pipelines import reply_pieces

# MARK: - Helpers


async def pieces(aggregator: OpeningAggregator, text: str, chunk: int = 3) -> list[str]:
    """One reply, streamed in `chunk`-character deltas like a model's tokens."""
    out = []
    for i in range(0, len(text), chunk):
        async for piece in aggregator.aggregate(text[i : i + chunk]):
            out.append(piece.text)
    if rest := await aggregator.flush():
        out.append(rest.text)
    return out


# MARK: - Aggregator


@pytest.mark.parametrize(
    "text, expected",
    [
        # Clauses in the opening, then whole sentences.
        (
            "I logged your lunch, a turkey sandwich and an apple. It was about 445, I think. Anything else, or not?",
            [
                "I logged your lunch,",
                "a turkey sandwich and an apple.",
                "It was about 445, I think.",
                "Anything else, or not?",
            ],
        ),
        ("You have three open items: parcel, car and card.", ["You have three open items:", "parcel, car and card."]),
        # A long sentence after a short opening is cut too, so it is ready in time.
        (
            "Dinner is logged. It included salmon (367 kcal), roasted potatoes, broccoli, and red wine.",
            ["Dinner is logged.", "It included salmon (367 kcal),", "roasted potatoes, broccoli,", "and red wine."],
        ),
        # But not at a clause that would sound chopped.
        ("Lunch is logged. It was about 445, I think.", ["Lunch is logged.", "It was about 445, I think."]),
        ("It is 12:32 PM on Tuesday, November 24, 2026.", ["It is 12:32 PM on Tuesday,", "November 24, 2026."]),
        # An opening shorter than `MIN_CLAUSE_CHARS` is too short to cover the rest's synthesis.
        ("Yes, that is on your list.", ["Yes, that is on your list."]),
        ("Great, I marked it done, and the rest is open.", ["Great, I marked it done,", "and the rest is open."]),
        # Commas and colons inside numbers and times are not clause ends.
        ("It came to about 2,970 calories at 9:30 today.", ["It came to about 2,970 calories at 9:30 today."]),
        ("No punctuation at all", ["No punctuation at all"]),
        ("", []),
    ],
)
@pytest.mark.parametrize("chunk", [1, 3, 200])
async def test_the_opening_is_cut_at_clauses(text, expected, chunk):
    assert await pieces(OpeningAggregator(), text, chunk) == expected


async def test_every_reply_and_every_interruption_starts_over():
    aggregator = OpeningAggregator()
    text = "I logged your lunch, about 445 calories."
    expected = ["I logged your lunch,", "about 445 calories."]
    assert await pieces(aggregator, text) == expected
    assert await pieces(aggregator, text) == expected
    async for _ in aggregator.aggregate("I logged your lunch, and "):
        pass
    await aggregator.handle_interruption()
    assert await pieces(aggregator, text) == expected


# MARK: - In the pipeline


async def test_the_local_profile_sends_the_tts_pieces_and_the_context_keeps_them():
    [stage] = reply_pieces(load_profile("local"))
    frames = [LLMTextFrame("I logged your lunch, about"), LLMTextFrame(" 445 calories."), LLMFullResponseEndFrame()]
    down, _ = await run_test(stage, frames_to_send=frames, expected_down_frames=None)
    sent = [f for f in down if isinstance(f, AggregatedTextFrame)]
    assert [f.text for f in sent] == ["I logged your lunch,", "about 445 calories."]
    assert all(f.append_to_context for f in sent)


def test_only_a_profile_that_asks_for_it_has_the_stage():
    assert reply_pieces(load_profile("fake")) == []
