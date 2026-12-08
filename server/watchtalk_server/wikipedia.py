"""Wikipedia tool: research a topic on English Wikipedia (SPEC section 8.5).

One request to Wikipedia's public API, which needs no key, finds the article
for the caller's words and returns its plain text. The article is kept for
the rest of the call, in memory only, so a follow-up question about it sends
no request: code reads the section the question names, else picks the
paragraphs that best match it. Only the topic leaves the host.

```text
wikipedia(topic)            -> saved this call? -no-> rate guard -> en.wikipedia.org/w/api.php -> save -> lead, sections
wikipedia(topic, question)  -> saved this call? -yes-> names a section? -yes-> that section, whole paragraphs
                                                                       -no--> best paragraphs
```

A lead says it is only the opening and lists the sections, with its own
reply hint: the model asked for a section once answered from the lead that
the article had none. A section comes in whole paragraphs, marked to
read word for word when the question asks to read it; one too long
for a reply stops at a sentence end, and asking for the rest goes on from
there.

The rate guard keeps the server under Wikimedia's limits for all calls
together: a request budget per minute, at most three requests at once, and
a pause after a 429 or 503 for as long as Wikipedia asks. Tool arguments
and results never reach the logs (section 8.4).
"""

import asyncio
import math
import os
import re
import time
import unicodedata
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx
from langchain.tools import ToolRuntime, tool
from loguru import logger
from pydantic import BaseModel, Field

from watchtalk_server.toolkit import AgentContext, ToolInputError, ToolUnavailableError

# MARK: - Constants

API_URL = "https://en.wikipedia.org/w/api.php"
# Wikimedia asks API clients to name themselves with a way to reach their
# operator; identified clients get a higher limit. The contact (a URL or an
# email) comes from `.env` and is never written into the code.
USER_AGENT = "WatchTalkServer/1.0 (self-hosted voice assistant)"
CONTACT_ENV = "WATCHTALK_WIKIPEDIA_CONTACT"
MAX_CONTACT_LENGTH = 200
# One request, tried at most twice, fits the profile's 10 s tool limit.
REQUEST_TIMEOUT_SECONDS = 4
RETRY_DELAY_SECONDS = 0.3

# Requests per minute, well under Wikimedia's: 10 without a contact (the
# limit for clients it cannot identify), 100 with one (it allows 200).
REQUESTS_PER_MINUTE = 10
REQUESTS_PER_MINUTE_WITH_CONTACT = 100
WINDOW_SECONDS = 60
MAX_CONCURRENT_REQUESTS = 3
# After a 429 or 503 without Retry-After: at least 5 s, doubling, at most 5 minutes.
MIN_PAUSE_SECONDS = 5
MAX_PAUSE_SECONDS = 300

MAX_TOPIC_LENGTH = 200
MAX_QUESTION_LENGTH = 300
# What the model reads: enough to answer from, short enough for a voice turn's prompt.
LEAD_CHARS = 1200
PASSAGE_CHARS = 1500
MIN_PASSAGE_CHARS = 200
# One long paragraph leaves room for the others.
MAX_PASSAGE_CHARS = 700
MAX_PASSAGES = 3
# A section read aloud: whole paragraphs, as much as one reply speaks
# within the local profile's 512 tokens.
READ_CHARS = 1600
MAX_MEANINGS = 8
# The section list after a lead; a longer one keeps the top-level names.
SECTIONS_CHARS = 400
# Articles kept per call.
MAX_SAVED_ARTICLES = 8

# Sections with nothing to say aloud.
SKIPPED_SECTIONS = {
    "see also", "notes", "references", "external links", "further reading", "explanatory notes", "citations",
    "bibliography", "sources", "footnotes", "works cited", "notes and references", "general and cited references",
}  # fmt: skip

HEADING = re.compile(r"^(={2,6})\s*(.+?)\s*={2,6}\s*$")
# The end of a sentence, where a long text is cut.
SENTENCE_END = re.compile(r"[.!?][\"')\]]?(?=\s)")
YEAR = re.compile(r"\b(1[5-9]\d\d|20\d\d)\b")
WORD = re.compile(r"[a-z0-9]+")

