import asyncio
import json
import contextlib
import importlib.util
import os
import sys
import time
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_speech_server", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()


@pytest.fixture
def hermes(monkeypatch):
    """Stub Hermes: config, profile scope, dashboard WS auth."""
    state = types.SimpleNamespace(config={"voice": {"speech_server": {"url": "ws://127.0.0.1:8765/v1/realtime"}}},
                                  ws_auth=True, ws_allowed=True, entered=[])

    @contextlib.contextmanager
    def scope(profile):
        state.entered.append(profile)
        yield

    config = types.ModuleType("hermes_cli.config")
    config.load_config = lambda: state.config
    config.get_env_value = lambda key: None
    profiles = types.ModuleType("hermes_cli.web_server_profiles")
    profiles._config_profile_scope = scope
    chat = types.ModuleType("hermes_cli.web_server_chat")
    chat._ws_auth_ok = lambda ws: state.ws_auth
    chat._ws_request_is_allowed = lambda ws: state.ws_allowed
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_profiles", profiles)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_chat", chat)
    monkeypatch.setattr(api.speech_server, "_speech_server_limiter",
                        api.core._MintLimiter(api.speech_server.SPEECH_SERVER_LIMIT, api.speech_server.SPEECH_SERVER_WINDOW_S))
    monkeypatch.setattr(api.speech_server, "_speech_server_auth_failure_limiter",
                        api.core._MintLimiter(api.speech_server.SPEECH_SERVER_AUTH_FAILURE_LIMIT, api.speech_server.SPEECH_SERVER_WINDOW_S))
    return state


def _settings(hermes, **values):
    hermes.config = {"voice": {"speech_server": values}}


class FakeUpstream:
    """The speech server's side: records what Conduit sent, replays scripted frames, then closes."""

    def __init__(self, frames=(), close_code=1000, close_reason=""):
        self.sent = []
        self.frames = list(frames)
        self.close_code = close_code
        self.close_reason = close_reason
        self.closed = False
        self.release = asyncio.Event()

    async def send(self, frame):
        self.sent.append(frame)
        if frame == "finish":
            self.release.set()

    async def recv(self):
        if self.frames:
            return self.frames.pop(0)
        await asyncio.sleep(3600)

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for frame in self.frames:
            yield frame
        await self.release.wait()

    async def close(self):
        self.closed = True


@pytest.fixture
def server(monkeypatch):
    state = types.SimpleNamespace(connects=[], upstream=FakeUpstream(), error=None)

    async def connect(url, headers):
        state.connects.append((url, headers))
        if state.error:
            raise state.error
        return state.upstream

    monkeypatch.setattr(api.speech_server, "_connect_speech_server", connect)
    return state


@pytest.fixture
def client(hermes, server):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def _wait_close(ws):
    while True:
        message = ws.receive()
        if message["type"] == "websocket.close":
            return types.SimpleNamespace(code=message.get("code"), reason=message.get("reason") or "")


# --- URL policy ---------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("ws://127.0.0.1:8765/v1/realtime", "ws://127.0.0.1:8765/v1/realtime"),
    ("http://192.168.1.20:8765", "ws://192.168.1.20:8765/v1/realtime"),
    ("10.0.0.5:8765", "ws://10.0.0.5:8765/v1/realtime"),
    ("ws://speech:8765/", "ws://speech:8765/v1/realtime"),
    ("ws://voice.lan:8765/realtime", "ws://voice.lan:8765/realtime"),
    ("ws://gpu-box.tailnet.ts.net:8765", "ws://gpu-box.tailnet.ts.net:8765/v1/realtime"),
    ("ws://100.101.102.103:8765", "ws://100.101.102.103:8765/v1/realtime"),
    ("ws://[fd00::5]:8765", "ws://[fd00::5]:8765/v1/realtime"),
    ("https://voice.example.com", "wss://voice.example.com/v1/realtime"),
    ("wss://voice.example.com:443/v1/realtime?model=x", "wss://voice.example.com:443/v1/realtime?model=x"),
])
def test_url_policy_accepts(raw, expected):
    assert api.speech_server.speech_server_url(raw) == expected


@pytest.mark.parametrize("raw,fragment", [
    ("", "No speech server is set"),
    ("ws://voice.example.com:8765", "needs wss://"),
    ("ws://8.8.8.8:8765", "needs wss://"),
    ("ws://134744072:8765", "needs wss://"),
    ("ws://0x08080808:8765", "needs wss://"),
    ("ftp://10.0.0.5", "must look like"),
    ("ws://user:pw@10.0.0.5:8765", "must look like"),
    ("ws://10.0.0.5:99999", "not valid"),
    ("ws://10.0.0.5/a b", "must look like"),
    ("ws://10.0.0.5/a\tb", "must look like"),
    ("ws://10.0.0.5/a\x00b", "must look like"),
    ("ws://10.0.0.5/a\x7fb", "must look like"),
])
def test_url_policy_refuses(raw, fragment):
    with pytest.raises(api.core.TokenError) as caught:
        api.speech_server.speech_server_url(raw)
    assert fragment in str(caught.value)
    assert caught.value.status == 503


