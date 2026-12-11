"""Chat threads on disk: written chats and Watch calls, their turns with steps, and full-text search.

One SQLite file, outside the install folder so it survives a reinstall.
Every method blocks, so callers run them with `asyncio.to_thread`; one
connection behind a lock serves them all.

```text
threads <--(thread_id)-- messages --(turn_id)--> turns --> steps     what the page shows
   |                        |                      +-- exchange        what the model sees next turns
   +--> threads_fts         +--> messages_fts                          search
```

A thread starts with a written message, a Watch call, an answered ring or a
missed one's voicemail (`origin`). Messages are the user's and WatchTalk's words,
typed or spoken, and events (a call started or ended, a missed ring) that
the page shows between them and the model never sees.
"""

import json
import os
import re
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, convert_to_messages

# MARK: - Constants

DEFAULT_DB = Path.home() / ".local" / "state" / "watchtalk" / "chat.sqlite3"
SCHEMA_VERSION = 2
# Snippet markers around a search match: control characters no message holds.
MATCH_START = "\x02"
MATCH_END = "\x03"
ORIGINS = ("chat", "watch", "ring", "voicemail")
SOURCES = ("typed", "spoken", "voicemail")
# The start of a thread's first message, for its name until it has a title.
OPENING_CHARS = 120

SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    id INTEGER PRIMARY KEY,
    origin TEXT NOT NULL CHECK (origin IN ('chat', 'watch', 'ring', 'voicemail')),
    caller TEXT,
    started_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    title TEXT,
    summary TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    thread_id INTEGER NOT NULL REFERENCES threads(id),
    at_ms INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'event')),
    text TEXT NOT NULL,
    turn_id INTEGER,
    source TEXT,
    meta TEXT
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, id);
CREATE INDEX IF NOT EXISTS messages_turn ON messages(turn_id);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY,
    thread_id INTEGER,
    started_ms INTEGER NOT NULL,
    ended_ms INTEGER,
    outcome TEXT,
    stats TEXT,
    trace TEXT,
    exchange TEXT
);
CREATE TABLE IF NOT EXISTS steps (
    turn_id INTEGER NOT NULL REFERENCES turns(id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('model', 'tool')),
    name TEXT NOT NULL,
    args TEXT,
    result TEXT,
    outcome TEXT,
    ms INTEGER,
    stats TEXT,
    PRIMARY KEY (turn_id, seq)
);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text, content='messages', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages WHEN new.role != 'event' BEGIN
    INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE VIRTUAL TABLE IF NOT EXISTS threads_fts USING fts5(
    title, summary, content='threads', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS threads_ai AFTER INSERT ON threads BEGIN
    INSERT INTO threads_fts(rowid, title, summary) VALUES (new.id, coalesce(new.title, ''), coalesce(new.summary, ''));
END;
CREATE TRIGGER IF NOT EXISTS threads_au AFTER UPDATE OF title, summary ON threads BEGIN
    INSERT INTO threads_fts(threads_fts, rowid, title, summary)
        VALUES ('delete', old.id, coalesce(old.title, ''), coalesce(old.summary, ''));
    INSERT INTO threads_fts(rowid, title, summary) VALUES (new.id, coalesce(new.title, ''), coalesce(new.summary, ''));
END;
"""

# Version 1 kept one thread cut into segments: each segment becomes a written thread.
MIGRATE_FROM_1 = """
DROP TRIGGER IF EXISTS messages_ai;
DROP TRIGGER IF EXISTS messages_au;
DROP TRIGGER IF EXISTS segments_au;
DROP TABLE IF EXISTS messages_fts;
DROP TABLE IF EXISTS segments_fts;
CREATE TABLE threads (
    id INTEGER PRIMARY KEY,
    origin TEXT NOT NULL CHECK (origin IN ('chat', 'watch', 'ring', 'voicemail')),
    caller TEXT,
    started_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    title TEXT,
    summary TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    attempts INTEGER NOT NULL DEFAULT 0
);
INSERT INTO threads (id, origin, started_ms, updated_ms, count, title, summary, status, attempts)
    SELECT id, 'chat', started_ms, ended_ms, count, title, summary, status, attempts FROM segments WHERE count > 0;
CREATE TABLE messages_2 (
    id INTEGER PRIMARY KEY,
    thread_id INTEGER NOT NULL REFERENCES threads(id),
    at_ms INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'event')),
    text TEXT NOT NULL,
    turn_id INTEGER,
    source TEXT,
    meta TEXT
);
INSERT INTO messages_2 (id, thread_id, at_ms, role, text, turn_id, source)
    SELECT id, segment_id, at_ms, role, text, turn_id, 'typed' FROM messages;
