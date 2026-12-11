"""The settings API and its store (SPEC section 8.7): no network, no Ollama."""

import json
import os

import pytest
from fastapi.testclient import TestClient

from watchtalk_server.app import create_app
from watchtalk_server.config import load_settings
from watchtalk_server.pipelines import agent_service
from watchtalk_server.tool_settings import ToolSettings, ToolSettingsStore, time_zones

from .test_config import TOKEN

BASE_URL = "http://127.0.0.1:8766"
SETTINGS = "/api/dashboard/settings"
# The local profile's agent has the meal tools and `weather`.
BASE_ENV = {"WATCHTALK_PROFILE": "local", "WATCHTALK_TOKENS": TOKEN}
LOCAL_TOOLS = load_settings(BASE_ENV).profile_tools

# MARK: - Fixtures


@pytest.fixture
def todo(tmp_path):
    (tmp_path / "Notes").mkdir()
    path = tmp_path / "Notes" / "todo.md"
    path.write_text("# Todo\n")
    return path.resolve()


def make_app(tmp_path, **env_changes):
    settings = load_settings({**BASE_ENV, **env_changes})
    settings.settings_file = tmp_path / "settings.local.json"
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True, exist_ok=True)
    (web / "index.html").write_text("<!doctype html><title>WatchTalk</title>")
    (web / "favicon.svg").write_text("<svg/>")
    (web / "assets" / "index-abc.js").write_text("app()")
    app = create_app(settings, web_root=web)
    return TestClient(app, base_url=BASE_URL), app.state.tool_settings


def form(**fields) -> dict[str, object]:
    return {"notes_file": "", "healthsync_url": "", "time_zone": "", "tools": LOCAL_TOOLS, **fields}


def save(client, **fields):
    return client.put(SETTINGS, json=form(**fields))


# MARK: - Weather


def test_weather_choices_are_shown_as_saved(tmp_path):
    client, _ = make_app(tmp_path)
    fields = {"weather_place": "Berlin, Germany", "weather_days": "today", "weather_units": "celsius"}
    assert save(client, **fields).status_code == 200
    shown = client.get(SETTINGS).json()
    assert {name: shown[name] for name in fields} == fields


def test_the_weather_place_can_be_cleared(tmp_path):
    client, store = make_app(tmp_path)
    save(client, weather_place="Berlin, Germany")
    assert save(client, weather_place=" ").status_code == 200
    assert store.current.weather_place is None


# MARK: - Chores

SHEET_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-xy"
CHORE_FIELDS = {"chores_list_range": "chores!B:B", "chores_log_range": "chores_dtl!A:B", "chores_cadence_range": "chores!C:C"}


def test_the_chore_sheet_is_saved_as_its_id_from_a_link(tmp_path, monkeypatch):
    monkeypatch.delenv("WATCHTALK_GSUITE_SECRET_NAME", raising=False)
    client, store = make_app(tmp_path)
    link = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit?gid=1871239509#gid=1871239509"
    assert save(client, chores_sheet=link, **CHORE_FIELDS).status_code == 200
    assert store.current.chores_sheet == SHEET_ID
    shown = client.get(SETTINGS).json()
    assert shown["chores_sheet"] == SHEET_ID and not shown["chores_sign_in_set"]
    assert {name: shown[name] for name in CHORE_FIELDS} == CHORE_FIELDS
    # Saved values reach the next call's snapshot and survive a restart.
    assert ToolSettingsStore(store.path, LOCAL_TOOLS).current.chores_log_range == "chores_dtl!A:B"