# --- status -------------------------------------------------------------------

def test_status_reports_configured_server(client, hermes):
    _settings(hermes, url="http://10.0.0.5:8765", api_key="secret")
    body = client.get(f"{BASE}/speech-server/status?profile=work").json()
    assert body == {"ok": True, "configured": True, "available": True,
                    "url": "ws://10.0.0.5:8765/v1/realtime", "has_key": True, "drive_turns": False, "own_model": False,
                    "model": None, "voice": None, "transcription_model": None, "reason": None}
    assert hermes.entered == ["work"]


# --- the server as data ----------------------------------------------------------

def test_the_set_model_goes_on_the_address_unless_the_address_names_one(hermes):
    _settings(hermes, url="wss://voice.example.com/v1/realtime?beta=1", model="gpt-realtime")
    assert api.speech_server.speech_server_target()[0] == "wss://voice.example.com/v1/realtime?beta=1&model=gpt-realtime"
    _settings(hermes, url="wss://voice.example.com/v1/realtime?model=mine", model="gpt-realtime")
    assert api.speech_server.speech_server_target()[0] == "wss://voice.example.com/v1/realtime?model=mine"
    _settings(hermes, url="wss://voice.example.com/v1/realtime", model="two words")
    assert api.speech_server.speech_server_target()[0] == "wss://voice.example.com/v1/realtime"


def test_a_model_or_voice_that_cant_be_given_to_a_server_is_logged(caplog):
    with caplog.at_level("WARNING"):
        assert api.speech_server.speech_server_model({"model": "gpt-realtime"}) == "gpt-realtime"
        assert api.speech_server.speech_server_voice({}) == ""
    assert "voice.speech_server" not in caplog.text
    with caplog.at_level("WARNING"):
        assert api.speech_server.speech_server_model({"model": "two words"}) == ""
        assert api.speech_server.speech_server_voice({"voice": 7}) == ""
    assert "voice.speech_server.model" in caplog.text and "voice.speech_server.voice" in caplog.text


def test_status_reports_the_model_voice_and_transcription_model(client, hermes):
    _settings(hermes, url="wss://voice.example.com", model="gpt-realtime", voice="marin",
              transcription_model="gpt-4o-mini-transcribe", drive_turns=True)
    body = client.get(f"{BASE}/speech-server/status").json()
    assert body["url"] == "wss://voice.example.com/v1/realtime"
    assert (body["model"], body["voice"], body["transcription_model"]) == ("gpt-realtime", "marin", "gpt-4o-mini-transcribe")
    assert body["drive_turns"] is True


def test_the_presets_that_ship_can_all_be_offered(client):
    with open(api.speech_server.SPEECH_SERVER_PRESETS_PATH, encoding="utf-8") as handle:
        shipped = json.load(handle)["presets"]
    presets = client.get(f"{BASE}/speech-server/presets").json()["presets"]
    assert [p["id"] for p in presets] == [p["id"] for p in shipped] and len(presets) >= 3
    for preset in presets:
        assert preset["name"] and isinstance(preset["drive_turns"], bool) and isinstance(preset["needs_key"], bool)
        assert ("url" in preset) != ("url_hint" in preset)
        if "voice" in preset:
            assert preset["voice"] in preset["voices"]
        if "models" in preset:
            assert preset["model"] in preset["models"]
    openai = next(p for p in presets if p["id"] == "openai-realtime")
    assert openai["url"] == "wss://api.openai.com/v1/realtime" and openai["drive_turns"] is True


def test_a_preset_that_cant_be_dialed_or_named_is_left_out(monkeypatch, tmp_path):
    path = tmp_path / "presets.json"
    path.write_text(json.dumps({"presets": [
        {"id": "ok", "name": "Fine", "url": "wss://voice.example.com"},
        {"id": "ok", "name": "Twice", "url": "wss://voice.example.com"},
        {"id": "public-plain", "name": "Plain", "url": "ws://voice.example.com"},
        {"id": "nameless", "url": "wss://voice.example.com"},
        "not an entry",
    ]}))
    monkeypatch.setattr(api.speech_server, "SPEECH_SERVER_PRESETS_PATH", str(path))
    monkeypatch.setattr(api.speech_server, "_speech_server_presets_cache", None)
    assert api.speech_server.speech_server_presets() == [
        {"id": "ok", "name": "Fine", "needs_key": False, "drive_turns": False, "url": "wss://voice.example.com/v1/realtime"}]
    monkeypatch.setattr(api.speech_server, "SPEECH_SERVER_PRESETS_PATH", str(tmp_path / "missing.json"))
    monkeypatch.setattr(api.speech_server, "_speech_server_presets_cache", None)
    assert api.speech_server.speech_server_presets() == []
    assert api.speech_server._speech_server_presets_cache is None, "failed read must not be cached"
    # Once the file is readable (or valid JSON), the next call loads and caches it.
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    monkeypatch.setattr(api.speech_server, "SPEECH_SERVER_PRESETS_PATH", str(bad))
    assert api.speech_server.speech_server_presets() == []
    assert api.speech_server._speech_server_presets_cache is None
    bad.write_text(json.dumps({"presets": [{"id": "ok", "name": "Recovered", "url": "wss://voice.example.com"}]}))
    assert api.speech_server.speech_server_presets() == [
        {"id": "ok", "name": "Recovered", "needs_key": False, "drive_turns": False,
         "url": "wss://voice.example.com/v1/realtime"}]
    assert api.speech_server._speech_server_presets_cache is not None


