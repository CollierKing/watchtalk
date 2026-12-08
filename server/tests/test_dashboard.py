"""The web app's access rules, API and static files (SPEC sections 8.7 and 8.9). No MLflow server."""

import asyncio
import json
from itertools import product

import httpx
import pytest
from fastapi.testclient import TestClient

from watchtalk_server.app import create_app
from watchtalk_server.config import SERVER_ROOT, load_settings
from watchtalk_server.dashboard import allowed_host, covered
from watchtalk_server.import_sessions import import_lines
from watchtalk_server.session_runs import MlflowRest
from watchtalk_server.testclient import Conversation

from .conftest import start_server
from .mlflow_stub import MlflowStub
from .test_call_quality import run_of
from .test_import_sessions import line
from .test_session_runs import SPEECH
from .test_settings import BASE_ENV, BASE_URL, SETTINGS, form, make_app

API = "/api/dashboard"
PATHS = [
    "/", "/calls/s1", "/calls/", "/benchmark", "/settings", "/settings/", "/assets/index-abc.js", "/assets/none.js",
    "/favicon.svg", API + "/weeks", API + "/calls", API + "/calls/s1", API + "/benchmark", SETTINGS,
    API + "/none", "/api/none", "/settings/none", API + "/server",
]
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
DOWN = "http://127.0.0.1:9"
SPEECH_SECRET = "what is the weather"


@pytest.fixture
def stub():
    server = MlflowStub()
    yield server
    server.close()


def put_runs(stub: MlflowStub, runs: list[dict], experiment: str = "watchtalk-sessions"):
    stub.experiments[experiment] = "1"
    for run in runs:
        info = {**run["info"], "experiment_id": "1", "run_name": "r"}
        stub.runs[info["run_id"]] = {
            "info": info,
            "tags": {t["key"]: t["value"] for t in run["data"]["tags"]},
            "metrics": {m["key"]: m["value"] for m in run["data"]["metrics"]},
            "history": {},
        }


# MARK: - Access


def test_every_route_of_the_app_is_known_to_the_check():
    """A new route is either behind the check or one of the Watch's own."""
    own = {
        "/healthz", "/voices", "/voices/{voice_id}/sample", "/voices/{voice_id}/acknowledgment", "/voices/{voice_id}/opening", "/push/voip", "/push/alert", "/calls",
        "/calls/{call_id}/missed", "/voicemail", "/voicemails", "/voicemail/{voicemail_id}/audio", "/voicemail/{voicemail_id}", "/ws",
        "/pair", "/api/admin/users", "/api/admin/users/{user_id}", "/api/admin/users/{user_id}/devices", "/api/admin/users/{user_id}/devices/{device_id}", "/api/admin/pairings",
    }
    app = create_app(load_settings(BASE_ENV))
    for route in app.routes:
        assert covered(route.path) != (route.path in own), route.path


def test_there_is_no_login(tmp_path):
    client, _ = make_app(tmp_path)
    for path in ("/", "/settings", "/benchmark", "/calls/s1", SETTINGS):
        response = client.get(path)
        assert response.status_code == 200 and "www-authenticate" not in response.headers


def test_the_server_says_its_version_and_commit(tmp_path):
    """The header shows them, and the install script waits for them on `/healthz`."""
    settings = load_settings(BASE_ENV)
    about = {"version": "1.2.3", "commit": "86e7017"}
    client = TestClient(create_app(settings, about=about), base_url=BASE_URL)
    assert client.get(API + "/server").json() == about
    assert client.get("/healthz").json() == {"status": "ok", **about}


@pytest.mark.parametrize(("method", "path"), list(product(METHODS, PATHS)))
def test_no_route_answers_through_the_tunnel(tmp_path, method, path):
    client, _ = make_app(tmp_path)
    response = client.request(method, path, headers={"CF-Connecting-IP": "203.0.113.9"}, follow_redirects=False)
    assert response.status_code == 404 and not response.content


@pytest.mark.parametrize(("method", "path"), list(product(METHODS, PATHS)))
def test_no_route_answers_under_another_name(tmp_path, method, path):
    """A website whose name points at this Mac (DNS rebinding) gets nothing."""
    client, _ = make_app(tmp_path)
    response = client.request(method, path, headers={"Host": "evil.example:8766"}, follow_redirects=False)
    assert response.status_code == 421 and not response.content


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("127.0.0.1:8766", True), ("localhost", True), ("LOCALHOST.:8766", True), ("[::1]:8766", True),
        ("mac.tailnet.ts.net:8443", True), ("mac.tailnet.ts.net.", True),
        ("", False), (None, False), (".ts.net", False), ("ts.net", False), ("evilts.net", False),
        ("mac.ts.net.evil.example", False), ("127.0.0.1.evil.example", False), ("localhost.evil.example", False),
        ("192.168.1.4:8766", False), ("[::2]:8766", False),
    ],
)
def test_allowed_hosts(host, allowed):
    assert allowed_host(host) is allowed


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
@pytest.mark.parametrize("method", ["PUT", "POST", "PATCH", "DELETE"])
def test_writes_from_other_sites_are_refused(tmp_path, site, method):
    client, store = make_app(tmp_path)
    headers = {"Sec-Fetch-Site": site}
    response = client.request(method, SETTINGS, headers=headers, json=form(time_zone="Asia/Tokyo"))
    assert response.status_code == 403 and store.current.time_zone is None
    assert client.put(SETTINGS, headers={"Sec-Fetch-Site": "same-origin"},
                      json=form(time_zone="Asia/Tokyo")).status_code == 200


