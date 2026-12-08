"""Chore tools against a fake Google Sheets client: no network, no Ollama."""

from datetime import date
from types import SimpleNamespace

import httplib2
import pytest
from googleapiclient.errors import HttpError
from langchain.tools import ToolRuntime
from pydantic import ValidationError

from watchtalk_server import chores
from watchtalk_server.chores import (
    Chore,
    ChoreStatusArgs,
    ChangeChoreArgs,
    LogChoreArgs,
    append_requests,
    matching_chores,
    parse_day,
    serial,
)
from watchtalk_server.sheets import GoogleAuth, GoogleSheets, SheetRange, SheetsError, Tab, parse_range, spreadsheet_id
from watchtalk_server.tool_settings import ToolSettings
from watchtalk_server.toolkit import AgentContext, ToolInputError, ToolUnavailableError
from watchtalk_server.tools import CUES, HINTS, READ_ONLY, REPLY_HINTS, TOOLS

from .test_meals import runtime

SHEET_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-xy"
SETTINGS = ToolSettings(
    chores_sheet=SHEET_ID,
    chores_list_range="chores!B:B",
    chores_log_range="chores_dtl!A:B",
    chores_cadence_range="chores!C:C",
)
TODAY = date(2026, 12, 1)  # a Tuesday
LOG_TAB_ID = 1350
# The fake log's rows: header in row 0, entries in rows 1 to 5.
END_ROW = 6

# MARK: - Fake Google Sheets


class FakeSheets:
    """Holds the chore list, cadences and log; records what the tools ask for."""

    def __init__(self, names=None, cadences=None, log=None):
        self.names = names if names is not None else [
            "Clean Bathroom", "Clean Downstairs Bathroom", "Change Attic Air Filter", "Change Cabin Air Filter",
            "Clean Refrigerator", "Bleach Toilets", "Pull Weeds",
        ]  # fmt: skip
        self.cadences = cadences if cadences is not None else [30, 30, 90, 365, 90, 30, ""]
        # Dates as Google sends them unformatted: serial numbers (or text someone typed).
        self.log = log if log is not None else [
            ["Bleach Toilets", serial(date(2026, 5, 17))],
            ["Clean Bathroom", serial(date(2026, 11, 20))],
            ["Bleach Toilets", serial(date(2026, 11, 1))],
            ["Pull Weeds", "4/1/2026"],
            ["Clean Bathroom", ""],
        ]  # fmt: skip
        self.reads: list[list[str]] = []
        self.updates: list[list[dict]] = []
        self.fail: Exception | None = None
        self.fail_write: Exception | None = None
        self.tab_rows = 1000

    async def read(self, spreadsheet, ranges):
        assert spreadsheet == SHEET_ID
        self.reads.append(ranges)
        if self.fail:
            raise self.fail
        columns = {
            "'chores'!B1:B": [["Chore"]] + [[n] for n in self.names],
            "'chores'!C1:C": [["Cadence"]] + [[c] for c in self.cadences],
            "'chores_dtl'!A1:B": [["Chore", "Date"]] + self.log,
        }
        return [columns[r] for r in ranges]

    async def tab(self, spreadsheet, name):
        assert name == "chores_dtl"
        return Tab(LOG_TAB_ID, self.tab_rows)

    async def batch_update(self, spreadsheet, requests):
        if self.fail_write:
            raise self.fail_write
        self.updates.append(requests)


@pytest.fixture
def sheet(monkeypatch):
    fake = FakeSheets()
    monkeypatch.setattr(chores, "client", lambda: fake)
    monkeypatch.setattr(chores, "today", lambda settings: TODAY)
    return fake


async def invoke(name: str, settings: ToolSettings = SETTINGS, **args) -> str:
    return await TOOLS[name].ainvoke({**args, "runtime": runtime(settings)})


def logged(update: list[dict]) -> tuple[str, int]:
    values = update[-1]["updateCells"]["rows"][0]["values"]
    return values[0]["userEnteredValue"]["stringValue"], values[1]["userEnteredValue"]["numberValue"]


# MARK: - Ranges and links


def test_ranges_in_a1_notation():
    assert parse_range("chores!B:B", 1) == SheetRange("chores", 1, 1, 0)
    assert parse_range(" 'My ''log'' tab'!A2:B500 ", 2) == SheetRange("My 'log' tab", 0, 2, 1, 499)
    assert parse_range("Log!AA:AB", 2).first_column == 26
    assert parse_range("chores_dtl!A:B", 2).a1 == "'chores_dtl'!A1:B"
    assert parse_range("x!C3:C9", 1).a1 == "'x'!C3:C9"