def test_test_reports_what_the_server_says_it_is(client, server):
    session = {"model": "gpt-realtime", "audio": {"input": {"turn_detection": {"type": "server_vad"}},
                                                  "output": {"voice": "marin"}}}
    server.upstream = FakeUpstream(frames=[json.dumps({"type": "session.created", "session": session})])
    body = client.post(f"{BASE}/speech-server/test").json()
    assert body["abilities"] == {"model": "gpt-realtime", "voice": "marin", "answers_alone": True}


def test_a_server_that_names_no_model_is_not_said_to_answer_alone(client, server):
    server.upstream = FakeUpstream(frames=['{"type":"session.created","session":{"voice":"af_heart"}}'])
    assert client.post(f"{BASE}/speech-server/test").json()["abilities"] == {
        "model": None, "voice": "af_heart", "answers_alone": None}
    quiet = {"model": "m", "turn_detection": {"type": "server_vad", "create_response": False}}
    assert api.speech_server.speech_server_abilities({"session": quiet})["answers_alone"] is False
    assert api.speech_server.speech_server_abilities({"session": {"model": "m", "turn_detection": None}})["answers_alone"] is False
    # A model named with nothing said about turn detection: not known.
    assert api.speech_server.speech_server_abilities({"session": {"model": "m"}})["answers_alone"] is None


def test_a_transcription_model_that_cant_be_used_is_logged_and_a_good_one_is_not(caplog):
    with caplog.at_level("WARNING"):
        assert api.speech_server.speech_server_transcription_model({"transcription_model": "gpt-4o-transcribe"}) == "gpt-4o-transcribe"
        assert api.speech_server.speech_server_transcription_model({}) == ""
    assert "transcription_model" not in caplog.text
    for bad in ("x" * 200, "two\nlines", 123, True):
        caplog.clear()
        with caplog.at_level("WARNING"):
            assert api.speech_server.speech_server_transcription_model({"transcription_model": bad}) == ""
        assert "transcription_model" in caplog.text


def test_status_without_a_server(client, hermes):
    hermes.config = {}
    body = client.get(f"{BASE}/speech-server/status").json()
    assert body["configured"] is False and body["available"] is False
    assert "No speech server is set" in body["reason"]


def test_status_explains_an_invalid_url(client, hermes):
    _settings(hermes, url="ws://voice.example.com")
    body = client.get(f"{BASE}/speech-server/status").json()
    assert body["configured"] is True and body["available"] is False and body["url"] is None
    assert "needs wss://" in body["reason"]


def test_status_says_when_the_config_cannot_be_read(client, hermes):
    def broken():
        raise PermissionError("config.yaml")
    sys.modules["hermes_cli.config"].load_config = broken
    body = client.get(f"{BASE}/speech-server/status").json()
    assert body["available"] is False
    assert "could not read its config (PermissionError)" in body["reason"]


def test_key_with_a_control_character_is_refused(hermes):
    _settings(hermes, url="ws://10.0.0.5:8765", api_key="sec\x00ret")
    with pytest.raises(api.core.TokenError) as caught:
        api.speech_server.speech_server_target()
    assert "control character" in str(caught.value)


def test_key_file_is_read_on_every_connection(hermes, tmp_path):
    key = tmp_path / "token"
    key.write_text("first\n")
    _settings(hermes, url="ws://10.0.0.5:8765", api_key_file=str(key))
    assert api.speech_server.speech_server_target() == ("ws://10.0.0.5:8765/v1/realtime", "first")
    key.write_text("rotated")  # a projected token the kubelet just refreshed
    assert api.speech_server.speech_server_target()[1] == "rotated"
    assert api.speech_server.speech_server_status()["has_key"] is True


def test_an_inline_key_wins_over_the_key_file(hermes, tmp_path):
    key = tmp_path / "token"
    key.write_text("from-file")
    _settings(hermes, url="ws://10.0.0.5:8765", api_key="inline", api_key_file=str(key))
    assert api.speech_server.speech_server_target()[1] == "inline"


def test_an_unreadable_key_file_is_an_error_not_no_key(hermes, tmp_path):
    _settings(hermes, url="ws://10.0.0.5:8765", api_key_file=str(tmp_path / "missing"))
    with pytest.raises(api.core.TokenError) as caught:
        api.speech_server.speech_server_target()
    assert caught.value.status == 503 and "key file" in str(caught.value)


