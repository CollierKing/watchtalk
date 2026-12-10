"""The owner's todo file: parse it into a tree and change one line at a time (SPEC section 8.5).

The file is the one `.md` file chosen on the settings page (section 8.7). It
carries no markers for WatchTalk: only headings, indentation and `- [ ]` /
`- [x]` lines give it structure. Every other line (`repo: …`, `---`, prose,
links) is kept as it is and never read for meaning.

```text
[file bytes] -> TodoFile.parse -> nodes: heading > item > sub-item (any depth)
             -> one change: insert a line, or flip one checkbox, plus a trace link
             -> re-read: unchanged? -> temp file + rename   changed? -> redo on the new text
```

The agent passes the user's own words; code matches them to lines by their
words (case, punctuation, word order, filler and word endings aside). The
model never sees the file, so the list cannot leak into unrelated answers:

```text
add_todo(text, under?)       -> line named `under`, else a section the text names, else the top -> insert `- [ ] text`
complete_todo(task, done?)   -> best-matching items: one -> flip it; several -> ask which; none -> say so
list_todos(section?)         -> line named `section` -> open items under it, as plain text
```

A line WatchTalk adds or changes ends with its own link block, one link per
change to the MLflow trace of that turn, the newest `KEEP_TRACES` kept:

    - [ ] washer fluid <sup><a href="…" target="_blank" title="watchtalk · added 2026-11-22 14:05">v1</a></sup>

It goes before Herdr Queue's trailing `<sup>…or1…</sup>` block, which Herdr
Queue only recognises at the end of a line.
"""

import asyncio
import html
import os
import re
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Literal

import jellyfish
from langchain.tools import ToolRuntime, tool
from langchain_core.messages import HumanMessage
from loguru import logger
from pydantic import BaseModel, Field

from watchtalk_server.toolkit import AgentContext, ToolInputError, ToolUnavailableError

# MARK: - Constants

# A todo file larger than this is not a todo file; the tools refuse it.
MAX_FILE_BYTES = 1024 * 1024
MAX_TODO_LENGTH = 200
# Rounds of `plain_text` a new todo gets; markup still left after them loses its angle brackets.
MARKUP_PASSES = 4
# Trace links kept per line, newest last.
KEEP_TRACES = 3
# How often an edit is redone when the file changed between reading and writing.
MAX_ATTEMPTS = 3
TRACE_TITLE_PREFIX = "watchtalk"
DEFAULT_INDENT_UNIT = "\t"

LINE = re.compile(r"([^\r\n]*)(\r\n|\n|\r|$)")
HEADING = re.compile(r"^(?P<hashes>#{1,6})[ \t]+(?P<text>.+?)(?:[ \t]+#+)?[ \t]*$")
ITEM = re.compile(r"^(?P<indent>[ \t]*)(?P<marker>[-*+])[ \t]+\[(?P<mark>[ xX])\](?:[ \t]+(?P<body>.*))?$")
CHECKBOX = re.compile(r"^(?P<head>[ \t]*[-*+][ \t]+\[)[ xX](?P<tail>\].*)$")
FENCE = re.compile(r"^[ \t]*(```|~~~)")
THEMATIC_BREAK = re.compile(r"^[ \t]{0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")