@pytest.mark.parametrize(
    ("text", "columns"),
    [("chores", 1), ("chores!B", 1), ("chores!B:C", 1), ("chores!A:A", 2), ("!B:B", 1), ("x!B5:B5", 1), ("x!B9:B2", 1)],
)
def test_ranges_that_do_not_fit_are_refused(text, columns):
    with pytest.raises(ValueError):
        parse_range(text, columns)


def test_spreadsheet_link_or_id():
    url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit?gid=1871239509#gid=1871239509"
    assert spreadsheet_id(url) == SHEET_ID
    assert spreadsheet_id(SHEET_ID) == SHEET_ID
    assert spreadsheet_id("  ") is None
    for bad in ("https://example.com/spreadsheets/d/" + SHEET_ID, "short", "has spaces in it but is long enough"):
        with pytest.raises(ValueError):
            spreadsheet_id(bad)


def test_google_auth_comes_from_env_and_never_shows_its_keys(monkeypatch):
    for name, value in {
        "WATCHTALK_GSUITE_SECRET_NAME": "gsuite-key",
        "WATCHTALK_GSUITE_AWS_KEY_ID": "AKIAEXAMPLE",
        "WATCHTALK_GSUITE_AWS_SECRET_KEY": "very-secret",
        "WATCHTALK_GSUITE_USER": "owner@example.com",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("WATCHTALK_GSUITE_SECRET_REGION", raising=False)
    auth = GoogleAuth.from_env()
    assert auth.region == "us-east-1" and auth.user == "owner@example.com"
    assert "very-secret" not in repr(auth) and "AKIA" not in repr(auth)
    monkeypatch.setenv("WATCHTALK_GSUITE_USER", "")
    assert GoogleAuth.from_env() is None


# MARK: - Matching


def test_spoken_names_match_chores():
    chores_ = [Chore(n, None) for n in FakeSheets().names]
    names = lambda said: [c.name for c in matching_chores(chores_, said)]  # noqa: E731
    assert names("bleached the toilets") == ["Bleach Toilets"]
    assert names("the attic filter") == ["Change Attic Air Filter"]
    # Fewer words of its own left over wins.
    assert names("bathroom") == ["Clean Bathroom"]
    assert names("downstairs bathroom") == ["Clean Downstairs Bathroom"]
    # Equally good: both named, so the agent asks.
    assert names("air filter") == ["Change Attic Air Filter", "Change Cabin Air Filter"]
    # Misheard by speech-to-text: same sound.
    assert names("pulled weads") == ["Pull Weeds"]
    assert names("fridge") == []


async def test_several_matches_are_named_so_the_agent_asks(sheet):
    with pytest.raises(ToolInputError, match="Several chores match: Change Attic Air Filter, Change Cabin Air Filter"):
        await invoke("log_chore", chore="air filter")
    assert sheet.updates == []


async def test_no_match_gives_the_list_for_a_synonym(sheet):
    with pytest.raises(ToolInputError, match="No chore on the list matches 'fridge'.*Clean Refrigerator.*add it as a todo"):
        await invoke("log_chore", chore="fridge")
    assert sheet.updates == []


# MARK: - log_chore


def row(index: int) -> dict:
    return {"sheetId": LOG_TAB_ID, "startRowIndex": index, "endRowIndex": index + 1, "startColumnIndex": 0, "endColumnIndex": 2}


async def test_log_chore_appends_the_entry_after_the_last_row(sheet):
    answer = await invoke("log_chore", chore="cleaned the bathroom")
    assert answer.startswith("Logged Clean Bathroom for Tuesday 1 December 2026. Before that: Friday 20 November 2026, 11 days")
    assert "Next due Thursday 31 December 2026." in answer
    assert sheet.reads == [["'chores'!B1:B", "'chores_dtl'!A1:B", "'chores'!C1:C"]]
    [update] = sheet.updates
    assert logged(update) == ("Clean Bathroom", serial(TODAY))
    # The row above gives its date format and dropdown; nothing is inserted or shifted.
    assert update[:2] == [
        {"copyPaste": {"source": row(END_ROW - 1), "destination": row(END_ROW), "pasteType": paste}}
        for paste in ("PASTE_FORMAT", "PASTE_DATA_VALIDATION")
    ]
    assert update[2]["updateCells"]["start"] == {"sheetId": LOG_TAB_ID, "rowIndex": END_ROW, "columnIndex": 0}
    assert update[2]["updateCells"]["fields"] == "userEnteredValue"


@pytest.mark.parametrize(
    ("said", "day"),
    [
        ("2026-11-30", date(2026, 11, 30)), ("11/30/26", date(2026, 11, 30)), ("11 30 26", date(2026, 11, 30)),
        ("November 30th", date(2026, 11, 30)), ("on Nov 30, 2026", date(2026, 11, 30)), ("yesterday", date(2026, 11, 30)),
        ("3 days ago", date(2026, 11, 28)), ("a week ago", date(2026, 11, 24)), ("Sunday", date(2026, 11, 29)),
        ("last Tuesday", date(2026, 11, 24)), ("tuesday", TODAY), ("December 25", date(2025, 12, 25)),
        ("Today", TODAY), (None, TODAY), ("", TODAY),
    ],
)  # fmt: skip
def test_dates_as_the_user_says_them(said, day):
    assert parse_day(said, TODAY) == day


@pytest.mark.parametrize(
    ("said", "error"),
    [("12/2/26", "in the future"), ("2025-11-29", "more than a year ago"), ("the other day", "Could not read")],
)
def test_dates_that_cannot_be_logged(said, error):
    with pytest.raises(ToolInputError, match=error):
        parse_day(said, TODAY)


async def test_logging_a_chore_closes_a_chore_check_in(sheet):
    closed: list[str] = []
    check_in = SimpleNamespace(condition="chore_due", close=closed.append)
    context = AgentContext(model=None, settings=SETTINGS, check_in=check_in)
    tool_runtime = ToolRuntime(
        state={}, context=context, config={}, stream_writer=lambda _: None, tool_call_id="t", store=None
    )
    answer = await TOOLS["log_chore"].ainvoke({"chore": "cleaned the bathroom", "runtime": tool_runtime})
    assert answer.endswith(" The check-in is closed.") and closed == ["logged"]
    assert "check-in" not in await invoke("log_chore", chore="pulled weeds")


async def test_log_chore_on_the_day_the_user_names(sheet):
    answer = await invoke("log_chore", chore="weeds", date="11/29/26")
    assert answer.startswith("Logged Pull Weeds for Sunday 29 November 2026. Before that: Wednesday 1 April 2026")
    assert logged(sheet.updates[0]) == ("Pull Weeds", serial(date(2026, 11, 29)))


async def test_a_future_day_is_refused_before_anything_is_read(sheet):
    with pytest.raises(ToolInputError, match="in the future"):
        await invoke("log_chore", chore="weeds", date="2026-12-05")
    assert sheet.reads == [] and sheet.updates == []


async def test_an_earlier_day_keeps_the_next_due_date_from_the_latest(sheet):
    answer = await invoke("log_chore", chore="toilets", date="2026-10-01")
    assert "Next due Tuesday 1 December 2026." in answer


async def test_a_chore_logged_for_that_day_is_not_added_again(sheet):
    sheet.log.append(["Bleach Toilets", serial(TODAY)])
    answer = await invoke("log_chore", chore="toilets")
    assert answer == "Bleach Toilets was already logged for Tuesday 1 December 2026; nothing was added or changed."
    assert sheet.updates == []


async def test_first_entry_in_an_empty_log_gets_a_date_format(sheet):
    sheet.log = []
    answer = await invoke("log_chore", chore="attic filter")
    assert "It is the first time it is logged." in answer
    [update] = sheet.updates
    assert [next(iter(r)) for r in update] == ["updateCells"]
    cells = update[0]["updateCells"]
    assert cells["start"]["rowIndex"] == 1
    assert cells["fields"] == "userEnteredValue,userEnteredFormat.numberFormat"
    assert cells["rows"][0]["values"][1]["userEnteredFormat"] == {"numberFormat": {"type": "DATE"}}


async def test_a_full_tab_gets_a_row_added(sheet):
    sheet.tab_rows = END_ROW
    await invoke("log_chore", chore="toilets")
    assert sheet.updates[0][0] == {"appendDimension": {"sheetId": LOG_TAB_ID, "dimension": "ROWS", "length": 1}}


def test_append_follows_the_log_range():
    log = parse_range("'Chore log'!D3:E", 2)
    requests = append_requests(log, Tab(9, 100), "Pull Weeds", TODAY, 7)
    assert requests[0]["copyPaste"]["source"] == {
        "sheetId": 9, "startRowIndex": 6, "endRowIndex": 7, "startColumnIndex": 3, "endColumnIndex": 5,
    }  # fmt: skip
    assert requests[2]["updateCells"]["start"] == {"sheetId": 9, "rowIndex": 7, "columnIndex": 3}
    with pytest.raises(ToolUnavailableError, match="range is full"):
        append_requests(parse_range("x!A1:B7", 2), Tab(9, 100), "Pull Weeds", TODAY, 7)


def test_date_is_optional_and_short():
    assert LogChoreArgs(chore="tub").date is None
    for bad in ({"chore": "tub", "date": "x" * 41}, {"chore": ""}):
        with pytest.raises(ValidationError):
            LogChoreArgs(**bad)


async def test_a_failed_write_says_the_chore_was_not_logged(sheet):
    sheet.fail_write = SheetsError("Google Sheets is not answering.")
    with pytest.raises(ToolUnavailableError, match="The chore was not logged: Google Sheets is not answering."):
        await invoke("log_chore", chore="toilets")


# MARK: - change_chore


async def test_change_moves_the_latest_entry_to_the_right_day(sheet):
    sheet.log.append(["Bleach Toilets", serial(TODAY)])
    answer = await invoke("change_chore", chore="toilets", new_date="yesterday")
    assert answer == (
        "Moved Bleach Toilets from Tuesday 1 December 2026 to Monday 30 November 2026. "
        "Last done now: Monday 30 November 2026. Next due Wednesday 30 December 2026."
    )
    [update] = sheet.updates
    cells = update[0]["updateCells"]
    # The date cell of the appended row (row 6) only.
    assert cells["start"] == {"sheetId": LOG_TAB_ID, "rowIndex": END_ROW, "columnIndex": 1}
    assert cells["rows"] == [{"values": [{"userEnteredValue": {"numberValue": serial(date(2026, 11, 30))}}]}]


async def test_change_an_entry_by_its_date(sheet):
    await invoke("change_chore", chore="toilets", date="May 17", new_date="2026-05-18")
    assert sheet.updates[0][0]["updateCells"]["start"]["rowIndex"] == 1


async def test_remove_an_entry(sheet):
    answer = await invoke("change_chore", chore="bathroom", remove=True)
    assert answer == "Removed the Clean Bathroom entry for Friday 20 November 2026. It is no longer logged at all."
    assert sheet.updates == [[{"deleteRange": {"range": row(2), "shiftDimension": "ROWS"}}]]


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"chore": "toilets"}, "Give new_date to move the entry, or remove=true"),
        ({"chore": "toilets", "date": "2026-11-02", "remove": True}, "not logged for Monday 2 November 2026. Its latest entries: Sunday 1 November"),
        ({"chore": "refrigerator", "remove": True}, "never been logged"),
        ({"chore": "toilets", "new_date": "May 17"}, "already logged for Sunday 17 May 2026 as well, so it was not moved. Tell the user both days are logged"),
    ],
)
async def test_changes_that_cannot_be_made_say_why(sheet, args, error):
    with pytest.raises(ToolInputError, match=error):
        await invoke("change_chore", **args)
    assert sheet.updates == []