@pytest.mark.parametrize("content", [b"", b"  \n", b"x" * (16 * 1024 + 1), b"\xff\xfe\x00bad"])
def test_an_empty_oversized_or_binary_key_file_is_refused(hermes, tmp_path, content):
    key = tmp_path / "token"
    key.write_bytes(content)
    _settings(hermes, url="ws://10.0.0.5:8765", api_key_file=str(key))
    with pytest.raises(api.core.TokenError) as caught:
        api.speech_server.speech_server_target()
    assert caught.value.status == 503


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs here")
def test_a_fifo_key_file_is_refused_without_blocking(hermes, tmp_path):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    _settings(hermes, url="ws://10.0.0.5:8765", api_key_file=str(fifo))
    with pytest.raises(api.core.TokenError):
        api.speech_server.speech_server_target()


def test_a_key_file_with_a_bom_and_a_home_relative_path_is_read(hermes, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "token").write_bytes("\ufefftok\n".encode("utf-8"))
    _settings(hermes, url="ws://10.0.0.5:8765", api_key_file="~/token")
    assert api.speech_server.speech_server_target()[1] == "tok"


def test_the_status_names_no_detail_of_an_unusable_key_file(hermes, tmp_path):
    _settings(hermes, url="ws://10.0.0.5:8765", api_key_file=str(tmp_path / "missing"))
    status = api.speech_server.speech_server_status()
    assert status["available"] is False and status["has_key"] is True
    assert "missing" not in status["reason"] and "FileNotFound" not in status["reason"]


def test_test_sends_the_key_files_contents_as_a_bearer(client, hermes, server, tmp_path):
    key = tmp_path / "token"
    key.write_text("projected-token")
    _settings(hermes, url="ws://10.0.0.5:8765", api_key_file=str(key))
    server.upstream = FakeUpstream(frames=['{"type":"session.created"}'])
    client.post(f"{BASE}/speech-server/test")
    assert server.connects[0][1] == {"Authorization": "Bearer projected-token"}


# --- test ---------------------------------------------------------------------

def test_test_reports_the_first_event_and_latency(client, server):
    server.upstream = FakeUpstream(frames=['{"type":"session.created","session":{}}'])
    body = client.post(f"{BASE}/speech-server/test").json()
    assert body["connected"] is True and body["event"] == "session.created"
    assert isinstance(body["latency_ms"], int) and body["reason"] is None
    assert server.connects == [("ws://127.0.0.1:8765/v1/realtime", {})]
    assert server.upstream.closed


def test_test_sends_the_key_as_a_bearer(client, hermes, server):
    _settings(hermes, url="ws://10.0.0.5:8765", api_key="secret")
    server.upstream = FakeUpstream(frames=['{"type":"session.created"}'])
    client.post(f"{BASE}/speech-server/test")
    assert server.connects[0][1] == {"Authorization": "Bearer secret"}


def test_test_without_a_server_says_why(client, hermes, server):
    hermes.config = {}
    body = client.post(f"{BASE}/speech-server/test").json()
    assert body["connected"] is False and "No speech server is set" in body["reason"]
    assert server.connects == []


def test_an_invalid_url_does_not_spend_a_rate_limit_slot(client, hermes, monkeypatch):
    monkeypatch.setattr(api.speech_server, "_speech_server_limiter", api.core._MintLimiter(1, api.speech_server.SPEECH_SERVER_WINDOW_S))
    # The fake server stays silent; the slot is spent either way.
    monkeypatch.setattr(api.speech_server, "SPEECH_SERVER_TEST_FIRST_EVENT_S", 0.05)
    _settings(hermes, url="ws://voice.example.com")
    for _ in range(3):
        assert "needs wss://" in client.post(f"{BASE}/speech-server/test").json()["reason"]
    _settings(hermes, url="ws://10.0.0.5:8765")
    assert client.post(f"{BASE}/speech-server/test").status_code == 200
    assert client.post(f"{BASE}/speech-server/test").status_code == 429


def test_test_reports_an_unreachable_server_without_echoing_the_error(client, server):
    server.error = OSError("connect to 127.0.0.1 secret detail")
    body = client.post(f"{BASE}/speech-server/test").json()
    assert body["connected"] is False
    assert "Could not reach the speech server" in body["reason"] and "secret" not in body["reason"]


def test_test_reports_a_refused_key(client, server):
    server.error = api.grok_live.RealtimeUpstreamRefused(401)
    body = client.post(f"{BASE}/speech-server/test").json()
    assert body["connected"] is False and "refused the key" in body["reason"]


def test_test_refuses_a_server_that_is_not_realtime(client, server):
    server.upstream = FakeUpstream(frames=["hello"])
    body = client.post(f"{BASE}/speech-server/test").json()
    assert body["connected"] is False and "OpenAI Realtime" in body["reason"]


def test_test_times_out_on_a_silent_server(client, server, monkeypatch):
    monkeypatch.setattr(api.speech_server, "SPEECH_SERVER_TEST_FIRST_EVENT_S", 0.05)
    body = client.post(f"{BASE}/speech-server/test").json()
    assert body["connected"] is False and "sent nothing" in body["reason"]
    assert server.upstream.closed


# --- socket -------------------------------------------------------------------

