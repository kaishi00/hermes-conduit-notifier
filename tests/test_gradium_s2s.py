import asyncio
import contextlib
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_gradium_s2s", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()
gradium = api.gradium_s2s


@pytest.fixture
def hermes(monkeypatch):
    """Stub Hermes: config, .env, profile scope, dashboard WS auth."""
    state = types.SimpleNamespace(config={}, env={}, ws_auth=True, ws_allowed=True, entered=[])

    @contextlib.contextmanager
    def scope(profile):
        state.entered.append(profile)
        yield

    config = types.ModuleType("hermes_cli.config")
    config.load_config = lambda: state.config
    config.get_env_value = lambda key: state.env.get(key)
    profiles = types.ModuleType("hermes_cli.web_server_profiles")
    profiles._config_profile_scope = scope
    chat = types.ModuleType("hermes_cli.web_server_chat")
    chat._ws_auth_ok = lambda ws: state.ws_auth
    chat._ws_request_is_allowed = lambda ws: state.ws_allowed
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_profiles", profiles)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_chat", chat)
    monkeypatch.setattr(gradium, "_gradium_s2s_limiter",
                        api.core._MintLimiter(gradium.GRADIUM_S2S_LIMIT, gradium.GRADIUM_S2S_WINDOW_S))
    monkeypatch.setattr(gradium, "_gradium_s2s_host_limiter",
                        api.core._MintLimiter(gradium.GRADIUM_S2S_HOST_LIMIT, gradium.GRADIUM_S2S_WINDOW_S))
    monkeypatch.setattr(gradium, "_gradium_s2s_status_limiter",
                        api.core._MintLimiter(gradium.GRADIUM_S2S_STATUS_LIMIT, gradium.GRADIUM_S2S_WINDOW_S))
    monkeypatch.setattr(gradium, "_gradium_s2s_auth_failure_limiter",
                        api.core._MintLimiter(gradium.GRADIUM_S2S_AUTH_FAILURE_LIMIT,
                                              gradium.GRADIUM_S2S_WINDOW_S))
    return state


class FakeUpstream:
    """Gradium's side of the relay: records what Conduit sent, replays scripted frames, then closes."""

    def __init__(self, frames=(), close_code=1000, close_reason=""):
        self.sent = []
        self.frames = list(frames)
        self.close_code = close_code
        self.close_reason = close_reason
        self.closed = False
        self.release = asyncio.Event()

    async def send(self, frame):
        self.sent.append(frame)

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for frame in self.frames:
            yield frame
        await self.release.wait()

    async def close(self):
        self.closed = True
        self.release.set()


@pytest.fixture
def gradium_upstream(monkeypatch):
    state = types.SimpleNamespace(connects=[], upstream=FakeUpstream(), error=None)

    async def connect(headers):
        state.connects.append(headers)
        if state.error:
            raise state.error
        return state.upstream

    monkeypatch.setattr(gradium, "_connect_gradium", connect)
    return state


@pytest.fixture
def client(hermes, gradium_upstream):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


@pytest.fixture
def keyed(hermes):
    hermes.env["GRADIUM_API_KEY"] = "gradium-test-key"
    return hermes


def _wait_close(ws):
    while True:
        message = ws.receive()
        if message["type"] == "websocket.close":
            return types.SimpleNamespace(code=message.get("code"), reason=message.get("reason") or "")


def _close_of(client, path=f"{BASE}/gradium-s2s/socket"):
    with client.websocket_connect(path) as ws:
        return _wait_close(ws)


# --- setup selection (pure) ---------------------------------------------------

def test_setup_defaults_to_english_marlowe():
    voice_id, language = gradium.gradium_s2s_setup({})
    assert (voice_id, language) == (gradium.GRADIUM_S2S_DEFAULT_VOICE_ID, "en")


@pytest.mark.parametrize("language,voice_id", [
    ("fr", "0fvH6XAKvA748v2v"), ("de", "MxhgvuHuUER7qjmL"),
    ("es", "EttFEG1C64bU6J3t"), ("pt", "PFqBlOXTW2ah2iBK"),
])
def test_setup_picks_the_languages_default_voice(language, voice_id):
    assert gradium.gradium_s2s_setup({"target_language": language}) == (voice_id, language)


def test_setup_unknown_language_falls_back_to_english():
    assert gradium.gradium_s2s_setup({"target_language": "ja"}) == (
        gradium.GRADIUM_S2S_DEFAULT_VOICE_ID, "en")


