"""Tool settings the owner changes on the settings page (SPEC section 8.7).

They live in a git-ignored `settings.local.json` next to `.env`. Each call
takes a snapshot at session start, so a saved change applies from the next
call with no restart.

```text
[settings page] -> validate -> [settings.local.json] -> store.current -> [session start: snapshot] -> [tools]
```

The notes file is any existing `.md` file on the host Mac, where the server
runs and writes; the owner types its path. It is stored resolved, so a
symlink is followed once here and never again by the tools.
"""

import json
import os
import re
import tempfile
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from functools import cache
from pathlib import Path
from zoneinfo import ZoneInfo, available_timezones

from loguru import logger

from watchtalk_server.sheets import SPREADSHEET_ID, parse_range

ELUVIX_TIERS: tuple[str, ...] = (
    "auto",
    "eluvix/fast-local",
    "eluvix/code-specialist",
    "eluvix/heavy-reasoning",
    "eluvix/frontier-verified",
)
_LOCALHOST_RE = re.compile(r"^(https?://)localhost(?=(?::\d+)?(?:/|$))", re.IGNORECASE)


def normalize_eluvix_url(raw: str) -> str:
    """Normalizes an Eluvix base URL, stripping trailing `/api/v1` or `/v1` and avoiding `localhost:3588` 301s."""
    url = raw.strip().rstrip("/")
    for suffix in ("/api/v1", "/v1"):
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
            break
    return _LOCALHOST_RE.sub(r"\g<1>127.0.0.1", url)

# MARK: - Constants

MAX_TOKEN_LENGTH = 512
MAX_URL_LENGTH = 2048
MAX_PLACE_LENGTH = 100
# The most calls the settings page can ask to record at once.
MAX_RECORD_CALLS = 50
# What the weather tool reports when the user names no day, and its units.
WEATHER_DAYS = ("today_and_next_3_days", "today", "next_3_days")
WEATHER_UNITS = ("fahrenheit", "celsius")
# Spoken as soon as a call connects, unless the owner types another phrase.
DEFAULT_ACKNOWLEDGMENT = "Hail, my lord"
MAX_ACKNOWLEDGMENT_LENGTH = 60
URL_PATTERN = re.compile(r"https?://[^\s/]+(/\S*)?")
# Call timing, in ms. The end-of-turn wait is Smart Turn's `stop_secs`:
# the silence after which a turn it judged unfinished ends anyway (Pipecat's
# default is 3 s). In 314 Watch turns, 12 of 286 pauses the owner spoke on
# after were over 2 s.
DEFAULT_TURN_WAIT_MS = 2000
TURN_WAIT_RANGE_MS = (500, 3000)
# The slow-turn line's delay; unset, the profile's `tool_cue_after_ms`. 0 is off.
CUE_AFTER_RANGE_MS = (500, 5000)
# How long after the user's last speech (or transcript) an open turn with no
# stop decision ends; such a turn is waiting on a transcript that may never
# come. Pipecat's default is 5 s; transcription took at most 1.7 s in
# 104 turns (2026-11-22 to 2026-12-01).
DEFAULT_UNHEARD_TIMEOUT_MS = 3000
UNHEARD_TIMEOUT_RANGE_MS = (2000, 5000)
TIMING_FIELDS = ("turn_wait_ms", "cue_after_ms", "unheard_timeout_ms")

# MARK: - Settings


@dataclass(frozen=True)
class ToolSettings:
    """One snapshot. Empty values mean "not set": tools fall back to their defaults."""

    # The resolved absolute path of an existing `.md` file on the host.
    notes_file: str | None = None
    # The HealthSync server and its bearer token. The token is never
    # shown on the page or logged.
    healthsync_url: str | None = None
    healthsync_token: str | None = None
    # IANA name of the owner's time zone; empty: the server's own.
    time_zone: str | None = None
    # Where the weather tool looks when the user names no place, as typed, and
    # its usual days and units; empty: `weather.DEFAULT_DAYS` and `DEFAULT_UNITS`.
    weather_place: str | None = None
    weather_days: str | None = None
    weather_units: str | None = None
    # Profile tools the owner turned off; a tool the profile adds later is on.
    disabled_tools: tuple[str, ...] = field(default_factory=tuple)
    # How many of the next Watch calls record their voice segments;
    # each recorded call counts it down, 0 is off.
    record_calls: int = 0
    # The acknowledgment spoken as soon as a call connects; an empty
    # phrase is `DEFAULT_ACKNOWLEDGMENT`.
    acknowledgment_on: bool = True
    acknowledgment_phrase: str | None = None
    # The chore sheet: its spreadsheet ID, the chore list (one column),
    # the log (Chore and Date columns) and, optionally, each chore's cadence in
    # days (one column, row-aligned with the list). Ranges in A1 notation, the
    # first row a header. Google sign-in is in `.env` (`sheets.GoogleAuth`).
    chores_sheet: str | None = None
    chores_list_range: str | None = None
    chores_log_range: str | None = None
    chores_cadence_range: str | None = None
    # Call timing, in ms; unset means the default.
    turn_wait_ms: int | None = None
    cue_after_ms: int | None = None
    unheard_timeout_ms: int | None = None
    # Eluvix Sovereign AI OS gateway (URL, API key, Switchyard tier, and episodic memory sync).
    eluvix_url: str | None = None
    eluvix_api_key: str | None = None
    eluvix_tier: str | None = None
    eluvix_memory_on: bool = True

    def zone(self) -> ZoneInfo | None:
        return ZoneInfo(self.time_zone) if self.time_zone else None

    @property
    def turn_wait(self) -> int:
        """The end-of-turn wait in effect, in ms."""
        return DEFAULT_TURN_WAIT_MS if self.turn_wait_ms is None else self.turn_wait_ms

    @property
    def unheard_timeout(self) -> int:
        """The no-transcript timeout in effect, in ms."""
        return DEFAULT_UNHEARD_TIMEOUT_MS if self.unheard_timeout_ms is None else self.unheard_timeout_ms