# Words that say nothing about which paragraph answers.
STOPWORDS = set(
    "a an the and or but of to in on at for with by from about as into than then so is are was were be been being "
    "am it its this that these those there here what which who whom whose when where why how do does did done can "
    "could would should will shall may might must tell me us you your i my he she him her his they them their we "
    "our more most any some anything something everything all also just ever has have had not no yes please know "
    "say said says look up find search wikipedia article info information give doing going get got happen "
    "happened happening news event events thing things stuff like many much want".split()
)  # fmt: skip
# Words that ask to read a section rather than say what is in it ("read the early life section").
SECTION_WORDS = {
    "read", "section", "part", "chapter", "heading", "paragraph", "bit", "out", "loud", "aloud", "hear", "listen",
    "word", "verbatim", "recite", "whole", "full", "entire",
}  # fmt: skip
# Words asking for the rest of a section ("keep reading", "read the rest of the career section").
CONTINUE_WORDS = {"rest", "continue", "continuing", "keep", "remaining", "remainder", "finish", "carry", "go", "going"}
# Words asking for the latest: the paragraphs about the latest years rank first.
RECENT = {"recent", "recently", "latest", "lately", "now", "current", "currently", "today", "newest", "nowadays"}
# Words the model writes for what articles say otherwise ("wife" for "married").
RELATED = (
    {"marry", "married", "wife", "husband", "spouse", "wed", "wedding", "engaged", "engagement"},
    {"child", "children", "kid", "son", "daughter"},
    {"born", "birth", "birthday"},
    {"die", "died", "death", "dead", "funeral"},
)
# BM25, with a heading's words counted twice.
BM25_K1 = 1.2
BM25_B = 0.75
RECENCY_WEIGHT = 3.0
RECENT_YEARS = 5

# MARK: - Arguments


class WikipediaArgs(BaseModel):
    topic: str = Field(
        description="What to look up, in a few words, e.g. 'Ada Lovelace' or 'Mercury planet'; the same words again for a follow-up.",
        min_length=1,
        max_length=MAX_TOPIC_LENGTH,
    )
    question: str | None = Field(
        None,
        description=(
            "The user's question about the topic in their own words, e.g. 'who is he married to' or 'read the early "
            "life section'; null to hear what the topic is."
        ),
        max_length=MAX_QUESTION_LENGTH,
    )


# MARK: - Tool


@tool(args_schema=WikipediaArgs)
async def wikipedia(runtime: ToolRuntime[AgentContext], topic: str, question: str | None = None) -> str:
    """Looks a topic up on Wikipedia: its article's opening and sections, or the parts that answer a question."""
    words = topic.strip()
    if not words:
        raise ToolInputError("Say what to look up.")
    saved = saved_articles(runtime)
    article = saved.get(normalize(words))
    if article is None:
        article = await fetch(words)
        if article is None:
            raise ToolInputError("Wikipedia has no article for that. Try other words once, else tell the user.")
        save(saved, words, article)
    if article.disambiguation:
        return meanings(article)
    if question and question.strip():
        return answer(article, question.strip(), reading_places(runtime))
    return lead_text(article)


TOOLS = (wikipedia,)
READ_ONLY = {"wikipedia"}

# Read by the agent (tools.HINTS); one sentence each.
HINTS: dict[str, str] = {
    "wikipedia": (
        "The wikipedia tool's first result is only the article's opening: for more on the topic, such as a section, "
        "call it again with the same topic and the user's question."
    ),
}

