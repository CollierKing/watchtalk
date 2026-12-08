"""Google Sheets for the chore tools (SPEC section 8.5): ranges, sign-in and requests.

Sign-in is the owner's usual one, through `fusetools`: a service account's
JSON key, kept in AWS Secrets Manager, acts as the owner's Workspace account
by domain-wide delegation, with the `spreadsheets` scope only. The secret's
name, region, AWS key pair and the delegated account come from `.env`; none
of them is written into the code or the settings.

```text
[.env] -> AWS Secrets Manager (fusetools) -> service account key -> delegated to the owner (fusetools)
       -> sheets v4 service (kept for the process) -> values.batchGet / spreadsheets.batchUpdate
```

The Google client is blocking, so each request runs in a worker thread, one at
a time (its HTTP connection is not thread-safe). Errors become `SheetsError`,
whose text names what failed and never a value from the sheet.
"""

import asyncio
import json
import os
import re
import threading
from dataclasses import dataclass
from typing import Any

from loguru import logger

# MARK: - Constants

SCOPE = "https://www.googleapis.com/auth/spreadsheets"
# Each request's own limit; the tool's limit (8.5, default 10 s) covers the whole call.
REQUEST_TIMEOUT_SECONDS = 5
DEFAULT_REGION = "us-east-1"
ENV_SECRET_NAME = "WATCHTALK_GSUITE_SECRET_NAME"
ENV_REGION = "WATCHTALK_GSUITE_SECRET_REGION"
ENV_KEY_ID = "WATCHTALK_GSUITE_AWS_KEY_ID"
ENV_SECRET_KEY = "WATCHTALK_GSUITE_AWS_SECRET_KEY"
ENV_USER = "WATCHTALK_GSUITE_USER"

SPREADSHEET_ID = re.compile(r"[A-Za-z0-9_-]{20,100}")
SPREADSHEET_URL = re.compile(r"https://docs\.google\.com/spreadsheets/d/(?P<id>[A-Za-z0-9_-]{20,100})(?:[/?#]\S*)?")
# `Tab!B:B`, `'My tab'!A2:B`, `Tab!A1:B500`: whole columns, the first row given or row 1.
A1_RANGE = re.compile(
    r"(?:'(?P<quoted>(?:[^']|'')+)'|(?P<tab>[^'!]+))!"
    r"(?P<first>[A-Za-z]{1,3})(?P<top>[1-9]\d{0,6})?:(?P<last>[A-Za-z]{1,3})(?P<bottom>[1-9]\d{0,6})?"
)
MAX_RANGE_LENGTH = 200

# MARK: - Errors


class SheetsError(Exception):
    """A request that failed, said so the caller can be told. Never contains a value from the sheet."""


# MARK: - Spreadsheets and ranges


def spreadsheet_id(raw: str) -> str | None:
    """The ID in a spreadsheet's URL, or the ID itself; empty means none."""
    raw = raw.strip()
    if not raw:
        return None
    if match := SPREADSHEET_URL.fullmatch(raw):
        return match["id"]
    if SPREADSHEET_ID.fullmatch(raw):
        return raw
    raise ValueError("The chore sheet must be a Google Sheets link or a spreadsheet ID.")


def column_index(letters: str) -> int:
    """0-based: A is 0, Z is 25, AA is 26."""
    index = 0
    for letter in letters.upper():
        index = index * 26 + ord(letter) - ord("A") + 1
    return index - 1