DROP TABLE messages;
ALTER TABLE messages_2 RENAME TO messages;
DROP TABLE segments;
ALTER TABLE turns ADD COLUMN thread_id INTEGER;
UPDATE turns SET thread_id = (SELECT thread_id FROM messages WHERE messages.turn_id = turns.id LIMIT 1);
"""


# MARK: - Rows


@dataclass(frozen=True)
class Step:
    """One model call or tool call of a turn, in the order they started."""

    seq: int
    kind: str  # "model" or "tool"
    name: str
    args: Any = None
    result: str | None = None
    outcome: str | None = None
    ms: int | None = None
    stats: dict[str, float] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq, "kind": self.kind, "name": self.name, "args": self.args, "result": self.result,
            "outcome": self.outcome, "ms": self.ms, "stats": self.stats,
        }  # fmt: skip


@dataclass(frozen=True)
class Thread:
    id: int
    origin: str  # chat, watch, ring, voicemail
    caller: str | None
    started_ms: int
    updated_ms: int
    count: int
    title: str | None
    summary: str | None
    status: str  # open (a summary is due once it is quiet), done, failed
    opening: str | None = None  # the start of its first message


# MARK: - ChatStore


def _make_private(path: Path):
    """Creates the database owner-only, like the other stores, and narrows an older file and its WAL and
    shared-memory files. SQLite gives new WAL and shared-memory files the database's mode."""
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
    for name in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        if name.exists():
            os.chmod(name, 0o600)