def test_socket_relays_both_ways(client, server):
    server.upstream = FakeUpstream(frames=['{"type":"session.created"}'])
    with client.websocket_connect(f"{BASE}/speech-server/socket?profile=work") as ws:
        assert ws.receive_text() == '{"type":"session.created"}'
        ws.send_text('{"type":"session.update"}')
        ws.send_text("finish")
        close = _wait_close(ws)
    assert server.upstream.sent == ['{"type":"session.update"}', "finish"]
    assert close.code == 1000
    assert server.connects == [("ws://127.0.0.1:8765/v1/realtime", {})]


@pytest.mark.parametrize("first,second", [("output_", ""), ("", "output_")])
def test_a_server_that_names_each_reply_frame_twice_is_passed_on_once(client, server, first, second):
    # Some servers send each frame under the beta's name and the GA's, for
    # clients of either; the call would play and caption every word twice
    # (issue 2783). The name the server used first is the one kept.
    frames = []
    for kind in ("audio.delta", "audio_transcript.delta", "audio_transcript.done", "audio.done", "text.delta"):
        payload = {"delta": "AAAA"} if kind.endswith("delta") else {}
        frames.append(json.dumps({"type": f"response.{first}{kind}", **payload}))
        frames.append(json.dumps({"type": f"response.{second}{kind}", **payload}))
    # Words that quote an event's name are words, and a frame both dialects
    # name alike goes through.
    frames.append(json.dumps({"type": f"response.{first}audio_transcript.delta",
                              "delta": 'She said "response.audio.delta"'}))
    frames.append('{"type":"response.done"}')
    # A frame nested past the parser's depth is passed on, not the call's end.
    deep = '{"type":"response.audio.delta","x":' + "[" * 100000 + "]" * 100000 + "}"
    frames.append(deep)
    server.upstream = FakeUpstream(frames=frames)
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        got = [json.loads(ws.receive_text())["type"] for _ in range(7)]
        assert ws.receive_text() == deep
        ws.send_text("finish")
        _wait_close(ws)
    assert got == [f"response.{first}audio.delta", f"response.{first}audio_transcript.delta",
                   f"response.{first}audio_transcript.done", f"response.{first}audio.done",
                   f"response.{first}text.delta", f"response.{first}audio_transcript.delta", "response.done"]


def test_socket_tells_a_driven_server_to_read_aloud(client, hermes, server):
    _settings(hermes, url="ws://127.0.0.1:8765", drive_turns=True, transcription_model="gpt-4o-mini-transcribe")
    server.upstream = FakeUpstream(frames=['{"type":"session.created"}'])
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "session.update", "session": {"audio": {"input": {}}}}))
        ws.send_text("finish")
        _wait_close(ws)
    session = json.loads(server.upstream.sent[0])["session"]
    assert session["instructions"] == api.speech_server.SPEECH_SERVER_SAY_INSTRUCTIONS
    assert session["audio"]["input"]["transcription"] == {"model": "gpt-4o-mini-transcribe"}


@pytest.mark.parametrize("drive_turns", [False, True])
def test_a_client_frame_nested_past_the_parsers_depth_goes_on_as_it_came(client, hermes, server, drive_turns):
    # #902 made every frame read on this path take RecursionError as an
    # unreadable frame; the client's direction too (notifier 903).
    _settings(hermes, url="ws://127.0.0.1:8765", drive_turns=drive_turns)
    server.upstream = FakeUpstream(frames=['{"type":"session.created"}'])
    deep = '{"type":"session.update","session":' + "[" * 100000 + "]" * 100000 + "}"
    after = json.dumps({"type": "input_audio_buffer.commit"})
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        ws.receive_text()
        ws.send_text(deep)
        ws.send_text(after)
        ws.send_text("finish")
        _wait_close(ws)
    assert server.upstream.sent[:2] == [deep, after]


def test_socket_without_a_server_closes_with_the_reason(client, hermes, server):
    hermes.config = {}
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        close = _wait_close(ws)
    assert close.code == api.speech_server.SPEECH_SERVER_CLOSE_NOT_CONFIGURED
    assert "No speech server is set" in close.reason
    assert server.connects == []


def test_socket_refuses_without_dashboard_auth(client, hermes, server):
    hermes.ws_auth = False
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        close = _wait_close(ws)
    assert close.code == api.speech_server.SPEECH_SERVER_CLOSE_UNAUTHORIZED
    assert server.connects == []


def test_socket_maps_an_unreachable_server_to_retryable(client, server):
    server.error = OSError("boom")
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        close = _wait_close(ws)
    assert close.code == api.speech_server.SPEECH_SERVER_CLOSE_UNREACHABLE


def test_socket_maps_a_name_that_didnt_resolve_to_retryable(client, server):
    server.error = api.core.TokenError(503, api.speech_server.SPEECH_SERVER_NAME_UNRESOLVED)
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        close = _wait_close(ws)
    assert close.code == api.speech_server.SPEECH_SERVER_CLOSE_UNREACHABLE
    server.error = api.core.TokenError(503, api.speech_server.SPEECH_SERVER_METADATA_REFUSED)
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        close = _wait_close(ws)
    assert close.code == api.speech_server.SPEECH_SERVER_CLOSE_REFUSED


def test_socket_maps_a_dropped_server_to_retryable(client, server):
    server.upstream = FakeUpstream(close_code=1006)
    server.upstream.release.set()
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        close = _wait_close(ws)
    assert close.code == api.speech_server.SPEECH_SERVER_CLOSE_UNREACHABLE