# Ends a lead that has more after it (`lead_text`), and tells `reply_hint` which hint to add.
MORE_NOTE = "(This is only the opening of the article."
# After the paragraphs that match a question or a section.
ANSWER_HINT = (
    "\n(Answer from the text above in two or three short spoken sentences: no list, no markdown. If it does not "
    "answer the question, say so.)"
)
# After a section the user asked to hear, whose first line ends with
# `READ_MARK`: summing it up once lost most of it, and a hint offering
# the choice between reading and answering was often taken as one to sum up.
READ_HINT = (
    "\n(Read the user all the text after the first line, word for word: headings included, adding, changing and "
    "leaving out nothing. Then stop.)"
)
READ_MORE_HINT = (
    "\n(Read the user all the text after the first line, word for word, up to the note in brackets: headings "
    "included, adding, changing and leaving out nothing. Then ask in one short sentence whether to keep reading.)"
)
READ_MARK = ", to read out:"
GOES_ON_NOTE = "(The section goes on."
# After a lead: with `ANSWER_HINT`, the model told the caller the article had
# no "Early life" section when the lead only did not cover it.
LEAD_HINT = (
    "\n(Answer from the opening above in two or three short spoken sentences: no list, no markdown. If the user "
    "asked about something it does not say, call wikipedia again with the same topic and their question before "
    "answering; never say the article lacks something until that call comes back without it.)"
)


def reply_hint(result: str) -> str:
    if MORE_NOTE in result:
        return LEAD_HINT
    if result.split("\n", 1)[0].endswith(READ_MARK):
        return READ_MORE_HINT if GOES_ON_NOTE in result else READ_HINT
    return ANSWER_HINT


# In place of `agent.OPENING_HINT` (tools.REPLY_HINTS): an answer from an
# article needs more than a four-word opening.
REPLY_HINTS: dict[str, Callable[[str], str]] = {"wikipedia": reply_hint}

# MARK: - Article


@dataclass(frozen=True)
class Passage:
    """One paragraph, with the headings it sits under (none for the lead)."""

    path: tuple[str, ...]
    text: str
    year: int | None

    @property
    def place(self) -> str:
        return ", ".join(self.path)


@dataclass(frozen=True)
class Article:
    title: str
    passages: tuple[Passage, ...]
    disambiguation: bool
    # Every heading's path, in article order, without the skipped sections.
    sections: tuple[tuple[str, ...], ...] = ()

    @property
    def lead(self) -> str:
        return "\n".join(p.text for p in self.passages if not p.place)


def parse(data: dict[str, Any]) -> Article | None:
    """The search's top article, or `None` when nothing matched."""
    pages = data.get("query", {}).get("pages")
    if not pages:
        return None
    page = min(pages, key=lambda p: p.get("index", 0))
    title = page["title"]
    if not isinstance(title, str):
        raise TypeError("title")
    passages, sections, path = [], [], []
    for raw in strip_math(page.get("extract") or "").splitlines():
        line = " ".join(raw.split())
        skipped = bool(path) and path[0].casefold() in SKIPPED_SECTIONS
        if heading := HEADING.match(line):
            level = len(heading.group(1)) - 1
            path = [*path[: level - 1], heading.group(2)]
            if path[0].casefold() not in SKIPPED_SECTIONS:
                sections.append(tuple(path))
        elif line and not skipped:
            passages.append(Passage(tuple(path), line, passage_year(", ".join(path), line)))
    disambiguation = "disambiguation" in (page.get("pageprops") or {})
    return Article(title, tuple(passages), disambiguation, tuple(sections))


def passage_year(place: str, text: str) -> int | None:
    """The latest year a paragraph is about: its heading's, else the latest it names, never a future one."""
    latest = date.today().year
    for source in (place, text):
        years = [int(y) for y in YEAR.findall(source) if int(y) <= latest]
        if years:
            return max(years)
    return None


def lead_text(article: Article, more: bool = True) -> str:
    """The lead; with `more`, a note that the article goes on, naming its sections."""
    lead = article.lead or (article.passages[0].text if article.passages else "")
    shown = clip(lead, LEAD_CHARS)
    text = f'Wikipedia, "{article.title}":\n{shown or "The article has no text to read."}'
    if not more or not (article.sections or shown != lead):
        return text
    note = MORE_NOTE
    if article.sections:
        note += f" Its sections: {section_list(article)}."
    note += " To read a section, or for anything the opening does not say, call wikipedia again with the same topic"
    return f"{text}\n{note} and the user's question.)"