def test_the_watchs_routes_are_untouched(tmp_path):
    client, _ = make_app(tmp_path)
    bearer = {"Authorization": f"Bearer {BASE_ENV['WATCHTALK_TOKENS']}"}
    assert client.get("/healthz").json()["status"] == "ok"
    assert client.get("/voices", headers=bearer).status_code == 200
    assert client.post("/calls", headers=bearer).json() == {"error": "push_not_configured"}
    assert client.post("/calls").status_code == 401 and client.get("/voices").status_code == 401
    # The Watch's routes still answer through the tunnel and under its name.
    tunnel = {**bearer, "CF-Connecting-IP": "203.0.113.9", "Host": "watch.example"}
    assert client.get("/voices", headers=tunnel).status_code == 200


# MARK: - Pages and files


@pytest.mark.parametrize("path", ["/", "/calls/some-id", "/benchmark", "/settings"])
def test_pages_are_the_app(tmp_path, path):
    client, _ = make_app(tmp_path)
    response = client.get(path)
    assert response.status_code == 200 and "<title>WatchTalk</title>" in response.text
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "private, no-cache"


def test_files_come_from_the_build_only(tmp_path):
    client, store = make_app(tmp_path)
    store.path.write_text("secret")
    assert client.get("/assets/index-abc.js").text == "app()"
    assert client.get("/favicon.svg").status_code == 200
    for path in ("/assets/../../settings.local.json", "/assets/%2e%2e/%2e%2e/settings.local.json", "/assets/none.js",
                 "/assets/", "/settings/none", "/api/none"):
        assert client.get(path).status_code == 404, path


def test_settings_and_api_work_without_a_build(tmp_path):
    settings = load_settings(BASE_ENV)
    settings.settings_file = tmp_path / "settings.local.json"
    client = TestClient(create_app(settings, web_root=tmp_path / "none"), base_url=BASE_URL)
    page = client.get("/settings")
    assert page.status_code == 503 and "not built" in page.text
    assert client.get(SETTINGS).status_code == 200


# MARK: - API


def runs_for_pages() -> list[dict]:
    return [
        run_of("s1", "2026-11-23T10:00:00", [900, 1500]),
        run_of("s2", "2026-11-24T10:00:00", [4000], tags={"server_sha": "def5678", "route": "tailscale_serve"}),
        run_of("t1", "2026-11-24T11:00:00", [100], tags={"source": "testclient"}),
        run_of("b1", "2026-11-24T12:00:00", [1200],
               tags={"source": "benchmark", "fixture": "quiet-question", "benchmark": "B1"}),
    ]


def test_calls_weeks_and_filters(tmp_path, stub):
    put_runs(stub, runs_for_pages())
    client, _ = make_app(tmp_path, WATCHTALK_MLFLOW_TRACKING_URI=stub.uri)
    client.put(SETTINGS, json=form(time_zone="America/Chicago"))

    def get(path):
        response = client.get(API + path)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        return response.json()

    calls = get("/calls")
    assert [c["session_id"] for c in calls["calls"]] == ["s2", "s1"] and calls["total"] == 2
    assert calls["filters"]["server_sha"] == ["abc1234", "def5678"] and calls["time_zone"] == "America/Chicago"
    assert len(get("/calls?limit=1")["calls"]) == 1 and get("/calls?limit=x&limit=-3")["total"] == 2
    weeks = get("/weeks")
    (week,) = weeks["weeks"]
    assert (week["sessions"], week["p50_ms"], week["p90_ms"]) == (2, 1500, 4000)
    assert week["p90_verdict"]["judged"] is False and weeks["targets"]["watch"]["p90_ms"] == 2000
    # Releases are marked whatever the filter.
    for path in ("/weeks", "/weeks?server_sha=abc1234"):
        assert [(r["kind"], r["value"], r["session_id"]) for r in get(path)["releases"]] == [("server", "def5678", "s2")]
    (week,) = get("/weeks?server_sha=def5678&route=tailscale_serve")["weeks"]
    assert week["sessions"] == 1 and get("/calls?model=none")["calls"] == []
    assert get("/calls?server_sha=def5678")["calls"][0]["session_id"] == "s2"
    (batch,) = get("/benchmark")["batches"]
    assert batch["batch"] == "B1" and batch["fixtures"][0]["p90_verdict"]["met"] is True


