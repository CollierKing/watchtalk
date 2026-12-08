"""The owner's web app: call quality, the benchmark, the settings and chat (SPEC sections 8.7, 8.9, 8.11).

```text
[browser on tailnet] -> DashboardAccess -> /, /calls/<id>, /benchmark, /settings, /chat -> web/dist/index.html
                                        -> /assets/*                                    -> web/dist
                                        -> /api/dashboard/*                             -> MLflow runs, settings store, recordings
                                        -> /api/dashboard/chat/*                        -> chat_api
```

No login (owner decision 2026-11-24): the server listens on loopback and only
the tailnet reaches it, through `tailscale serve`. Never through the
Cloudflare Tunnel: Cloudflare's edge sets `CF-Connecting-IP` on every request
it forwards, so those get 404. Other websites cannot use it through the
owner's browser: a request must be addressed to this Mac or a tailnet name
(DNS rebinding), and a write must come from the app itself.
`DashboardAccess` stands in front of every method on every dashboard path, so
a route cannot forget the check.
"""

import asyncio
import json
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from watchtalk_server import targets
from watchtalk_server.call_quality import (
    FILTERS,
    RunReader,
    RunsUnavailable,
    batches,
    filter_options,
    matches,
    releases,
    watch_calls,
    weekly,
)
from watchtalk_server.config import SERVER_ROOT
from watchtalk_server.eluvix import ELUVIX_TIERS, normalize_eluvix_url, probe_eluvix_status, resolve_eluvix
from watchtalk_server.recordings import Recordings
from watchtalk_server.sheets import GoogleAuth, spreadsheet_id
from watchtalk_server.tool_settings import (
    DEFAULT_ACKNOWLEDGMENT,
    MAX_ACKNOWLEDGMENT_LENGTH,
    CUE_AFTER_RANGE_MS,
    MAX_RECORD_CALLS,
    TURN_WAIT_RANGE_MS,
    UNHEARD_TIMEOUT_RANGE_MS,
    SettingsError,
    ToolSettings,
    ToolSettingsStore,
    notes_file,
    time_zones,
)
from watchtalk_server.weather import DEFAULT_DAYS, DEFAULT_UNITS

if TYPE_CHECKING:
    from watchtalk_server.acknowledgment import Acknowledgments

# MARK: - Constants

API = "/api/dashboard"
# The Vite build (README "Web app"); git-ignored.
WEB_ROOT = SERVER_ROOT / "web" / "dist"
MAX_SETTINGS_BYTES = 64 * 1024
DEFAULT_CALLS = 50
MAX_CALLS = 1000
# First path segments the check covers. `/calls` itself is the Watch-token API (SPEC 6.13).
COVERED = frozenset({"settings", "benchmark", "chat", "assets", "api", "favicon.svg"})
MISSED_PATH = re.compile(r"/calls/[^/]+/missed")
LOOPBACK = frozenset({"localhost", "127.0.0.1", "[::1]"})
TAILNET_SUFFIX = ".ts.net"  # The name `tailscale serve` forwards.
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
UNAVAILABLE = {
    "off": "Call quality is off: the server has no MLflow address (WATCHTALK_MLFLOW_TRACKING_URI).",
    "down": "MLflow is not answering, so call quality cannot be shown. Calls and settings are not affected.",
}


# MARK: - Access


def covered(path: str) -> bool:
    """Whether a path belongs to the web app.

    `/calls` and `/calls/<call_id>/missed` (section 6.14) are the Watch-token
    API; `/api/admin` is the bearer-protected VoxNexus control-plane API; any
    other `/calls/...` or `/api/...` path belongs to the web dashboard.
    """
    if path == "/api/admin" or path.startswith("/api/admin/"):
        return False
    first = path.strip("/").partition("/")[0]
    if first == "calls":
        return path != "/calls" and MISSED_PATH.fullmatch(path) is None
    return first == "" or first in COVERED


def allowed_host(header: str | None) -> bool:
    """Whether a `Host` header names loopback or a tailnet name."""
    name = (header or "").strip().lower()
    # `[::1]:8766` keeps its brackets; anything else loses its port.
    name = name.partition("]")[0] + "]" if name.startswith("[") else name.partition(":")[0]
    name = name.removesuffix(".")
    return name in LOOPBACK or (name.endswith(TAILNET_SUFFIX) and len(name) > len(TAILNET_SUFFIX))