def test_socket_keeps_the_servers_own_close_reason(client, server):
    server.upstream = FakeUpstream(close_code=4000, close_reason="model not loaded")
    server.upstream.release.set()
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        close = _wait_close(ws)
    assert close.code == api.speech_server.SPEECH_SERVER_CLOSE_REFUSED
    assert close.reason == "The speech server closed the connection (4000: model not loaded)"


def test_socket_sends_the_key_as_a_bearer(client, hermes, server):
    _settings(hermes, url="ws://10.0.0.5:8765", api_key="secret")
    server.upstream.release.set()
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        _wait_close(ws)
    assert server.connects == [("ws://10.0.0.5:8765/v1/realtime", {"Authorization": "Bearer secret"})]


def test_socket_closes_an_idle_client(client, server, monkeypatch):
    monkeypatch.setattr(api.speech_server, "SPEECH_SERVER_IDLE_S", 0.05)
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        close = _wait_close(ws)
    assert close.code == 1000 and close.reason == "Idle for too long"
    assert server.upstream.closed


def test_socket_keeps_a_client_whose_read_back_is_still_playing(client, server, monkeypatch):
    # Conduit holds its microphone back while a long reply plays on the
    # speaker; a server that sent the reply's audio ahead isn't idle yet
    # (notifier issue 1737).
    import base64
    monkeypatch.setattr(api.speech_server, "SPEECH_SERVER_IDLE_S", 0.3)
    pcm = base64.b64encode(b"\x00" * int(0.6 * 24000 * 2)).decode()
    server.upstream = FakeUpstream(frames=[json.dumps({"type": "response.output_audio.delta", "delta": pcm})])
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        started = time.monotonic()
        close = _wait_close(ws)
        waited = time.monotonic() - started
    assert close.code == 1000 and close.reason == "Idle for too long"
    assert 0.85 <= waited < 3


def test_socket_caps_open_relays_on_the_host(client, server, monkeypatch):
    monkeypatch.setattr(api.speech_server, "_speech_server_open", {"a": 3, "b": 3, "c": 2})
    with client.websocket_connect(f"{BASE}/speech-server/socket?profile=work") as ws:
        close = _wait_close(ws)
    assert close.code == api.speech_server.SPEECH_SERVER_CLOSE_RATE_LIMITED
    assert server.connects == []


def test_socket_rate_limit_closes_with_4429(client, server, monkeypatch):
    monkeypatch.setattr(api.speech_server, "_speech_server_limiter", api.core._MintLimiter(1, api.speech_server.SPEECH_SERVER_WINDOW_S))
    server.upstream.release.set()
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        _wait_close(ws)
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        close = _wait_close(ws)
    assert close.code == api.speech_server.SPEECH_SERVER_CLOSE_RATE_LIMITED


def test_socket_refuses_oversized_frames(client, server):
    with client.websocket_connect(f"{BASE}/speech-server/socket") as ws:
        ws.send_text("x" * (api.speech_server.SPEECH_SERVER_MAX_CLIENT_FRAME_BYTES + 1))
        close = _wait_close(ws)
    assert close.code == 1009


def test_socket_caps_open_relays_per_profile(client, server, monkeypatch):
    monkeypatch.setattr(api.speech_server, "_speech_server_open", {api.core._limiter_key("work"): api.speech_server.SPEECH_SERVER_MAX_OPEN_PER_PROFILE})
    with client.websocket_connect(f"{BASE}/speech-server/socket?profile=work") as ws:
        close = _wait_close(ws)
    assert close.code == api.speech_server.SPEECH_SERVER_CLOSE_RATE_LIMITED
    assert server.connects == []


def test_capability_is_advertised():
    assert "speech-server" in api.capabilities.ROUTE_CAPABILITIES


# --- Cloud metadata addresses and the key file -----------------------------------


@pytest.mark.parametrize("host", [
    "169.254.169.254", "169.254.170.2", "169.254.170.23", "168.63.129.16", "100.100.100.200",
    "[fd00:ec2::254]", "[::ffff:169.254.169.254]", "2852039166", "0xa9fea9fe",
    "metadata.google.internal", "sub.metadata.google.internal", "metadata.goog",
])
@pytest.mark.parametrize("scheme", ["ws", "wss", "https"])
def test_cloud_metadata_addresses_are_refused_over_any_scheme(host, scheme):
    with pytest.raises(api.core.TokenError) as caught:
        api.speech_server.speech_server_url(f"{scheme}://{host}/v1/realtime")
    assert caught.value.status == 503 and "metadata" in str(caught.value)


def test_other_link_local_speech_servers_still_work():
    assert api.speech_server.speech_server_url("ws://169.254.10.20:8765").startswith("ws://169.254.10.20:8765")