async def test_a_new_date_with_remove_moves_the_entry(sheet):
    answer = await invoke("change_chore", chore="toilets", new_date="yesterday", remove=True)
    assert answer.startswith("Moved Bleach Toilets from Sunday 1 November 2026 to Monday 30 November 2026.")
    assert "updateCells" in sheet.updates[0][0]


async def test_a_move_to_the_same_day_changes_nothing(sheet):
    answer = await invoke("change_chore", chore="toilets", new_date="November 1")
    assert answer == "Bleach Toilets is already logged for Sunday 1 November 2026; nothing was changed."
    assert sheet.updates == []


def test_change_args():
    assert ChangeChoreArgs(chore="tub").remove is False


# MARK: - chore_status


async def test_status_of_one_chore(sheet):
    answer = await invoke("chore_status", chore="toilets")
    assert answer == (
        "Bleach Toilets: last done Sunday 1 November 2026, 30 days ago; logged twice. "
        "Every 30 days, so it is due today."
    )
    assert "overdue by 11 days" not in await invoke("chore_status", chore="bathroom")
    assert (await invoke("chore_status", chore="weeds")).startswith("Pull Weeds: last done Wednesday 1 April 2026, 244 days ago")
    assert await invoke("chore_status", chore="refrigerator") == (
        "Clean Refrigerator: never logged. It is meant to be done every 90 days."
    )