def test_one_call(tmp_path, stub):
    put_runs(stub, runs_for_pages())
    client, _ = make_app(tmp_path, WATCHTALK_MLFLOW_TRACKING_URI=stub.uri)
    call = client.get(API + "/calls/s1").json()["call"]
    assert call["replies_ms"] == [900, 1500] and call["replies_in_order"] is False  # Not logged one by one.
    assert call["watch"]["stall_rebuilds"] == 1 and call["end_reason"] == "client_requested"
    # Any session, not only the Watch's: the benchmark's are runs too.
    assert client.get(API + "/calls/b1").json()["call"]["source"] == "benchmark"
    missing = client.get(API + "/calls/none")
    assert missing.status_code == 404 and missing.json()["error"]
    assert client.get(API + "/none").status_code == 404


def test_nothing_private_in_the_api(tmp_path, stub):
    secret = {"transcript": SPEECH_SECRET, "prompt": SPEECH_SECRET, "mlflow.user": SPEECH_SECRET}
    put_runs(stub, [run_of("s1", "2026-11-23T10:00:00", [900], tags=secret),
                    run_of("b1", "2026-11-23T10:00:00", [900],
                           tags={**secret, "source": "benchmark", "fixture": "barge-in", "benchmark": "B"})])
    client, store = make_app(tmp_path, WATCHTALK_MLFLOW_TRACKING_URI=stub.uri)
    client.put(SETTINGS, json=form(healthsync_token="s3cret-token-value"))
    assert store.current.healthsync_token
    text = "".join(
        client.get(API + path).text
        for path in ("/weeks", "/calls", "/calls/s1", "/benchmark", "/settings")
    )
    for private in (SPEECH_SECRET, "s3cret", BASE_ENV["WATCHTALK_TOKENS"]):
        assert private not in text


@pytest.mark.parametrize(("uri", "reason"), [(DOWN, "down"), (None, "off")])
def test_with_mlflow_down_or_off_the_api_says_so_and_settings_work(tmp_path, uri, reason):
    client, store = make_app(tmp_path, **({"WATCHTALK_MLFLOW_TRACKING_URI": uri} if uri else {}))
    for path in ("/weeks", "/calls", "/calls/s1", "/benchmark"):
        response = client.get(API + path)
        assert response.status_code == 503 and response.json()["reason"] == reason and "MLflow" in response.json()["error"]
    saved = client.put(SETTINGS, json=form(time_zone="Asia/Tokyo"))
    assert saved.status_code == 200 and store.current.time_zone == "Asia/Tokyo"


# MARK: - End to end (`fake` profile)


async def test_a_call_is_unaffected_while_the_dashboard_waits_on_a_silent_mlflow(tmp_path):
    """An MLflow that accepts connections and never answers, and pages asking all through a call."""
    hung = await asyncio.start_server(lambda reader, writer: asyncio.sleep(60), "127.0.0.1", 0)
    uri = f"http://127.0.0.1:{hung.sockets[0].getsockname()[1]}"
    server = start_server(tmp_path, WATCHTALK_MLFLOW_TRACKING_URI=uri)
    statuses = []

    async def browse(client):
        while True:
            statuses.append((await client.get(API + "/weeks")).status_code)

    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}", timeout=30) as client:
            browsing = [asyncio.create_task(browse(client)) for _ in range(3)]
            result = await Conversation(server.url, server.token, SPEECH, barge_in_ms=None,
                                        after_speech="silence", timeout=20).run()
            for task in browsing:
                task.cancel()
            await asyncio.gather(*browsing, return_exceptions=True)
        assert result.violations == [] and [t.reason for t in result.turns] == ["completed"]
        assert statuses and set(statuses) == {503}
    finally:
        server.stop()
        hung.close()


async def test_a_live_call_shows_up_with_its_reply_times(tmp_path, stub):
    server = start_server(tmp_path, WATCHTALK_MLFLOW_TRACKING_URI=stub.uri,
                          WATCHTALK_MLFLOW_SESSIONS_EXPERIMENT="sessions-e2e")
    try:
        result = await Conversation(server.url, server.token, SPEECH, barge_in_ms=None,
                                    after_speech="silence", timeout=20).run()
        summary = server.summary_for(result.session_id)
        rest = MlflowRest(stub.uri)
        for _ in range(50):
            if any(run["info"]["status"] == "FINISHED" for run in stub.runs_in("sessions-e2e")):
                break
            await asyncio.sleep(0.1)
        # The same session's log line is already a run.
        assert await import_lines([line(json.loads(json.dumps(summary)))], rest, "sessions-e2e") == {"skipped": 1}
        await rest.close()
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as client:
            call = (await client.get(f"{API}/calls/{result.session_id}")).json()["call"]
        assert call["replies_ms"] == summary["first_audio_ms"] and call["replies_in_order"] is True
    finally:
        server.stop()


def test_the_build_is_where_the_server_looks():
    """`web/vite.config.ts` writes what the server serves."""
    config = (SERVER_ROOT / "web" / "vite.config.ts").read_text()
    assert 'outDir: "dist"' in config