# Plain text: what the model and the caller see of a line.
SUP = re.compile(r"<sup\b[^>]*>.*?</sup>", re.IGNORECASE | re.DOTALL)
AUTOLINK = re.compile(r"<(https?://[^<>\s]+)>")
MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)\s]*(?:\s+\"[^\"]*\")?\)")
HTML_LINK = re.compile(r"<a\b[^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)
TAG = re.compile(r"</?[A-Za-z][^<>]*>")
EMPHASIS = re.compile(r"~~|\*\*|__|`")
LINK_SYNTAX = re.compile(r"!\[|\]\s*\(")

# Link blocks: ours (every anchor labelled vN with a "watchtalk …" title), and
# any blocks of links only at the end of a line (Herdr Queue's `or1`).
ANCHOR = re.compile(r"<a\b(?P<attributes>[^<>]*)>(?P<label>[^<>]*)</a>")
ATTRIBUTE = re.compile(r'(?P<name>[a-z-]+)="(?P<value>[^"]*)"')
LINK_BLOCK = re.compile(r"<sup>(?P<inner>\s*(?:<a\b[^<>]*>[^<>]*</a>\s*)+)</sup>")
TRAILING_BLOCKS = re.compile(r"(?:[ \t]*<sup>\s*(?:<a\b[^<>]*>[^<>]*</a>\s*)+</sup>)+[ \t]*$")
TRACE_LABEL = re.compile(r"v(\d+)")

# MARK: - Model


@dataclass
class Node:
    """A heading or a checkbox item. `id` is its index in `TodoFile.nodes` for one parse."""

    id: int
    kind: Literal["heading", "item"]
    line: int
    text: str  # plain text, see `plain_text`
    parent: int | None
    depth: int  # heading level, or the item's indent width
    checked: bool = False
    children: list[int] = field(default_factory=list)
    # Last line of the node's own block: an item with its sub-lines, or a
    # heading up to its first sub-heading. Blank lines and `---` at the end
    # are not part of it.
    end: int = 0


@dataclass(frozen=True)
class TraceLink:
    url: str
    action: str  # "added", "checked", "unchecked"
    at: datetime

    @property
    def title(self) -> str:
        return f"{TRACE_TITLE_PREFIX} · {self.action} {self.at:%Y-%m-%d %H:%M}"


# MARK: - Plain text


def plain_text(body: str) -> str:
    """A line's text without link blocks, URLs of links, HTML tags or emphasis marks."""
    text = SUP.sub(" ", body)
    text = AUTOLINK.sub(r"\1", text)
    text = MD_LINK.sub(r"\1", text)
    text = HTML_LINK.sub(r"\1", text)
    text = TAG.sub(" ", text)
    text = EMPHASIS.sub("", html.unescape(text))
    return " ".join(text.split())


def todo_text(raw: str) -> str:
    """The text for a new item: one line, without a checkbox the model may have added, and as plain text.

    The model may have copied links, images or HTML from a tool's result; the
    owner's Markdown app would render them, and load a remote image. Entities
    can hide markup until they are decoded, so this repeats until nothing changes.
    """
    text = " ".join(raw.split())
    text = re.sub(r"^(?:[-*+][ \t]*)?(?:\[[ xX]?\][ \t]*)?", "", text).strip()
    for _ in range(MARKUP_PASSES):
        cleaned = plain_text(text)
        if cleaned == text:
            break
        text = cleaned
    else:
        text = re.sub(r"[<>]", "", text)
    # What `MD_LINK` does not match (nested brackets, other titles) still never
    # forms a link or an image: no `![`, and a space between `]` and `(`.
    text = LINK_SYNTAX.sub(lambda m: "[" if m.group() == "![" else "] (", text)
    if not text:
        raise ToolInputError("The todo text is empty; say what the todo is.")
    if len(text) > MAX_TODO_LENGTH:
        raise ToolInputError(f"Keep the todo under {MAX_TODO_LENGTH} characters, like the other items.")
    return text


# MARK: - TodoFile


class TodoFile:
    """One parse of the file. Lines keep their own endings, so unchanged lines are written back byte for byte.

    Make one change per parse: a change moves lines, so `nodes` no longer
    match the text after it.
    """

    def __init__(self, text: str):
        self.lines: list[str] = []
        self.endings: list[str] = []
        for match in LINE.finditer(text):
            if match.start() == len(text) and match.end() == len(text):
                break
            self.lines.append(match[1])
            self.endings.append(match[2])
        self.nodes: list[Node] = []
        self._parse()

    def text(self) -> str:
        return "".join(line + ending for line, ending in zip(self.lines, self.endings))

    # MARK: Parsing

    def _parse(self):
        headings: list[Node] = []
        items: list[Node] = []
        fenced = False
        for number, line in enumerate(self.lines):
            if FENCE.match(line):
                fenced = not fenced
                continue
            if fenced:
                continue
            if heading := HEADING.match(line):
                level = len(heading["hashes"])
                while headings and headings[-1].depth >= level:
                    headings.pop()
                node = self._add(
                    "heading",
                    number,
                    plain_text(heading["text"]),
                    headings[-1] if headings else None,
                    level,
                )
                headings.append(node)
                items = []
                continue
            item = ITEM.match(line)
            if not item or not plain_text(item["body"] or ""):
                continue
            width = len(item["indent"].expandtabs(4))
            while items and items[-1].depth >= width:
                items.pop()
            parent = items[-1] if items else (headings[-1] if headings else None)
            node = self._add(
                "item",
                number,
                plain_text(item["body"]),
                parent,
                width,
                checked=item["mark"] != " ",
            )
            items.append(node)
        for node in self.nodes:
            node.end = self._end_of(node)

    def _add(self, kind, line, text, parent: Node | None, depth, checked=False) -> Node:
        node = Node(
            len(self.nodes),
            kind,
            line,
            text,
            parent.id if parent else None,
            depth,
            checked,
        )
        self.nodes.append(node)
        if parent:
            parent.children.append(node.id)
        return node

    def _end_of(self, node: Node) -> int:
        """The last content line of the node's block (see `Node.end`)."""
        end = node.line
        fenced = False
        for number in range(node.line + 1, len(self.lines)):
            line = self.lines[number]
            if not fenced and HEADING.match(line):
                break
            if not line.strip():
                continue
            if node.kind == "item" and not fenced and len(_indent(line).expandtabs(4)) <= node.depth:
                break
            if FENCE.match(line):
                fenced = not fenced
            if fenced or not THEMATIC_BREAK.match(line):
                end = number
        return end

    # MARK: Queries

    def path(self, node: Node) -> tuple[str, ...]:
        parts = [node.text]
        while node.parent is not None:
            node = self.nodes[node.parent]
            parts.append(node.text)
        return tuple(reversed(parts))

    def find(self, path: tuple[str, ...], occurrence: int = 0) -> Node | None:
        """The `occurrence`-th node with this path, to find a node again after the file changed."""
        found = [n for n in self.nodes if self.path(n) == path]
        return found[occurrence] if occurrence < len(found) else None

    def occurrence(self, node: Node) -> int:
        path = self.path(node)
        return [n.id for n in self.nodes if self.path(n) == path].index(node.id)

    def descendants(self, node: Node | None) -> list[Node]:
        """Every node under `node` (the whole file for None), in file order."""
        if node is None:
            return list(self.nodes)
        found: list[Node] = []
        stack = list(reversed(node.children))
        while stack:
            child = self.nodes[stack.pop()]
            found.append(child)
            stack.extend(reversed(child.children))
        return found

    # MARK: Changes

    def add_item(self, parent: Node | None, text: str, trace: TraceLink | None = None) -> int:
        """Inserts `- [ ] text` as the parent's last child, or at the top of the file; returns its line."""
        body = todo_text(text)
        if trace:
            body = with_trace(body, trace)
        indent, marker, after = self._placement(parent) if parent else self._top_placement()
        ending = self._ending()
        index = after + 1
        # A new last line keeps the file's choice of ending with a newline or not.
        final_newline = not self.lines or bool(self.endings[-1])
        new_ending = ending if index < len(self.lines) or final_newline else ""
        if after >= 0 and not self.endings[after]:
            self.endings[after] = ending
        self.lines.insert(index, f"{indent}{marker} [ ] {body}")
        self.endings.insert(index, new_ending)
        return index

    def set_checked(self, node: Node, done: bool, trace: TraceLink | None = None) -> bool:
        """Sets the item's checkbox; False when it already was so (nothing changes)."""
        if node.kind != "item":
            raise ValueError("only items have a checkbox")
        if node.checked == done:
            return False
        match = CHECKBOX.match(self.lines[node.line])
        line = f"{match['head']}{'x' if done else ' '}{match['tail']}"
        if trace:
            item = ITEM.match(line)
            line = line[: item.start("body")] + with_trace(item["body"], trace)
        self.lines[node.line] = line
        node.checked = done
        return True

    def _top_placement(self) -> tuple[str, str, int]:
        """(indent, bullet marker, line to insert after) for an item that belongs to no section.

        It goes first in the file, after leading blank lines and YAML front
        matter: at the end it would read as part of the last section.
        """
        start = 0
        if self.lines and self.lines[0].strip() == "---":
            close = next((n for n in range(1, len(self.lines)) if self.lines[n].strip() in ("---", "...")), None)
            if close is not None:
                start = close + 1
        while start < len(self.lines) and not self.lines[start].strip():
            start += 1
        top = [n for n in self.nodes if n.kind == "item" and n.parent is None]
        marker = ITEM.match(self.lines[top[0].line])["marker"] if top else "-"
        return "", marker, start - 1

    def _placement(self, parent: Node) -> tuple[str, str, int]:
        """(indent, bullet marker, line to insert after) for a new last child of `parent`."""
        items = [self.nodes[c] for c in parent.children if self.nodes[c].kind == "item"]
        if items:
            sibling = ITEM.match(self.lines[items[-1].line])
            return sibling["indent"], sibling["marker"], parent.end
        if parent.kind == "heading":
            return "", "-", parent.end
        own = ITEM.match(self.lines[parent.line])
        return own["indent"] + self._indent_unit(), own["marker"], parent.end

    def _indent_unit(self) -> str:
        """The file's usual step from an item to its sub-item, e.g. a tab or two spaces."""
        steps: Counter[str] = Counter()
        for node in self.nodes:
            if node.kind == "item" and node.parent is not None and self.nodes[node.parent].kind == "item":
                outer, inner = (
                    _indent(self.lines[self.nodes[node.parent].line]),
                    _indent(self.lines[node.line]),
                )
                if inner.startswith(outer) and len(inner) > len(outer):
                    steps[inner[len(outer) :]] += 1
        return steps.most_common(1)[0][0] if steps else DEFAULT_INDENT_UNIT

    def _ending(self) -> str:
        endings = Counter(e for e in self.endings if e)
        return endings.most_common(1)[0][0] if endings else "\n"


def _indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


# MARK: - Trace links


def with_trace(body: str, trace: TraceLink) -> str:
    """The item text with `trace` added to its own link block, made before any trailing link blocks if new."""
    for block in LINK_BLOCK.finditer(body):
        anchors = [_anchor(a) for a in ANCHOR.finditer(block["inner"])]
        if all(TRACE_LABEL.fullmatch(label) and title.startswith(TRACE_TITLE_PREFIX) for _, title, label in anchors):
            number = max(int(label[1:]) for _, _, label in anchors) + 1
            kept = [*anchors, (trace.url, trace.title, f"v{number}")][-KEEP_TRACES:]
            return body[: block.start()] + _render(kept) + body[block.end() :]
    block = _render([(trace.url, trace.title, "v1")])
    if trailing := TRAILING_BLOCKS.search(body):
        return f"{body[: trailing.start()].rstrip()} {block} {body[trailing.start() :].strip()}"
    return f"{body.rstrip()} {block}"


def _anchor(match: re.Match) -> tuple[str, str, str]:
    attributes = {a["name"]: html.unescape(a["value"]) for a in ATTRIBUTE.finditer(match["attributes"])}
    return attributes.get("href", ""), attributes.get("title", ""), match["label"]


def _render(anchors: list[tuple[str, str, str]]) -> str:
    links = (
        f'<a href="{html.escape(url, quote=True)}" target="_blank" title="{html.escape(title, quote=True)}">{label}</a>'
        for url, title, label in anchors
    )
    return "<sup>" + " ".join(links) + "</sup>"


# MARK: - Reading and writing


def read(path: str | None) -> bytes:
    """The file's bytes, or `ToolUnavailableError` saying why the tools cannot use it."""
    if not path:
        raise ToolUnavailableError("No todo file is set; the owner picks one on the settings page.")
    try:
        size = os.stat(path).st_size
        if size > MAX_FILE_BYTES:
            raise ToolUnavailableError("The todo file is too large to edit.")
        return Path(path).read_bytes()
    except OSError:
        raise ToolUnavailableError("The todo file set on the settings page cannot be read.") from None


def parse(data: bytes) -> TodoFile:
    try:
        return TodoFile(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise ToolUnavailableError("The todo file is not UTF-8 text.") from None


def load(path: str | None) -> TodoFile:
    return parse(read(path))


def edit[R](path: str | None, change: Callable[[TodoFile], R]) -> tuple[R, int]:
    """Applies `change` to a fresh parse and writes the result atomically; returns its value and bytes written.

    `change` edits the `TodoFile` in place and returns a value; when the
    text is unchanged nothing is written. If the file changed on disk after
    it was read, the change is redone on the new text, so an edit made at the
    same moment (in Obsidian, or by Herdr Queue) is kept.
    """
    for _ in range(MAX_ATTEMPTS):
        original = read(path)
        todo = parse(original)
        before = todo.text()
        value = change(todo)
        updated = todo.text()
        if updated == before:
            return value, 0
        data = updated.encode("utf-8")
        if _replace_if_unchanged(Path(path), original, data):
            return value, len(data)
    raise ToolUnavailableError("The todo file kept changing while saving; nothing was saved.")


def _replace_if_unchanged(path: Path, original: bytes, data: bytes) -> bool:
    """Writes `data` to a temporary file beside `path` and renames it over `path`, unless `path` changed."""
    mode = path.stat().st_mode & 0o7777
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if path.read_bytes() != original:
            Path(tmp).unlink(missing_ok=True)
            return False
        os.replace(tmp, path)
        return True
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# MARK: - Matching what was said

# Shortest word compared by sound: shorter words share Metaphone keys too often.
MIN_SOUND_LENGTH = 4
# Lines named when the user has to pick one.
MAX_CHOICES = 5
# Share of the spoken words an item and its parents must contain to count as the one meant.
MIN_COVER = 0.6
# Words a spoken name or task carries that list text usually does not.
FILLER = frozenset(
    "a an the my our i it is and to do done on in of for under up list lists section todo todos item items".split()
)


def words(text: str) -> str:
    """Lowercase words only, for comparing what was said with item text."""
    return " ".join(re.findall(r"\w+", text.casefold()))


def stem(word: str) -> str:
    """A rough word root, the same for both sides: errands/errand, picked/pick, transferred/transfer."""
    for suffix in ("ing", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[: -len(suffix)]
            if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "aeiouls":
                word = word[:-1]
            return word
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def keywords(text: str) -> frozenset[str]:
    """The words that name something, as roots, without `FILLER`."""
    return frozenset(stem(w) for w in words(text).split() if w not in FILLER)


@cache
def sound(word: str) -> str | None:
    """A word's Metaphone key ("rights" and "writes" share one), for words long enough to compare."""
    return jellyfish.metaphone(word) or None if len(word) >= MIN_SOUND_LENGTH else None


def matched(wanted: frozenset[str], have: frozenset[str]) -> frozenset[str]:
    """The wanted words that `have` holds: the same root, else the same sound (speech-to-text mishears words)."""
    sounds = {sound(w) for w in have} - {None}
    return frozenset(w for w in wanted if w in have or (sound(w) or "") in sounds)


def named_nodes(todo: TodoFile, name: str | None) -> list[Node]:
    """Headings and items a spoken name fits: the same words, else all of its words, ignoring filler.

    "my errands" fits "Errands"; "the black friday list" fits "Finalize black friday list".
    "IBKR > Transfer Funds to Sofi" names the item and one of its parents.
    """
    *parents, last = (name or "").split(">")
    wanted = keywords(last)
    if not wanted:
        return []
    found = (
        [n for n in todo.nodes if keywords(n.text) == wanted]
        or [n for n in todo.nodes if wanted <= keywords(n.text)]
        or [n for n in todo.nodes if matched(wanted, keywords(n.text)) == wanted]
    )
    for parent in filter(keywords, parents):
        found = [
            n
            for n in found
            if any(matched(keywords(parent), keywords(a)) == keywords(parent) for a in todo.path(n)[:-1])
        ]
    return found


def said_by_user(name: str | None, said: frozenset[str] | None) -> bool:
    """Whether a name the model passed has words in it the user said (`said` None: unknown, so yes).

    The model sometimes fills `under` with a section the user never named; that one is ignored.
    """
    named = keywords(name or "") - {"none", "null"}
    return bool(named) and (said is None or bool(matched(named, said)))


def sections_named_in(todo: TodoFile, text: str) -> list[Node]:
    """The deepest headings or parent items whose words all appear in a todo's text.

    "write the eval report for speculator" names the Speculator heading.
    """
    have = keywords(text)
    found = [
        n for n in todo.nodes if (n.kind == "heading" or n.children) and keywords(n.text) and keywords(n.text) <= have
    ]
    deepest = max((len(todo.path(n)) for n in found), default=0)
    return [n for n in found if len(todo.path(n)) == deepest]


def matching_items(todo: TodoFile, task: str, done: bool, said: frozenset[str] | None = None) -> list[Node]:
    """The items a spoken task could mean (see `_matching_items`), narrowed by the conversation.

    Of several, the one whose parents share the most words with what the user said this session wins:
    after "syncing of fitness sessions", "test" means the "test" under it, not "Clef testing" elsewhere.
    """
    found = _matching_items(todo, task, done)
    if len(found) < 2 or not said:
        return found
    scores = [len(matched(keywords(" ".join(todo.path(n)[:-1])), said)) for n in found]
    best = max(scores)
    if best and scores.count(best) == 1:
        return [found[scores.index(best)]]
    return found


def _matching_items(todo: TodoFile, task: str, done: bool) -> list[Node]:
    """The items a spoken task could mean: those sharing the most of its words, counting their parents' words.

    Of equally good items, those not yet in the wanted state come first.
    """
    if ">" in task:
        return [n for n in named_nodes(todo, task) if n.kind == "item"]
    wanted = keywords(task)
    scored: list[tuple[tuple[int, int, int], Node]] = []
    for node in todo.nodes:
        text = keywords(node.text)
        own = matched(wanted, text)
        if node.kind != "item" or not own:
            continue
        with_parents = matched(wanted, text.union(*(keywords(a) for a in todo.path(node)[:-1])))
        if len(with_parents) >= MIN_COVER * len(wanted):
            # More words found, then more in the item itself, then more spelled the same.
            scored.append(((len(with_parents), len(own), len(wanted & text)), node))
    best = max((score for score, _ in scored), default=None)
    found = [node for score, node in scored if score == best]
    return [n for n in found if n.checked != done] or found


def open_subitems(todo: TodoFile, node: Node) -> list[Node]:
    return [n for n in todo.descendants(node) if n.kind == "item" and not n.checked]


# MARK: - Tool arguments


class AddTodoArgs(BaseModel):
    text: str = Field(
        description="The todo, short like a list item, e.g. 'washer fluid' or 'book camping for December'.",
        min_length=1,
        max_length=MAX_TODO_LENGTH,
    )
    under: str | None = Field(
        None,
        description="The section or item the user named for it, in their words, e.g. 'errands'; null if they named none.",
    )


class CompleteTodoArgs(BaseModel):
    task: str = Field(
        description="The todo the user did, in their words, e.g. 'picked up the prescription'.",
        min_length=1,
        max_length=300,
    )
    done: bool = Field(True, description="Only to mark it not done again: false. Leave out to check it off.")
    whole_item: bool = Field(
        False,
        description=(
            "True only after the user confirmed checking off an item whose sub-items are still open; "
            "checks the item and every open sub-item."
        ),
    )


class ListTodosArgs(BaseModel):
    section: str | None = Field(
        None,
        description="The section or item the user asked about, e.g. 'errands'; null for the whole list.",
    )


# MARK: - Tools


def _trace(runtime: ToolRuntime[AgentContext], action: str) -> TraceLink | None:
    """This turn's MLflow trace link, stamped with the owner's local time; None when tracing is off."""
    url = runtime.context.trace_link()
    if not url:
        return None
    zone = runtime.context.settings.zone()
    return TraceLink(url, action, datetime.now(zone) if zone else datetime.now().astimezone())


def _said(runtime: ToolRuntime[AgentContext]) -> frozenset[str] | None:
    """The words of everything the user said this session, or None when the tool cannot see the messages."""
    messages = (runtime.state or {}).get("messages") if isinstance(runtime.state, dict) else None
    if not messages:
        return None
    said = [m.content for m in messages if isinstance(m, HumanMessage) and isinstance(m.content, str)]
    return keywords(" ".join(said))


def _where(todo: TodoFile, node: Node | None) -> str:
    return " > ".join(todo.path(node)) if node else "the top of the list"


def _listed(todo: TodoFile, nodes: list[Node]) -> str:
    return "; ".join(f"{i}) {_where(todo, n)}" for i, n in enumerate(nodes[:MAX_CHOICES], 1))


def _names(nodes: list[Node]) -> str:
    return ", ".join(f"'{n.text}'" for n in nodes)


async def _write[R](
    path: str,
    find: tuple[tuple[str, ...], int] | None,
    change: Callable[[TodoFile, Node | None], R],
) -> R:
    """Re-finds the chosen node in a fresh read and applies `change` to it (see `edit`)."""

    def apply(todo: TodoFile) -> R:
        node = todo.find(*find) if find else None
        if find and node is None:
            raise ToolInputError("That part of the todo list changed meanwhile; call the tool again.")
        return change(todo, node)

    value, size = await asyncio.to_thread(edit, path, apply)
    # Section 8.4: the size only, never the text.
    logger.info(f"Todo file saved ({size} bytes)" if size else "Todo file unchanged")
    return value


@tool(args_schema=AddTodoArgs)
async def add_todo(text: str, runtime: ToolRuntime[AgentContext], under: str | None = None) -> str:
    """Add a todo to the user's todo list, under the section or item it belongs to."""
    path = runtime.context.settings.notes_file
    todo = await asyncio.to_thread(load, path)
    text = todo_text(text)
    named = said_by_user(under, _said(runtime))
    found = named_nodes(todo, under) if named else []
    if len(found) > 1:
        raise ToolInputError(
            f"Several parts of the todo list match {under!r}: {_listed(todo, found)}. Ask the user which one, then call again with `under` set to it as listed."
        )
    missing = named and not found
    found = found or sections_named_in(todo, text)
    parent = found[0] if len(found) == 1 else None
    find = (todo.path(parent), todo.occurrence(parent)) if parent else None
    await _write(path, find, lambda t, node: t.add_item(node, text, _trace(runtime, "added")))
    where = f"under {_where(todo, parent)}" if parent else "at the top of the list"
    if missing:
        return f"Nothing on the todo list is called {under!r}, so '{text}' went {where}."
    return f"Added '{text}' {where}."


@tool(args_schema=CompleteTodoArgs)
async def complete_todo(
    task: str, runtime: ToolRuntime[AgentContext], done: bool = True, whole_item: bool = False
) -> str:
    """Check off a todo the user says they did, or mark one not done again."""
    path = runtime.context.settings.notes_file
    todo = await asyncio.to_thread(load, path)
    matches = matching_items(todo, task, done, _said(runtime))
    if not matches:
        raise ToolInputError(f"No item on the todo list matches {task!r}. Tell the user; do not guess another item.")
    if len(matches) > 1:
        raise ToolInputError(
            f"Several items match: {_listed(todo, matches)}. Ask the user which one. Once they pick one (by "
            "number, by name, or by saying yes to one you named), call again with `task` set to it exactly as "
            "listed here; never ask the user to spell it out."
        )
    item = matches[0]
    open_below = open_subitems(todo, item) if done and not item.checked and not whole_item else []
    if open_below:
        raise ToolInputError(
            f"Not checked off: '{item.text}' ({_where(todo, item)}) still has open sub-items: "
            f"{_listed(todo, open_below)}. Ask the user whether they meant one of these, or the whole item with its "
            "sub-items; for the whole item, call again with whole_item=true, which checks it and every open sub-item."
        )
    state = "done" if done else "not done"
    # The whole item: the item and its open sub-items, as the agent offers it ("including those sub-items").
    below = open_subitems(todo, item) if done and whole_item else []
    if item.checked == done and not below:
        return f"'{item.text}' ({_where(todo, item)}) was already marked {state}; nothing changed."
    action = "checked" if done else "unchecked"

    def change(t: TodoFile, node: Node) -> None:
        for each in [node, *(open_subitems(t, node) if below else [])]:
            t.set_checked(each, done, _trace(runtime, action))

    await _write(path, (todo.path(item), todo.occurrence(item)), change)
    if below:
        return f"Marked '{item.text}' ({_where(todo, item)}) and its sub-items {_names(below)} {state}."
    return f"Marked '{item.text}' ({_where(todo, item)}) {state}."


@tool(args_schema=ListTodosArgs)
async def list_todos(runtime: ToolRuntime[AgentContext], section: str | None = None) -> str:
    """The open items on the user's todo list, or in one section of it."""
    todo = await asyncio.to_thread(load, runtime.context.settings.notes_file)
    node = None
    if keywords(section or "") - {"none", "null"}:
        found = named_nodes(todo, section)
        if len(found) > 1:
            raise ToolInputError(
                f"Several parts of the todo list match {section!r}: {_listed(todo, found)}. Ask the user which one."
            )
        if not found:
            headings = ", ".join(n.text for n in todo.nodes if n.kind == "heading") or "none"
            raise ToolInputError(f"No section matches {section!r}. The headings are: {headings}.")
        node = found[0]
    return open_items_text(todo, node)


def open_items_text(todo: TodoFile, under: Node | None) -> str:
    """Every open item as an indented list. A done item is shown, marked done, only above open sub-items."""
    base = len(todo.path(under)) if under else 0
    nodes = todo.descendants(under)
    shown = {n.id for n in nodes if n.kind == "heading" or not n.checked}
    for node in nodes:
        if node.kind == "item" and not node.checked:
            parent = node.parent
            while parent is not None and (under is None or parent != under.id):
                shown.add(parent)
                parent = todo.nodes[parent].parent
    lines: list[str] = []
    count = 0
    for node in nodes:
        if node.id not in shown:
            continue
        indent = "  " * (len(todo.path(node)) - 1 - base)
        if node.kind == "heading":
            lines.append(f"{indent}{node.text}:")
        elif node.checked:
            lines.append(f"{indent}- {node.text} (done)")
        else:
            count += 1
            lines.append(f"{indent}- {node.text}")
    title = f"Open items under {_where(todo, under)}" if under else "Open items on the todo list"
    if count == 0:
        return f"{title}: none."
    return f"{title} ({count}):\n" + "\n".join(lines)


TOOLS = (add_todo, complete_todo, list_todos)

HINTS: dict[str, str] = {
    "add_todo": "Call add_todo right away with a short text; set `under` only to a section the user named, in their words.",
    "complete_todo": (
        "When the user says they did, finished, booked, picked up or sent something on their todo list, call "
        "complete_todo in that reply with `task` in their words (done=false to uncheck); say it is done only for "
        "the items its reply marked."
    ),
}