class SettingsError(ValueError):
    """A value that cannot be saved, said so the page can show it. Never contains a secret."""


def _check_ms(value: int | None, limits: tuple[int, int], name: str, also: str = ""):
    low, high = limits
    if value is not None and (type(value) is not int or not low <= value <= high):
        raise SettingsError(f"{name} must be {also}from {low / 1000:g} to {high / 1000:g} seconds.")


@cache
def time_zones() -> list[str]:
    return sorted(available_timezones())


def notes_file(raw: str) -> str | None:
    """The resolved path of an existing, writable `.md` file; empty means none. `~` is the home folder."""
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise SettingsError("The notes file must be an absolute path, such as /Users/you/Notes/todo.md.")
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise SettingsError("The notes file does not exist on this Mac.") from None
    if path.suffix.lower() != ".md" or not path.is_file():
        raise SettingsError("The notes file must be a .md file.")
    if not os.access(path, os.R_OK | os.W_OK):
        raise SettingsError("The server cannot read and write the notes file.")
    return str(path)


# MARK: - Store


class ToolSettingsStore:
    """Holds the current snapshot and writes `settings.local.json`."""

    def __init__(self, path: Path, profile_tools: list[str], timing_defaults: dict[str, int] | None = None):
        self.path = path
        self.profile_tools = list(profile_tools)
        # The call timing a call gets with nothing set (`pipelines.call_timing`), shown on the page.
        self.timing_defaults = dict(timing_defaults or {})
        # The page's saves and a call's recording countdown both
        # read, change and write; this keeps one from undoing the other.
        self._lock = threading.Lock()
        self.current = self._load()

    # MARK: Validation

    def check(self, settings: ToolSettings) -> ToolSettings:
        """Raises `SettingsError` for the first value that cannot be saved."""
        if settings.notes_file is not None and notes_file(settings.notes_file) != settings.notes_file:
            raise SettingsError("The notes file path must be stored resolved.")
        url = settings.healthsync_url
        if url is not None and (len(url) > MAX_URL_LENGTH or not URL_PATTERN.fullmatch(url)):
            raise SettingsError("The HealthSync URL must be an http:// or https:// URL.")
        token = settings.healthsync_token
        if token is not None and (len(token) > MAX_TOKEN_LENGTH or not re.fullmatch(r"\S+", token)):
            raise SettingsError(f"The HealthSync token must be one word of at most {MAX_TOKEN_LENGTH} characters.")
        if settings.time_zone is not None and settings.time_zone not in time_zones():
            raise SettingsError("Unknown time zone.")
        place = settings.weather_place
        if place is not None and (len(place) > MAX_PLACE_LENGTH or not place.isprintable() or not place.strip()):
            raise SettingsError(f"The weather place must be a name of at most {MAX_PLACE_LENGTH} characters.")
        if settings.weather_days is not None and settings.weather_days not in WEATHER_DAYS:
            raise SettingsError("Unknown weather days.")
        if settings.weather_units is not None and settings.weather_units not in WEATHER_UNITS:
            raise SettingsError("Unknown weather units.")
        if unknown := set(settings.disabled_tools) - set(self.profile_tools):
            raise SettingsError(f"Unknown tools: {', '.join(sorted(unknown))}.")
        phrase = settings.acknowledgment_phrase
        if phrase is not None and (
            len(phrase) > MAX_ACKNOWLEDGMENT_LENGTH or not phrase.isprintable() or not phrase.strip()
        ):
            raise SettingsError(f"The acknowledgment must be a phrase of at most {MAX_ACKNOWLEDGMENT_LENGTH} characters.")
        if type(settings.acknowledgment_on) is not bool:
            raise SettingsError("The acknowledgment switch must be on or off.")
        if settings.chores_sheet is not None and not SPREADSHEET_ID.fullmatch(settings.chores_sheet):
            raise SettingsError("The chore sheet must be a Google Sheets link or a spreadsheet ID.")
        for name, columns in (("chores_list_range", 1), ("chores_log_range", 2), ("chores_cadence_range", 1)):
            value = getattr(settings, name)
            if value is not None:
                try:
                    parse_range(value, columns)
                except ValueError as e:
                    raise SettingsError(str(e)) from None
        calls = settings.record_calls
        if type(calls) is not int or not 0 <= calls <= MAX_RECORD_CALLS:
            raise SettingsError(f"Calls to record must be a whole number from 0 to {MAX_RECORD_CALLS}.")
        _check_ms(settings.turn_wait_ms, TURN_WAIT_RANGE_MS, "The end-of-turn wait")
        if settings.cue_after_ms != 0:
            _check_ms(settings.cue_after_ms, CUE_AFTER_RANGE_MS, "The slow-turn line delay", "0 (off) or ")
        _check_ms(settings.unheard_timeout_ms, UNHEARD_TIMEOUT_RANGE_MS, "The no-transcript timeout")
        if settings.unheard_timeout < settings.turn_wait:
            # Else it would end unfinished turns before the end-of-turn wait does.
            raise SettingsError("The no-transcript timeout must be at least the end-of-turn wait.")
        e_url = settings.eluvix_url
        if e_url is not None and (len(e_url) > MAX_URL_LENGTH or not URL_PATTERN.fullmatch(e_url)):
            raise SettingsError("The Eluvix URL must be an http:// or https:// URL.")
        e_key = settings.eluvix_api_key
        if e_key is not None and (len(e_key) > MAX_TOKEN_LENGTH or not re.fullmatch(r"\S+", e_key)):
            raise SettingsError(f"The Eluvix API key must be one word of at most {MAX_TOKEN_LENGTH} characters.")
        if settings.eluvix_tier is not None and settings.eluvix_tier not in ELUVIX_TIERS:
            raise SettingsError("Unknown Eluvix routing tier.")
        if type(settings.eluvix_memory_on) is not bool:
            raise SettingsError("The Eluvix memory switch must be on or off.")
        return settings

    # MARK: Saving

    def update(self, change: Callable[[ToolSettings], ToolSettings]) -> list[str]:
        """Saves `change(current)`, read and written under one lock; returns the fields that changed."""
        with self._lock:
            return self._save(change(self.current))

    def save(self, settings: ToolSettings) -> list[str]:
        """Checks and writes `settings` atomically; returns the names of the fields that changed."""
        with self._lock:
            return self._save(settings)

    def take_recording(self) -> bool:
        """Whether this call records its voice segments; counts the calls left down by one."""
        with self._lock:
            if self.current.record_calls <= 0:
                return False
            self._save(replace(self.current, record_calls=self.current.record_calls - 1))
            return True

    def _save(self, settings: ToolSettings) -> list[str]:
        if settings.eluvix_url is not None:
            settings = replace(settings, eluvix_url=normalize_eluvix_url(settings.eluvix_url))
        self.check(settings)
        changed = [k for k, v in asdict(settings).items() if asdict(self.current)[k] != v]
        if not changed:
            return []
        data = {k: (list(v) if isinstance(v, tuple) else v) for k, v in asdict(settings).items()}
        # mkstemp creates the file readable by the owner only; it holds a token.
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".settings.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        self.current = settings
        # Section 8.4: field names only, never values.
        logger.info(f"Settings changed: {', '.join(changed)}")
        return changed

    def _load(self) -> ToolSettings:
        """The saved settings; a value that no longer passes its check falls back to unset."""
        if not self.path.is_file():
            return ToolSettings()
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            logger.warning(f"{self.path.name} is unreadable; using defaults")
            return ToolSettings()
        settings = ToolSettings()
        for name in asdict(settings):
            value = data.get(name) if isinstance(data, dict) else None
            if value is None:
                continue
            if name == "disabled_tools":
                if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
                    logger.warning(f"{self.path.name}: {name} is invalid; ignoring it")
                    continue
                value = tuple(t for t in value if t in self.profile_tools)
            elif name in TIMING_FIELDS:
                if type(value) is not int:
                    logger.warning(f"{self.path.name}: {name} is invalid; ignoring it")
                    continue
            elif name in ("record_calls", "acknowledgment_on", "eluvix_memory_on"):
                if type(value) is not type(getattr(settings, name)):
                    logger.warning(f"{self.path.name}: {name} is invalid; ignoring it")
                    continue
            elif not isinstance(value, str):
                logger.warning(f"{self.path.name}: {name} is invalid; ignoring it")
                continue
            if name == "eluvix_url":
                value = normalize_eluvix_url(value)
            try:
                settings = self.check(replace(settings, **{name: value}))
            except SettingsError:
                logger.warning(f"{self.path.name}: {name} is invalid; ignoring it")
        return settings
