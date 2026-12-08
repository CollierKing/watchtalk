"""Wikipedia tool against a stub Wikipedia API: no network, no Ollama."""

import httpx
import pytest
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from watchtalk_server import wikipedia as wikipedia_module
from watchtalk_server.agent import OPENING_HINT
from watchtalk_server.toolkit import AgentContext, ToolInputError, ToolUnavailableError
from watchtalk_server.tools import CUES, HINTS, READ_ONLY, REPLY_HINTS, TOOLS
from watchtalk_server.wikipedia import (
    ANSWER_HINT,
    LEAD_CHARS,
    LEAD_HINT,
    MAX_SAVED_ARTICLES,
    MORE_NOTE,
    PASSAGE_CHARS,
    READ_CHARS,
    REQUESTS_PER_MINUTE,
    REQUESTS_PER_MINUTE_WITH_CONTACT,
    READ_HINT,
    READ_MORE_HINT,
    SECTIONS_CHARS,
    Article,
    Passage,
    RateGuard,
    WikipediaArgs,
    answer,
    clip,
    reply_hint,
    section_list,
    strip_math,
    terms,
)

from .test_agent import call, service, turn, user, said

# Shaped like the API's plain-text extract (`exsectionformat=wiki`).
LOVELACE = """Augusta Ada King, Countess of Lovelace was an English mathematician.

She is often regarded as the first computer programmer.


== Biography ==


=== Childhood ===
Lovelace was born in London in 1815.

=== Adult years ===
She married William King in 1835.

== Work ==
She wrote the first algorithm for the Analytical Engine in 1843.

== Legacy ==
A programming language, Ada, was named after her in 1980.

== See also ==
Charles Babbage algorithm

== References ==
"""

MERCURY = """Mercury most commonly refers to:

Mercury (planet), the closest planet to the Sun
Mercury (element), a chemical element
Mercury or The Mercury may also refer to:


== Companies ==
Mercury Communications, a British telecommunications firm
"""


# The note that ends a lead with sections after it.
LOVELACE_NOTE = (
    "(This is only the opening of the article. Its sections: Biography (Childhood, Adult years); Work; Legacy. "
    "To read a section, or for anything the opening does not say, call wikipedia again with the same topic and the "
    "user's question.)"
)

BABBAGE = "Charles Babbage was an English polymath.\n"


def page(title: str, extract: str, disambiguation: bool = False) -> dict:
    found = {"pageid": 1, "ns": 0, "title": title, "index": 1, "extract": extract}
    if disambiguation:
        found["pageprops"] = {"disambiguation": ""}
    return {"batchcomplete": True, "query": {"pages": [found]}}


def suggesting(suggestion: str, found: dict | None = None) -> dict:
    """A search result that also suggests other words, as with `gsrinfo=suggestion`."""
    data = found or {"batchcomplete": True, "query": {}}
    return {**data, "query": {**data["query"], "searchinfo": {"suggestion": suggestion}}}


# MARK: - Stub Wikipedia


