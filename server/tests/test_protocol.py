"""Wire protocol v1 parsing and builders (SPEC section 6)."""

import json

import pytest

from watchtalk_server import protocol
from watchtalk_server.protocol import CloseCode, ProtocolError

from .conftest import start_message

# MARK: - session.start


def test_valid_start_keeps_client_info_and_transcripts_flag():
    request = protocol.parse_start(start_message(options={"transcripts": True}))
    assert request.client["device_model"] == "Watch7,8"
    assert request.transcripts is True


def test_start_without_options_defaults_transcripts_off():
    message = start_message()
    del message["options"]
    assert protocol.parse_start(message).transcripts is False


@pytest.mark.parametrize("version", [2, 0, "1", 1.0, True, None])
def test_start_with_other_version_is_unsupported(version):
    with pytest.raises(ProtocolError) as e:
        protocol.parse_start(start_message(protocol_version=version))
    assert e.value.code == "unsupported_protocol_version"
    assert e.value.spec.close_code == CloseCode.UNSUPPORTED_PROTOCOL_VERSION


def test_start_without_version_is_invalid_not_fatal():
    message = start_message()
    del message["protocol_version"]
    with pytest.raises(ProtocolError) as e:
        protocol.parse_start(message)
    assert e.value.code == "invalid_message" and not e.value.spec.fatal


@pytest.mark.parametrize(
    "audio",
    [
        None,
        {"uplink": {**protocol.UPLINK_FORMAT, "sample_rate": 48000}, "downlink": protocol.DOWNLINK_FORMAT},
        {"uplink": protocol.UPLINK_FORMAT, "downlink": {**protocol.DOWNLINK_FORMAT, "channels": 2}},
        {"uplink": protocol.UPLINK_FORMAT},
    ],
)
def test_start_with_other_audio_format_is_unsupported(audio):
    with pytest.raises(ProtocolError) as e:
        protocol.parse_start(start_message(audio=audio))
    assert e.value.code == "unsupported_audio_format"
    assert e.value.spec.close_code == CloseCode.UNSUPPORTED_AUDIO_FORMAT


@pytest.mark.parametrize("field,value", [("client", "x"), ("options", []), ("options", {"transcripts": 1})])
def test_start_with_invalid_fields_is_invalid_message(field, value):
    with pytest.raises(ProtocolError) as e:
        protocol.parse_start(start_message(**{field: value}))
    assert e.value.code == "invalid_message"


def test_start_ignores_unknown_fields():
    assert protocol.parse_start(start_message(future_field={"a": 1}))


def test_start_audio_codecs_are_optional_and_validated():
    assert protocol.parse_start(start_message()).codecs == []
    assert protocol.parse_start(start_message(options={"audio_codecs": ["opus"]})).codecs == ["opus"]
    for bad in ("opus", [1], [""], ["x" * 33], ["opus"] * 9):
        with pytest.raises(ProtocolError) as e:
            protocol.parse_start(start_message(options={"audio_codecs": bad}))
        assert e.value.code == "invalid_message"


def test_codec_choice_follows_the_server_preference():
    assert protocol.choose_codec(["opus"], ["opus", "pcm_s16le"]) == "opus"
    assert protocol.choose_codec([], ["opus", "pcm_s16le"]) == "pcm_s16le"
    assert protocol.choose_codec(["opus"], ["pcm_s16le"]) == "pcm_s16le"
    assert protocol.choose_codec(["flac"], ["opus"]) == "pcm_s16le"


def test_opus_frames_need_not_be_even():
    assert protocol.valid_audio_frame(b"\x01\x02\x03", 3200, "opus")
    assert not protocol.valid_audio_frame(b"\x01\x02\x03", 3200)
    assert not protocol.valid_audio_frame(b"", 3200, "opus")


def test_start_resume_is_optional_and_validated():
    assert protocol.parse_start(start_message()).resume is None
    request = protocol.parse_start(start_message(resume={"session_id": "abc", "token": "t0k"}))
    assert request.resume == protocol.ResumeRequest(session_id="abc", token="t0k")
    for bad in ("abc", {"session_id": "abc"}, {"session_id": "", "token": "t"},
                {"session_id": "abc", "token": 1}, {"session_id": "a" * 129, "token": "t"}):
        with pytest.raises(ProtocolError) as e:
            protocol.parse_start(start_message(resume=bad))
        assert e.value.code == "invalid_message"


# MARK: - Envelope


def test_start_voice_is_optional_and_validated():
    assert protocol.parse_start(start_message()).voice is None
    assert protocol.parse_start(start_message(options={"voice": "af_heart"})).voice == "af_heart"
    for bad in ("", "v" * 65, 3, ["af_heart"]):
        with pytest.raises(ProtocolError) as e:
            protocol.parse_start(start_message(options={"voice": bad}))
        assert e.value.code == "invalid_message"


