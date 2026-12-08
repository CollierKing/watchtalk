"""Chore tools: log a household chore and say when it was last done (SPEC section 8.5).

Chores are not todos: they recur, and each time one is done is a dated entry
in the owner's Google Sheet. The sheet and its ranges come from the settings
page (section 8.7); the Google sign-in from `.env` (`sheets.GoogleAuth`).

```text
log_chore(chore, date?)            -> chore list + log -> match the name -> append [Chore, Date] after the log's last row
change_chore(chore, date?, ...)    -> chore list + log -> the entry -> its date changed, or the entry removed
chore_status(chore?)               -> chore list + log (+ cadence) -> last done, days since, due or overdue
```

- The chore list is one column under a header. The log's Chore column is a
  strict dropdown of it, so a logged name is always one of the list's.
- New entries are appended after the log's last row and take the format and
  dropdown of the row above. The owner's summary tab takes the latest date
  per chore (`MAXIFS`), so the log's order does not matter.
- A date the model passes is parsed here ("2026-11-30", "11/30/26",
  "November 30", "yesterday", "3 days ago", "last Tuesday"); none is today
  in the owner's time zone. The model does not know today's date, so a
  relative day is passed as words, not computed.
- Last dates and day counts are computed here from the log (the latest
  entry per chore), never read from the summary tab's formulas.

Tool arguments, chore names and dates never reach the logs (section 8.4).
"""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel, Field

from watchtalk_server.sheets import GoogleAuth, GoogleSheets, SheetRange, SheetsError, Tab, parse_range
from watchtalk_server.todos import MIN_COVER, keywords, matched
from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.toolkit import AgentContext, ToolInputError, ToolUnavailableError

# MARK: - Constants

MAX_CHORE_LENGTH = 100
# Days back a chore can be logged ("last Tuesday", "a month ago").
MAX_DAYS_BACK = 366
# Chores named when the user has to pick one, or listed without a chore.
MAX_CHOICES = 8
MAX_LISTED = 3
# A name that matches nothing gets the whole list, so the model can map a
# synonym ("fridge" to "Clean Refrigerator"); a longer list is cut.
MAX_LIST_CHARS = 1500
# Google Sheets' day 0.
SERIAL_EPOCH = date(1899, 12, 30)
TEXT_DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y")
MAX_DATE_LENGTH = 40
# A date the model passes: with a year, then without one (the latest such day not after today).
SPOKEN_DATE_FORMATS = (
    "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y", "%m.%d.%Y", "%m.%d.%y", "%m %d %Y", "%m %d %y",
    "%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y", "%A %B %d %Y", "%a %b %d %Y",
)  # fmt: skip
YEARLESS_DATE_FORMATS = ("%m/%d", "%m-%d", "%B %d", "%b %d", "%d %B", "%d %b", "%A %B %d")
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DAYS_AGO = re.compile(r"(\d{1,3}|a|one|two|three|four|five|six|seven) (day|week)s? (ago|back|earlier)")
NUMBER_WORDS = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}
ORDINAL = re.compile(r"(?<=\d)(st|nd|rd|th)\b")
# A `chore` of only these words asks about all chores ("which chores are overdue").
OVERVIEW_WORDS = keywords(
    "all any every which what chores due overdue next late list are need should have soon upcoming coming doing today this week"
)

# MARK: - Sheet


@dataclass(frozen=True)
class Chore:
    name: str
    cadence: int | None  # days between completions, when the sheet says


@dataclass(frozen=True)
class Entry:
    name: str
    day: date
    row: int = 0  # 0-based row on the log's tab


@dataclass(frozen=True)
class Setup:
    """The settings page's chore sheet, its ranges parsed."""

    spreadsheet: str
    chores: SheetRange
    log: SheetRange
    cadence: SheetRange | None


@dataclass(frozen=True)
class Sheet:
    chores: list[Chore]
    log: list[Entry]
    end_row: int = 1  # 0-based: the first row after the log's last filled one

    def entries(self, name: str) -> list[Entry]:
        return [e for e in self.log if e.name == name]

    def last(self, name: str) -> date | None:
        return max((e.day for e in self.entries(name)), default=None)