def test_a_name_that_resolves_to_a_metadata_address_is_never_dialled(monkeypatch):
    dialled = []

    async def fake_dial(*args, **kwargs):
        dialled.append(args)
        return FakeUpstream()

    monkeypatch.setattr(api.grok_live, "_connect_realtime", fake_dial)
    monkeypatch.setattr(api.speech_server.socket, "getaddrinfo",
                        lambda h, p, type=0: [(0, 0, 0, "", ("169.254.169.254", p))])
    with pytest.raises(api.core.TokenError, match="metadata"):
        asyncio.run(api.speech_server._connect_speech_server("wss://rebind.example/v1/realtime", {}))
    assert dialled == []


def test_the_socket_dials_the_addresses_the_check_resolved(monkeypatch):
    dials = []

    async def fake_dial(url, headers, max_size, open_timeout, pinned_addresses=None):
        dials.append((url, pinned_addresses))
        return FakeUpstream()

    monkeypatch.setattr(api.grok_live, "_connect_realtime", fake_dial)
    monkeypatch.setattr(api.speech_server.socket, "getaddrinfo",
                        lambda h, p, type=0: [(0, 0, 0, "", ("::1", p, 0, 0)), (0, 0, 0, "", ("127.0.0.1", p)),
                                              (0, 0, 0, "", ("127.0.0.1", p))])
    monkeypatch.setattr(api.grok_live, "_realtime_dial_is_direct", lambda url: True)
    asyncio.run(api.speech_server._connect_speech_server("ws://localhost:8765/v1/realtime", {}))
    assert dials == [("ws://localhost:8765/v1/realtime", ["::1", "127.0.0.1"])]
    # Through a proxy the proxy looks the name up, so nothing is pinned.
    monkeypatch.setattr(api.grok_live, "_realtime_dial_is_direct", lambda url: False)
    asyncio.run(api.speech_server._connect_speech_server("wss://voice.example/v1/realtime", {}))
    assert dials[-1] == ("wss://voice.example/v1/realtime", None)


def test_a_direct_dial_whose_name_didnt_resolve_is_refused_not_looked_up_again(monkeypatch):
    dials = []

    async def fake_dial(*args, **kwargs):
        dials.append(kwargs)
        return FakeUpstream()

    def unresolved(*args, **kwargs):
        raise OSError("temporary failure in name resolution")

    monkeypatch.setattr(api.grok_live, "_connect_realtime", fake_dial)
    monkeypatch.setattr(api.speech_server.socket, "getaddrinfo", unresolved)
    monkeypatch.setattr(api.grok_live, "_realtime_dial_is_direct", lambda url: True)
    with pytest.raises(api.core.TokenError, match="didn't resolve"):
        asyncio.run(api.speech_server._connect_speech_server("ws://voice.lan:8765/v1/realtime", {}))
    assert dials == []
    # A proxy can still reach a name this host can't look up.
    monkeypatch.setattr(api.grok_live, "_realtime_dial_is_direct", lambda url: False)
    asyncio.run(api.speech_server._connect_speech_server("wss://voice.example/v1/realtime", {}))
    assert dials == [{"pinned_addresses": None}]


def test_websockets_before_15_dial_directly_whatever_the_environment_says(monkeypatch):
    def old_connect(url, **kwargs):  # No proxy argument: it never reads the environment.
        pass

    monkeypatch.setattr(api.grok_live, "_realtime_connect", lambda: (old_connect, "additional_headers"))
    monkeypatch.setattr(api.core, "_proxy_websocket_kwargs", lambda url, c: {})
    monkeypatch.setenv("https_proxy", "http://proxy.lan:3128")
    assert api.grok_live._realtime_dial_is_direct("wss://voice.example/v1/realtime") is True
    # CONDUIT_PUSH_PROXY always dials for us.
    monkeypatch.setattr(api.core, "_proxy_websocket_kwargs", lambda url, c: {"sock": object()})
    assert api.grok_live._realtime_dial_is_direct("wss://voice.example/v1/realtime") is False


def test_a_pinned_realtime_dial_tries_each_address_with_the_urls_name(monkeypatch):
    calls = []

    def connect(url, **kwargs):
        calls.append((url, kwargs))

        async def opened():
            if kwargs["host"] == "::1":
                raise ConnectionRefusedError("nothing on ::1")
            return "socket"
        return opened()

    monkeypatch.setattr(api.grok_live, "_realtime_connect", lambda: (connect, "additional_headers"))
    monkeypatch.setattr(api.core, "_proxy_websocket_kwargs", lambda url, c: {})
    monkeypatch.setattr(api.core, "_same_origin_websocket_connect", lambda c: c)
    assert asyncio.run(api.grok_live._connect_realtime("wss://localhost/v1/realtime", {}, 1024, 5,
                                                       pinned_addresses=["::1", "127.0.0.1"])) == "socket"
    assert [(url, kwargs["host"], kwargs["port"]) for url, kwargs in calls] == [
        ("wss://localhost/v1/realtime", "::1", 443), ("wss://localhost/v1/realtime", "127.0.0.1", 443)]


def test_a_pinned_http_dial_tries_the_next_checked_address():
    import socket as _socket
    listener = _socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        # 127.0.0.2 is loopback too, but nothing listens there for this port.
        create = api.speech_server._pinned_create_connection(["127.0.0.2", "127.0.0.1"])
        sock = create(("voice.lan", port), 2)
        assert sock.getpeername() == ("127.0.0.1", port)
        sock.close()
    finally:
        listener.close()