def test_voice_set_fields():
    assert protocol.parse_voice_set({"voice": "bm_george"}) == ("bm_george", False)
    assert protocol.parse_voice_set({"voice": "bm_george", "preview": True}) == ("bm_george", True)
    for bad in ({}, {"voice": ""}, {"voice": "v" * 65}, {"voice": "a", "preview": "yes"}):
        with pytest.raises(ProtocolError) as e:
            protocol.parse_voice_set(bad)
        assert e.value.code == "invalid_message"


def test_ready_names_voices_only_when_the_profile_offers_them():
    assert {"voices", "voice", "voice_changes_in_call"} & set(protocol.session_ready("id", False, "t")) == set()
    state = protocol.VoiceState(voices=[("a1", "Alpha"), ("b2", "Beta")], current="b2", changes_in_call=False)
    ready = protocol.session_ready("id", False, "t", voice=state)
    assert ready["voices"] == [{"id": "a1", "name": "Alpha"}, {"id": "b2", "name": "Beta"}]
    assert (ready["voice"], ready["voice_changes_in_call"]) == ("b2", False)


def test_envelope_rules():
    assert protocol.check_envelope({"type": "session.end", "protocol_version": 1}) == "session.end"
    # Unknown types pass through so they can be ignored before the version check.
    assert protocol.check_envelope({"type": "future.thing"}) == "future.thing"
    for bad in (None, {}, {"type": 3}, {"type": "session.end"}, {"type": "session.end", "protocol_version": 2}):
        with pytest.raises(ProtocolError) as e:
            protocol.check_envelope(bad)
        assert e.value.code == "invalid_message"


def test_decode_object_rejects_non_objects():
    assert protocol.decode_object("[1]") is None
    assert protocol.decode_object("not json") is None
    assert protocol.decode_object('{"type":"x"}') == {"type": "x"}


def test_end_reason():
    assert protocol.parse_end_reason({"reason": "user_hangup"}) == "user_hangup"
    with pytest.raises(ProtocolError):
        protocol.parse_end_reason({"reason": "bored"})


# MARK: - Audio frames and sizes


@pytest.mark.parametrize("size,valid", [(0, False), (1, False), (640, True), (3199, False), (3200, True), (3202, False)])
def test_uplink_frame_validity(size, valid):
    assert protocol.valid_audio_frame(bytes(size), protocol.MAX_UPLINK_BINARY) is valid


def test_text_size_limit_counts_utf8_bytes():
    assert not protocol.text_too_large("a" * protocol.MAX_TEXT_BYTES)
    assert protocol.text_too_large("é" * (protocol.MAX_TEXT_BYTES // 2 + 1))


# MARK: - Server messages


def test_server_messages_carry_version_and_never_name_the_provider():
    ready = protocol.session_ready("id", transcripts=False, resume_token="t0k")
    assert ready["audio"] == {"uplink": protocol.UPLINK_FORMAT, "downlink": protocol.DOWNLINK_FORMAT}
    assert (ready["resume_token"], ready["resumed"]) == ("t0k", False)
    assert protocol.session_ready("id", False, "t0k", resumed=True)["resumed"] is True
    for message in (
        ready,
        protocol.speaking_started(),
        protocol.speaking_stopped("completed"),
        protocol.playback_clear(),
        protocol.session_end("max_duration"),
        protocol.error("provider_error"),
    ):
        assert message["protocol_version"] == 1
        assert set(message) & {"provider", "model", "voice"} == set()


# MARK: - session.end stats (sections 6.5, 8.4)


def test_client_stats_keep_short_scalar_entries():
    stats = {"ready_ms": 812, "output_volume": 0.75, "engine_running": True, "output_route": "Speaker"}
    assert protocol.parse_client_stats({"stats": stats}) == stats


@pytest.mark.parametrize(
    "stats",
    [
        None,
        {},
        [1, 2],
        {"Bad-Key": 1},
        {"nested": {"a": 1}},
        {"listed": [1]},
        {"route": "x" * 65},
        {f"k{i}": i for i in range(protocol.MAX_CLIENT_STATS + 1)},
    ],
)
def test_client_stats_drop_anything_else(stats):
    assert protocol.parse_client_stats({"stats": stats}) is None


def test_error_table_matches_spec_close_codes():
    expected = {
        "session_not_started": 1002,
        "unsupported_protocol_version": 4001,
        "unsupported_audio_format": 4002,
        "start_timeout": 4008,
        "provider_unavailable": 1011,
        "provider_error": 1011,
        "internal_error": 1011,
    }
    for code, close in expected.items():
        assert protocol.ERRORS[code].fatal and protocol.ERRORS[code].close_code == close
    assert not protocol.ERRORS["invalid_message"].fatal
    assert not protocol.ERRORS["unexpected_message"].fatal
    assert json.loads(protocol.encode(protocol.error("start_timeout")))["fatal"] is True