def setup(settings: ToolSettings) -> Setup:
    """The chore sheet from the settings page, or `ToolUnavailableError` when it is not set."""
    if not (settings.chores_sheet and settings.chores_list_range and settings.chores_log_range):
        raise ToolUnavailableError(
            "No chore sheet is set up. The owner sets its link and ranges on the settings page."
        )
    return Setup(
        settings.chores_sheet,
        parse_range(settings.chores_list_range, 1),
        parse_range(settings.chores_log_range, 2),
        parse_range(settings.chores_cadence_range, 1) if settings.chores_cadence_range else None,
    )


def client() -> GoogleSheets:
    """The process's Google Sheets client; replaced in tests with a fake."""
    auth = GoogleAuth.from_env()
    if auth is None:
        raise ToolUnavailableError("Google sign-in for the chore sheet is not set up in the server's .env.")
    if auth not in _clients:
        _clients.clear()
        _clients[auth] = GoogleSheets(auth)
    return _clients[auth]


_clients: dict[GoogleAuth, GoogleSheets] = {}


async def load(google: Any, where: Setup) -> Sheet:
    """The chore list, cadences and log, in one request."""
    ranges = [where.chores.a1, where.log.a1] + ([where.cadence.a1] if where.cadence else [])
    try:
        found = await google.read(where.spreadsheet, ranges)
    except SheetsError as e:
        raise ToolUnavailableError(str(e)) from None
    names, log = found[0][1:], found[1][1:]
    cadences = found[2][1:] if where.cadence else []
    chores: list[Chore] = []
    seen: set[str] = set()
    for i, row in enumerate(names):
        name = _text(row[0]) if row else ""
        if name and name not in seen:
            seen.add(name)
            chores.append(Chore(name, _cadence(cadences[i][0]) if i < len(cadences) and cadences[i] else None))
    first = where.log.header_row + 1
    entries = [
        Entry(_text(row[0]), day, first + i)
        for i, row in enumerate(log)
        if len(row) >= 2 and _text(row[0]) and (day := _day(row[1])) is not None
    ]
    return Sheet(chores, entries, first + len(log))


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _cadence(value: Any) -> int | None:
    try:
        days = int(float(value))
    except (TypeError, ValueError):
        return None
    return days if days > 0 else None