def section_list(article: Article) -> str:
    """Top-level sections with their subsections in brackets; top-level names alone when that is too long."""
    tops: dict[str, list[str]] = {}
    for path in article.sections:
        subs = tops.setdefault(path[0], [])
        if len(path) > 1:
            subs.append(path[-1])
    full = "; ".join(f"{top} ({', '.join(subs)})" if subs else top for top, subs in tops.items())
    if len(full) <= SECTIONS_CHARS:
        return full
    names: list[str] = []
    for top in tops:
        if len("; ".join([*names, top, "and more"])) > SECTIONS_CHARS:
            return "; ".join([*names, "and more"])
        names.append(top)
    return "; ".join(names)


def meanings(article: Article) -> str:
    """A disambiguation page's first meanings, for the model to ask which one."""
    lines = [p.text for p in article.passages if not p.text.endswith(":")]
    return (
        f'"{article.title}" has several meanings on Wikipedia, among them: {"; ".join(lines[:MAX_MEANINGS])}.\n'
        "Ask the user which one they mean, then look that one up with more specific words."
    )


# MARK: - Follow-up questions


# Where reading a section stopped: the section, and the paragraph and
# character to go on from, or `None` once it was read to the end.
Place = tuple[tuple[str, ...], tuple[int, int] | None]


def answer(article: Article, question: str, reading: dict[str, Place] | None = None) -> str:
    """The section `question` names, else the paragraphs that best match it in article order, else the lead.

    Asking for the rest of a section ("keep reading") goes on from where
    `reading` says the last read of it stopped. A question asking to read or
    hear a section, or naming it a section, marks it to read out: a choice
    left to the model was a choice to sum it up.
    """
    reading = {} if reading is None else reading
    asked = set(terms(question))
    going_on = bool(asked & stems(CONTINUE_WORDS))
    read = bool(asked & stems(SECTION_WORDS | CONTINUE_WORDS))
    section = named_section(article, question)
    last = reading.get(article.title)
    if section is None and going_on and last and not asked - stems(SECTION_WORDS | CONTINUE_WORDS):
        section = last[0]
    if section and any(p.path[: len(section)] == section for p in article.passages):
        start = (0, 0)
        if going_on and last and last[0] == section:
            if last[1] is None:
                return f'Wikipedia, "{article.title}": the section "{", ".join(section)}" was read to the end.'
            start = last[1]
        text, stop = read_section(article, section, start, read)
        reading[article.title] = (section, stop)
        return text
    picked = best_passages(article, question)
    if not picked:
        nothing = "(Nothing else in the article matches the question."
        if article.sections:
            nothing += f" Its sections: {section_list(article)}."
        return f"{lead_text(article, more=False)}\n{nothing})"
    parts = fit(article, picked)
    lines = [f'Wikipedia, "{article.title}", the parts that match the question:']
    for i in sorted(parts):
        place = article.passages[i].place
        lines.append(f"({place}) {parts[i]}" if place else parts[i])
    return "\n".join(lines)


def read_section(
    article: Article, section: tuple[str, ...], start: tuple[int, int], read: bool = False
) -> tuple[str, tuple[int, int] | None]:
    """`section` from `start` in whole paragraphs within `READ_CHARS`, and where it stopped (`None` at its end).

    A subsection's paragraphs follow its heading on a line of its own. A
    paragraph that does not fit is cut at a sentence end, and a note says
    the section goes on and how to hear the rest.
    """
    picked = [i for i, p in enumerate(article.passages) if p.path[: len(section)] == section]
    first, offset = start
    budget, path = READ_CHARS, section
    continued = ", continued" if start != (0, 0) else ""
    lines = [f'Wikipedia, "{article.title}", the section "{", ".join(section)}"{continued}{READ_MARK if read else ":"}']
    stop = None
    for i in (i for i in picked if i >= first):
        passage = article.passages[i]
        begin = offset if i == first else 0
        text = passage.text[begin:]
        heading = f"{passage.path[-1]}:" if passage.path != path and begin == 0 else ""
        path = passage.path
        if len(heading) + len(text) <= budget:
            lines += [heading, text] if heading else [text]
            budget -= len(heading) + len(text)
            continue
        if len(lines) > 1 and budget - len(heading) < MIN_PASSAGE_CHARS:
            stop = (i, begin)
            break
        if heading:
            lines.append(heading)
            budget -= len(heading)
        cut, _ = cut_point(text, budget)
        lines.append(text[:cut].rstrip())
        rest = len(text[cut:]) - len(text[cut:].lstrip())
        stop = (i, begin + cut + rest)
        break
    if stop is not None:
        lines.append(
            f'{GOES_ON_NOTE} For the rest, call wikipedia again with the same topic and the question "read the rest '
            f'of the {section[-1]} section".)'
        )
    return "\n".join(lines), stop