async def test_status_without_a_chore_lists_the_most_overdue(sheet):
    for said in (None, "which chores are overdue", "what is due"):
        answer = await invoke("chore_status", chore=said) if said else await invoke("chore_status")
        lines = answer.splitlines()
        # Never logged counts as overdue by its cadence: Cabin 365, Attic and Refrigerator 90, Downstairs 30.
        assert lines[0] == "4 of 7 chores are overdue. Most overdue first:"
        assert [line.split(":")[0] for line in lines[1:]] == [
            "Change Cabin Air Filter", "Change Attic Air Filter", "Clean Refrigerator",
        ]  # fmt: skip


async def test_status_without_overdue_chores_says_what_comes_due(sheet):
    sheet.names, sheet.cadences = ["Bleach Toilets", "Clean Bathroom"], [30, 30]
    lines = (await invoke("chore_status")).splitlines()
    assert lines[0] == "No chore is overdue. Coming due first:"
    assert lines[1].startswith("Bleach Toilets") and "due today" in lines[1]
    assert "next due in 19 days, Sunday 20 December 2026" in lines[2]


async def test_status_without_cadences_lists_those_undone_longest(sheet):
    sheet.cadences = []
    lines = (await invoke("chore_status", settings=SETTINGS.__class__(**{**SETTINGS.__dict__, "chores_cadence_range": None}))).splitlines()
    assert lines[0] == "Chores undone longest:"
    assert [line.split(":")[0] for line in lines[1:]] == ["Clean Downstairs Bathroom", "Change Attic Air Filter", "Change Cabin Air Filter"]
    assert len(sheet.reads[0]) == 2