def test_the_page_says_whether_google_sign_in_is_set(tmp_path, monkeypatch):
    for name in ("WATCHTALK_GSUITE_SECRET_NAME", "WATCHTALK_GSUITE_AWS_KEY_ID", "WATCHTALK_GSUITE_AWS_SECRET_KEY", "WATCHTALK_GSUITE_USER"):
        monkeypatch.setenv(name, "set")
    client, _ = make_app(tmp_path)
    shown = client.get(SETTINGS).json()
    assert shown["chores_sign_in_set"] is True and "set" not in {v for v in shown.values() if isinstance(v, str)}


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"chores_sheet": "https://example.com/sheet"}, "chore sheet"),
        ({"chores_list_range": "chores!B:C"}, "1 column wide"),
        ({"chores_log_range": "chores_dtl!A:A"}, "2 columns wide"),
        ({"chores_cadence_range": "chores"}, "written like"),
    ],
)
def test_chore_settings_that_do_not_fit_are_refused(tmp_path, fields, said):
    client, store = make_app(tmp_path)
    response = save(client, **fields)
    assert response.status_code == 400 and said in response.json()["error"] and not store.path.exists()


# MARK: - Call timing


def test_timing_is_saved_and_reaches_the_next_call(tmp_path):
    from watchtalk_server.pipelines import call_timing, user_params
    from watchtalk_server.config import load_profile

    client, store = make_app(tmp_path)
    assert save(client, turn_wait_ms=1500, cue_after_ms=0, unheard_timeout_ms=4000).status_code == 200
    shown = client.get(SETTINGS).json()
    assert (shown["turn_wait_ms"], shown["cue_after_ms"], shown["unheard_timeout_ms"]) == (1500, 0, 4000)
    snapshot = ToolSettingsStore(store.path, LOCAL_TOOLS).current
    params = user_params(None, snapshot)
    assert params.user_turn_strategies.stop[0]._turn_analyzer.params.stop_secs == 1.5
    assert params.user_turn_stop_timeout == 4.0
    assert agent_service(load_profile("local"), tool_settings=snapshot)._cue_after == 0
    assert call_timing(load_profile("local"), snapshot) == {
        "turn_wait_ms": 1500, "unheard_timeout_ms": 4000, "cue_after_ms": 0,
    }


def test_empty_timing_fields_use_the_defaults(tmp_path):
    from watchtalk_server.pipelines import user_params

    client, store = make_app(tmp_path)
    save(client, turn_wait_ms=1500)
    assert save(client, turn_wait_ms=None).status_code == 200
    assert store.current.turn_wait_ms is None
    params = user_params(None, store.current)
    assert params.user_turn_strategies.stop[0]._turn_analyzer.params.stop_secs == 2.0
    assert params.user_turn_stop_timeout == 3.0
    assert agent_service(load_settings(BASE_ENV).profile, tool_settings=store.current)._cue_after == 1.5


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"turn_wait_ms": 400}, "end-of-turn wait must be from 0.5 to 3 seconds"),
        ({"turn_wait_ms": 3500}, "end-of-turn wait"),
        ({"cue_after_ms": 200}, "0 (off) or from 0.5 to 5 seconds"),
        ({"unheard_timeout_ms": 6000}, "no-transcript timeout must be from 2 to 5 seconds"),
        ({"turn_wait_ms": 3000, "unheard_timeout_ms": 2500}, "at least the end-of-turn wait"),
        ({"turn_wait_ms": 1.5}, "whole number of milliseconds"),
        ({"cue_after_ms": "1500"}, "whole number of milliseconds"),
    ],
)
def test_timing_that_does_not_fit_is_refused(tmp_path, fields, said):
    client, store = make_app(tmp_path)
    response = save(client, **fields)
    assert response.status_code == 400 and said in response.json()["error"] and not store.path.exists()


def test_the_summary_records_the_timing_in_effect():
    from watchtalk_server.config import load_profile
    from watchtalk_server.metrics import SessionMetrics
    from watchtalk_server.pipelines import call_timing

    assert call_timing(load_profile("fake"), ToolSettings(turn_wait_ms=1000)) == {}
    metrics = SessionMetrics("s", "local")
    metrics.timing = call_timing(load_profile("local"), ToolSettings(turn_wait_ms=1000))
    assert json.loads(metrics.summary())["timing"] == {"turn_wait_ms": 1000, "unheard_timeout_ms": 3000, "cue_after_ms": 1500}