def fit(article: Article, picked: list[int]) -> dict[int, str]:
    """The picked paragraphs, in the order given, cut to fit `PASSAGE_CHARS` (`MAX_PASSAGE_CHARS` each)."""
    budget, parts = PASSAGE_CHARS, {}
    for i in picked:
        if budget < MIN_PASSAGE_CHARS:
            break
        parts[i] = clip(article.passages[i].text, min(budget, MAX_PASSAGE_CHARS))
        budget -= len(parts[i])
    return parts


def named_section(article: Article, question: str) -> tuple[str, ...] | None:
    """The first section whose heading is all the question asks for ("read the early life section").

    A question with words beyond the heading ("what did he do at Baidu in his
    career") or asking for the latest is left to `best_passages`.
    """
    asked = set(terms(question)) - stems(SECTION_WORDS | CONTINUE_WORDS)
    if not asked or asked & RECENT:
        return None
    wanted = asked - set(terms(article.title))
    if not wanted:
        return None
    for path in article.sections:
        words = set(terms(path[-1]))
        if words and wanted <= words <= asked:
            return path
    return None


def best_passages(article: Article, question: str) -> list[int]:
    """Indexes of up to `MAX_PASSAGES` passages, best first; none when nothing matches.

    Scored with BM25 over each paragraph and its headings (counted twice). A
    question asking for the latest ("recent", "now") also ranks paragraphs by
    how recent a year they are about.
    """
    asked = set(terms(question))
    recent = bool(asked & RECENT)
    # The article's own name matches everywhere.
    wanted = related(asked - RECENT) - set(terms(article.title))
    docs = [terms(p.text) + 2 * terms(p.place) for p in article.passages]
    if not docs or not (wanted or recent):
        return []
    average = sum(map(len, docs)) / len(docs) or 1
    idf = {w: math.log(1 + (len(docs) - (df := sum(w in d for d in docs)) + 0.5) / (df + 0.5)) for w in wanted}
    years = [p.year for p in article.passages if p.year]
    latest = max(years, default=None)
    scores = []
    for i, doc in enumerate(docs):
        score = 0.0
        for w in wanted:
            if count := doc.count(w):
                score += idf[w] * count * (BM25_K1 + 1) / (count + BM25_K1 * (1 - BM25_B + BM25_B * len(doc) / average))
        year = article.passages[i].year
        if recent and latest and year:
            score += RECENCY_WEIGHT * max(0.0, 1 - (latest - year) / RECENT_YEARS)
        scores.append(score)
    ranked = sorted((i for i, s in enumerate(scores) if s > 0), key=lambda i: (-scores[i], i))
    return ranked[:MAX_PASSAGES]


def related(words: set[str]) -> set[str]:
    """`words` with the members of any `RELATED` group they belong to."""
    found = set(words)
    for group in RELATED:
        stems = {stem(w) for w in group}
        if stems & words:
            found |= stems
    return found


def terms(text: str) -> list[str]:
    """Lowercase words without accents, stop words or plain endings."""
    folded = unicodedata.normalize("NFKD", text.casefold())
    words = WORD.findall("".join(c for c in folded if not unicodedata.combining(c)))
    return [stem(w) for w in words if w not in STOPWORDS and len(w) > 1]