class ChatStore:
    """The threads in one SQLite file. The file is opened, and made, on first use, so a server that never
    chats or calls has none."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._connection: sqlite3.Connection | None = None

    @property
    def _db(self) -> sqlite3.Connection:
        """The connection; callers hold `_lock`."""
        if self._connection is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _make_private(self.path)
            db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 1:
                db.execute("PRAGMA foreign_keys=OFF")
                with db:
                    db.execute("BEGIN")
                    for statement in _statements(MIGRATE_FROM_1):
                        db.execute(statement)
                db.executescript(SCHEMA)
                db.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
                db.execute("INSERT INTO threads_fts(threads_fts) VALUES ('rebuild')")
            else:
                db.executescript(SCHEMA)
            # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- SCHEMA_VERSION is an int constant
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            db.execute("PRAGMA foreign_keys=ON")
            self._connection = db
        return self._connection

    def close(self):
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    # MARK: Writing

    def create_thread(self, origin: str, at_ms: int, caller: str | None = None) -> int:
        assert origin in ORIGINS
        with self._lock:
            return self._db.execute(
                "INSERT INTO threads (origin, caller, started_ms, updated_ms) VALUES (?, ?, ?, ?)",
                (origin, caller, at_ms, at_ms),
            ).lastrowid

    def add_message(
        self, thread_id: int, role: str, text: str, at_ms: int, turn_id: int | None = None,
        source: str | None = None, meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        """Saves a message in its thread. The thread's summary is due again once it is quiet."""
        assert source is None or source in SOURCES
        with self._lock, self._db:
            self._db.execute("BEGIN")
            message_id = self._db.execute(
                "INSERT INTO messages (thread_id, at_ms, role, text, turn_id, source, meta) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (thread_id, at_ms, role, text, turn_id, source, None if meta is None else json.dumps(meta)),
            ).lastrowid
            counts = 0 if role == "event" else 1
            self._db.execute(
                "UPDATE threads SET updated_ms = max(updated_ms, ?), count = count + ?,"
                " status = CASE WHEN ? THEN 'open' ELSE status END, attempts = CASE WHEN ? THEN 0 ELSE attempts END"
                " WHERE id = ?",
                (at_ms, counts, counts, counts, thread_id),
            )
            row = self._db.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            return self._message(row, {})

    def start_turn(self, thread_id: int, started_ms: int) -> int:
        with self._lock:
            return self._db.execute(
                "INSERT INTO turns (thread_id, started_ms) VALUES (?, ?)", (thread_id, started_ms)
            ).lastrowid

    def finish_turn(
        self, turn_id: int, ended_ms: int, outcome: str, stats: dict[str, Any], trace: str | None,
        exchange: list[dict[str, Any]], steps: list[Step],
    ):  # fmt: skip
        """Records how a turn went. The reply message is saved on its own (`add_message`)."""
        with self._lock, self._db:
            self._db.execute("BEGIN")
            self._db.execute(
                "UPDATE turns SET ended_ms = ?, outcome = ?, stats = ?, trace = ?, exchange = ? WHERE id = ?",
                (ended_ms, outcome, json.dumps(stats), trace, json.dumps(exchange), turn_id),
            )
            self._db.executemany(
                "INSERT INTO steps (turn_id, seq, kind, name, args, result, outcome, ms, stats)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        turn_id, s.seq, s.kind, s.name, None if s.args is None else json.dumps(s.args), s.result,
                        s.outcome, s.ms, None if s.stats is None else json.dumps(s.stats),
                    )
                    for s in steps
                ],
            )  # fmt: skip

    def close_unfinished_turns(self, ended_ms: int) -> int:
        """Marks turns a restart cut off as `interrupted`. How many there were."""
        with self._lock:
            return self._db.execute(
                "UPDATE turns SET ended_ms = ?, outcome = 'interrupted', stats = '{}', exchange = '[]'"
                " WHERE ended_ms IS NULL",
                (ended_ms,),
            ).rowcount

    # MARK: Reading

    def thread(self, thread_id: int) -> Thread | None:
        with self._lock:
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- THREAD_SELECT is a constant; values are bound
            row = self._db.execute(f"{THREAD_SELECT} WHERE t.id = ?", (thread_id,)).fetchone()
        return _thread(row) if row is not None else None

    def threads(self) -> list[Thread]:
        """Every thread with a message, the most recently active first."""
        with self._lock:
            # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- THREAD_SELECT is a constant
            rows = self._db.execute(
                f"{THREAD_SELECT} WHERE t.count > 0 ORDER BY t.updated_ms DESC, t.id DESC"
            ).fetchall()
        return [_thread(r) for r in rows]

    def newest_thread(self) -> int | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id FROM threads WHERE count > 0 ORDER BY updated_ms DESC, id DESC LIMIT 1"
            ).fetchone()
        return row[0] if row is not None else None

    def page(
        self, thread_id: int, *, before: int | None = None, after: int | None = None, around: int | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:  # fmt: skip
        """A run of a thread's messages in order: the newest, older than `before`, newer than `after`, or centred
        on `around`."""
        with self._lock:
            if around is not None:
                older = self._db.execute(
                    "SELECT * FROM messages WHERE thread_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
                    (thread_id, around, limit // 2),
                ).fetchall()
                newer = self._db.execute(
                    "SELECT * FROM messages WHERE thread_id = ? AND id >= ? ORDER BY id LIMIT ?",
                    (thread_id, around, limit - len(older)),
                ).fetchall()
                rows = [*reversed(older), *newer]
            elif after is not None:
                rows = self._db.execute(
                    "SELECT * FROM messages WHERE thread_id = ? AND id > ? ORDER BY id LIMIT ?", (thread_id, after, limit)
                ).fetchall()
            else:
                where, args = ("AND id < ?", (before,)) if before is not None else ("", ())
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- where is one of two literals; values are bound
                rows = self._db.execute(
                    f"SELECT * FROM messages WHERE thread_id = ? {where} ORDER BY id DESC LIMIT ?",
                    (thread_id, *args, limit),
                ).fetchall()[::-1]
            has_older = bool(rows) and self._exists(
                "SELECT 1 FROM messages WHERE thread_id = ? AND id < ?", thread_id, rows[0]["id"]
            )
            has_newer = bool(rows) and self._exists(
                "SELECT 1 FROM messages WHERE thread_id = ? AND id > ?", thread_id, rows[-1]["id"]
            )
            turns = self._turns([r["turn_id"] for r in rows if r["role"] == "assistant" and r["turn_id"]])
            return {
                "messages": [self._message(r, turns) for r in rows],
                "has_older": has_older,
                "has_newer": has_newer,
            }

    def search(self, query: str, limit: int) -> list[dict[str, Any]]:
        """Messages in any thread that match every word of `query` (each as a prefix), newest first, with a
        highlighted snippet."""
        match = fts_query(query)
        if not match:
            return []
        with self._lock:
            rows = self._db.execute(
                "SELECT m.id, m.at_ms, m.role, m.thread_id, m.source,"
                f" snippet(messages_fts, 0, '{MATCH_START}', '{MATCH_END}', '…', 16) AS snippet"
                " FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid"
                " WHERE messages_fts MATCH ? ORDER BY m.id DESC LIMIT ?",
                (match, limit),
            ).fetchall()
        return [
            {"id": r["id"], "at": iso(r["at_ms"]), "role": r["role"], "thread_id": r["thread_id"],
             "source": r["source"], "snippet": r["snippet"]}
            for r in rows
        ]  # fmt: skip

    def matching_threads(self, query: str) -> list[int]:
        """Threads whose title or summary match every word of `query`."""
        match = fts_query(query)
        if not match:
            return []
        with self._lock:
            rows = self._db.execute("SELECT rowid FROM threads_fts WHERE threads_fts MATCH ?", (match,)).fetchall()
        return [r[0] for r in rows]

    def history(
        self, thread_id: int, max_chars: int, max_turns: int, note: Callable[[int], BaseMessage] | None = None
    ) -> list[BaseMessage]:
        """The thread's newest finished turns that fit `max_chars`, as the model sees them: words, tool
        exchanges, replies. A line WatchTalk said with no one asking (a call's opening, a voicemail) counts
        as a turn of its own; a turn still running does not count. `note(at_ms)` goes before each of the
        user's messages: the time it was said."""
        with self._lock:
            rows = self._db.execute(
                "SELECT m.role, m.text, m.turn_id, m.at_ms, t.exchange, t.ended_ms FROM messages m"
                " LEFT JOIN turns t ON t.id = m.turn_id"
                " WHERE m.thread_id = ? AND m.role != 'event' AND (m.turn_id IS NULL OR t.ended_ms IS NOT NULL)"
                " ORDER BY m.id DESC LIMIT ?",
                (thread_id, max_turns * 2),
            ).fetchall()
        units: list[tuple[Any, list[sqlite3.Row]]] = []
        for row in reversed(rows):
            key = row["turn_id"] if row["turn_id"] is not None else ("message", len(units))
            if units and units[-1][0] == key:
                units[-1][1].append(row)
            else:
                units.append((key, [row]))
        kept: list[list[BaseMessage]] = []
        used = 0
        for _key, unit in reversed(units[-max_turns:]):
            exchange = unit[0]["exchange"] or "[]"
            size = sum(len(r["text"]) for r in unit) + (len(exchange) if exchange != "[]" else 0)
            if kept and used + size > max_chars:
                break
            used += size
            messages: list[BaseMessage] = []
            for r in unit:
                if r["role"] == "user":
                    if note is not None:
                        messages.append(note(r["at_ms"]))
                    messages.append(HumanMessage(r["text"]))
                    messages.extend(convert_to_messages(json.loads(exchange)))
                elif r["text"]:
                    messages.append(AIMessage(r["text"]))
            if unit[0]["role"] != "user" and exchange != "[]":
                messages[:0] = convert_to_messages(json.loads(exchange))
            kept.append(messages)
        return [m for unit in reversed(kept) for m in unit]

    def thread_for(self, key: str, value: str) -> int | None:
        """The thread with an event whose meta has `key` equal to `value`: a call's session id, a voicemail's id."""
        assert key in ("session_id", "voicemail_id")
        with self._lock:
            row = self._db.execute(
                f"SELECT thread_id FROM messages WHERE role = 'event' AND json_extract(meta, '$.{key}') = ?"
                " ORDER BY id LIMIT 1",
                (value,),
            ).fetchone()
        return row[0] if row is not None else None

    # MARK: Summaries

    def threads_due(self, now_ms: int, quiet_ms: int, max_attempts: int) -> list[Thread]:
        """Threads quiet for longer than `quiet_ms` whose summary is due, oldest first."""
        with self._lock:
            rows = self._db.execute(
                f"{THREAD_SELECT} WHERE t.count > 0 AND t.updated_ms < ?"
                " AND (t.status = 'open' OR (t.status = 'failed' AND t.attempts < ?)) ORDER BY t.updated_ms",
                (now_ms - quiet_ms, max_attempts),
            ).fetchall()
        return [_thread(r) for r in rows]

    def thread_lines(self, thread_id: int) -> list[tuple[str, str]]:
        """The thread's words for its summary: `(role, text)`, spoken and typed alike."""
        with self._lock:
            rows = self._db.execute(
                "SELECT role, text FROM messages WHERE thread_id = ? AND role != 'event' ORDER BY id", (thread_id,)
            ).fetchall()
        return [(r["role"], r["text"]) for r in rows]

    def save_summary(self, thread_id: int, title: str, summary: str):
        with self._lock:
            self._db.execute(
                "UPDATE threads SET title = ?, summary = ?, status = 'done' WHERE id = ?", (title, summary, thread_id)
            )

    def summary_failed(self, thread_id: int):
        with self._lock:
            self._db.execute("UPDATE threads SET status = 'failed', attempts = attempts + 1 WHERE id = ?", (thread_id,))

    # MARK: Helpers

    def _exists(self, sql: str, *args) -> bool:
        return self._db.execute(sql, args).fetchone() is not None

    def _turns(self, ids: list[int]) -> dict[int, dict[str, Any]]:
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        turns = {
            r["id"]: {
                "id": r["id"], "started": iso(r["started_ms"]), "ended": iso(r["ended_ms"]) if r["ended_ms"] else None,
                "ms": r["ended_ms"] - r["started_ms"] if r["ended_ms"] else None, "outcome": r["outcome"],
                "stats": json.loads(r["stats"] or "{}"), "trace": r["trace"], "steps": [],
            }  # fmt: skip
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- marks is only ? placeholders; ids are bound
            for r in self._db.execute(f"SELECT * FROM turns WHERE id IN ({marks})", ids)
        }
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- marks is only ? placeholders; ids are bound
        for r in self._db.execute(f"SELECT * FROM steps WHERE turn_id IN ({marks}) ORDER BY turn_id, seq", ids):
            turns[r["turn_id"]]["steps"].append(
                Step(
                    seq=r["seq"], kind=r["kind"], name=r["name"], args=json.loads(r["args"]) if r["args"] else None,
                    result=r["result"], outcome=r["outcome"], ms=r["ms"],
                    stats=json.loads(r["stats"]) if r["stats"] else None,
                ).as_dict()
            )  # fmt: skip
        return turns

    @staticmethod
    def _message(row: sqlite3.Row, turns: dict[int, dict[str, Any]]) -> dict[str, Any]:
        return {
            "id": row["id"], "at": iso(row["at_ms"]), "role": row["role"], "text": row["text"],
            "thread_id": row["thread_id"], "source": row["source"],
            "meta": json.loads(row["meta"]) if row["meta"] else None,
            "turn": turns.get(row["turn_id"]) if row["role"] == "assistant" else None,
        }  # fmt: skip


THREAD_SELECT = (
    f"SELECT t.*, (SELECT substr(text, 1, {OPENING_CHARS}) FROM messages WHERE thread_id = t.id AND role != 'event'"
    " ORDER BY id LIMIT 1) AS opening FROM threads t"
)


def _thread(row: sqlite3.Row) -> Thread:
    return Thread(
        id=row["id"], origin=row["origin"], caller=row["caller"], started_ms=row["started_ms"],
        updated_ms=row["updated_ms"], count=row["count"], title=row["title"], summary=row["summary"],
        status=row["status"], opening=row["opening"],
    )  # fmt: skip


def _statements(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]


# MARK: - Text


def fts_query(text: str) -> str:
    """An FTS5 query that matches every word of `text` as a prefix. Quoting each word keeps FTS5 syntax out."""
    words = re.findall(r"\w+", text)[:12]
    return " ".join(f'"{w}"*' for w in words)


def iso(ms: int) -> str:
    """Milliseconds since the epoch as an ISO 8601 UTC time."""
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