def column_letters(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(ord("A") + rest) + letters
    return letters


@dataclass(frozen=True)
class SheetRange:
    """Columns of one tab. Its first row is the header; data rows follow it."""

    tab: str
    first_column: int  # 0-based
    columns: int
    header_row: int  # 0-based
    last_row: int | None = None  # 0-based, inclusive; None: to the end of the tab

    @property
    def a1(self) -> str:
        """The range as the Sheets API takes it."""
        tab = "'" + self.tab.replace("'", "''") + "'"
        first, last = column_letters(self.first_column), column_letters(self.first_column + self.columns - 1)
        bottom = "" if self.last_row is None else str(self.last_row + 1)
        return f"{tab}!{first}{self.header_row + 1}:{last}{bottom}"


def parse_range(text: str, columns: int) -> SheetRange:
    """A range in A1 notation, such as `chores!B:B`, of exactly `columns` columns."""
    match = A1_RANGE.fullmatch(text.strip()) if len(text) <= MAX_RANGE_LENGTH else None
    if not match:
        raise ValueError("Ranges are written like chores!B:B or 'My tab'!A2:B.")
    tab = match["quoted"].replace("''", "'") if match["quoted"] else match["tab"].strip()
    first, last = column_index(match["first"]), column_index(match["last"])
    if last - first + 1 != columns:
        raise ValueError(f"The range {text.strip()} must be {columns} column{'s' if columns > 1 else ''} wide.")
    top = int(match["top"]) - 1 if match["top"] else 0
    bottom = int(match["bottom"]) - 1 if match["bottom"] else None
    if bottom is not None and bottom <= top:
        raise ValueError(f"The range {text.strip()} must have a header row and rows under it.")
    return SheetRange(tab, first, columns, top, bottom)


# MARK: - Sign-in


@dataclass(frozen=True)
class GoogleAuth:
    """Where the service account key is kept and whom it acts as, from `.env`."""

    secret_name: str
    region: str
    key_id: str
    secret_key: str
    user: str

    @classmethod
    def from_env(cls) -> "GoogleAuth | None":
        """None unless all of it is set (the region has a default)."""
        values = [os.environ.get(name, "").strip() for name in (ENV_SECRET_NAME, ENV_KEY_ID, ENV_SECRET_KEY, ENV_USER)]
        if not all(values):
            return None
        name, key_id, secret_key, user = values
        return cls(name, os.environ.get(ENV_REGION, "").strip() or DEFAULT_REGION, key_id, secret_key, user)

    def __repr__(self) -> str:
        # Never the keys, not even in a traceback.
        return "GoogleAuth(<redacted>)"


def _service(auth: GoogleAuth) -> Any:
    """A Sheets v4 service signed in as `auth.user`; the key is read from Secrets Manager each time this runs."""
    import httplib2
    from fusetools.cloud_tools import AWS
    from fusetools.gsuite_tools import GSheets
    from googleapiclient.discovery import build

    try:
        raw = AWS.get_secret_manager(
            secret_name=auth.secret_name, pub=auth.key_id, sec=auth.secret_key, region_name=auth.region
        )
        key = json.loads(raw)
    except Exception as e:  # noqa: BLE001 - boto's errors carry no secret, but only the type is logged
        logger.warning(f"Google sign-in: reading the key from Secrets Manager failed ({type(e).__name__})")
        raise SheetsError("The Google key could not be read from AWS Secrets Manager; check the .env settings.") from None
    _, credentials = GSheets.create_service_serv_acct_dict(member_acct_email=auth.user, dict_creds=key, scopes=[SCOPE])
    # fusetools' own service has no request time limit (60 s); this one has the same credentials and one.
    http = credentials.authorize(httplib2.Http(timeout=REQUEST_TIMEOUT_SECONDS))
    return build("sheets", "v4", http=http, cache_discovery=False)


# MARK: - Client


@dataclass(frozen=True)
class Tab:
    id: int
    rows: int  # rows the tab has, filled or not


class GoogleSheets:
    """The requests the chore tools make. Tests replace it with a fake that has the same methods."""

    def __init__(self, auth: GoogleAuth):
        self._auth = auth
        self._service: Any = None
        self._lock = threading.Lock()

    async def read(self, spreadsheet: str, ranges: list[str]) -> list[list[list[Any]]]:
        """Each range's rows, unformatted: numbers as numbers, dates as serial numbers (days from 1899-12-30)."""

        def run(service: Any) -> Any:
            return (
                service.spreadsheets()
                .values()
                .batchGet(
                    spreadsheetId=spreadsheet,
                    ranges=ranges,
                    valueRenderOption="UNFORMATTED_VALUE",
                    dateTimeRenderOption="SERIAL_NUMBER",
                )
                .execute()
            )

        result = await self._call("read", run)
        found = result.get("valueRanges", [])
        return [(found[i].get("values", []) if i < len(found) else []) for i in range(len(ranges))]

    async def tab(self, spreadsheet: str, name: str) -> "Tab":
        """The tab named `name`: its numeric ID, which `batch_update` requests address, and its row count."""

        def run(service: Any) -> Any:
            return (
                service.spreadsheets()
                .get(spreadsheetId=spreadsheet, fields="sheets(properties(sheetId,title,gridProperties(rowCount)))")
                .execute()
            )

        result = await self._call("tabs", run)
        for sheet in result.get("sheets", []):
            properties = sheet.get("properties", {})
            if properties.get("title") == name:
                rows = int(properties.get("gridProperties", {}).get("rowCount", 0))
                return Tab(int(properties["sheetId"]), rows)
        raise SheetsError(f"The chore sheet has no tab named {name!r}; check the ranges on the settings page.")

    async def batch_update(self, spreadsheet: str, requests: list[dict[str, Any]]) -> None:
        """Applies `requests` together: all of them or none."""

        def run(service: Any) -> Any:
            return service.spreadsheets().batchUpdate(spreadsheetId=spreadsheet, body={"requests": requests}).execute()

        await self._call("write", run)

    async def _call(self, action: str, run: Any) -> Any:
        return await asyncio.to_thread(self._run, action, run)

    def _run(self, action: str, run: Any) -> Any:
        from googleapiclient.errors import HttpError
        from httplib2 import HttpLib2Error
        from oauth2client.client import AccessTokenRefreshError

        with self._lock:
            if self._service is None:
                self._service = _service(self._auth)
            try:
                return run(self._service)
            except HttpError as e:
                status = e.resp.status
                logger.warning(f"Google Sheets {action} failed: HTTP {status}")
                if status in (401, 403):
                    self._service = None
                    raise SheetsError("Google refused access to the chore sheet.") from None
                if status == 404:
                    raise SheetsError("The chore sheet was not found; check its link on the settings page.") from None
                if status == 400:
                    raise SheetsError("Google did not accept the chore sheet's ranges; check them on the settings page.") from None
                raise SheetsError("Google Sheets is not answering.") from None
            except AccessTokenRefreshError:
                # The service account is not allowed to act as the owner (domain-wide delegation).
                logger.warning(f"Google Sheets {action} failed: sign-in refused")
                self._service = None
                raise SheetsError("Google refused to sign in for the chore sheet.") from None
            except (OSError, HttpLib2Error) as e:
                logger.warning(f"Google Sheets {action} failed: {type(e).__name__}")
                raise SheetsError("Google Sheets is not answering.") from None