def stems(words: set[str]) -> set[str]:
    return {stem(w) for w in words}


def stem(word: str) -> str:
    """"married" and "marry", "studies" and "study" alike."""
    for ending in ("ing", "ed", "es", "s"):
        if word.endswith(ending) and len(word) - len(ending) >= 3 and not word.isdigit():
            word = word[: -len(ending)]
            break
    return word[:-1] + "y" if word.endswith("i") else word


# MARK: - Saved articles


def saved_articles(runtime: ToolRuntime[AgentContext] | None) -> dict[str, Article]:
    """This call's articles by the words that found them and by title; a throwaway dict without a call."""
    context = runtime.context if runtime else None
    if context is None:
        return {}
    return context.memory.setdefault("wikipedia", {})


def save(saved: dict[str, Article], words: str, article: Article) -> None:
    titles = list(dict.fromkeys(a.title for a in saved.values()))
    if article.title not in titles and len(titles) >= MAX_SAVED_ARTICLES:
        oldest = titles[0]
        for key in [k for k, a in saved.items() if a.title == oldest]:
            del saved[key]
    saved[normalize(words)] = article
    saved[normalize(article.title)] = article


def reading_places(runtime: ToolRuntime[AgentContext] | None) -> dict[str, Place]:
    """Where this call last stopped reading a section, by article title; a throwaway dict without a call."""
    context = runtime.context if runtime else None
    if context is None:
        return {}
    return context.memory.setdefault("wikipedia_reading", {})


def normalize(words: str) -> str:
    return " ".join(WORD.findall(words.casefold()))


# MARK: - Text


def clip(text: str, limit: int) -> str:
    """At most `limit` characters, cut at a sentence end where there is one in the second half."""
    if len(text) <= limit:
        return text
    cut, sentence = cut_point(text, limit)
    return text[:cut] if sentence else text[:cut] + " ..."


def cut_point(text: str, limit: int) -> tuple[int, bool]:
    """Where to cut `text` to at most `limit` characters: the last sentence end in the second half, else the last
    word end; and whether it is a sentence end."""
    head = text[:limit]
    ends = [m.end() for m in SENTENCE_END.finditer(head + " ")]
    if ends and ends[-1] > limit // 2:
        return ends[-1], True
    space = head.rfind(" ")
    return (space if space > 0 else limit), False


def strip_math(text: str) -> str:
    """Removes the TeX that plain-text extracts keep for formulas (`{\\displaystyle ...}`)."""
    out, i = [], 0
    while (start := text.find("{\\displaystyle", i)) >= 0:
        out.append(text[i:start])
        depth, j = 0, start
        while j < len(text):
            depth += {"{": 1, "}": -1}.get(text[j], 0)
            j += 1
            if depth == 0:
                break
        i = j
    out.append(text[i:])
    return "".join(out)


# MARK: - Rate guard