def _day(value: Any) -> date | None:
    """A log date: a serial number, or text in a usual date form."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return SERIAL_EPOCH + timedelta(days=int(value)) if 1 <= value < 2_958_466 else None
    for form in TEXT_DATE_FORMATS:
        try:
            return datetime.strptime(str(value).strip(), form).date()
        except ValueError:
            continue
    return None


def serial(day: date) -> int:
    return (day - SERIAL_EPOCH).days


def parse_day(said: str | None, now: date) -> date:
    """The day a date argument names; none is today. Refuses a future day or one over a year back."""
    text = ORDINAL.sub("", " ".join((said or "").lower().replace(",", " ").split()))
    text = text.removeprefix("on ").strip()
    day = _relative_day(text, now) if text else now
    if day is None:
        day = _written_day(text, now)
    if day is None:
        raise ToolInputError(f"Could not read the date {said!r}; call again with it as YYYY-MM-DD.")
    if day > now:
        raise ToolInputError(f"{spoken(day)} is in the future; a chore is logged for the day it was done.")
    if (now - day).days > MAX_DAYS_BACK:
        raise ToolInputError(f"{spoken(day)} is more than a year ago; nothing that old is logged.")
    return day


def _relative_day(text: str, now: date) -> date | None:
    if text == "today":
        return now
    if text == "yesterday":
        return now - timedelta(days=1)
    if text in ("the day before yesterday", "day before yesterday"):
        return now - timedelta(days=2)
    if match := DAYS_AGO.fullmatch(text):
        count = NUMBER_WORDS.get(match[1]) or int(match[1])
        return now - timedelta(days=count * (7 if match[2] == "week" else 1))
    words = text.split()
    if words and words[-1] in WEEKDAYS and len(words) <= 2 and words[0] in (words[-1], "last", "this", "past"):
        back = (now.weekday() - WEEKDAYS.index(words[-1])) % 7
        # "Tuesday" on a Tuesday is today; "last Tuesday" is a week back.
        return now - timedelta(days=back or (7 if words[0] == "last" else 0))
    return None


def _written_day(text: str, now: date) -> date | None:
    for form in SPOKEN_DATE_FORMATS:
        try:
            return datetime.strptime(text, form).date()
        except ValueError:
            continue
    for form in YEARLESS_DATE_FORMATS:
        try:
            # With a leap year, so February 29 parses; the year is then set.
            parsed = datetime.strptime(f"2000 {text}", f"%Y {form}").date()
        except ValueError:
            continue
        for year in (now.year, now.year - 1):
            try:
                day = parsed.replace(year=year)
            except ValueError:
                continue
            if day <= now:
                return day
    return None


# MARK: - Matching what was said


def matching_chores(chores: list[Chore], said: str) -> list[Chore]:
    """The chores a spoken name could mean, best first; several only when they are equally good.

    The same words as todo matching (`todos.keywords`, `todos.matched`): word roots, no filler, sound-alikes.
    A chore needs most of the spoken words; of those, the most words found wins, then the chore with
    the fewest words of its own left over ("bathroom" means "Clean Bathroom" before "Clean Downstairs Bathroom").
    """
    wanted = keywords(said)
    if not wanted:
        return []
    exact = [c for c in chores if keywords(c.name) == wanted]
    if exact:
        return exact
    scored: list[tuple[tuple[int, int, int], Chore]] = []
    for chore in chores:
        have = keywords(chore.name)
        found = matched(wanted, have)
        if found and len(found) >= MIN_COVER * len(wanted):
            left_over = len(have - matched(have, wanted))
            scored.append(((len(found), -left_over, len(wanted & have)), chore))
    best = max((score for score, _ in scored), default=None)
    return [chore for score, chore in scored if score == best]


def closest(chores: list[Chore], said: str) -> list[Chore]:
    """Chores sharing any word with what was said, most first."""
    wanted = keywords(said)
    scored = [(len(matched(wanted, keywords(c.name))), c) for c in chores]
    return [c for n, c in sorted(scored, key=lambda pair: -pair[0]) if n][:MAX_CHOICES]


def pick(sheet: Sheet, said: str) -> Chore:
    """The one chore meant, else `ToolInputError` saying how to go on."""
    if not sheet.chores:
        raise ToolUnavailableError("The chore list on the sheet is empty; check its range on the settings page.")
    found = matching_chores(sheet.chores, said)
    if len(found) == 1:
        return found[0]
    if found:
        names = ", ".join(c.name for c in found[:MAX_CHOICES])
        raise ToolInputError(f"Several chores match: {names}. Ask the user which one, then call again with its name.")
    listed = "; ".join(c.name for c in sheet.chores)
    if len(listed) > MAX_LIST_CHARS:
        listed = listed[:MAX_LIST_CHARS].rsplit(";", 1)[0] + "; …"
    raise ToolInputError(
        f"No chore on the list matches {said!r}. The chores: {listed}. If one of them is what the user meant, "
        "call again with its exact name. Otherwise do not call log_chore again: tell the user it is not on the "
        "chore list, that new chores are added on the chore sheet itself, and offer to add it as a todo instead."
    )


# MARK: - Words


def spoken(day: date) -> str:
    return f"{day:%A} {day.day} {day:%B %Y}"


def ago(days: int) -> str:
    if days == 0:
        return "today"
    if days == 1:
        return "yesterday"
    return f"{days} days ago"


def times(count: int) -> str:
    return "once" if count == 1 else "twice" if count == 2 else f"{count} times"


def today(settings: ToolSettings) -> date:
    zone = settings.zone()
    return datetime.now(zone).date() if zone else datetime.now().astimezone().date()


def status_line(sheet: Sheet, chore: Chore, now: date) -> str:
    entries = sheet.entries(chore.name)
    last = sheet.last(chore.name)
    if last is None:
        line = f"{chore.name}: never logged."
        return line + (f" It is meant to be done every {chore.cadence} days." if chore.cadence else "")
    line = f"{chore.name}: last done {spoken(last)}, {ago((now - last).days)}; logged {times(len(entries))}."
    if chore.cadence:
        due = last + timedelta(days=chore.cadence)
        late = (now - due).days
        when = (
            "due today" if late == 0
            else f"overdue by {late} day{'s' if late != 1 else ''}" if late > 0
            else f"next due in {-late} day{'s' if late != -1 else ''}, {spoken(due)}"
        )  # fmt: skip
        line += f" Every {chore.cadence} days, so it is {when}."
    return line


def overview(sheet: Sheet, now: date) -> str:
    """Without a chore: the overdue ones, else what comes due next, else those undone longest."""
    if not sheet.chores:
        raise ToolUnavailableError("The chore list on the sheet is empty; check its range on the settings page.")
    with_cadence = [c for c in sheet.chores if c.cadence]
    if with_cadence:
        late: list[tuple[int, Chore]] = []
        for chore in with_cadence:
            last = sheet.last(chore.name)
            # Never logged counts as overdue by its whole cadence.
            days = (now - last).days - chore.cadence if last else chore.cadence
            late.append((days, chore))
        late.sort(key=lambda pair: -pair[0])
        overdue = [(d, c) for d, c in late if d > 0]
        if overdue:
            lines = [f"{len(overdue)} of {len(sheet.chores)} chores are overdue. Most overdue first:"]
            lines += [status_line(sheet, c, now) for _, c in overdue[:MAX_LISTED]]
            return "\n".join(lines)
        soon = sorted(late, key=lambda pair: pair[0], reverse=True)[:MAX_LISTED]
        return "\n".join(["No chore is overdue. Coming due first:"] + [status_line(sheet, c, now) for _, c in soon])
    undone = sorted(sheet.chores, key=lambda c: sheet.last(c.name) or date.min)[:MAX_LISTED]
    return "\n".join(["Chores undone longest:"] + [status_line(sheet, c, now) for c in undone])


# MARK: - Writing


def _row(log: SheetRange, tab: Tab, row: int) -> dict[str, Any]:
    return {
        "sheetId": tab.id, "startRowIndex": row, "endRowIndex": row + 1,
        "startColumnIndex": log.first_column, "endColumnIndex": log.first_column + log.columns,
    }  # fmt: skip


def append_requests(log: SheetRange, tab: Tab, chore: str, day: date, row: int) -> list[dict[str, Any]]:
    """One atomic batch: the entry in `row`, the first after the log's last, with the format of the row above."""
    if log.last_row is not None and row > log.last_row:
        raise ToolUnavailableError("The chore log's range is full; widen it on the settings page.")
    requests: list[dict[str, Any]] = []
    if row >= tab.rows:
        requests.append({"appendDimension": {"sheetId": tab.id, "dimension": "ROWS", "length": row - tab.rows + 1}})
    date_cell: dict[str, Any] = {"userEnteredValue": {"numberValue": serial(day)}}
    fields = "userEnteredValue"
    if row - 1 > log.header_row:
        # The row above's date format, then the Chore column's dropdown: PASTE_FORMAT leaves data validation out.
        above, new_row = _row(log, tab, row - 1), _row(log, tab, row)
        requests += [
            {"copyPaste": {"source": above, "destination": new_row, "pasteType": paste}}
            for paste in ("PASTE_FORMAT", "PASTE_DATA_VALIDATION")
        ]
    else:
        date_cell["userEnteredFormat"] = {"numberFormat": {"type": "DATE"}}
        fields = "userEnteredValue,userEnteredFormat.numberFormat"
    requests.append(
        {
            "updateCells": {
                "start": {"sheetId": tab.id, "rowIndex": row, "columnIndex": log.first_column},
                "rows": [{"values": [{"userEnteredValue": {"stringValue": chore}}, date_cell]}],
                "fields": fields,
            }
        }
    )
    return requests