class DashboardAccess:
    """Refuses the web app's paths through the tunnel, under another name, and for writes from another site."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "http" and covered(scope["path"]):
            denied = self._denial(Request(scope))
            if denied is not None:
                await denied(scope, receive, send)
                return
        await self.app(scope, receive, send)

    def _denial(self, request: Request) -> Response | None:
        if request.headers.get("cf-connecting-ip"):
            return Response(status_code=404)
        if not allowed_host(request.headers.get("host")):
            return Response(status_code=421)
        if request.method not in ("GET", "HEAD") and request.headers.get("sec-fetch-site") not in (
            None, "same-origin", "none"
        ):
            return Response(status_code=403)
        return None


# MARK: - Routes


def add_dashboard(
    app: FastAPI, store: ToolSettingsStore, runs: RunReader, web_root: Path = WEB_ROOT,
    recordings: Recordings | None = None, acknowledgments: "Acknowledgments | None" = None,
    about: dict[str, str] | None = None,
):
    """The pages, the API and the static files. `DashboardAccess` must wrap `app`.

    `about` is the server's version and commit, shown in the header.
    """
    save_lock = asyncio.Lock()
    recordings = recordings or Recordings()

    def reply(content: object, status_code: int = 200) -> JSONResponse:
        return JSONResponse(content, status_code=status_code, headers=HEADERS)

    def unavailable(e: RunsUnavailable) -> JSONResponse:
        return reply({"error": UNAVAILABLE[e.reason], "reason": e.reason}, 503)

    def filters(request: Request) -> dict[str, str]:
        return {name: value for name in FILTERS if (value := request.query_params.get(name))}

    # MARK: Server

    @app.get(API + "/server")
    async def get_server():
        return reply(about or {"version": "unknown", "commit": "unknown"})

    # MARK: Call quality

    @app.get(API + "/weeks")
    async def get_weeks(request: Request):
        try:
            calls = await runs.calls()
        except RunsUnavailable as e:
            return unavailable(e)
        zone = store.current.zone()
        totals = await asyncio.to_thread(weekly, calls, zone, filters(request))
        marks = await asyncio.to_thread(releases, calls, zone)
        return reply({**totals, "releases": marks, "targets": targets.as_dict(), "time_zone": store.current.time_zone})

    @app.get(API + "/calls")
    async def get_calls(request: Request):
        raw = request.query_params.get("limit", "")
        limit = min(int(raw), MAX_CALLS) if raw.isascii() and raw.isdigit() else DEFAULT_CALLS
        try:
            calls = await runs.calls()
        except RunsUnavailable as e:
            return unavailable(e)
        wanted = filters(request)
        found = [call for call in watch_calls(calls) if matches(call, wanted)]
        return reply({
            "calls": [call.row() for call in found[:limit]],
            "total": len(found),
            "filters": filter_options(calls),
            "targets": targets.as_dict(),
            "time_zone": store.current.time_zone,
        })

    @app.get(API + "/calls/{session_id}")
    async def get_call(session_id: str):
        try:
            calls = await runs.calls()
        except RunsUnavailable as e:
            return unavailable(e)
        call = next((c for c in calls if c.session_id == session_id), None)
        if call is None:
            return reply({"error": "There is no call with this id."}, 404)
        return reply({"call": call.detail(), "targets": targets.as_dict(), "time_zone": store.current.time_zone})

    @app.get(API + "/benchmark")
    async def get_benchmark():
        try:
            calls = await runs.calls()
        except RunsUnavailable as e:
            return unavailable(e)
        found = await asyncio.to_thread(batches, calls)
        return reply({"batches": found, "targets": targets.as_dict(), "time_zone": store.current.time_zone})

    # MARK: Settings

    @app.get(API + "/settings")
    async def get_settings():
        return reply(await asyncio.to_thread(settings_view, store, acknowledgments))

    async def json_body(request: Request) -> object | JSONResponse:
        """The request's JSON, or the error reply. Settings are accepted as JSON only (section 8.7 rule 2)."""
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            return reply({"error": "Settings must be sent as JSON."}, 415)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_SETTINGS_BYTES:
                return reply({"error": "The settings are too large."}, 413)
        try:
            return json.loads(bytes(body))
        except ValueError:
            return reply({"error": "Settings must be sent as JSON."}, 400)

    @app.put(API + "/settings")
    async def put_settings(request: Request):
        form = await json_body(request)
        if isinstance(form, JSONResponse):
            return form
        async with save_lock:
            try:
                # The calls left to record are the recordings panel's, and a call may count them down meanwhile.
                await asyncio.to_thread(
                    store.update, lambda current: replace(from_form(form, store), record_calls=current.record_calls)
                )
            except SettingsError as e:
                return reply({"error": str(e)}, 400)
            # a new phrase is synthesized now, not at the next call.
            if acknowledgments is not None:
                acknowledgments.prepare_soon(store.current)
            return reply(await asyncio.to_thread(settings_view, store, acknowledgments))

    # MARK: Recordings

    @app.get(API + "/recordings")
    async def get_recordings():
        return reply(await asyncio.to_thread(recordings_view, store, recordings))

    @app.put(API + "/recordings")
    async def put_recordings(request: Request):
        form = await json_body(request)
        if isinstance(form, JSONResponse):
            return form
        calls = form.get("record_calls") if isinstance(form, dict) else None
        async with save_lock:
            try:
                await asyncio.to_thread(store.update, lambda current: replace(current, record_calls=calls))
            except SettingsError as e:
                return reply({"error": str(e)}, 400)
            return reply(await asyncio.to_thread(recordings_view, store, recordings))

    @app.delete(API + "/recordings")
    async def delete_recordings():
        await asyncio.to_thread(recordings.delete_all)
        return reply(await asyncio.to_thread(recordings_view, store, recordings))

    # MARK: Eluvix

    @app.get(API + "/eluvix/status")
    async def get_eluvix_status():
        eluvix = resolve_eluvix(os.environ, store.current)
        return reply(await probe_eluvix_status(eluvix))

    @app.api_route(API + "/{path:path}", methods=["GET", "HEAD", "PUT", "POST", "PATCH", "DELETE"])
    async def no_such_api(path: str):
        return reply({"error": "Not found."}, 404)

    # MARK: Pages and static files

    static = StaticFiles(directory=web_root, check_dir=False)

    async def file(request: Request, path: str) -> Response:
        if not (web_root / "index.html").is_file():
            return Response(
                "The web app is not built on this server. See \"Web app\" in the server README.\n",
                status_code=503, media_type="text/plain", headers=HEADERS,
            )
        response = await static.get_response(path, request.scope)
        response.headers.update({**HEADERS, "Cache-Control": "private, no-cache"})
        return response

    @app.get("/")
    @app.get("/calls/{session_id}")
    @app.get("/benchmark")
    @app.get("/settings")
    @app.get("/chat")
    @app.get("/chat/{thread}")
    async def page(request: Request):
        return await file(request, "index.html")

    @app.get("/assets/{path:path}")
    async def asset(request: Request, path: str):
        return await file(request, f"assets/{path}")

    @app.get("/favicon.svg")
    async def favicon(request: Request):
        return await file(request, "favicon.svg")