class RateGuard:
    """Keeps every call's requests together under Wikimedia's limits; refuses rather than waits.

    A voice turn cannot wait a minute, so a request over the budget or during
    a pause is not sent and the tool says when lookups resume.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.sent: deque[float] = deque()
        self.in_flight = 0
        self.paused_until = 0.0
        self.last_pause = 0.0

    def admit(self, per_minute: int) -> None:
        """Counts one request, or raises `ToolUnavailableError` saying when lookups resume."""
        now = self.clock()
        if now < self.paused_until:
            wait = math.ceil(self.paused_until - now)
            raise ToolUnavailableError(f"Wikipedia asked for a pause; lookups resume in {wait} seconds.")
        while self.sent and now - self.sent[0] >= WINDOW_SECONDS:
            self.sent.popleft()
        if len(self.sent) >= per_minute:
            wait = math.ceil(WINDOW_SECONDS - (now - self.sent[0]))
            raise ToolUnavailableError(f"Too many Wikipedia lookups this minute; they resume in {wait} seconds.")
        if self.in_flight >= MAX_CONCURRENT_REQUESTS:
            raise ToolUnavailableError("Wikipedia lookups are busy; try again in a moment.")
        self.sent.append(now)

    def pause(self, retry_after: float | None) -> float:
        """Stops requests for Retry-After seconds, else for twice the last pause (at least 5 s)."""
        seconds = retry_after if retry_after is not None else self.last_pause * 2
        seconds = min(MAX_PAUSE_SECONDS, max(MIN_PAUSE_SECONDS, seconds))
        self.last_pause = seconds
        self.paused_until = self.clock() + seconds
        return seconds

    def succeeded(self) -> None:
        self.last_pause = 0.0


guard = RateGuard()


def retry_after(response: httpx.Response) -> float | None:
    """Retry-After in seconds; the date form is treated as absent."""
    try:
        return max(0.0, float(response.headers["retry-after"]))
    except (KeyError, ValueError):
        return None


# MARK: - HTTP


def contact() -> str | None:
    """The operator's contact from `.env`, when it is one printable line."""
    value = os.environ.get(CONTACT_ENV, "").strip()
    if value and len(value) <= MAX_CONTACT_LENGTH and value.isprintable() and ")" not in value:
        return value
    return None


def user_agent() -> str:
    reach = contact()
    return USER_AGENT.replace(")", f"; {reach})") if reach else USER_AGENT


def client() -> httpx.AsyncClient:
    """Replaced in tests with a stub transport."""
    return httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS, headers={"User-Agent": user_agent()})


async def fetch(words: str) -> Article | None:
    """The article the search puts first; Wikipedia's suggested words' instead when that one shares no word with
    `words` or there is none ("Dario Amadei" found a football tournament before "dario amodei")."""
    params = {
        "action": "query",
        "format": "json",
        "formatversion": 2,
        "generator": "search",
        "gsrsearch": words,
        "gsrlimit": 1,
        "gsrinfo": "suggestion",
        "prop": "extracts|pageprops",
        "ppprop": "disambiguation",
        "explaintext": 1,
        "exsectionformat": "wiki",
        "redirects": 1,
    }
    async with client() as http:
        data = await get(http, params)
        article = read_article(data)
        suggestion = data.get("query", {}).get("searchinfo", {}).get("suggestion")
        off = article is None or not set(terms(article.title)) & set(terms(words))
        if off and isinstance(suggestion, str) and normalize(suggestion) != normalize(words):
            article = read_article(await get(http, {**params, "gsrsearch": suggestion})) or article
    return article


def read_article(data: dict[str, Any]) -> Article | None:
    try:
        return parse(data)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise ToolUnavailableError("Wikipedia sent an article that could not be read.") from None


async def get(http: httpx.AsyncClient, params: dict[str, Any]) -> dict[str, Any]:
    """One API request through the rate guard, tried once more after a network failure or a 5xx.

    A 429 or 503 is not tried again: Wikipedia asks for a pause of its
    Retry-After, at least 5 s, and the guard keeps it.
    """
    per_minute = REQUESTS_PER_MINUTE_WITH_CONTACT if contact() else REQUESTS_PER_MINUTE
    response = None
    for attempt in range(2):
        guard.admit(per_minute)
        guard.in_flight += 1
        try:
            response = await http.get(API_URL, params=params)
        except httpx.TransportError:
            response = None
        finally:
            guard.in_flight -= 1
        if response is not None and response.status_code in (429, 503):
            seconds = guard.pause(retry_after(response))
            logger.warning("wikipedia: HTTP {}, lookups paused for {:.0f} s", response.status_code, seconds)
            if response.status_code == 429:
                raise ToolUnavailableError("Wikipedia's request limit is reached; try again later.")
            raise ToolUnavailableError("Wikipedia is not answering.")
        if response is not None and response.status_code < 500:
            break
        if attempt == 0:
            await asyncio.sleep(RETRY_DELAY_SECONDS)
    if response is not None and response.status_code == 200:
        try:
            data = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and "error" not in data:
            guard.succeeded()
            return data
    raise ToolUnavailableError("Wikipedia is not answering.")