def test_setup_explicit_voice_wins():
    assert gradium.gradium_s2s_setup({"voice_id": "ClonedVoice9", "target_language": "fr"}) == (
        "ClonedVoice9", "fr")


def test_setup_frame_names_the_models_and_target():
    frame = gradium.gradium_s2s_setup_frame("Voice123", "fr")
    assert frame == {
        "type": "setup",
        "model_name": "s2s-translate",
        "stt_model_name": "stt-translate",
        "tts_model_name": "default",
        "input_format": "pcm",
        "output_format": "pcm",
        "voice_id": "Voice123",
        "json_config": {"target_language": "fr"},
    }


def test_forwardable_close_reads_gradium_codes():
    assert gradium._forwardable_close(1008, "bad setup") == (gradium.GRADIUM_CLOSE_REFUSED, "bad setup")
    assert gradium._forwardable_close(1000, "") == (1000, "")
    assert gradium._forwardable_close(None, "")[0] == 1005


# --- status -------------------------------------------------------------------

def test_status_without_key_names_the_fix(client, hermes):
    body = client.get(f"{BASE}/gradium-s2s/status?profile=work").json()
    assert body["ok"] is True and body["available"] is False
    assert "GRADIUM_API_KEY" in body["reason"]
    assert hermes.entered == ["work"]


def test_status_with_key_reports_setup(client, keyed):
    body = client.get(f"{BASE}/gradium-s2s/status").json()
    assert body["available"] is True
    assert body["voice_id"] == gradium.GRADIUM_S2S_DEFAULT_VOICE_ID
    assert body["target_language"] == "en"
    assert body["target_languages"] == ["en", "fr", "de", "es", "pt"]
    assert (body["input_sample_rate"], body["output_sample_rate"]) == (24000, 48000)


def test_status_never_echoes_the_key(client, keyed):
    body = client.get(f"{BASE}/gradium-s2s/status").json()
    assert "gradium-test-key" not in json.dumps(body)


def test_status_reads_profile_config(client, keyed):
    keyed.config = {"voice": {"gradium_s2s": {"target_language": "fr"}}}
    body = client.get(f"{BASE}/gradium-s2s/status").json()
    assert (body["target_language"], body["voice_id"]) == ("fr", "0fvH6XAKvA748v2v")


# --- socket -------------------------------------------------------------------

def test_socket_refuses_without_key(client, hermes, gradium_upstream):
    closed = _close_of(client)
    assert closed.code == gradium.GRADIUM_CLOSE_NO_CREDENTIAL
    assert gradium_upstream.connects == []


def test_socket_relays_setup_then_frames_with_the_key_header(client, keyed, gradium_upstream):
    gradium_upstream.upstream.frames = ['{"type": "ready", "sample_rate": 48000}']
    with client.websocket_connect(f"{BASE}/gradium-s2s/socket") as ws:
        ws.send_json({"type": "audio", "audio": "AAAA"})
        assert ws.receive_json() == {"type": "ready", "sample_rate": 48000}
        gradium_upstream.upstream.release.set()
        _wait_close(ws)
    # The host's key went up in the upgrade header, never to the phone.
    assert gradium_upstream.connects == [{"x-api-key": "gradium-test-key"}]
    sent = [json.loads(frame) for frame in gradium_upstream.upstream.sent]
    assert sent[0]["type"] == "setup"
    assert sent[0]["voice_id"] == gradium.GRADIUM_S2S_DEFAULT_VOICE_ID
    assert sent[0]["json_config"] == {"target_language": "en"}
    assert sent[1] == {"type": "audio", "audio": "AAAA"}


def test_socket_forwards_gradium_refusal(client, keyed, gradium_upstream):
    gradium_upstream.error = api.grok_live.RealtimeUpstreamRefused(401)
    closed = _close_of(client)
    assert closed.code == gradium.GRADIUM_CLOSE_NO_CREDENTIAL


def test_socket_forwards_gradium_close_code(client, keyed, gradium_upstream):
    gradium_upstream.upstream.close_code = 1008
    gradium_upstream.upstream.close_reason = "invalid setup"
    gradium_upstream.upstream.release.set()
    closed = _close_of(client)
    assert closed.code == gradium.GRADIUM_CLOSE_REFUSED
    assert "invalid setup" in closed.reason