# MARK: - Recordings view


def recordings_view(store: ToolSettingsStore, recordings: Recordings) -> dict:
    """What the recordings panel shows: the calls left to record and what is stored. Never the audio."""
    return {
        "record_calls": store.current.record_calls,
        "max_record_calls": MAX_RECORD_CALLS,
        "recording_now": recordings.recording_now,
        "folder": str(recordings.root),
        **recordings.summary(),
    }


# MARK: - Settings form


def settings_view(store: ToolSettingsStore, acknowledgments: "Acknowledgments | None" = None) -> dict:
    """The settings as the page shows them. Never the HealthSync token, only whether one is saved."""
    current = store.current
    return {
        "notes_file": current.notes_file,
        "notes_file_gone": bool(current.notes_file) and not Path(current.notes_file).is_file(),
        "healthsync_url": current.healthsync_url,
        "healthsync_token_set": current.healthsync_token is not None,
        "time_zone": current.time_zone,
        "time_zones": time_zones(),
        "weather_place": current.weather_place,
        "weather_days": current.weather_days or DEFAULT_DAYS,
        "weather_units": current.weather_units or DEFAULT_UNITS,
        "tools": [{"name": tool, "enabled": tool not in current.disabled_tools} for tool in store.profile_tools],
        "acknowledgment_on": current.acknowledgment_on,
        "acknowledgment_phrase": current.acknowledgment_phrase or DEFAULT_ACKNOWLEDGMENT,
        "acknowledgment_default": DEFAULT_ACKNOWLEDGMENT,
        "acknowledgment_max_length": MAX_ACKNOWLEDGMENT_LENGTH,
        # Whether this profile speaks one (`acknowledgment` in its file).
        "acknowledgment_available": acknowledgments is not None and acknowledgments.available,
        "chores_sheet": current.chores_sheet,
        "chores_list_range": current.chores_list_range,
        "chores_log_range": current.chores_log_range,
        "chores_cadence_range": current.chores_cadence_range,
        # Whether `.env` has the Google sign-in; its values never leave the server.
        "chores_sign_in_set": GoogleAuth.from_env() is not None,
        # Call timing, in ms: the saved values (null: the default), the
        # defaults (empty for a profile without turn detection) and the ranges.
        "turn_wait_ms": current.turn_wait_ms,
        "cue_after_ms": current.cue_after_ms,
        "unheard_timeout_ms": current.unheard_timeout_ms,
        "timing_defaults": store.timing_defaults,
        "timing_ranges": {
            "turn_wait_ms": list(TURN_WAIT_RANGE_MS),
            "cue_after_ms": list(CUE_AFTER_RANGE_MS),
            "unheard_timeout_ms": list(UNHEARD_TIMEOUT_RANGE_MS),
        },
        "eluvix_url": current.eluvix_url,
        "eluvix_key_set": current.eluvix_api_key is not None,
        "eluvix_env_set": bool(
            os.environ.get("WATCHTALK_ELUVIX_URL", "").strip()
            or os.environ.get("WATCHTALK_ELUVIX_API_KEY", "").strip()
        ),
        "eluvix_tier": current.eluvix_tier or "auto",
        "eluvix_tiers": list(ELUVIX_TIERS),
        "eluvix_memory_on": current.eluvix_memory_on,
    }