class StubWikipedia:
    """Knows Ada Lovelace and Mercury; `fail` lists failures to give first."""

    PAGES = {
        "ada lovelace": page("Ada Lovelace", LOVELACE),
        "lovelace": page("Ada Lovelace", LOVELACE),
        "mercury": page("Mercury", MERCURY, True),
        "charles babbage": page("Charles Babbage", BABBAGE),
        # Misheard names: an unrelated top hit, or none, with a suggestion.
        "ada lovelase": suggesting("ada lovelace", page("1950 FIFA World Cup Group 3", "Group 3 of the 1950 Cup.")),
        "ada lovlace": suggesting("ada lovelace"),
        "babbage charles": suggesting("cabbage charles", page("Charles Babbage", BABBAGE)),
    }

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.fail: list = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            failure = self.fail.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure if isinstance(failure, httpx.Response) else httpx.Response(failure, json={"error": True})
        found = self.PAGES.get(request.url.params["gsrsearch"].casefold())
        # The API leaves `query` out when the search finds nothing.
        return httpx.Response(200, json=found or {"batchcomplete": True})


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def stub(monkeypatch, clock):
    server = StubWikipedia()

    def client():
        # The real client's headers, with the stub transport.
        return httpx.AsyncClient(transport=httpx.MockTransport(server), headers={"User-Agent": wikipedia_module.user_agent()})

    monkeypatch.setattr(wikipedia_module, "client", client)
    monkeypatch.setattr(wikipedia_module, "RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(wikipedia_module, "guard", RateGuard(clock))
    monkeypatch.delenv(wikipedia_module.CONTACT_ENV, raising=False)
    return server


def runtime(context: AgentContext | None = None) -> ToolRuntime:
    context = context or AgentContext(model=None)
    return ToolRuntime(state={}, context=context, config={}, stream_writer=lambda _: None, tool_call_id="t", store=None)


async def invoke(call: ToolRuntime | None = None, **args) -> str:
    """One tool call; pass the same `call` for calls in one phone call."""
    return await TOOLS["wikipedia"].ainvoke({**args, "runtime": call or runtime()})


# MARK: - Lead


async def test_without_a_question_the_lead_is_read_with_the_sections_after_it(stub):
    result = await invoke(topic="Ada Lovelace")
    assert result.splitlines() == [
        'Wikipedia, "Ada Lovelace":',
        "Augusta Ada King, Countess of Lovelace was an English mathematician.",
        "She is often regarded as the first computer programmer.",
        LOVELACE_NOTE,
    ]


async def test_a_lead_with_nothing_after_it_has_no_note(stub):
    result = await invoke(topic="Charles Babbage")
    assert result == 'Wikipedia, "Charles Babbage":\nCharles Babbage was an English polymath.'


def test_a_cut_lead_without_sections_says_the_article_goes_on():
    long = Article("Long", (Passage((), "One sentence here. " * 100, None),), False)
    text = wikipedia_module.lead_text(long)
    assert len(text) < LEAD_CHARS + 300 and text.endswith(
        "(This is only the opening of the article. To read a section, or for anything the opening does not say, "
        "call wikipedia again with the same topic and the user's question.)"
    )


def test_a_long_section_list_keeps_the_top_level_names():
    many = tuple((f"Section {n}", f"Part {n}") for n in range(40))
    article = Article("Many", (), False, many)
    listed = section_list(article)
    assert len(listed) <= SECTIONS_CHARS and listed.startswith("Section 0; Section 1;")
    assert listed.endswith("; and more")
    assert "Part" not in listed


async def test_one_request_sends_only_the_topic(stub):
    await invoke(topic="  Ada Lovelace ")
    [request] = stub.requests
    assert request.url.host == "en.wikipedia.org" and request.url.path == "/w/api.php"
    params = request.url.params
    assert params["gsrsearch"] == "Ada Lovelace" and params["gsrlimit"] == "1" and params["explaintext"] == "1"
    assert request.headers["user-agent"] == wikipedia_module.USER_AGENT


@pytest.mark.parametrize("topic", ["Ada Lovelase", "Ada Lovlace"])
async def test_an_unrelated_or_missing_top_hit_gives_way_to_the_suggestion(stub, topic):
    call = runtime()
    result = await invoke(call, topic=topic)
    assert result.startswith('Wikipedia, "Ada Lovelace":')
    assert [r.url.params["gsrsearch"] for r in stub.requests] == [topic, "ada lovelace"]
    assert stub.requests[0].url.params["gsrinfo"] == "suggestion"
    # Saved under the words asked, so a follow-up sends nothing.
    await invoke(call, topic=topic, question="When did she marry?")
    assert len(stub.requests) == 2


async def test_a_top_hit_sharing_a_word_with_the_topic_is_kept(stub):
    result = await invoke(topic="Babbage Charles")
    assert result.startswith('Wikipedia, "Charles Babbage":') and len(stub.requests) == 1


# MARK: - Follow-up questions


async def test_a_follow_up_reads_the_saved_article_without_a_request(stub):
    call = runtime()
    await invoke(call, topic="Ada Lovelace")
    result = await invoke(call, topic="ada lovelace", question="When did she marry?")
    assert result.splitlines() == [
        'Wikipedia, "Ada Lovelace", the parts that match the question:',
        "(Biography, Adult years) She married William King in 1835.",
    ]
    # Found again by its title, too.
    await invoke(call, topic="Ada Lovelace", question="algorithm")
    assert len(stub.requests) == 1


async def test_another_call_fetches_again(stub):
    await invoke(topic="Ada Lovelace")
    await invoke(topic="Ada Lovelace", question="algorithm")
    assert len(stub.requests) == 2


async def test_matching_paragraphs_come_in_article_order_without_skipped_sections(stub):
    result = await invoke(topic="Ada Lovelace", question="algorithm and programming language")
    assert result.splitlines()[1:] == [
        "(Work) She wrote the first algorithm for the Analytical Engine in 1843.",
        "(Legacy) A programming language, Ada, was named after her in 1980.",
    ]
    # "See also" names the algorithm too, but is never read.
    assert "Charles Babbage" not in result


async def test_a_question_about_the_latest_ranks_recent_years_first(stub):
    result = await invoke(topic="Ada Lovelace", question="what happened recently")
    assert result.splitlines()[1:] == ["(Legacy) A programming language, Ada, was named after her in 1980."]


async def test_a_question_nothing_matches_gets_the_lead_and_the_sections(stub):
    result = await invoke(topic="Ada Lovelace", question="favourite colour")
    assert result.startswith('Wikipedia, "Ada Lovelace":\nAugusta Ada King')
    assert result.endswith(
        "(Nothing else in the article matches the question. Its sections: Biography (Childhood, Adult years); Work; "
        "Legacy.)"
    )
    # Its hint has the model say so, not look again.
    assert MORE_NOTE not in result and reply_hint(result) == ANSWER_HINT


# MARK: - Sections


async def test_a_question_naming_a_section_reads_it_with_its_subsections(stub):
    result = await invoke(topic="Ada Lovelace", question="Can you read the biography section?")
    assert result.splitlines() == [
        'Wikipedia, "Ada Lovelace", the section "Biography", to read out:',
        "Childhood:",
        "Lovelace was born in London in 1815.",
        "Adult years:",
        "She married William King in 1835.",
    ]


async def test_a_question_naming_a_subsection_reads_only_it(stub):
    result = await invoke(topic="Ada Lovelace", question="tell me about her childhood")
    assert result.splitlines() == [
        'Wikipedia, "Ada Lovelace", the section "Biography, Childhood":',
        "Lovelace was born in London in 1815.",
    ]


@pytest.mark.parametrize(
    "question",
    [
        # Words beyond the heading.
        "what work did she do on the algorithm",
        # The latest, not the section.
        "what is her legacy now",
        # Only the article's name.
        "Ada Lovelace",
    ],
)
async def test_a_question_that_is_more_than_a_heading_ranks_paragraphs(stub, question):
    result = await invoke(topic="Ada Lovelace", question=question)
    assert "the section" not in result.splitlines()[0]


def long_section(sizes: list[int]) -> Article:
    """Early life with paragraphs of about `sizes` characters, each of numbered sentences."""
    paragraphs = []
    for n, size in enumerate(sizes):
        sentences = [f"Paragraph {n} sentence {k} goes on here." for k in range(size // 34 + 1)]
        paragraphs.append(Passage(("Early life",), " ".join(sentences)[:size].rsplit(".", 1)[0] + ".", None))
    return Article("Someone", tuple(paragraphs), False, (("Early life",),))


def test_a_section_comes_in_whole_paragraphs():
    # Dario Amodei's Early life: 367, 821 and 244 characters. A 700-character
    # cap on each paragraph once dropped the end of the second.
    article = long_section([367, 821, 244])
    lines = answer(article, "read the early life section").splitlines()
    assert lines[1:] == [p.text for p in article.passages]


def body(lines: list[str]) -> list[str]:
    """A section read's text, without its first line or the note that it goes on."""
    return lines[1:-1] if lines[-1].startswith("(The section goes on.") else lines[1:]


def test_a_long_section_stops_at_a_sentence_end_and_the_rest_goes_on_from_there():
    article = long_section([700, 700, 700, 700])
    reading: dict = {}
    first = answer(article, "read the early life section", reading).splitlines()
    assert first[0] == 'Wikipedia, "Someone", the section "Early life", to read out:'
    assert first[-1] == (
        '(The section goes on. For the rest, call wikipedia again with the same topic and the question "read the '
        'rest of the Early life section".)'
    )
    assert reply_hint("\n".join(first)) == READ_MORE_HINT
    assert sum(map(len, first[1:-1])) <= READ_CHARS and first[-2].endswith(".")
    rest = answer(article, "read the rest of the early life section", reading).splitlines()
    assert rest[0] == 'Wikipedia, "Someone", the section "Early life", continued, to read out:'
    heard = body(first) + body(rest)
    while rest[-1].startswith("(The section goes on."):
        rest = answer(article, "keep reading", reading).splitlines()
        heard += body(rest)
    # Nothing is left out or said twice.
    assert " ".join(heard) == " ".join(p.text for p in article.passages)
    assert answer(article, "go on", reading) == 'Wikipedia, "Someone": the section "Early life" was read to the end.'
    # Asked again without "rest", it starts over.
    assert answer(article, "read the early life section", reading).splitlines()[:2] == first[:2]


async def test_the_rest_of_a_section_is_kept_for_the_call(stub):
    call = runtime()
    await invoke(call, topic="Ada Lovelace", question="read the biography section")
    assert call.context.memory["wikipedia_reading"]["Ada Lovelace"] == (("Biography",), None)
    result = await invoke(call, topic="Ada Lovelace", question="keep reading")
    assert result == 'Wikipedia, "Ada Lovelace": the section "Biography" was read to the end.'


@pytest.mark.parametrize(
    "question", ["read me the early life section word for word", "I want to hear the whole early life section"]
)
def test_asking_to_hear_a_section_word_for_word_still_names_it(question):
    article = long_section([300])
    assert answer(article, question).splitlines()[0] == 'Wikipedia, "Someone", the section "Early life", to read out:'


async def test_a_section_asked_about_is_not_marked_to_read_out(stub):
    call = runtime()
    about = await invoke(call, topic="Ada Lovelace", question="tell me about her childhood")
    assert about.splitlines()[0] == 'Wikipedia, "Ada Lovelace", the section "Biography, Childhood":'
    assert reply_hint(about) == ANSWER_HINT
    heard = await invoke(call, topic="Ada Lovelace", question="her childhood section")
    assert heard.splitlines()[0] == 'Wikipedia, "Ada Lovelace", the section "Biography, Childhood", to read out:'
    assert reply_hint(heard) == READ_HINT


async def test_a_lead_has_the_hint_to_look_again_and_an_answer_the_hint_to_say_so(stub):
    call = runtime()
    assert reply_hint(await invoke(call, topic="Ada Lovelace")) == LEAD_HINT
    assert reply_hint(await invoke(call, topic="Ada Lovelace", question="When did she marry?")) == ANSWER_HINT
    assert reply_hint(await invoke(call, topic="Ada Lovelace", question="read the work section")) == READ_HINT


async def test_related_words_match(stub):
    result = await invoke(topic="Ada Lovelace", question="wife")
    assert result.splitlines()[1:] == ["(Biography, Adult years) She married William King in 1835."]


def test_question_words_lose_stop_words_endings_and_accents():
    assert terms("When did she write the Algorithms?") == ["write", "algorithm"]
    assert terms("Married in Málaga, 1835") == terms("marry malaga 1835") == ["marry", "malaga", "1835"]


async def test_saved_articles_are_bounded_per_call(stub, monkeypatch):
    call = runtime()
    await invoke(call, topic="Ada Lovelace")
    saved = call.context.memory["wikipedia"]
    for i in range(MAX_SAVED_ARTICLES):
        stub.PAGES[f"topic {i}"] = page(f"Topic {i}", "Text.")
        await invoke(call, topic=f"topic {i}")
    assert len({a.title for a in saved.values()}) == MAX_SAVED_ARTICLES
    assert "ada lovelace" not in saved and "topic 0" in saved
    for i in range(MAX_SAVED_ARTICLES):
        del stub.PAGES[f"topic {i}"]


# MARK: - Other answers


async def test_a_disambiguation_page_has_the_agent_ask_which(stub):
    result = await invoke(topic="mercury", question="orbit")
    assert result.startswith(
        '"Mercury" has several meanings on Wikipedia, among them: Mercury (planet), the closest planet to the Sun; '
        "Mercury (element), a chemical element; Mercury Communications, a British telecommunications firm."
    )
    assert "Ask the user which one" in result


async def test_no_article_lets_the_model_try_other_words(stub):
    with pytest.raises(ToolInputError, match="no article"):
        await invoke(topic="asdkjqwhezx")
    with pytest.raises(ToolInputError, match="what to look up"):
        await invoke(topic="   ")
    with pytest.raises(ValidationError):
        WikipediaArgs(topic="")
    with pytest.raises(ValidationError):
        WikipediaArgs(topic="x" * 201)


# MARK: - Text


def test_long_text_is_cut_at_a_sentence_end():
    text = "One sentence here. " * 100
    cut = clip(text, LEAD_CHARS)
    assert len(cut) <= LEAD_CHARS and cut.endswith("here.")
    assert clip("short.", PASSAGE_CHARS) == "short."
    # No sentence end in the second half: cut at a word.
    assert clip("word " * 50, 30) == "word word word word word word ..."


def test_formula_markup_is_removed():
    text = "Light gives {\\displaystyle {\\ce {6CO2 + 6H2O}}} sugar, and {\\displaystyle x^{2}} more."
    assert strip_math(text) == "Light gives  sugar, and  more."
    assert strip_math("no markup") == "no markup"


# MARK: - Rate guard


async def test_requests_over_the_budget_are_not_sent(stub, clock):
    for i in range(REQUESTS_PER_MINUTE):
        stub.PAGES[f"t{i}"] = page(f"T{i}", "Text.")
        await invoke(topic=f"t{i}")
    clock.now += 20
    with pytest.raises(ToolUnavailableError, match="resume in 40 seconds"):
        await invoke(topic="Ada Lovelace")
    assert len(stub.requests) == REQUESTS_PER_MINUTE
    # A saved article still answers.
    clock.now += 40
    assert "Ada Lovelace" in await invoke(topic="Ada Lovelace")
    for i in range(REQUESTS_PER_MINUTE):
        del stub.PAGES[f"t{i}"]


@pytest.mark.parametrize("status", [429, 503])
async def test_429_and_503_pause_for_retry_after_and_are_not_retried(stub, clock, status):
    stub.fail = [httpx.Response(status, headers={"Retry-After": "30"})]
    with pytest.raises(ToolUnavailableError):
        await invoke(topic="Ada Lovelace")
    assert len(stub.requests) == 1
    clock.now += 29
    with pytest.raises(ToolUnavailableError, match="resume in 1 seconds"):
        await invoke(topic="Ada Lovelace")
    assert len(stub.requests) == 1
    clock.now += 1
    assert "Ada Lovelace" in await invoke(topic="Ada Lovelace")


async def test_without_retry_after_the_pause_starts_at_5_s_and_doubles(stub, clock):
    for expected in (5, 10, 20):
        stub.fail = [429]
        with pytest.raises(ToolUnavailableError, match="request limit"):
            await invoke(topic="Ada Lovelace")
        assert wikipedia_module.guard.paused_until - clock.now == expected
        clock.now += expected
    # A success resets it.
    await invoke(topic="Ada Lovelace")
    stub.fail = [429]
    with pytest.raises(ToolUnavailableError):
        await invoke(topic="Ada Lovelace")
    assert wikipedia_module.guard.paused_until - clock.now == 5


def test_at_most_three_requests_at_once(clock):
    guard = RateGuard(clock)
    guard.in_flight = 3
    with pytest.raises(ToolUnavailableError, match="busy"):
        guard.admit(10)


async def test_a_contact_from_env_joins_the_user_agent_and_raises_the_budget(stub, monkeypatch):
    monkeypatch.setenv(wikipedia_module.CONTACT_ENV, "https://example.org/watchtalk")
    await invoke(topic="Ada Lovelace")
    assert stub.requests[-1].headers["user-agent"] == (
        "WatchTalkServer/1.0 (self-hosted voice assistant; https://example.org/watchtalk)"
    )
    for i in range(REQUESTS_PER_MINUTE + 1):
        stub.PAGES[f"t{i}"] = page(f"T{i}", "Text.")
        await invoke(topic=f"t{i}")
    assert REQUESTS_PER_MINUTE_WITH_CONTACT > REQUESTS_PER_MINUTE + 2
    # A value that would break the header is ignored.
    monkeypatch.setenv(wikipedia_module.CONTACT_ENV, "a) b")
    assert wikipedia_module.user_agent() == wikipedia_module.USER_AGENT
    for i in range(REQUESTS_PER_MINUTE + 1):
        del stub.PAGES[f"t{i}"]


# MARK: - Failures


async def test_one_network_failure_or_other_5xx_is_retried(stub):
    stub.fail = [httpx.ConnectTimeout("slow")]
    assert "Ada Lovelace" in await invoke(topic="Ada Lovelace")
    stub.fail = [502]
    assert "Ada Lovelace" in await invoke(topic="Ada Lovelace")


@pytest.mark.parametrize(
    "fail, text",
    [
        ([502, 502], "not answering"),
        ([httpx.ConnectError("down"), httpx.ConnectError("down")], "not answering"),
        ([400], "not answering"),
        ([httpx.Response(200, text="<html>")], "not answering"),
        # The API reports a bad request in the body, with 200.
        ([httpx.Response(200, json={"error": {"code": "badvalue"}})], "not answering"),
        ([httpx.Response(200, json={"query": {"pages": [{"index": 1}]}})], "could not be read"),
    ],
)
async def test_failures_become_text_the_model_can_say(stub, fail, text):
    stub.fail = fail
    with pytest.raises(ToolUnavailableError, match=text):
        await invoke(topic="Ada Lovelace")


# MARK: - Agent


def test_wikipedia_is_registered():
    assert "wikipedia" in READ_ONLY and "wikipedia" in HINTS and "wikipedia" in CUES and "wikipedia" in REPLY_HINTS


async def test_the_agent_calls_the_tool_and_answers_from_the_article(stub):
    svc = service(
        [call("wikipedia", {"topic": "Ada Lovelace"}), AIMessage("She was an English mathematician.")],
        tools=[TOOLS["wikipedia"]],
        reply_hints=REPLY_HINTS,
    )
    context = user("Who was Ada Lovelace?")
    spoken, events = await turn(svc, context)
    assert spoken == "She was an English mathematician." and ("wikipedia", "ok") in events
    result = said(context.get_messages())[2]["content"]
    assert "first computer programmer" in result
    assert result.endswith(LEAD_HINT) and OPENING_HINT not in result


async def test_a_section_after_a_lead_comes_from_the_saved_article_with_the_section_hint(stub):
    svc = service(
        [
            call("wikipedia", {"topic": "Ada Lovelace"}),
            call("wikipedia", {"topic": "Ada Lovelace", "question": "read the biography section"}, id="call_2"),
            AIMessage("She was born in London in 1815."),
        ],
        tools=[TOOLS["wikipedia"]],
        reply_hints=REPLY_HINTS,
    )
    context = user("Read me Ada Lovelace's biography.")
    spoken, events = await turn(svc, context)
    assert spoken == "She was born in London in 1815." and events.count(("wikipedia", "ok")) == 2
    lead, section = [m["content"] for m in said(context.get_messages()) if m["role"] == "tool"]
    assert lead.endswith(LEAD_HINT) and LOVELACE_NOTE in lead
    assert section.endswith(READ_HINT) and "born in London in 1815" in section
    assert len(stub.requests) == 1