def move_requests(log: SheetRange, tab: Tab, entry: Entry, day: date) -> list[dict[str, Any]]:
    """The entry's date cell set to `day`; its format stays."""
    return [
        {
            "updateCells": {
                "start": {"sheetId": tab.id, "rowIndex": entry.row, "columnIndex": log.first_column + 1},
                "rows": [{"values": [{"userEnteredValue": {"numberValue": serial(day)}}]}],
                "fields": "userEnteredValue",
            }
        }
    ]


def remove_requests(log: SheetRange, tab: Tab, entry: Entry) -> list[dict[str, Any]]:
    """The entry's cells removed, the log's rows under it moved up; other columns stay."""
    return [{"deleteRange": {"range": _row(log, tab, entry.row), "shiftDimension": "ROWS"}}]


async def _write(google: Any, where: Setup, requests: Any, failed: str) -> None:
    try:
        tab = await google.tab(where.spreadsheet, where.log.tab)
        await google.batch_update(where.spreadsheet, requests(tab))
    except SheetsError as e:
        raise ToolUnavailableError(f"{failed}: {e}") from None


# MARK: - Tool arguments


DATE_DESCRIPTION = (
    "As the user said it: '2026-11-30', '11/30/26', 'November 30', 'yesterday', '3 days ago' or 'last Tuesday'. "
    "Do not work out a date yourself"
)