def test_status_chore_is_optional():
    assert ChoreStatusArgs().chore is None


# MARK: - Not set up


async def test_without_a_sheet_on_the_settings_page_the_tool_is_unavailable(sheet):
    with pytest.raises(ToolUnavailableError, match="No chore sheet is set up"):
        await invoke("chore_status", settings=ToolSettings())
    assert sheet.reads == []


async def test_without_google_sign_in_the_tool_is_unavailable(monkeypatch):
    monkeypatch.delenv("WATCHTALK_GSUITE_SECRET_NAME", raising=False)
    with pytest.raises(ToolUnavailableError, match="Google sign-in for the chore sheet is not set up"):
        await invoke("log_chore", chore="toilets")


async def test_a_failed_read_is_unavailable(sheet):
    sheet.fail = SheetsError("Google refused access to the chore sheet.")
    with pytest.raises(ToolUnavailableError, match="Google refused access"):
        await invoke("chore_status", chore="toilets")


@pytest.mark.parametrize(
    ("status", "said"),
    [(403, "refused access"), (404, "was not found"), (400, "ranges"), (503, "not answering")],
)
def test_google_errors_become_sentences_without_detail(status, said):
    google = GoogleSheets(GoogleAuth("s", "r", "k", "x", "u"))
    google._service = object()

    def run(service):
        raise HttpError(httplib2.Response({"status": status}), b'{"error": {"message": "Clean Bathroom"}}')

    with pytest.raises(SheetsError, match=said) as raised:
        google._run("read", run)
    assert "Clean Bathroom" not in str(raised.value)
    # A refusal signs in again next time.
    assert (google._service is None) == (status == 403)


# MARK: - Registry


def test_chore_tools_are_registered():
    names = {"log_chore", "change_chore", "chore_status"}
    # a hint only where the description is not enough.
    assert names <= set(TOOLS) and set(HINTS) & names == {"log_chore", "change_chore"}
    assert "chore_status" in READ_ONLY and not {"log_chore", "change_chore"} & READ_ONLY
    assert CUES["log_chore"] == CUES["change_chore"] == "On it." and CUES["chore_status"] == "Checking."
    assert "chore_status" in REPLY_HINTS
    assert "complete_todo" in HINTS["log_chore"]