def test_a_resolver_that_never_answers_times_out_off_the_speech_server_workers(monkeypatch):
    def slow(h, p, type=0):
        time.sleep(0.3)
        return [(0, 0, 0, "", ("10.0.0.5", p))]

    monkeypatch.setattr(api.speech_server, "SPEECH_SERVER_CONNECT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(api.speech_server.socket, "getaddrinfo", slow)
    with pytest.raises(api.core.TokenError, match="resolve in time"):
        asyncio.run(api.speech_server._connect_speech_server("wss://slow.example/v1/realtime", {}))


def test_the_key_file_cant_be_one_of_hermes_or_conduits_own_secrets(hermes, tmp_path, monkeypatch):
    for rel in (".env", "conduit-push.json", ".ssh/id_rsa"):
        secret = tmp_path / rel
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_text("secret-value\n")
        _settings(hermes, url="ws://10.0.0.5:8765", api_key_file=str(secret))
        with pytest.raises(api.core.TokenError):
            api.speech_server.speech_server_target()
    link = tmp_path / "token-link"
    link.symlink_to(tmp_path / "conduit-push.json")
    _settings(hermes, url="ws://10.0.0.5:8765", api_key_file=str(link))
    with pytest.raises(api.core.TokenError):
        api.speech_server.speech_server_target()
    for blocked in ("/etc/hermes/secret.key", "/proc/" + "self/environ"):
        assert api.speech_server._speech_server_key_file_refused(blocked) is True
    assert api.speech_server._speech_server_key_file_refused("/run/secrets/speech_key") is False

    # A plain key file, and one reached through a link (a mounted secret), still work.
    key = tmp_path / "secrets" / "speech.key"
    key.parent.mkdir()
    key.write_text("good-key\n")
    mounted = tmp_path / "mounted.key"
    mounted.symlink_to(key)
    for path in (key, mounted):
        _settings(hermes, url="ws://10.0.0.5:8765", api_key_file=str(path))
        assert api.speech_server.speech_server_target()[1] == "good-key"

    # A file the administrator pins in Hermes' managed config is read as set.
    managed_scope = types.ModuleType("hermes_cli.managed_scope")
    managed_scope.is_key_managed = lambda name: name == "voice.speech_server.api_key_file"
    monkeypatch.setitem(sys.modules, "hermes_cli.managed_scope", managed_scope)
    pinned = tmp_path / "pinned" / ".env"
    pinned.parent.mkdir()
    pinned.write_text("pinned-key\n")
    _settings(hermes, url="ws://10.0.0.5:8765", api_key_file=str(pinned))
    assert api.speech_server.speech_server_target()[1] == "pinned-key"


def test_speech_server_test_and_relay_report_proxy_unavailable(client, hermes, monkeypatch):
    _settings(hermes, url="wss://speech.example.test/realtime")

    async def broken_connect(url, headers):
        raise api.core.ProxyUnavailableError("CONDUIT_PUSH_PROXY requires websockets 15")

    monkeypatch.setattr(api.speech_server, "_connect_speech_server", broken_connect)
    resp = client.post(f"{BASE}/speech-server/test")
    assert resp.status_code == 200
    body = resp.json()
    assert body["connected"] is False and "CONDUIT_PUSH_PROXY" in body["reason"]

    closed = []

    async def refuse(code, reason):
        closed.append((code, reason))

    asyncio.run(api.speech_server._speech_server_relay(
        None, refuse, "wss://speech.example.test/realtime", "",
    ))
    assert len(closed) == 1
    assert closed[0][0] == api.speech_server.SPEECH_SERVER_CLOSE_REFUSED
    assert "CONDUIT_PUSH_PROXY" in closed[0][1]


def test_audio_a_read_back_drops_never_holds_a_quiet_call(server, monkeypatch):
    # A Local Live read-back mutes an unsolicited reply the server sends
    # ahead: the user never hears it, so it doesn't keep the call.
    import base64
    monkeypatch.setattr(api.speech_server, "SPEECH_SERVER_IDLE_S", 0.2)
    pcm = base64.b64encode(b"\x00" * int(5 * 24000 * 2)).decode()
    server.upstream = FakeUpstream(frames=[json.dumps({"type": "response.output_audio.delta", "delta": pcm})])

    class DroppingReadBack:
        def attach(self, send, close):
            pass

        async def from_client(self, text):
            return False

        def passed_on(self, text):
            return text

        async def from_server(self, text):
            return None

        def close(self):
            pass

    class QuietConduit:
        async def receive(self):
            await asyncio.sleep(3600)

    closes = []

    async def refuse(code, reason):
        closes.append((code, reason))

    async def run():
        started = time.monotonic()
        await asyncio.wait_for(api.speech_server._speech_server_relay(
            QuietConduit(), refuse, "ws://10.0.0.5:8765/v1/realtime", "", read_back=DroppingReadBack()), timeout=3)
        return time.monotonic() - started

    waited = asyncio.run(run())
    assert closes == [(1000, "Idle for too long")]
    assert waited < 2