class LogChoreArgs(BaseModel):
    chore: str = Field(
        description="The chore in the user's words, without 'I did' or when, e.g. 'air filter' or 'cleaned the bathroom'.",
        min_length=1,
        max_length=MAX_CHORE_LENGTH,
    )
    date: str | None = Field(
        None, description=f"The day it was done; leave out for today. {DATE_DESCRIPTION}.", max_length=MAX_DATE_LENGTH
    )


class ChangeChoreArgs(BaseModel):
    chore: str = Field(description="The logged chore in the user's words.", min_length=1, max_length=MAX_CHORE_LENGTH)
    date: str | None = Field(
        None,
        description=f"The day the entry to change is logged for; leave out for its latest entry. {DATE_DESCRIPTION}.",
        max_length=MAX_DATE_LENGTH,
    )
    new_date: str | None = Field(
        None, description=f"The day it was really done, to move the entry there. {DATE_DESCRIPTION}.", max_length=MAX_DATE_LENGTH
    )
    remove: bool = Field(
        False, description="True only to remove the entry, without new_date, e.g. when it was logged by mistake."
    )


class ChoreStatusArgs(BaseModel):
    chore: str | None = Field(
        None,
        description="The chore asked about in the user's words; null to hear which chores are overdue or due next.",
        max_length=MAX_CHORE_LENGTH,
    )


# MARK: - Tools


@tool(args_schema=LogChoreArgs)
async def log_chore(chore: str, runtime: ToolRuntime[AgentContext], date: str | None = None) -> str:
    """Logs that the user did a household chore on their chore list, on the day they say (today when they name none).

    It cannot add a new chore to the list.
    """
    settings = runtime.context.settings
    where = setup(settings)
    google = client()
    now = today(settings)
    day = parse_day(date, now)
    sheet = await load(google, where)
    found = pick(sheet, chore)
    previous = [e.day for e in sheet.entries(found.name)]
    if day in previous:
        return f"{found.name} was already logged for {spoken(day)}; nothing was added or changed."
    await _write(
        google, where, lambda tab: append_requests(where.log, tab, found.name, day, sheet.end_row), "The chore was not logged"
    )
    before = max((d for d in previous if d < day), default=None)
    line = f"Logged {found.name} for {spoken(day)}."
    line += f" Before that: {spoken(before)}, {(day - before).days} days earlier." if before else " It is the first time it is logged."
    last = max([day, *previous])
    if found.cadence:
        line += f" Next due {spoken(last + timedelta(days=found.cadence))}."
    return line + await runtime.context.logged("chores")