def test_damaged_timing_falls_back_to_the_defaults(tmp_path):
    path = tmp_path / "settings.local.json"
    path.write_text(json.dumps({"turn_wait_ms": "fast", "cue_after_ms": 99999, "unheard_timeout_ms": 4000}))
    current = ToolSettingsStore(path, LOCAL_TOOLS).current
    assert (current.turn_wait_ms, current.cue_after_ms, current.unheard_timeout_ms) == (None, None, 4000)


# MARK: - Saving


def test_saved_values_persist_and_reach_the_next_call(tmp_path, todo, monkeypatch):
    monkeypatch.delenv("WATCHTALK_GSUITE_SECRET_NAME", raising=False)
    client, store = make_app(tmp_path)
    shown = client.get(SETTINGS)
    assert shown.status_code == 200 and shown.headers["cache-control"] == "no-store"
    assert shown.json() == {
        "notes_file": None, "notes_file_gone": False, "healthsync_url": None, "healthsync_token_set": False,
        "time_zone": None, "time_zones": time_zones(), "weather_place": None,
        "weather_days": "today_and_next_3_days", "weather_units": "fahrenheit",
        "tools": [{"name": t, "enabled": True} for t in LOCAL_TOOLS],
        "acknowledgment_on": True, "acknowledgment_phrase": "Hail, my lord", "acknowledgment_default": "Hail, my lord",
        "acknowledgment_max_length": 60, "acknowledgment_available": True,
        "chores_sheet": None, "chores_list_range": None, "chores_log_range": None, "chores_cadence_range": None,
        "chores_sign_in_set": False,
        "turn_wait_ms": None, "cue_after_ms": None, "unheard_timeout_ms": None,
        "timing_defaults": {"turn_wait_ms": 2000, "unheard_timeout_ms": 3000, "cue_after_ms": 1500},
        "timing_ranges": {"turn_wait_ms": [500, 3000], "cue_after_ms": [500, 5000], "unheard_timeout_ms": [2000, 5000]},
    }
    response = save(
        client,
        notes_file=f" {todo} ",
        healthsync_url="http://127.0.0.1:8765",
        healthsync_token="s3cret-token-value",
        time_zone="Asia/Tokyo",
        weather_place="Berlin, Germany",
        weather_days="next_3_days",
        weather_units="celsius",
        tools=[t for t in LOCAL_TOOLS if t != "weather"],
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["notes_file"], body["healthsync_token_set"], body["time_zone"]) == (str(todo), True, "Asia/Tokyo")
    assert [t["name"] for t in body["tools"] if not t["enabled"]] == ["weather"]
    expected = ToolSettings(
        notes_file=str(todo),
        healthsync_url="http://127.0.0.1:8765",
        healthsync_token="s3cret-token-value",
        time_zone="Asia/Tokyo",
        weather_place="Berlin, Germany",
        weather_days="next_3_days",
        weather_units="celsius",
        disabled_tools=("weather",),
    )
    assert store.current == expected
    assert os.stat(store.path).st_mode & 0o777 == 0o600
    # A restarted server reads the same values back.
    assert ToolSettingsStore(store.path, LOCAL_TOOLS).current == expected

    # The next call's agent has the snapshot and no turned-off tool.
    profile = load_settings(BASE_ENV).profile
    agent = agent_service(profile, tool_settings=store.current)
    assert agent._context.settings == expected and "weather" not in agent._agent.nodes["tools"].bound._tools_by_name
    assert agent_service(profile)._context.settings == ToolSettings()


def test_token_is_never_sent_and_an_empty_field_keeps_it(tmp_path):
    client, store = make_app(tmp_path)
    saved = save(client, healthsync_token="s3cret-token-value")
    shown = client.get(SETTINGS)
    assert "s3cret" not in saved.text + shown.text and shown.json()["healthsync_token_set"] is True
    save(client, time_zone="Europe/London", healthsync_token="  ")
    assert store.current.healthsync_token == "s3cret-token-value"
    refused = save(client, healthsync_token="another s3cret")
    assert refused.status_code == 400 and "s3cret" not in refused.text
    assert save(client, clear_healthsync_token=True).json()["healthsync_token_set"] is False
    assert store.current.healthsync_token is None