def from_form(form: object, store: ToolSettingsStore) -> ToolSettings:
    """The submitted settings. An empty token field keeps the saved token."""
    if not isinstance(form, dict):
        raise SettingsError("Settings must be a JSON object.")

    def one(name: str) -> str | None:
        value = form.get(name)
        if value is not None and not isinstance(value, str):
            raise SettingsError(f"{name} must be text.")
        return (value or "").strip() or None

    enabled = form.get("tools")
    if not isinstance(enabled, list) or not all(isinstance(tool, str) for tool in enabled):
        raise SettingsError("tools must list the tools that are on.")
    acknowledgment_on = form.get("acknowledgment_on", store.current.acknowledgment_on)
    if not isinstance(acknowledgment_on, bool):
        raise SettingsError("acknowledgment_on must be true or false.")
    token = None if form.get("clear_healthsync_token") is True else (
        one("healthsync_token") or store.current.healthsync_token
    )
    eluvix_memory_on = form.get("eluvix_memory_on", store.current.eluvix_memory_on)
    if not isinstance(eluvix_memory_on, bool):
        raise SettingsError("eluvix_memory_on must be true or false.")
    eluvix_key = None if form.get("clear_eluvix_api_key") is True else (
        one("eluvix_api_key") or store.current.eluvix_api_key
    )
    raw_eluvix_url = one("eluvix_url") if "eluvix_url" in form else store.current.eluvix_url
    eluvix_url = normalize_eluvix_url(raw_eluvix_url) if raw_eluvix_url else None
    eluvix_tier = one("eluvix_tier") if "eluvix_tier" in form else store.current.eluvix_tier
    if eluvix_tier == "auto" and "eluvix_tier" in form and store.current.eluvix_tier is None:
        eluvix_tier = None
    return store.check(
        ToolSettings(
            notes_file=notes_file(one("notes_file") or ""),
            healthsync_url=one("healthsync_url"),
            healthsync_token=token,
            time_zone=one("time_zone"),
            weather_place=one("weather_place"),
            weather_days=one("weather_days"),
            weather_units=one("weather_units"),
            disabled_tools=tuple(t for t in store.profile_tools if t not in enabled),
            acknowledgment_on=acknowledgment_on,
            # The default phrase is stored as unset, so a later default change reaches it.
            acknowledgment_phrase=_phrase(one("acknowledgment_phrase")),
            chores_sheet=_spreadsheet(one("chores_sheet")),
            chores_list_range=one("chores_list_range"),
            chores_log_range=one("chores_log_range"),
            chores_cadence_range=one("chores_cadence_range"),
            turn_wait_ms=_ms(form, "turn_wait_ms"),
            cue_after_ms=_ms(form, "cue_after_ms"),
            unheard_timeout_ms=_ms(form, "unheard_timeout_ms"),
            eluvix_url=eluvix_url,
            eluvix_api_key=eluvix_key,
            eluvix_tier=eluvix_tier,
            eluvix_memory_on=eluvix_memory_on,
        )
    )


def _ms(form: dict, name: str) -> int | None:
    """A timing field: whole milliseconds, or null or absent for the default."""
    value = form.get(name)
    if value is None:
        return None
    if type(value) is not int:
        raise SettingsError(f"{name} must be a whole number of milliseconds.")
    return value


def _spreadsheet(typed: str | None) -> str | None:
    """The spreadsheet ID in a pasted Google Sheets link, or the ID as typed."""
    try:
        return spreadsheet_id(typed or "")
    except ValueError as e:
        raise SettingsError(str(e)) from None


def _phrase(typed: str | None) -> str | None:
    return None if typed is None or typed == DEFAULT_ACKNOWLEDGMENT else typed
