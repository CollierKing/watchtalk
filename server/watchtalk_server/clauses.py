"""Cuts the agent's reply into pieces for the TTS (SPEC section 8.5).

Kokoro returns audio only once a whole piece is synthesized, in time that
grows with its length, so a reply that opens with a long sentence starts
late. The pieces of the reply's opening may end at a clause; every later one
is a sentence, as in Pipecat's own aggregator.

```text
[agent text] -> OpeningAggregator -> "Lunch logged," | "about 400 calories." -> [TTS]
                                           audio here       synthesized while it plays
```
"""

from collections.abc import AsyncIterator

from pipecat.utils.text.base_text_aggregator import Aggregation, TextType
from pipecat.utils.text.simple_text_aggregator import SimpleTextAggregator

# MARK: - Constants

# A comma inside a number ("2,970") or a time ("9:30") has no space after it.
CLAUSE_ENDS = ",;:—–"
# A shorter opening ("Yes,") would stop playing before the rest is synthesized.
MIN_CLAUSE_CHARS = 12
# After the first piece, shorter clauses ("November 24,") would sound chopped.
MIN_LATER_CLAUSE_CHARS = 24
# Pieces may end at a clause until this much of the reply has been sent, so a
# long sentence after a short opening ("Dinner is logged.") does not leave a
# silence: Kokoro would still be synthesizing it when the opening ends.
OPENING_CHARS = 60

# MARK: - OpeningAggregator


class OpeningAggregator(SimpleTextAggregator):
    """Sentences, except that the pieces of a reply's opening may end at a clause."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._sent = 0  # Characters of this reply sent so far.

    async def aggregate(self, text: str) -> AsyncIterator[Aggregation]:
        for char in text:
            async for piece in super().aggregate(char):
                self._sent += len(piece.text)
                yield piece
            if self._sent < OPENING_CHARS and (clause := self._clause(char)):
                self._sent += len(clause.text)
                await super().reset()
                yield clause

    def _clause(self, char: str) -> Aggregation | None:
        """The opening clause, once the space after its punctuation has arrived."""
        clause = self._text.strip()
        shortest = MIN_LATER_CLAUSE_CHARS if self._sent else MIN_CLAUSE_CHARS
        if not char.isspace() or len(clause) < shortest or clause[-1] not in CLAUSE_ENDS:
            return None
        return Aggregation(text=clause, type=TextType.SENTENCE)

    async def flush(self) -> Aggregation | None:
        """The rest of the reply; the next text starts a new one."""
        rest = await super().flush()
        self._sent = 0
        return rest

    async def handle_interruption(self):
        await super().handle_interruption()
        self._sent = 0