def test_a_new_healthsync_url_needs_the_token_again(tmp_path):
    client, store = make_app(tmp_path)
    save(client, healthsync_url="http://127.0.0.1:8765", healthsync_token="s3cret-token-value")
    moved = save(client, healthsync_url="https://elsewhere.example")
    assert moved.status_code == 400 and "token again" in moved.text
    assert (store.current.healthsync_url, store.current.healthsync_token) == ("http://127.0.0.1:8765", "s3cret-token-value")
    save(client, healthsync_url="https://elsewhere.example", healthsync_token="new-token")
    assert (store.current.healthsync_url, store.current.healthsync_token) == ("https://elsewhere.example", "new-token")
    assert save(client, healthsync_url="", clear_healthsync_token=True).status_code == 200


def test_notes_file_is_any_md_file_and_stored_resolved(tmp_path, todo):
    client, store = make_app(tmp_path)
    link = tmp_path / "link.md"
    link.symlink_to(todo)
    assert save(client, notes_file=str(link)).json()["notes_file"] == str(todo)
    assert store.current.notes_file == str(todo)
    todo.unlink()
    assert client.get(SETTINGS).json()["notes_file_gone"] is True


@pytest.mark.parametrize("value", ["relative/todo.md", "/no/such/file.md", "{dir}", "{txt}", "{dir}/../Notes"])
def test_a_notes_path_that_is_not_an_md_file_is_refused(tmp_path, todo, value):
    (tmp_path / "notes.txt").write_text("x")
    value = value.format(dir=todo.parent, txt=tmp_path / "notes.txt")
    client, store = make_app(tmp_path)
    save(client, time_zone="Asia/Tokyo")
    saved = store.path.read_text()
    response = save(client, notes_file=value, time_zone="UTC")
    assert response.status_code == 400 and response.json()["error"].startswith("The notes file")
    assert store.path.read_text() == saved and store.current.time_zone == "Asia/Tokyo"


@pytest.mark.parametrize(
    "fields",
    [
        {"time_zone": "Mars/Base"},
        {"healthsync_url": "ftp://host"},
        {"healthsync_token": "two words"},
        {"time_zone": 7},
        {"tools": "weather"},
        {"tools": None},
        {"tools": [1]},
        {"weather_place": "x" * 101},
        {"weather_place": "Ber\x07lin"},
        {"weather_place": 7},
        {"weather_days": "always"},
        {"weather_units": "kelvin"},
    ],
)
def test_invalid_values_are_refused_and_nothing_is_written(tmp_path, fields):
    client, store = make_app(tmp_path)
    response = save(client, **fields)
    assert response.status_code == 400 and response.json()["error"] and not store.path.exists()


def test_only_small_json_is_read(tmp_path):
    client, store = make_app(tmp_path)
    assert client.put(SETTINGS, data={"time_zone": "Asia/Tokyo"}).status_code == 415
    as_json = {"Content-Type": "application/json"}
    assert client.put(SETTINGS, headers=as_json, content="{").status_code == 400
    assert client.put(SETTINGS, headers=as_json, content="[]").status_code == 400
    assert client.put(SETTINGS, headers=as_json, content=" " * 70_000).status_code == 413
    assert not store.path.exists()


def test_values_that_no_longer_pass_fall_back_at_startup(tmp_path):
    path = tmp_path / "settings.local.json"
    path.write_text(
        json.dumps(
            {
                "notes_file": "/etc/hosts",
                "time_zone": "Asia/Tokyo",
                "healthsync_url": 7,
                "disabled_tools": ["weather", "gone"],
            }
        )
    )
    store = ToolSettingsStore(path, ["weather"])
    assert store.current == ToolSettings(time_zone="Asia/Tokyo", disabled_tools=("weather",))