@tool(args_schema=ChangeChoreArgs)
async def change_chore(
    chore: str,
    runtime: ToolRuntime[AgentContext],
    date: str | None = None,
    new_date: str | None = None,
    remove: bool = False,
) -> str:
    """Moves a logged chore entry to the day it was really done, or removes the entry."""
    if not new_date and not remove:
        raise ToolInputError("Give new_date to move the entry, or remove=true to remove it.")
    # The model sometimes sends both for a move; a new date means the entry stays.
    remove = remove and not new_date
    settings = runtime.context.settings
    where = setup(settings)
    google = client()
    now = today(settings)
    day = parse_day(date, now) if date else None
    target = parse_day(new_date, now) if new_date else None
    sheet = await load(google, where)
    found = pick(sheet, chore)
    entries = sheet.entries(found.name)
    if not entries:
        raise ToolInputError(f"{found.name} has never been logged, so there is nothing to change.")
    if day is None:
        entry = max(entries, key=lambda e: (e.day, e.row))
    elif not (same := [e for e in entries if e.day == day]):
        days = ", ".join(spoken(e.day) for e in sorted(entries, key=lambda e: e.day, reverse=True)[:5])
        raise ToolInputError(f"{found.name} is not logged for {spoken(day)}. Its latest entries: {days}.")
    else:
        entry = same[-1]
    if target is None:
        await _write(google, where, lambda tab: remove_requests(where.log, tab, entry), "The entry was not removed")
        line = f"Removed the {found.name} entry for {spoken(entry.day)}."
        rest = [e.day for e in entries if e is not entry]
    else:
        if target == entry.day:
            return f"{found.name} is already logged for {spoken(target)}; nothing was changed."
        if any(e.day == target for e in entries if e is not entry):
            raise ToolInputError(
                f"{found.name} is already logged for {spoken(target)} as well, so it was not moved. Tell the user both "
                f"days are logged and ask whether to remove the {spoken(entry.day)} entry."
            )
        await _write(google, where, lambda tab: move_requests(where.log, tab, entry, target), "The entry was not changed")
        line = f"Moved {found.name} from {spoken(entry.day)} to {spoken(target)}."
        rest = [target, *(e.day for e in entries if e is not entry)]
    last = max(rest, default=None)
    line += f" Last done now: {spoken(last)}." if last else " It is no longer logged at all."
    if last and found.cadence:
        line += f" Next due {spoken(last + timedelta(days=found.cadence))}."
    return line


@tool(args_schema=ChoreStatusArgs)
async def chore_status(runtime: ToolRuntime[AgentContext], chore: str | None = None) -> str:
    """When a household chore was last done and whether it is due, or which chores are overdue."""
    settings = runtime.context.settings
    sheet = await load(client(), setup(settings))
    now = today(settings)
    if chore and keywords(chore) - OVERVIEW_WORDS:
        return status_line(sheet, pick(sheet, chore), now)
    return overview(sheet, now)


TOOLS = (log_chore, change_chore, chore_status)
READ_ONLY = {"chore_status"}

# Read by the agent (tools.HINTS); one sentence each.
HINTS: dict[str, str] = {
    "log_chore": (
        "Chores are household tasks on the chore sheet, not todos: when the user did one, call log_chore (never "
        "complete_todo) with the day in their words as date. No tool adds a new chore; offer a todo instead."
    ),
    "change_chore": (
        "To move or remove a logged chore entry ('delete the rake leaves entry from two days ago'), call change_chore "
        "with the chore and its date in the user's words."
    ),
}

# In place of `agent.OPENING_HINT` (tools.REPLY_HINTS): an overview names several chores.
REPLY_HINTS: dict[str, str] = {
    "chore_status": (
        "\n(Short sentences to be spoken: no list, no markdown. Give the date and how long ago from above, name at "
        "most three chores, and ask nothing at the end.)"
    ),
}
