import abc
import asyncio
import base64
import contextlib
import dataclasses
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
import types
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_local_live", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()


@pytest.fixture
def hermes(monkeypatch, tmp_path):
    """Stub Hermes: config, per-profile homes, dashboard WS auth, the auth seam."""
    state = types.SimpleNamespace(config={"voice": {"speech_server": {"url": "ws://127.0.0.1:8765/v1/realtime"}}},
                                  ws_auth=True, ws_allowed=True, profile=None, providers={}, token_routes=set())
    homes = {}

    def home():
        name = state.profile or "default"
        return homes.setdefault(name, tmp_path / name)

    @contextlib.contextmanager
    def scope(profile):
        previous, state.profile = state.profile, profile
        try:
            yield
        finally:
            state.profile = previous

    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = home
    config = types.ModuleType("hermes_cli.config")
    config.load_config = lambda: state.config
    config.get_env_value = lambda key: None
    profiles = types.ModuleType("hermes_cli.web_server_profiles")
    profiles._config_profile_scope = scope
    chat = types.ModuleType("hermes_cli.web_server_chat")
    chat._ws_auth_ok = lambda ws: state.ws_auth
    chat._ws_request_is_allowed = lambda ws: state.ws_allowed

    base = types.ModuleType("hermes_cli.dashboard_auth.base")

    class DashboardAuthProvider(abc.ABC):
        name = ""
        display_name = ""
        supports_token = False

        @abc.abstractmethod
        def start_login(self, *, redirect_uri): ...

        @abc.abstractmethod
        def complete_login(self, **kwargs): ...

        @abc.abstractmethod
        def verify_session(self, **kwargs): ...

    @dataclasses.dataclass(frozen=True)
    class TokenPrincipal:
        principal: str
        provider: str
        scopes: tuple = ()

    base.DashboardAuthProvider = DashboardAuthProvider
    base.TokenPrincipal = TokenPrincipal
    registry = types.ModuleType("hermes_cli.dashboard_auth.registry")
    registry.get_provider = lambda name: state.providers.get(name)
    registry.list_providers = lambda: list(state.providers.values())

    def register_provider(provider):
        if provider.name in state.providers:
            raise ValueError("already registered")
        state.providers[provider.name] = provider

    registry.register_provider = register_provider
    token_auth = types.ModuleType("hermes_cli.dashboard_auth.token_auth")
    token_auth.register_token_route = state.token_routes.add
    dashboard_auth = types.ModuleType("hermes_cli.dashboard_auth")
    dashboard_auth.base, dashboard_auth.registry, dashboard_auth.token_auth = base, registry, token_auth

    for name, module in {
        "hermes_constants": constants,
        "hermes_cli": types.ModuleType("hermes_cli"),
        "hermes_cli.config": config,
        "hermes_cli.web_server_profiles": profiles,
        "hermes_cli.web_server_chat": chat,
        "hermes_cli.dashboard_auth": dashboard_auth,
        "hermes_cli.dashboard_auth.base": base,
        "hermes_cli.dashboard_auth.registry": registry,
        "hermes_cli.dashboard_auth.token_auth": token_auth,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(api.speech_server, "_speech_server_limiter",
                        api.core._MintLimiter(api.speech_server.SPEECH_SERVER_LIMIT, api.speech_server.SPEECH_SERVER_WINDOW_S))
    monkeypatch.setattr(api.local_live, "_local_live_auth_state", {"ready": True, "reason": None, "started": True})
    monkeypatch.setattr(api.local_live, "_local_live_calls", {})
    monkeypatch.setattr(api.local_live, "_local_live_last_request", {})
    monkeypatch.setattr(api.local_live, "_local_live_answered_alone", {})
    state.home = home
    return state


class FakeUpstream:
    """The speech server: records what Conduit's socket forwarded, then waits."""

    def __init__(self):
        self.sent = []
        self.close_code = 1000
        self.close_reason = ""
        self.release = asyncio.Event()

    async def send(self, frame):
        self.sent.append(frame)
        if frame == "finish":
            self.release.set()

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        await self.release.wait()
        if False:
            yield

    async def close(self):
        pass


@pytest.fixture
def server(monkeypatch):
    state = types.SimpleNamespace(upstream=FakeUpstream())

    async def connect(url, headers):
        return state.upstream

    monkeypatch.setattr(api.speech_server, "_connect_speech_server", connect)
    return state


@pytest.fixture
def client(hermes, server):
    app = FastAPI()

    @app.middleware("http")
    async def token_seam(request: Request, call_next):
        # Hermes' token-auth seam, as far as Local Live needs it.
        if request.url.path in hermes.token_routes or request.url.path in api.local_live.LOCAL_LIVE_TOKEN_PATHS:
            auth = request.headers.get("authorization", "")
            token = auth.split(" ", 1)[1] if auth.lower().startswith("bearer ") else ""
            provider = hermes.providers.get(api.local_live.LOCAL_LIVE_PROVIDER_NAME) or api.local_live._local_live_provider()
            principal = provider.verify_token(token=token)
            if principal is not None:
                request.state.token_principal = principal
        return await call_next(request)

    app.include_router(api.router, prefix=BASE)
    with TestClient(app) as test_client:
        yield test_client


def _key(hermes, profile=None):
    with hermes_scope(hermes, profile):
        return api.local_live.local_live_key(profile)


@contextlib.contextmanager
def hermes_scope(hermes, profile):
    previous, hermes.profile = hermes.profile, profile
    try:
        yield
    finally:
        hermes.profile = previous


def _completion(text="What's the weather?", stream=False):
    return {"model": "aria-voice", "stream": stream,
            "messages": [{"role": "system", "content": "You are a voice assistant."},
                         {"role": "user", "content": "Hi"},
                         {"role": "assistant", "content": "Hello!"},
                         {"role": "user", "content": text}]}


def _sse_text(body):
    words = []
    for line in body.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            delta = json.loads(line[6:])["choices"][0]["delta"]
            words.append(delta.get("content") or "")
    return "".join(words)


# --- Keys ----------------------------------------------------------------------

def test_key_is_made_once_kept_private_and_names_its_profile(hermes):
    key = _key(hermes, "work")
    assert key.startswith("cll1.")
    assert _key(hermes, "work") == key
    with hermes_scope(hermes, "work"):
        stored = api.local_live._local_live_key_path()
    assert json.loads(stored.read_text())["api_key"] == key
    assert stat_mode(stored) == 0o600
    assert api.local_live.local_live_profile_for_key(key) == "work"


def test_a_mixed_case_profiles_key_verifies_in_that_profile(hermes):
    key = _key(hermes, "Work")
    assert api.local_live.local_live_profile_for_key(key) == "Work"


def stat_mode(path):
    return os.stat(path).st_mode & 0o777


def test_default_profile_key_and_rotation(hermes):
    key = _key(hermes)
    assert api.local_live.local_live_profile_for_key(key) == ""
    with hermes_scope(hermes, None):
        rotated = api.local_live.local_live_key(None, rotate=True)
    assert rotated != key
    assert api.local_live.local_live_profile_for_key(key) is None
    assert api.local_live.local_live_profile_for_key(rotated) == ""


# Two dashboard processes on one HERMES_HOME (`hermes dashboard` and the
# desktop's `hermes serve`, say): the key is made slowly, so both read "no key
# yet" before either writes unless the file lock keeps them apart.
_FIRST_KEY_WORKER = textwrap.dedent("""
    import importlib.util, pathlib, secrets, sys, time, types
    home = pathlib.Path(sys.argv[1])
    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = lambda: home
    sys.modules["hermes_constants"] = constants
    spec = importlib.util.spec_from_file_location("plugin_api", sys.argv[2])
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    token_urlsafe = secrets.token_urlsafe
    def slow(n):
        time.sleep(0.5)
        return token_urlsafe(n)
    api.local_live.secrets = types.SimpleNamespace(token_urlsafe=slow)
    print(api.local_live.local_live_key(None))
""")


def test_two_processes_making_the_first_key_at_once_hand_out_the_same_one(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text(_FIRST_KEY_WORKER)
    home = tmp_path / "home"
    home.mkdir()
    processes = [subprocess.Popen([sys.executable, str(worker), str(home), str(ROOT / "dashboard" / "plugin_api.py")],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
    keys = []
    for process in processes:
        out, err = process.communicate(timeout=60)
        assert process.returncode == 0, err
        keys.append(out.strip().splitlines()[-1])
    stored = json.loads((home / api.local_live.LOCAL_LIVE_FILE).read_text())["api_key"]
    # Only the key on disk verifies, so both must have handed out that one.
    assert keys == [stored, stored]


@pytest.mark.parametrize("token", ["", "cll1", "cll1.-.", "cll2.-.abc", "cll1.!!!.abc", "Bearer x", "cll1.d29yaw.abc",
                                   "cll1.-." + "a" * 600])
def test_malformed_or_unknown_keys_name_no_profile(hermes, token):
    _key(hermes, "work")
    assert api.local_live.local_live_profile_for_key(token) is None


def test_another_profiles_key_with_this_profiles_name_is_refused(hermes):
    work = _key(hermes, "work")
    _key(hermes, "home")
    forged = ".".join(["cll1", api.local_live._local_live_profile_part("home"), work.split(".")[2]])
    assert api.local_live.local_live_profile_for_key(forged) is None


# --- Auth seam -------------------------------------------------------------------

def test_provider_is_token_only(hermes):
    provider = api.local_live._local_live_provider()
    key = _key(hermes, "work")
    assert provider.supports_token and not provider.supports_session
    assert provider.verify_token(token=key).principal == "local-live:work"
    assert provider.verify_token(token="nope") is None
    with pytest.raises(NotImplementedError):
        provider.start_login(redirect_uri="https://x")


def _dashboard(monkeypatch, auth_required):
    app = types.SimpleNamespace(state=types.SimpleNamespace(auth_required=auth_required))
    web_server = types.ModuleType("hermes_cli.web_server")
    web_server.app = app
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", web_server)


def test_registers_key_and_routes_on_a_loopback_dashboard(hermes, monkeypatch):
    _dashboard(monkeypatch, auth_required=False)
    api.local_live._local_live_auth_state.update(ready=False)
    api.local_live._local_live_register_auth()
    assert api.local_live._local_live_auth_state["ready"]
    assert api.local_live.LOCAL_LIVE_PROVIDER_NAME in hermes.providers
    assert hermes.token_routes == set(api.local_live.LOCAL_LIVE_TOKEN_PATHS)


def test_stays_off_when_a_public_dashboard_has_nothing_else_to_sign_in_with(hermes, monkeypatch):
    # Registered alone, the key would pass for the sign-in a public bind needs.
    _dashboard(monkeypatch, auth_required=True)
    api.local_live._local_live_auth_state.update(ready=False)
    api.local_live._local_live_register_auth()
    assert not api.local_live._local_live_auth_state["ready"]
    assert hermes.providers == {} and hermes.token_routes == set()


def test_registers_beside_a_public_dashboards_sign_in(hermes, monkeypatch):
    _dashboard(monkeypatch, auth_required=True)
    hermes.providers["basic"] = types.SimpleNamespace(name="basic")
    api.local_live._local_live_auth_state.update(ready=False)
    api.local_live._local_live_register_auth()
    assert api.local_live._local_live_auth_state["ready"]


def test_without_the_seam_local_live_says_why(hermes, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_cli.dashboard_auth", None)
    api.local_live._local_live_auth_state.update(ready=False)
    api.local_live._local_live_register_auth()
    assert api.local_live._local_live_auth_state["reason"] == api.local_live.LOCAL_LIVE_UNAVAILABLE


# --- Status ------------------------------------------------------------------------

def test_status_gives_the_model_address_and_key(client, hermes):
    body = client.get(f"{BASE}/local-live/status?profile=work").json()
    assert body["available"] is True
    assert body["model_path"] == "/api/plugins/conduit_push/local-live/v1"
    assert api.local_live.local_live_profile_for_key(body["api_key"]) == "work"
    assert body["in_call"] is False


def test_status_without_the_seam_has_no_key(client, hermes):
    api.local_live._local_live_auth_state.update(ready=False, reason=api.local_live.LOCAL_LIVE_UNAVAILABLE)
    body = client.get(f"{BASE}/local-live/status").json()
    assert body["available"] is False
    assert body["api_key"] is None
    assert body["reason"] == api.local_live.LOCAL_LIVE_UNAVAILABLE


def test_no_key_is_made_before_a_speech_server_is_set(client, hermes, tmp_path):
    """notifier#1391: the voice server's key is made for a speech server, so
    a profile with none has no key that could sign in to the model routes."""
    hermes.config["voice"]["speech_server"]["url"] = ""
    body = client.get(f"{BASE}/local-live/status").json()
    assert body["api_key"] is None and body["available"] is False and body["reason"]
    refused = client.post(f"{BASE}/local-live/key")
    assert refused.status_code == 409 and refused.json()["detail"] == api.local_live.LOCAL_LIVE_NO_SERVER_REASON
    assert not list(tmp_path.rglob(api.local_live.LOCAL_LIVE_FILE)), "nothing written"
    hermes.config["voice"]["speech_server"]["url"] = "ws://127.0.0.1:8765/v1/realtime"
    assert api.local_live.local_live_profile_for_key(client.get(f"{BASE}/local-live/status").json()["api_key"]) == ""


def test_key_rotation_route(client, hermes):
    old = client.get(f"{BASE}/local-live/status").json()["api_key"]
    new = client.post(f"{BASE}/local-live/key").json()["api_key"]
    assert new != old and api.local_live.local_live_profile_for_key(old) is None


# --- Turns -----------------------------------------------------------------------

def test_model_routes_need_the_key(client):
    assert client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion()).status_code == 401
    assert client.get(f"{BASE}/local-live/v1/models",
                      headers={"Authorization": "Bearer cll1.-.wrong"}).status_code == 401


def test_models_lists_one_model(client, hermes):
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    assert client.get(f"{BASE}/local-live/v1/models", headers=headers).json()["data"][0]["id"] == "conduit"


def test_without_a_call_the_server_still_gets_an_answer(client, hermes):
    # A server's warmup request comes before any call; failing it would stop
    # the server from starting.
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    body = client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion(), headers=headers).json()
    assert body["choices"][0]["message"]["content"] == api.local_live.LOCAL_LIVE_NO_CALL_REPLY
    assert client.get(f"{BASE}/local-live/status").json()["last_request_at"] is not None
    streamed = client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion(stream=True), headers=headers)
    assert streamed.headers["content-type"].startswith("text/event-stream")
    assert _sse_text(streamed.text) == api.local_live.LOCAL_LIVE_NO_CALL_REPLY
    assert streamed.text.rstrip().endswith("data: [DONE]")


def _wait_for_call(speaks=False):
    """Until a call of that kind is open on some profile.

    The socket's upgrade is accepted before its call registers: a request
    sent in between gets the no-call reply, and the test then waits on a
    turn that never comes."""
    deadline = time.monotonic() + 10
    while True:
        with api.local_live._local_live_calls_lock:
            calls = [call for listed in api.local_live._local_live_calls.values() for call in listed]
        if any(not call.closed and call.speaks == speaks for call in calls):
            return
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _ask_in_background(client, headers, body):
    _wait_for_call()
    result = {}

    def run():
        result["response"] = client.post(f"{BASE}/local-live/v1/chat/completions", json=body, headers=headers)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, result


def test_a_turn_goes_to_the_phone_and_its_words_stream_back(client, hermes, server):
    headers = {"Authorization": f"Bearer {_key(hermes, 'work')}"}
    with client.websocket_connect(f"{BASE}/local-live/socket?profile=work") as ws:
        ws.send_text('{"type":"session.update"}')
        thread, result = _ask_in_background(client, headers, _completion("Turn on the lights", stream=True))
        turn = json.loads(ws.receive_text())
        assert turn == {"type": "conduit.turn", "turn_id": "t1", "text": "Turn on the lights"}
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": "t1", "text": "Done, "}))
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": "t1", "text": "the lights are on."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": "t1"}))
        thread.join(10)
        ws.send_text("finish")
    response = result["response"]
    assert response.status_code == 200
    assert _sse_text(response.text) == "Done, the lights are on."
    # Turn frames never reach the speech server.
    assert server.upstream.sent == ['{"type":"session.update"}', "finish"]


def test_a_turn_for_another_profile_isnt_sent_to_this_call(client, hermes):
    headers = {"Authorization": f"Bearer {_key(hermes, 'home')}"}
    with client.websocket_connect(f"{BASE}/local-live/socket?profile=work") as ws:
        body = client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion(), headers=headers).json()
        ws.send_text("finish")
    assert body["choices"][0]["message"]["content"] == api.local_live.LOCAL_LIVE_NO_CALL_REPLY


def test_a_new_turn_cancels_the_one_before(client, hermes):
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        first, first_result = _ask_in_background(client, headers, _completion("one"))
        assert json.loads(ws.receive_text())["turn_id"] == "t1"
        second, second_result = _ask_in_background(client, headers, _completion("two"))
        assert json.loads(ws.receive_text()) == {"type": "conduit.turn.cancel", "turn_id": "t1"}
        assert json.loads(ws.receive_text())["turn_id"] == "t2"
        first.join(10)
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": "t2", "text": "Two."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": "t2"}))
        second.join(10)
        ws.send_text("finish")
    assert first_result["response"].json()["choices"][0]["message"]["content"] == ""
    assert second_result["response"].json()["choices"][0]["message"]["content"] == "Two."


def test_a_phone_error_ends_the_turn(client, hermes):
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        thread, result = _ask_in_background(client, headers, _completion())
        ws.receive_text()
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": "t1", "text": "Hermes is offline."}))
        ws.send_text(json.dumps({"type": "conduit.turn.error", "turn_id": "t1", "message": "offline"}))
        thread.join(10)
        ws.send_text("finish")
    assert result["response"].json()["choices"][0]["message"]["content"] == "Hermes is offline."


def test_turn_text_is_the_newest_user_message():
    assert api.local_live._local_live_user_text(_completion("  hello\n  there ")) == "hello there"
    parts = {"messages": [{"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "image_url"},
                                                        {"type": "input_text", "text": "b"}]}]}
    assert api.local_live._local_live_user_text(parts) == "a b"
    assert api.local_live._local_live_user_text({"messages": [{"role": "system", "content": "x"}]}) == ""


def test_capability_is_advertised():
    assert "local-live" in api.capabilities.ROUTE_CAPABILITIES


def test_a_speak_socket_has_its_text_read_back_unchanged(client, hermes, server):
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket?mode=speak") as ws:
        _wait_for_call(speaks=True)
        streamed = client.post(f"{BASE}/local-live/v1/chat/completions",
                               json=_completion("It's sunny, 21 degrees.", stream=True), headers=headers)
        ws.send_text("finish")
    assert _sse_text(streamed.text) == "It's sunny, 21 degrees."
    # Nothing went to the phone: there's no turn to run.
    assert server.upstream.sent == ["finish"]


def _wait_for(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_speak_and_live_sockets_on_one_profile_each_get_their_own_requests(client, hermes, server):
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    item = {"type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Read  me."}]}}
    with client.websocket_connect(f"{BASE}/local-live/socket") as live:
        with client.websocket_connect(f"{BASE}/local-live/socket?mode=speak") as speak:
            speak.send_text(json.dumps(item))
            _wait_for(lambda: any("Read  me." in sent for sent in server.upstream.sent))
            read = client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion("Read me."), headers=headers)
            assert read.json()["choices"][0]["message"]["content"] == "Read me."
            # A retry (the server lost the answer) still reads back.
            again = client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion("Read me."), headers=headers)
            assert again.json()["choices"][0]["message"]["content"] == "Read me."
            # The newer speak socket doesn't take the live call's turn.
            thread, result = _ask_in_background(client, headers, _completion("What's the time?"))
            turn = json.loads(live.receive_text())
            assert turn["text"] == "What's the time?"
            live.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
            thread.join(10)
            speak.send_text("finish")
        live.send_text("finish")
    assert result["response"].status_code == 200


def test_a_turns_reply_is_capped(client, hermes, monkeypatch):
    monkeypatch.setattr(api.local_live, "LOCAL_LIVE_MAX_REPLY_CHARS", 10)
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        thread, result = _ask_in_background(client, headers, _completion())
        ws.receive_text()
        for _ in range(3):
            ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": "t1", "text": "abcdefg"}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": "t1"}))
        thread.join(10)
        ws.send_text("finish")
    assert result["response"].json()["choices"][0]["message"]["content"] == "abcdefgabc"


def test_auth_start_retries_once_the_dashboard_is_imported(monkeypatch):
    monkeypatch.setitem(api.local_live._local_live_auth_state, "started", False)
    monkeypatch.delitem(sys.modules, "hermes_cli.web_server", raising=False)
    api.local_live._local_live_start_auth()
    assert api.local_live._local_live_auth_state["started"] is False


def test_a_runaway_voice_server_is_rate_limited(client, hermes, monkeypatch):
    monkeypatch.setattr(api.local_live, "_local_live_limiter", api.core._MintLimiter(2, 60.0, message="Too many"))
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    codes = [client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion(), headers=headers).status_code
             for _ in range(3)]
    assert codes == [200, 200, 429]


def test_models_route_counts_against_the_rate_limit(client, hermes, monkeypatch):
    monkeypatch.setattr(api.local_live, "_local_live_limiter", api.core._MintLimiter(1, 60.0, message="Too many"))
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    codes = [client.get(f"{BASE}/local-live/v1/models", headers=headers).status_code for _ in range(2)]
    assert codes == [200, 429]


def test_non_text_message_content_is_no_turn():
    body = {"messages": [{"role": "user", "content": {"text": "hi"}}]}
    assert api.local_live._local_live_user_text(body) == ""
    parts = {"messages": [{"role": "user", "content": [{"type": "text", "text": 5}, {"type": "text", "text": "hi"}]}]}
    assert api.local_live._local_live_user_text(parts) == "hi"


def test_a_flood_of_wrong_keys_stops_reading_files(monkeypatch):
    monkeypatch.setattr(api.local_live, "_local_live_key_check_limiter", api.core._MintLimiter(2, 60.0, message="Too many"))
    monkeypatch.setattr(api.local_live, "_local_live_key_check_total_limiter", api.core._MintLimiter(100, 60.0, message="Too many"))
    checked = []
    monkeypatch.setattr(api.local_live, "_local_live_check_key", lambda token: checked.append(token))
    for n in range(4):
        assert api.local_live.local_live_profile_for_key(f"cll1.-.wrong{n}") is None
    assert len(checked) == 2


def test_a_verify_racing_a_rotation_does_not_cache_the_old_key(monkeypatch):
    monkeypatch.setattr(api.local_live, "_local_live_verified", {})

    def check_during_rotation(token):
        monkeypatch.setattr(api.local_live, "_local_live_key_generation", api.local_live._local_live_key_generation + 1)
        return "work"

    monkeypatch.setattr(api.local_live, "_local_live_check_key", check_during_rotation)
    assert api.local_live.local_live_profile_for_key("cll1.d29yaw.old") == "work"
    assert "cll1.d29yaw.old" not in api.local_live._local_live_verified


def test_malformed_keys_spend_no_checks_and_one_profile_cant_lock_out_another(monkeypatch):
    monkeypatch.setattr(api.local_live, "_local_live_key_check_limiter", api.core._MintLimiter(2, 60.0, message="Too many"))
    monkeypatch.setattr(api.local_live, "_local_live_key_check_total_limiter", api.core._MintLimiter(100, 60.0, message="Too many"))
    checked = []
    monkeypatch.setattr(api.local_live, "_local_live_check_key", lambda token: checked.append(token))
    for n in range(5):
        assert api.local_live.local_live_profile_for_key(f"garbage{n}") is None
    assert checked == []
    for n in range(3):
        api.local_live.local_live_profile_for_key(f"cll1.-.wrong{n}")
    work = "cll1." + base64.urlsafe_b64encode(b"work").decode().rstrip("=") + ".wrong"
    api.local_live.local_live_profile_for_key(work)
    assert len(checked) == 3 and checked[-1] == work


def test_an_unforeseen_error_starting_auth_retries_with_a_true_reason(monkeypatch):
    def broken():
        raise RuntimeError("registry broke")

    monkeypatch.setattr(api.local_live, "_local_live_register_auth", broken)
    monkeypatch.setattr(api.local_live, "_local_live_auth_state", {**api.local_live._local_live_auth_state, "started": True})
    api.local_live._local_live_register_auth_thread()
    assert api.local_live._local_live_auth_state["started"] is False
    assert "RuntimeError" in api.local_live._local_live_auth_state["reason"]


def test_the_total_key_check_budget_backs_up_every_profile(monkeypatch):
    monkeypatch.setattr(api.local_live, "_local_live_key_check_limiter", api.core._MintLimiter(100, 60.0, message="Too many"))
    monkeypatch.setattr(api.local_live, "_local_live_key_check_total_limiter", api.core._MintLimiter(2, 60.0, message="Too many"))
    checked = []
    monkeypatch.setattr(api.local_live, "_local_live_check_key", lambda token: checked.append(token))
    for name in (b"a", b"b", b"c"):
        api.local_live.local_live_profile_for_key("cll1." + base64.urlsafe_b64encode(name).decode().rstrip("=") + ".wrong")
    assert len(checked) == 2
    assert api.local_live.local_live_profile_for_key(None) is None


def test_wrong_keys_spending_a_profiles_budget_dont_lock_out_its_right_key(hermes, monkeypatch):
    monkeypatch.setattr(api.local_live, "_local_live_verified", {})
    monkeypatch.setattr(api.local_live, "_local_live_known", {})
    monkeypatch.setattr(api.local_live, "_local_live_key_check_limiter", api.core._MintLimiter(2, 60.0, message="Too many"))
    monkeypatch.setattr(api.local_live, "_local_live_key_check_total_limiter", api.core._MintLimiter(100, 60.0, message="Too many"))
    key = _key(hermes, "work")
    assert api.local_live.local_live_profile_for_key(key) == "work"
    wrong = ".".join(key.split(".")[:2] + ["wrong"])
    for _ in range(5):
        assert api.local_live.local_live_profile_for_key(wrong) is None
    # The 30 s cache has expired: the right key still gets in, the wrong one doesn't.
    api.local_live._local_live_verified.clear()
    assert api.local_live.local_live_profile_for_key(key) == "work"
    api.local_live._local_live_verified.clear()
    assert api.local_live.local_live_profile_for_key(wrong) is None


def test_a_rotation_by_another_process_retires_the_remembered_key(hermes, monkeypatch):
    monkeypatch.setattr(api.local_live, "_local_live_verified", {})
    monkeypatch.setattr(api.local_live, "_local_live_known", {})
    key = _key(hermes, "work")
    assert api.local_live.local_live_profile_for_key(key) == "work"
    # Another dashboard process replaces the file; this one's counter never moves.
    with hermes_scope(hermes, "work"):
        path = hermes.home() / api.local_live.LOCAL_LIVE_FILE
    rotated = ".".join(key.split(".")[:2] + ["rotated"])
    replacement = path.with_name("replacement")
    replacement.write_text(json.dumps({"version": 1, "api_key": rotated}))
    os.replace(replacement, path)
    api.local_live._local_live_verified.clear()
    assert api.local_live.local_live_profile_for_key(key) is None
    assert api.local_live.local_live_profile_for_key(rotated) == "work"


def test_a_rotation_racing_the_remembered_key_sends_it_the_long_way(monkeypatch):
    monkeypatch.setattr(api.local_live, "_local_live_verified", {})
    calls = []

    def known_until_rotated(token, profile):
        calls.append(token)
        if len(calls) > 1:
            return False
        monkeypatch.setattr(api.local_live, "_local_live_key_generation", api.local_live._local_live_key_generation + 1)
        return True

    monkeypatch.setattr(api.local_live, "_local_live_is_known", known_until_rotated)
    monkeypatch.setattr(api.local_live, "_local_live_check_key", lambda token: None)
    assert api.local_live.local_live_profile_for_key("cll1.-.old") is None
    assert api.local_live._local_live_verified == {}


def test_a_rotation_here_retires_the_remembered_key(hermes, monkeypatch):
    monkeypatch.setattr(api.local_live, "_local_live_verified", {})
    monkeypatch.setattr(api.local_live, "_local_live_known", {})
    key = _key(hermes, "work")
    assert api.local_live.local_live_profile_for_key(key) == "work"
    with hermes_scope(hermes, "work"):
        api.local_live.local_live_key("work", rotate=True)
    assert "work" not in api.local_live._local_live_known
    assert api.local_live.local_live_profile_for_key(key) is None


# --- Read-back speech servers ---------------------------------------------------
#
# A server that only transcribes and reads text back (the farm's voice
# adapter): it refuses automatic responses, and the plugin runs the call's
# turns on the relay.

import queue as _queue

from starlette.websockets import WebSocketDisconnect

LIVE_UPDATE = {"type": "session.update", "session": {"type": "realtime", "audio": {"input": {
    "format": {"type": "audio/pcm", "rate": 24000},
    "turn_detection": {"type": "server_vad", "create_response": True, "interrupt_response": True}}}}}
PCM = base64.b64encode(b"\x10\x27" * 240).decode()


def _check(marker):
    return {"type": "response.create", "response": {"conversation": "none", "input": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": marker}]}]}}


class ReadBackUpstream:
    """The farm voice adapter's realtime socket, as far as the relay sees it:
    automatic responses refused, each response the text it's given, read back."""

    def __init__(self, refuses=True, says=None):
        self.refuses = refuses
        # What its transcripts say instead of the text (a server with a model).
        self.says = says
        self.hold = False
        self.held = None
        # Holds a response without starting it, and drops it on a cancel
        # without a word (the adapter can, on Python 3.12+).
        self.unstarted = False
        # Answers the next response.create this many times with busy.
        self.busy = 0
        # Its own response's start reaches the relay before that refusal.
        self.busy_created_first = False
        # Leaves a held response's cancel unanswered until answer_cancel().
        self.defer_cancel = False
        self.deferred = None
        # Streams a response's audio over this long before its end.
        self.stream_s = 0.0
        # Echoes a response.create's metadata on its response.created, as
        # OpenAI's servers do; or refuses one that carries any.
        self.echo = False
        self.refuses_metadata = False
        self.sent = []
        self.events = _queue.Queue()
        self.close_code = 1000
        self.close_reason = ""
        self.count = 0
        # What each response's audio is.
        self.pcm = PCM

    def push(self, event):
        self.events.put(json.dumps(event))

    def creates(self):
        return [frame for frame in self.sent if isinstance(frame, dict) and frame.get("type") == "response.create"]

    def spoken(self):
        return [api.local_live_read_back._local_live_item_words(frame["response"]["input"][0]) for frame in self.creates()]

    async def send(self, frame):
        if frame == "finish":
            self.events.put(None)
            return
        try:
            event = json.loads(frame)
        except RecursionError:
            # A frame too deep to parse, kept as it came (notifier 903).
            self.sent.append(frame)
            return
        self.sent.append(event)
        kind = event.get("type")
        if kind == "session.update":
            detection = api.local_live_read_back._local_live_turn_detection(event)
            if detection is not None and self.refuses:
                self.push({"type": "error", "error": {"type": "invalid_request_error",
                                                      "code": "realtime_live_unavailable",
                                                      "param": "session.audio.input.turn_detection.create_response",
                                                      "message": "This speech server reads text aloud only."}})
            else:
                self.push({"type": "session.updated", "session": event["session"]})
        elif kind == "response.create":
            if self.busy:
                self.busy -= 1
                if self.busy_created_first:
                    self.push({"type": "response.created", "response": {"id": "other"}})
                self.push({"type": "error", "error": {"code": "conversation_already_has_active_response"}})
                # The response it was busy with ends.
                self.push({"type": "response.done", "response": {"id": "other", "status": "completed"}})
                return
            metadata = (event.get("response") or {}).get("metadata")
            if metadata is not None and self.refuses_metadata:
                self.push({"type": "error", "error": {"code": "unknown_parameter", "param": "response.metadata"}})
                return
            self.count += 1
            rid = f"resp{self.count}"
            text = api.local_live_read_back._local_live_item_words((event.get("response") or {}).get("input", [None])[0]) or ""
            if self.unstarted:
                self.held = (rid, text)
                return
            created = {"id": rid, "status": "in_progress"}
            if self.echo:
                created["metadata"] = metadata
            self.push({"type": "response.created", "response": created})
            if self.hold:
                self.held = (rid, text)
                return
            if self.stream_s:
                threading.Thread(target=self._stream, args=(rid, text), daemon=True).start()
                return
            self._speak(rid, text)
        elif kind == "response.cancel" and self.unstarted:
            self.held = None
        elif kind == "response.cancel" and self.held is not None and self.defer_cancel:
            self.deferred, self.held = self.held, None
        elif kind == "response.cancel" and self.held is not None:
            rid, _ = self.held
            self.held = None
            # Audio already on its way when the cancel lands.
            self.push({"type": "response.output_audio.delta", "response_id": rid, "delta": PCM})
            self.push({"type": "response.done", "response": {"id": rid, "status": "cancelled"}})

    def answer_cancel(self):
        rid, _ = self.deferred
        self.deferred = None
        self.push({"type": "response.done", "response": {"id": rid, "status": "cancelled"}})

    def _stream(self, rid, text):
        self.push({"type": "response.output_audio_transcript.delta", "response_id": rid, "delta": text})
        end = time.monotonic() + self.stream_s
        while time.monotonic() < end:
            self.push({"type": "response.output_audio.delta", "response_id": rid, "delta": PCM})
            time.sleep(0.05)
        self.push({"type": "response.output_audio_transcript.done", "response_id": rid, "transcript": text})
        self.push({"type": "response.done", "response": {"id": rid, "status": "completed"}})

    def _speak(self, rid, text):
        said = self.says or text
        self.push({"type": "response.output_audio_transcript.delta", "response_id": rid, "delta": said})
        self.push({"type": "response.output_audio.delta", "response_id": rid, "delta": self.pcm})
        self.push({"type": "response.output_audio_transcript.done", "response_id": rid, "transcript": said})
        self.push({"type": "response.done", "response": {"id": rid, "status": "completed"}})

    def __aiter__(self):
        return self

    async def __anext__(self):
        while True:
            try:
                frame = self.events.get_nowait()
            except _queue.Empty:
                await asyncio.sleep(0.005)
                continue
            if frame is None:
                raise StopAsyncIteration
            return frame

    async def close(self):
        self.events.put(None)


def _next(ws, kind):
    """Frames from the relay until one of ``kind``, which it returns with the ones before."""
    seen = []
    while True:
        frame = json.loads(ws.receive_text())
        seen.append(frame)
        if frame.get("type") == kind:
            return frame, seen


def _finish(ws):
    """Ends the server's side, then waits for the relay to close the call's."""
    ws.send_text("finish")
    with contextlib.suppress(Exception):
        while True:
            ws.receive_text()


def _ready(ws, upstream, greeting=None):
    ws.send_text(json.dumps(LIVE_UPDATE))
    updated, seen = _next(ws, "session.updated")
    assert [frame["type"] for frame in seen] == ["session.updated"]
    marker = "conduit-ready-1234"
    ws.send_text(json.dumps(_check(marker)))
    ask, _ = _next(ws, "conduit.turn")
    assert ask["text"] == marker
    if greeting:
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": ask["turn_id"], "text": greeting}))
    ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": ask["turn_id"]}))
    done, seen = _next(ws, "response.done")
    return seen


def test_a_read_back_server_gets_automatic_responses_off_and_the_call_never_sees_the_refusal(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        seen = _ready(ws, upstream)
        _finish(ws)
    # The check's ask went to the phone, which answered it with nothing: the
    # call still sees its response begin and end, and the server said nothing.
    assert [frame["type"] for frame in seen] == ["response.created", "response.done"]
    assert seen[-1]["response"]["status"] == "completed"
    updates = [frame for frame in upstream.sent if frame["type"] == "session.update"]
    assert updates[0] == LIVE_UPDATE
    detection = updates[1]["session"]["audio"]["input"]["turn_detection"]
    assert detection == {"type": "server_vad", "create_response": False, "interrupt_response": False}
    assert updates[1]["session"]["audio"]["input"]["format"] == LIVE_UPDATE["session"]["audio"]["input"]["format"]
    assert upstream.creates() == []


def test_the_greeting_is_read_back_as_the_checks_reply(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        seen = _ready(ws, upstream, greeting="Hi, I'm listening.")
        _finish(ws)
    assert upstream.spoken() == ["Hi, I'm listening."]
    assert [frame["type"] for frame in seen] == ["response.created", "response.output_audio_transcript.delta",
                                                 "response.output_audio.delta",
                                                 "response.output_audio_transcript.done", "response.done"]


def test_a_spoken_turn_runs_on_the_phone_and_its_reply_is_read_back_a_sentence_at_a_time(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.push({"type": "input_audio_buffer.speech_started", "item_id": "item1"})
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "item_id": "item1",
                       "transcript": " Turn on   the lights "})
        turn, seen = _next(ws, "conduit.turn")
        # The words reach the call before its turn does.
        assert [frame["type"] for frame in seen] == ["input_audio_buffer.speech_started",
                                                     "conversation.item.input_audio_transcription.completed",
                                                     "conduit.turn"]
        assert turn["text"] == "Turn on the lights"
        for delta in ("Done, the lights ", "are on. Is there anything else ", "you'd like me to do tonight?"):
            ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"], "text": delta}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == ["Done, the lights are on.", "Is there anything else you'd like me to do tonight?"]
    # One response for the whole reply, its transcript spaced between sentences.
    kinds = [frame["type"] for frame in seen]
    assert kinds.count("response.created") == 1 and kinds.count("response.done") == 1
    assert "".join(frame["delta"] for frame in seen if frame["type"] == "response.output_audio_transcript.delta") == \
        "Done, the lights are on. Is there anything else you'd like me to do tonight?"
    assert kinds.count("response.output_audio.delta") == 2
    assert done["response"]["status"] == "completed"
    # Nothing the plugin keeps reaches the server.
    assert not any(frame["type"].startswith("conduit.") for frame in upstream.sent)


def test_speaking_over_the_reply_stops_it_and_lets_the_turn_go(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.hold = True
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Tell me a story"})
        turn, _ = _next(ws, "conduit.turn")
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"],
                                 "text": "Once upon a time, there was a fox. "}))
        _next(ws, "response.created")
        upstream.push({"type": "input_audio_buffer.speech_started", "item_id": "item2"})
        done, seen = _next(ws, "response.done")
        assert [frame["type"] for frame in seen] == ["input_audio_buffer.speech_started", "response.done"]
        assert done["response"]["status"] == "cancelled"
        # The cancelled response's late audio and end stay with the plugin;
        # the words let the old turn go, and the next one speaks.
        upstream.hold = False
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Stop"})
        old = turn
        turn, seen = _next(ws, "conduit.turn")
        assert [frame["type"] for frame in seen] == ["conversation.item.input_audio_transcription.completed",
                                                     "conduit.turn.cancel", "conduit.turn"]
        assert seen[1]["turn_id"] == old["turn_id"]
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"], "text": "Okay."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert {"type": "response.cancel"} in upstream.sent
    assert upstream.spoken() == ["Once upon a time, there was a fox.", "Okay."]
    assert [frame["type"] for frame in seen].count("response.output_audio.delta") == 1


def test_the_users_stop_reaches_the_server_once_whether_or_not_a_sentence_is_in_progress(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        # Mid-sentence: the plugin cancels the sentence it asked for, once.
        upstream.hold = True
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Tell me a story"})
        turn, _ = _next(ws, "conduit.turn")
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"],
                                 "text": "Once upon a time, there was a fox. "}))
        _next(ws, "response.created")
        # The server holds its answer to the cancel, so the second tap lands
        # while the first is still winding down.
        upstream.defer_cancel = True
        ws.send_text(json.dumps({"type": "response.cancel"}))
        cancel, _ = _next(ws, "conduit.turn.cancel")
        assert cancel["turn_id"] == turn["turn_id"]
        # A second tap then tells the server nothing new. The audio after it
        # is relayed in order, so once it arrives both taps were handled.
        ws.send_text(json.dumps({"type": "response.cancel"}))
        ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": PCM}))
        deadline = time.monotonic() + 10
        while not any(frame.get("type") == "input_audio_buffer.append" for frame in upstream.sent):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert [frame["type"] for frame in upstream.sent].count("response.cancel") == 1
        upstream.defer_cancel = False
        upstream.answer_cancel()
        done, _ = _next(ws, "response.done")
        assert done["response"]["status"] == "cancelled"
        # The server already finished the sentence, which may still play on
        # the phone: the stop goes on, so a server that keeps its microphone
        # shut while its audio plays opens it (#1325).
        upstream.hold = False
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Another"})
        turn, _ = _next(ws, "conduit.turn")
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"], "text": "Okay."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
        _next(ws, "response.done")
        ws.send_text(json.dumps({"type": "response.cancel"}))
        # A server with nothing to cancel may say so; the call never hears it.
        upstream.push({"type": "error", "error": {"code": "response_cancel_not_active", "message": "No active response"}})
        ws.send_text("finish")
        seen = []
        with contextlib.suppress(Exception):
            while True:
                seen.append(json.loads(ws.receive_text()))
        assert all(frame.get("type") != "error" for frame in seen)
    assert [frame["type"] for frame in upstream.sent].count("response.cancel") == 2
    assert upstream.sent[-1] == {"type": "response.cancel"}


def test_a_server_initiated_filler_opens_the_reply_and_the_sentences_join_it(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.push({"type": "conversation.item.input_audio_transcription.completed",
                       "transcript": "Weather tonight"})
        turn, _ = _next(ws, "conduit.turn")
        # The server starts a filler of its own before the reply lands: the
        # call hears it, and it opens the reply's response.
        upstream.push({"type": "response.created", "response": {"id": "filler1", "status": "in_progress"}})
        upstream.push({"type": "response.output_audio_transcript.delta", "response_id": "filler1",
                       "delta": "One sec."})
        upstream.push({"type": "response.output_audio.delta", "response_id": "filler1", "delta": PCM})
        upstream.push({"type": "response.output_audio_transcript.done", "response_id": "filler1",
                       "transcript": "One sec."})
        created, seen = _next(ws, "response.output_audio_transcript.done")
        assert created["type"] == "response.output_audio_transcript.done"
        assert seen[0]["type"] == "response.created" and seen[0]["response"]["id"] == "filler1"
        assert [frame["type"] for frame in seen] == [
            "response.created", "response.output_audio_transcript.delta",
            "response.output_audio.delta", "response.output_audio_transcript.done"]
        # The reply waits for the filler's end: the seam, not a cut-over.
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"],
                                 "text": "Clear skies, sixty degrees."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
        # Two pump ticks and a beat: with the guard gone, the sentence would
        # be on its way to the server inside this window.
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            assert upstream.creates() == []
            time.sleep(0.05)
        upstream.push({"type": "response.done", "response": {"id": "filler1", "status": "completed"}})
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == ["Clear skies, sixty degrees."]
    # The filler's own end stays with the plugin (the reply's response stays
    # open); the sentence joins it, its transcript spaced from the filler's,
    # and the one response the call saw closes under the filler's id.
    assert [frame["type"] for frame in seen].count("response.created") == 0
    assert "".join(frame["delta"] for frame in seen
                   if frame["type"] == "response.output_audio_transcript.delta") == " Clear skies, sixty degrees."
    assert done["response"]["id"] == "filler1" and done["response"]["status"] == "completed"


def test_talking_over_a_filler_cancels_it_and_ends_the_reply(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.push({"type": "conversation.item.input_audio_transcription.completed",
                       "transcript": "Tell me a story"})
        turn, _ = _next(ws, "conduit.turn")
        upstream.push({"type": "response.created", "response": {"id": "filler1", "status": "in_progress"}})
        upstream.push({"type": "response.output_audio.delta", "response_id": "filler1", "delta": PCM})
        _next(ws, "response.created")
        # The user talks over the filler: it stops, and their words let its turn go.
        upstream.push({"type": "input_audio_buffer.speech_started", "item_id": "item2"})
        done, _ = _next(ws, "response.done")
        assert done["response"]["id"] == "filler1" and done["response"]["status"] == "cancelled"
        # The filler's late audio stays with the plugin.
        upstream.push({"type": "response.output_audio.delta", "response_id": "filler1", "delta": PCM})
        upstream.push({"type": "response.done", "response": {"id": "filler1", "status": "cancelled"}})
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Stop"})
        old = turn
        turn, seen = _next(ws, "conduit.turn")
        assert [frame["type"] for frame in seen] == [
            "conversation.item.input_audio_transcription.completed", "conduit.turn.cancel", "conduit.turn"]
        assert seen[1]["turn_id"] == old["turn_id"]
        _finish(ws)
    assert {"type": "response.cancel"} in upstream.sent


def test_a_filler_after_a_sentence_plays_on_the_reply_already_open(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        _heard(upstream, "Plan my evening")
        turn, _ = _next(ws, "conduit.turn")
        _say(ws, turn, "Dinner is at seven. ", done=False)
        _, before = _next(ws, "response.output_audio_transcript.done")
        # Hermes is still at work on the rest: the server fills the pause.
        upstream.push({"type": "response.created", "response": {"id": "filler1", "status": "in_progress"}})
        upstream.push({"type": "response.output_audio_transcript.delta", "response_id": "filler1",
                       "delta": "One sec."})
        upstream.push({"type": "response.output_audio.delta", "response_id": "filler1", "delta": PCM})
        upstream.push({"type": "response.output_audio_transcript.done", "response_id": "filler1",
                       "transcript": "One sec."})
        _, during = _next(ws, "response.output_audio_transcript.done")
        _say(ws, turn, "Then a movie at nine.")
        upstream.push({"type": "response.done", "response": {"id": "filler1", "status": "completed"}})
        done, after = _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == ["Dinner is at seven.", "Then a movie at nine."]
    seen = before + during + after
    # The call sees one response for the reply, the filler inside it.
    assert [frame["type"] for frame in seen].count("response.created") == 1
    assert "".join(frame["delta"] for frame in seen
                   if frame["type"] == "response.output_audio_transcript.delta") == \
        "Dinner is at seven. One sec. Then a movie at nine."
    assert [frame["transcript"] for frame in seen
            if frame["type"] == "response.output_audio_transcript.done"] == \
        ["Dinner is at seven.", " One sec.", " Then a movie at nine."]
    assert done["response"]["status"] == "completed"


def test_fillers_in_several_deltas_and_back_to_back_are_spaced_once(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        _heard(upstream, "Plan my evening")
        turn, _ = _next(ws, "conduit.turn")
        seen = []
        for rid in ("filler1", "filler2"):
            upstream.push({"type": "response.created", "response": {"id": rid, "status": "in_progress"}})
            for delta in ("One ", "sec."):
                upstream.push({"type": "response.output_audio_transcript.delta", "response_id": rid,
                               "delta": delta})
            upstream.push({"type": "response.output_audio_transcript.done", "response_id": rid,
                           "transcript": "One sec."})
            _, frames = _next(ws, "response.output_audio_transcript.done")
            seen += frames
            upstream.push({"type": "response.done", "response": {"id": rid, "status": "completed"}})
        _say(ws, turn, "Dinner is at seven.")
        done, frames = _next(ws, "response.done")
        seen += frames
        _finish(ws)
    assert [frame["type"] for frame in seen].count("response.created") == 1
    assert "".join(frame["delta"] for frame in seen
                   if frame["type"] == "response.output_audio_transcript.delta") == \
        "One sec. One sec. Dinner is at seven."
    assert [frame["transcript"] for frame in seen
            if frame["type"] == "response.output_audio_transcript.done"] == \
        ["One sec.", " One sec.", " Dinner is at seven."]
    assert done["response"]["id"] == "filler1"


def test_a_server_response_between_turns_stays_with_the_plugin(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        # No turn open: there's no reply for it to open.
        upstream.push({"type": "response.created", "response": {"id": "own1", "status": "in_progress"}})
        upstream.push({"type": "response.output_audio_transcript.delta", "response_id": "own1", "delta": "Hi."})
        upstream.push({"type": "response.output_audio.delta", "response_id": "own1", "delta": PCM})
        upstream.push({"type": "response.done", "response": {"id": "own1", "status": "completed"}})
        _heard(upstream, "What's on today?")
        turn, seen = _next(ws, "conduit.turn")
        assert [frame["type"] for frame in seen] == [
            "conversation.item.input_audio_transcription.completed", "conduit.turn"]
        # It left nothing said behind: a cough still doesn't cost the reply.
        upstream.push({"type": "input_audio_buffer.speech_started", "item_id": "cough"})
        _heard(upstream, "")
        _next(ws, "conversation.item.input_audio_transcription.completed")
        _say(ws, turn, "Two meetings.")
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert not any(frame["type"] == "conduit.turn.cancel" for frame in seen)
    assert "".join(frame["delta"] for frame in seen
                   if frame["type"] == "response.output_audio_transcript.delta") == "Two meetings."
    assert done["response"]["status"] == "completed"


def test_a_typed_turn_is_run_by_the_plugin_not_read_back(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    item = {"type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "What time is it?"}]}}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        ws.send_text(json.dumps(item))
        ws.send_text(json.dumps({"type": "response.create"}))
        turn, _ = _next(ws, "conduit.turn")
        assert turn["text"] == "What time is it?"
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"], "text": "Nine."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
        _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == ["Nine."]
    assert not any(frame["type"] == "conversation.item.create" for frame in upstream.sent)


def test_a_server_that_answers_by_itself_is_relayed_as_before(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        ws.send_text(json.dumps(LIVE_UPDATE))
        _next(ws, "session.updated")
        ws.send_text(json.dumps(_check("conduit-ready-5678")))
        # The server's own response to the check: the plugin isn't in it.
        _next(ws, "response.done")
        _finish(ws)
    assert upstream.sent[0] == LIVE_UPDATE and upstream.sent[1] == _check("conduit-ready-5678")
    assert len(upstream.sent) == 2


def test_a_server_that_doesnt_read_back_ends_the_call(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream(says="I am a model and I say what I like")
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Hello"})
        turn, _ = _next(ws, "conduit.turn")
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"],
                                 "text": "Hello there, how are you doing today? I hope the weather is kind. "}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                ws.receive_text()
    assert closed.value.code == api.speech_server.SPEECH_SERVER_CLOSE_REFUSED
    assert closed.value.reason == api.local_live_read_back.LOCAL_LIVE_NOT_READ_BACK
    assert len(upstream.creates()) == 2


def test_read_back_sentences_start_early_and_join_short_ones():
    clock = [0.0]
    sentences = api.local_live_read_back._ReadBackSentences(lambda: clock[0])
    assert sentences.feed("Yes. ") == ["Yes."]
    assert sentences.feed("It is. Short. ") == []
    assert sentences.feed("And this one is long enough to go on its own. ") == \
        ["It is. Short. And this one is long enough to go on its own."]
    assert sentences.feed("Waiting for the rest") == []
    clock[0] = api.local_live_read_back.LOCAL_LIVE_READ_BACK_FLUSH_S + 1
    assert sentences.tick() == ["Waiting for the"]
    assert sentences.finish() == ["rest"]
    long = api.local_live_read_back._ReadBackSentences()
    out = long.feed("word " * 120)
    assert out and all(len(sentence) <= api.local_live_read_back.LOCAL_LIVE_READ_BACK_MAX_SENTENCE_CHARS for sentence in out)
    assert api.local_live_read_back._ReadBackSentences().feed("It costs 3.50 today. ") == ["It costs 3.50 today."]


def test_read_back_is_checked_only_on_sentences_that_can_tell():
    assert api.local_live_read_back._local_live_read_back_matches("Hello there, how are you today?", "Hello there, how are you today?")
    assert api.local_live_read_back._local_live_read_back_matches("Something else entirely here now", "Hello there, how are you today?") \
        is False
    assert api.local_live_read_back._local_live_read_back_matches("Hi.", "Hi there.") is None
    assert api.local_live_read_back._local_live_read_back_matches("twenty one degrees and sunny out", "21 degrees and sunny out") is None


def test_only_a_refusal_of_automatic_responses_turns_read_back_on():
    assert api.local_live_read_back._local_live_refuses_live({"type": "error", "error": {"code": "realtime_live_unavailable"}})
    assert api.local_live_read_back._local_live_refuses_live({"type": "error", "error": {
        "param": "session.audio.input.turn_detection.create_response"}})
    assert not api.local_live_read_back._local_live_refuses_live({"type": "error", "error": {"code": "invalid_api_key"}})
    legacy = {"type": "session.update", "session": {"turn_detection": {"type": "server_vad"}}}
    changed, interrupts = api.local_live_read_back._local_live_read_back_update(legacy)
    assert changed["session"]["turn_detection"] == {"type": "server_vad", "create_response": False,
                                                    "interrupt_response": False}
    assert interrupts and legacy["session"]["turn_detection"] == {"type": "server_vad"}
    off = {"type": "session.update", "session": {"turn_detection": {"create_response": False}}}
    assert api.local_live_read_back._local_live_turn_detection(off) is None


def _say(ws, turn, *deltas, done=True):
    for delta in deltas:
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"], "text": delta}))
    if done:
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))


def _heard(upstream, words):
    upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": words})


def test_a_cough_while_hermes_works_doesnt_cost_the_reply(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        _heard(upstream, "What's on today?")
        turn, _ = _next(ws, "conduit.turn")
        # Nothing said yet: the noise is shown, the turn stays.
        upstream.push({"type": "input_audio_buffer.speech_started", "item_id": "cough"})
        _heard(upstream, "")
        _, seen = _next(ws, "conversation.item.input_audio_transcription.completed")
        assert [frame["type"] for frame in seen] == ["input_audio_buffer.speech_started",
                                                     "conversation.item.input_audio_transcription.completed"]
        _say(ws, turn, "Two meetings and a dentist appointment at four.")
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert done["response"]["status"] == "completed"
    assert not any(frame["type"] == "conduit.turn.cancel" for frame in seen)
    assert upstream.spoken() == ["Two meetings and a dentist appointment at four."]


def test_new_words_while_the_reply_speaks_start_a_new_turn(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.hold = True
        _heard(upstream, "Tell me a story")
        first, _ = _next(ws, "conduit.turn")
        _say(ws, first, "Once upon a time, there was a fox. ", done=False)
        _next(ws, "response.created")
        upstream.hold = False
        # No speech_started (a server that doesn't send it): the words alone.
        _heard(upstream, "Actually, what time is it?")
        second, seen = _next(ws, "conduit.turn")
        kinds = [frame["type"] for frame in seen]
        # The words show, the reply ends, and its turn gives way to theirs.
        assert kinds == ["conversation.item.input_audio_transcription.completed", "response.done",
                         "conduit.turn.cancel", "conduit.turn"]
        assert seen[1]["response"]["status"] == "cancelled" and seen[2]["turn_id"] == first["turn_id"]
        _say(ws, second, "Nine.")
        _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == ["Once upon a time, there was a fox.", "Nine."]


def test_a_cancel_the_server_drops_silently_holds_the_next_reply_only_briefly(client, hermes, server, monkeypatch):
    monkeypatch.setattr(api.local_live_read_back, "LOCAL_LIVE_READ_BACK_CANCEL_TIMEOUT_S", 0.2)
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.unstarted = True
        _heard(upstream, "Tell me a story")
        first, _ = _next(ws, "conduit.turn")
        _say(ws, first, "Once upon a time. ", done=False)
        _wait_for(lambda: len(upstream.creates()) == 1)
        upstream.push({"type": "input_audio_buffer.speech_started"})
        _next(ws, "response.done")
        upstream.unstarted = False
        _heard(upstream, "Stop")
        second, _ = _next(ws, "conduit.turn")
        started = time.monotonic()
        _say(ws, second, "Okay.")
        _next(ws, "response.done")
        waited = time.monotonic() - started
        _finish(ws)
    assert upstream.spoken() == ["Once upon a time.", "Okay."]
    assert waited < 5


def test_a_busy_server_gets_the_sentence_again_once_free(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.busy = 1
        _heard(upstream, "Hi")
        turn, _ = _next(ws, "conduit.turn")
        _say(ws, turn, "Hello there.")
        _, seen = _next(ws, "response.done")
        _finish(ws)
    # Asked twice: refused while busy, then read back.
    assert upstream.spoken() == ["Hello there.", "Hello there."]
    deltas = [frame["delta"] for frame in seen if frame["type"] == "response.output_audio_transcript.delta"]
    assert deltas == ["Hello there."]
    assert not any(frame["type"] == "error" for frame in seen)


def test_a_long_sentence_still_playing_isnt_given_up_on(client, hermes, server, monkeypatch):
    monkeypatch.setattr(api.local_live_read_back, "LOCAL_LIVE_READ_BACK_RESPONSE_TIMEOUT_S", 0.3)
    server.upstream = upstream = ReadBackUpstream()
    upstream.stream_s = 1.0
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        _heard(upstream, "Read me something long")
        turn, _ = _next(ws, "conduit.turn")
        _say(ws, turn, "This sentence takes a whole second to say. ", "And this one follows it.")
        _, seen = _next(ws, "response.done")
        _finish(ws)
    # The second went only once the first was over: nothing of the first was cut.
    assert upstream.spoken() == ["This sentence takes a whole second to say.", "And this one follows it."]
    assert sum(1 for frame in seen if frame["type"] == "response.output_audio.delta") >= 20
    assert not any(frame["type"] == "error" for frame in seen)


def test_a_sentence_never_passes_the_cap():
    out = api.local_live_read_back._ReadBackSentences().feed("Ok. " + "word " * 200 + "end. ")
    assert out[0] == "Ok." and all(len(sentence) <= api.local_live_read_back.LOCAL_LIVE_READ_BACK_MAX_SENTENCE_CHARS for sentence in out)
    assert " ".join(out) == " ".join(("Ok. " + "word " * 200 + "end.").split())


def test_both_turn_detection_blocks_turn_automatic_responses_off():
    both = {"type": "session.update", "session": {"turn_detection": {"type": "server_vad"},
                                                  "audio": {"input": {"turn_detection": {"type": "server_vad",
                                                                                         "interrupt_response": False}}}}}
    changed, interrupts = api.local_live_read_back._local_live_read_back_update(both)
    assert api.local_live_read_back._local_live_turn_detections(changed) == [] and interrupts is False


def test_speech_before_the_reply_says_anything_holds_it_until_the_words_are_in(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        _heard(upstream, "Book a table")
        first, _ = _next(ws, "conduit.turn")
        upstream.push({"type": "input_audio_buffer.speech_started", "item_id": "more"})
        _next(ws, "input_audio_buffer.speech_started")
        # The reply's first sentence waits while the user may be speaking.
        _say(ws, first, "Sure, for how many people? ", done=False)
        time.sleep(0.3)
        assert upstream.creates() == []
        # Their words come: a new turn, and the held sentence is never said.
        _heard(upstream, "for two at eight")
        second, _ = _next(ws, "conduit.turn")
        _say(ws, second, "Done, two at eight.")
        _next(ws, "response.done")
        # A sound that comes to nothing lets a held reply go on.
        _heard(upstream, "Thanks")
        third, _ = _next(ws, "conduit.turn")
        upstream.push({"type": "input_audio_buffer.speech_started", "item_id": "noise"})
        _next(ws, "input_audio_buffer.speech_started")
        _say(ws, third, "You're welcome.")
        time.sleep(0.3)
        assert upstream.spoken() == ["Done, two at eight."]
        upstream.push({"type": "conversation.item.input_audio_transcription.failed", "item_id": "noise",
                       "error": {"code": "server_error"}})
        _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == ["Done, two at eight.", "You're welcome."]


# A sound over a reply that's being said (notifier issue 2085).

def _sound(upstream, item="noise"):
    upstream.push({"type": "input_audio_buffer.speech_started", "item_id": item})


def _nothing(upstream, item="noise"):
    upstream.push({"type": "conversation.item.input_audio_transcription.completed", "item_id": item, "transcript": ""})


def _story(ws, upstream, *sentences, done=False):
    """A turn whose first sentence the server is held in the middle of."""
    _ready(ws, upstream)
    upstream.hold = True
    _heard(upstream, "Tell me a story")
    turn, _ = _next(ws, "conduit.turn")
    _say(ws, turn, *sentences, done=done)
    _next(ws, "response.created")
    return turn


def test_a_noise_over_the_reply_has_it_go_on_from_the_sentence_it_cut(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        turn = _story(ws, upstream, "Once upon a time, there was a fox. ")
        _sound(upstream)
        done, seen = _next(ws, "response.done")
        # The call stops playing at once, as when the user talks over it.
        assert [frame["type"] for frame in seen] == ["input_audio_buffer.speech_started", "response.done"]
        assert done["response"]["status"] == "cancelled"
        # Hermes' turn goes on meanwhile.
        _say(ws, turn, "It lived in a wood by the edge of the sea.")
        upstream.hold = False
        _nothing(upstream)
        done, seen = _next(ws, "response.done")
        _finish(ws)
    kinds = [frame["type"] for frame in seen]
    assert "conduit.turn.cancel" not in kinds and kinds.count("response.created") == 1
    assert done["response"]["status"] == "completed"
    assert upstream.spoken() == ["Once upon a time, there was a fox.", "Once upon a time, there was a fox.",
                                 "It lived in a wood by the edge of the sea."]


def test_a_noise_while_a_finished_reply_still_plays_has_its_unheard_sentences_said_again(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    # Ten seconds a sentence, sent at once: the first is still playing.
    upstream.pcm = base64.b64encode(b"\x00" * 480_000).decode()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        _heard(upstream, "Tell me a story")
        turn, _ = _next(ws, "conduit.turn")
        _say(ws, turn, "Once upon a time, there was a fox. ", "It lived in a wood by the edge of the sea.")
        done, _ = _next(ws, "response.done")
        assert done["response"]["status"] == "completed"
        _sound(upstream)
        _nothing(upstream)
        done, seen = _next(ws, "response.done")
        assert done["response"]["status"] == "completed"
        # A reply the user has stopped doesn't come back.
        ws.send_text(json.dumps({"type": "response.cancel"}))
        deadline = time.monotonic() + 10
        while {"type": "response.cancel"} not in upstream.sent and time.monotonic() < deadline:
            time.sleep(0.01)
        _sound(upstream)
        _nothing(upstream)
        time.sleep(0.2)
        _finish(ws)
    said = ["Once upon a time, there was a fox.", "It lived in a wood by the edge of the sea."]
    assert upstream.spoken() == said + said


def test_what_the_user_heard_isnt_said_again():
    now = [100.0]
    playback = api.local_live_read_back._ReadBackPlayback(lambda: now[0])
    second = json.dumps({"type": "response.output_audio.delta", "delta": base64.b64encode(b"\x00" * 48_000).decode()})
    for sentence in ("One.", "Two.", "Three."):
        playback.begin(sentence)
        playback.sent(second, sentence=True)
    now[0] += 1.5
    assert playback.unheard() == ["Two.", "Three."]
    now[0] += 5
    assert playback.unheard() == []
    # One the server is still saying counts, however little of it came.
    assert playback.unheard(speaking=True) == ["Three."]


def test_a_noise_after_the_reply_has_played_says_nothing_again(client, hermes, server, monkeypatch):
    monkeypatch.setattr(api.local_live_read_back, "LOCAL_LIVE_READ_BACK_PLAYBACK_LAG_S", 0.0)
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        _heard(upstream, "Thanks")
        turn, _ = _next(ws, "conduit.turn")
        _say(ws, turn, "You're welcome.")
        _next(ws, "response.done")
        time.sleep(0.1)
        _sound(upstream)
        _nothing(upstream)
        time.sleep(0.2)
        _finish(ws)
    assert upstream.spoken() == ["You're welcome."]


def test_a_server_that_says_nothing_of_a_noise_still_gets_the_reply_back(client, hermes, server, monkeypatch):
    monkeypatch.setattr(api.local_live_read_back, "LOCAL_LIVE_READ_BACK_QUIET_S", 0.1)
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _story(ws, upstream, "Once upon a time, there was a fox.", done=True)
        _sound(upstream)
        _next(ws, "response.done")
        upstream.hold = False
        upstream.push({"type": "input_audio_buffer.speech_stopped", "item_id": "noise"})
        done, _ = _next(ws, "response.done")
        _finish(ws)
    assert done["response"]["status"] == "completed"
    assert upstream.spoken() == ["Once upon a time, there was a fox."] * 2


def _microphone(ws, level):
    audio = base64.b64encode(int(level).to_bytes(2, "little", signed=True) * 480).decode()
    ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": audio}))


@pytest.mark.parametrize("room", [0, 400])
def test_a_noise_the_server_never_ends_gives_the_reply_back_once_the_room_is_quiet(client, hermes, server, monkeypatch, room):
    # Hugging Face speech-to-speech with faster-whisper: a noise's
    # speech_started, then nothing. The noise is over before the server says
    # it started, and the room has a hum of its own.
    monkeypatch.setattr(api.local_live_read_back, "LOCAL_LIVE_READ_BACK_QUIET_S", 0.3)
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _story(ws, upstream, "Once upon a time, there was a fox.", done=True)
        _microphone(ws, 9000)
        _microphone(ws, room)
        time.sleep(0.05)
        _sound(upstream)
        _next(ws, "response.done")
        upstream.hold = False
        for _ in range(5):
            _microphone(ws, room)
            time.sleep(0.05)
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert done["response"]["status"] == "completed"
    assert "conduit.turn.cancel" not in [frame["type"] for frame in seen]
    assert upstream.spoken() == ["Once upon a time, there was a fox."] * 2


def test_a_reply_isnt_said_over_a_user_who_keeps_talking(client, hermes, server, monkeypatch):
    monkeypatch.setattr(api.local_live_read_back, "LOCAL_LIVE_READ_BACK_QUIET_S", 0.2)
    monkeypatch.setattr(api.local_live_read_back, "LOCAL_LIVE_READ_BACK_HOLD_S", 0.6)
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        turn = _story(ws, upstream, "Once upon a time, there was a fox. ")
        _sound(upstream)
        _next(ws, "response.done")
        upstream.hold = False
        # Speech, with the short pauses speech has.
        for level in (9000, 0, 6000, 7000, 0, 8000) * 3:
            _microphone(ws, level)
            time.sleep(0.05)
        cancel, _ = _next(ws, "conduit.turn.cancel")
        assert cancel["turn_id"] == turn["turn_id"]
        _finish(ws)
    assert upstream.spoken() == ["Once upon a time, there was a fox."]


def test_a_noises_empty_words_dont_bring_the_reply_back_over_new_speech(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _story(ws, upstream, "Once upon a time, there was a fox. ")
        _sound(upstream)
        _next(ws, "response.done")
        upstream.hold = False
        _sound(upstream, "speech")
        _nothing(upstream)
        # Nor once that speech has ended and its words are on their way.
        upstream.push({"type": "input_audio_buffer.speech_stopped", "item_id": "speech"})
        _nothing(upstream)
        time.sleep(0.2)
        assert len(upstream.creates()) == 1
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "item_id": "speech",
                       "transcript": "Stop"})
        _next(ws, "conduit.turn")
        _finish(ws)
    assert upstream.spoken() == ["Once upon a time, there was a fox."]


def test_a_server_that_never_ends_a_cancelled_sentence_doesnt_keep_the_reply_waiting(client, hermes, server, monkeypatch):
    monkeypatch.setattr(api.local_live_read_back, "LOCAL_LIVE_READ_BACK_QUIET_S", 0.3)
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _story(ws, upstream, "Once upon a time, there was a fox.", done=True)
        upstream.defer_cancel = True
        _sound(upstream)
        _next(ws, "response.done")
        upstream.hold = False
        started = time.monotonic()
        _nothing(upstream)
        done, _ = _next(ws, "response.done")
        assert time.monotonic() - started < 5
        _finish(ws)
    assert done["response"]["status"] == "completed"
    assert upstream.spoken() == ["Once upon a time, there was a fox."] * 2


def test_noise_after_noise_doesnt_keep_a_reply_on_one_sentence(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _story(ws, upstream, "Once upon a time, there was a fox. ", "It lived in a wood by the edge of the sea.", done=True)
        for again in range(3):
            _sound(upstream)
            _next(ws, "response.done")
            if again == 2:
                upstream.hold = False
            _nothing(upstream)
            _next(ws, "response.created")
        done, _ = _next(ws, "response.done")
        _finish(ws)
    assert done["response"]["status"] == "completed"
    assert upstream.spoken() == ["Once upon a time, there was a fox."] * 3 + ["It lived in a wood by the edge of the sea."]


# --- Agent mode: a fast front model ------------------------------------------------

class FrontModel:
    """A stand-in OpenAI-compatible server: each request gets the next scripted
    answer, a list of SSE chunk deltas (or an int HTTP status)."""

    def __init__(self):
        import http.server
        self.answers = []
        self.requests = []
        model = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body,
                                       "headers": {name.lower(): value for name, value in self.headers.items()}})
                answer = model.answers.pop(0) if model.answers else [{"content": "ok"}]
                if isinstance(answer, dict) and "delay" in answer:
                    # A slow model: nothing for this long, then its answer.
                    time.sleep(answer["delay"])
                    answer = answer["answer"]
                if isinstance(answer, int):
                    self.send_response(answer)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for delta in answer:
                    chunk = {"choices": [{"index": 0, "delta": delta}]}
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def front(hermes):
    model = FrontModel()
    hermes.config["voice"]["local_live"] = {"front_model": {"base_url": model.base_url, "model": "fast-1",
                                                            "api_key": "sk-front"}}
    yield model
    model.close()


AGENT_TOOLS = [{"type": "function", "name": "start_job", "description": "Start a Hermes job.",
                "parameters": {"type": "object", "properties": {"instructions": {"type": "string"}}}},
               {"type": "function", "function": {"name": "list_jobs", "parameters": {"type": "object"}}},
               {"type": "function", "name": "bad name!"}]


def _agent(ws, instructions="You are Hermes' voice."):
    ws.send_text(json.dumps({"type": "conduit.agent", "instructions": instructions, "tools": AGENT_TOOLS}))
    assert json.loads(ws.receive_text()) == {"type": "conduit.agent.ready", "tools": 2}


def test_status_reports_the_fast_model(client, hermes, front):
    body = client.get(f"{BASE}/local-live/status").json()
    assert body["front_model"] == {"configured": True, "available": True, "base_url": front.base_url,
                                   "model": "fast-1", "has_key": True, "reasoning_effort": None, "reason": None}
    del hermes.config["voice"]["local_live"]
    assert client.get(f"{BASE}/local-live/status").json()["front_model"]["configured"] is False


def test_status_reports_the_fast_models_reasoning_effort(client, hermes, front, monkeypatch):
    # Conduit's Local settings show it, and offer the choice only when the status names it.
    def shown():
        return client.get(f"{BASE}/local-live/status").json()["front_model"]

    settings = hermes.config["voice"]["local_live"]["front_model"]
    settings["reasoning_effort"] = " none "
    assert (shown()["available"], shown()["reasoning_effort"]) == (True, "none")
    settings["reasoning_effort"] = ""
    assert (shown()["available"], shown()["reasoning_effort"]) == (True, None)
    # One that can't be sent still shows, with the reason, so it can be changed there.
    settings["reasoning_effort"] = "very hard"
    assert (shown()["available"], shown()["reasoning_effort"]) == (False, "very hard")
    assert "reasoning_effort" in shown()["reason"]

    def unreadable():
        raise api.core.TokenError(503, "The Hermes host could not read its config (OSError).")
    monkeypatch.setattr(api.local_live_agent, "_local_live_front_model_settings", unreadable)
    assert shown()["reasoning_effort"] is None


def test_the_fast_models_address():
    assert api.local_live_agent.local_live_front_model_url("http://10.1.10.52:8080/v1") == "http://10.1.10.52:8080/v1/chat/completions"
    assert api.local_live_agent.local_live_front_model_url("https://api.example.com/v1/") == \
        "https://api.example.com/v1/chat/completions"
    assert api.local_live_agent.local_live_front_model_url("box.lan:11434/v1/chat/completions") == \
        "http://box.lan:11434/v1/chat/completions"
    for bad in ("", "http://api.example.com/v1", "ftp://box/v1", "http://user:pw@box/v1",
                "http://169.254.169.254/v1", "https://169.254.169.254/v1",
                "http://169.254.170.2/v1", "http://169.254.170.23/v1", "https://168.63.129.16/v1",
                "https://100.100.100.200/v1", "http://[fd00:ec2::254]/v1", "https://[fd00:ec2::23]/v1",
                "http://2852039166/v1", "https://0xa9fea9fe/v1",
                "http://metadata.google.internal/v1", "https://metadata.google.internal/v1",
                "http://metadata.goog/v1", "https://metadata.goog/v1"):
        with pytest.raises(api.core.TokenError):
            api.local_live_agent.local_live_front_model_url(bad)
    with pytest.raises(api.core.TokenError, match="model name"):
        api.local_live_agent.local_live_front_model_target({"base_url": "http://box.lan/v1"})


def test_the_fast_models_reasoning_effort_and_headers_are_checked():
    settings = {"base_url": "http://10.1.10.52:8080/v1", "model": "fast-1", "api_key": "sk-front"}
    assert api.local_live_agent.local_live_front_model_target(settings)[3:] == (None, {})
    assert api.local_live_agent.local_live_front_model_target(
        {**settings, "reasoning_effort": "none"})[3] == "none"
    # YAML reads a bare `off` as False.
    assert api.local_live_agent.local_live_front_model_reasoning_effort(
        {**settings, "reasoning_effort": False}) == "none"
    assert api.local_live_agent.local_live_front_model_target(
        {**settings, "headers": {"x-opencode-session": "s", "X-Test": " 1 "}})[4] == \
        {"x-opencode-session": "s", "X-Test": "1"}
    assert api.local_live_agent.local_live_front_model_headers({"headers": {"X-Test": "caf\u00e9"}}) == {"X-Test": "caf\u00e9"}
    for bad in ("no spaces", "x" * 33, "why\n", 3, True):
        with pytest.raises(api.core.TokenError, match="reasoning_effort"):
            api.local_live_agent.local_live_front_model_reasoning_effort({**settings, "reasoning_effort": bad})
    for bad in (["not", "a", "mapping"], {"bad name": "v"}, {"X-Test": "a\r\nb"}, {"X-Test": 3},
                {"": "v"}, {"X-" * 40: "v"}, {"X-Test": "\u2603"}):
        with pytest.raises(api.core.TokenError, match="headers"):
            api.local_live_agent.local_live_front_model_headers({**settings, "headers": bad})


def test_the_fast_model_stream_refuses_dns_resolving_to_metadata_ip(monkeypatch):
    opened = []
    monkeypatch.setattr(api.speech_server.socket, "getaddrinfo",
                        lambda h, p, type=0: [(0, 0, 0, "", ("169.254.169.254", p))])
    monkeypatch.setattr(api.local_live_agent._local_live_front_opener, "open",
                        lambda *a, **k: opened.append(a))

    async def consume():
        async for _ in api.local_live_agent._local_live_front_stream(
            ("https://rebind.example/v1/chat/completions", "fast-1", "", None, {}), [{"role": "user", "content": "hi"}], []
        ):
            pass

    with pytest.raises(api.local_live_agent._LocalLiveFrontUnavailable):
        asyncio.run(consume())
    assert opened == []


def test_the_fast_model_dials_the_address_it_checked_not_a_second_lookup(monkeypatch):
    import http.server
    import socket as _socket

    seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen["host"] = self.headers.get("Host")
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.dumps({"choices": [{"message": {"content": "hi"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    real = _socket.getaddrinfo
    lookups = []

    def rebinding(host, p, *args, **kwargs):
        if host == "speech.lan":
            lookups.append(host)
            # The first lookup is the check; any later one would land on metadata.
            address = "127.0.0.1" if len(lookups) == 1 else "169.254.169.254"
            return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", (address, p))]
        return real(host, p, *args, **kwargs)

    monkeypatch.setattr(api.speech_server.socket, "getaddrinfo", rebinding)

    async def consume():
        async for _ in api.local_live_agent._local_live_front_stream(
            (f"http://speech.lan:{port}/v1/chat/completions", "fast-1", "", None, {}), [{"role": "user", "content": "hi"}], []
        ):
            pass

    try:
        with contextlib.suppress(Exception):
            asyncio.run(consume())
    finally:
        server.shutdown()
    assert lookups == ["speech.lan"]
    assert seen["host"] == f"speech.lan:{port}"


def test_the_fast_models_key_file_cant_be_a_secret_unless_the_administrator_pins_it(tmp_path, monkeypatch):
    key = tmp_path / "front-token"
    key.write_text("sk-front-file\n")
    settings = {"base_url": "http://10.1.10.52:8080/v1", "model": "fast-1", "api_key_file": str(key)}
    assert api.local_live_agent.local_live_front_model_target(settings)[2] == "sk-front-file"

    secret = tmp_path / "conduit-push.json"
    secret.write_text("sk-secret\n")
    with pytest.raises(api.core.TokenError, match="voice.local_live.front_model.api_key_file"):
        api.local_live_agent.local_live_front_model_target({**settings, "api_key_file": str(secret)})

    managed_scope = types.ModuleType("hermes_cli.managed_scope")
    managed_scope.is_key_managed = lambda k: k == "voice.local_live.front_model.api_key_file"
    monkeypatch.setitem(sys.modules, "hermes_cli.managed_scope", managed_scope)
    assert api.local_live_agent.local_live_front_model_target({**settings, "api_key_file": str(secret)})[2] == "sk-secret"


def test_agent_mode_answers_with_the_fast_model_not_a_hermes_turn(client, hermes, server, front):
    front.answers = [[{"role": "assistant"}, {"content": "<think>hmm</think>Hi! "}, {"content": "It's noon."}]]
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        streamed = client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion("What time is it?", stream=True),
                               headers=headers)
        ws.send_text("finish")
    assert _sse_text(streamed.text) == "Hi! It's noon."
    request = front.requests[0]
    assert request["path"] == "/v1/chat/completions" and request["auth"] == "Bearer sk-front"
    assert request["body"]["model"] == "fast-1" and request["body"]["stream"] is True
    assert "reasoning_effort" not in request["body"]
    assert request["headers"]["user-agent"].startswith("Hermes-Conduit-Notifier/")
    messages = request["body"]["messages"]
    assert messages[0]["role"] == "system" and messages[0]["content"].startswith("You are Hermes' voice.")
    # The speech server's own history and system prompt aren't used: the call keeps its own.
    assert messages[1:] == [{"role": "user", "content": "What time is it?"}]
    assert [tool["function"]["name"] for tool in request["body"]["tools"]] == ["start_job", "list_jobs"]
    # Agent frames never reach the speech server.
    assert server.upstream.sent == ["finish"]


def test_the_fast_model_gets_its_reasoning_effort_and_headers(client, hermes, server, front):
    hermes.config["voice"]["local_live"]["front_model"].update({
        "reasoning_effort": "none",
        "headers": {"x-opencode-session": "conduit-local-live", "X-Test": "yes",
                    "Content-Type": "text/plain", "Authorization": "Bearer not-this",
                    "Accept": "text/plain", "user-agent": "not-this"},
    })
    front.answers = [[{"role": "assistant"}, {"content": "Hi."}]]
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        streamed = client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion("Hi", stream=True),
                               headers=headers)
        ws.send_text("finish")
    assert _sse_text(streamed.text) == "Hi."
    request = front.requests[0]
    assert request["body"]["reasoning_effort"] == "none"
    assert request["headers"]["x-opencode-session"] == "conduit-local-live"
    assert request["headers"]["x-test"] == "yes"
    # Headers the plugin sets itself cannot be replaced by the config.
    assert request["headers"]["content-type"] == "application/json"
    assert request["headers"]["accept"] == "text/event-stream"
    assert request["headers"]["user-agent"] == f"Hermes-Conduit-Notifier/{api.capabilities.LOADED_VERSION}"
    assert request["auth"] == "Bearer sk-front"


def test_the_fast_model_gets_the_calls_tools_in_one_order_whatever_order_the_phone_sent(client, hermes, server, front):
    # A local server reuses its cached prompt only when the tools read the same on every call (#2669).
    def reversed_keys(value):
        if isinstance(value, dict):
            return {key: reversed_keys(value[key]) for key in reversed(list(value))}
        return [reversed_keys(item) for item in value] if isinstance(value, list) else value

    tools = [{"type": "function", "name": "start_job", "description": "Start a Hermes job.",
              "parameters": {"type": "object", "required": ["instructions"],
                             "properties": {"instructions": {"type": "string", "description": "What to do."},
                                            "chat": {"type": "string", "enum": ["this", "new"]}}}}]
    front.answers = [[{"content": "Hi."}], [{"content": "Hi again."}]]
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    sent = []
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        # A reconnect sends the call's setup again, built anew on the phone.
        for each in (tools, reversed_keys(tools)):
            ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "Be brief.", "tools": each}))
            assert json.loads(ws.receive_text())["type"] == "conduit.agent.ready"
            client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion("Hi", stream=True), headers=headers)
            sent.append(json.dumps(front.requests[-1]["body"]["tools"]))
        ws.send_text("finish")
    first, second = sent
    assert first == second
    assert '"enum": ["this", "new"]' in first, "lists keep their order"


def test_a_fast_model_that_never_stops_is_cut_off(client, hermes, front, monkeypatch):
    monkeypatch.setattr(api.local_live, "LOCAL_LIVE_MAX_REPLY_CHARS", 10)
    front.answers = [[{"content": "abcdef"}, {"content": "ghijkl"}, {"content": "mnop"}]]
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        streamed = client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion("Talk", stream=True),
                               headers=headers)
        ws.send_text("finish")
    assert _sse_text(streamed.text) == "abcdefghij"


def test_plain_http_fast_models_skip_proxies():
    # An empty ProxyHandler opens nothing, so the opener has no proxy route at all.
    assert not any(isinstance(handler, api.gemini_qwen_live.urllib.request.ProxyHandler)
                   for handler in api.local_live_agent._local_live_front_direct_opener.handlers)
    pinned = api.speech_server._speech_server_pinned_opener(["10.0.0.9"], api.gemini_qwen_live._NoRedirect)
    assert not any(isinstance(handler, api.gemini_qwen_live.urllib.request.ProxyHandler) for handler in pinned.handlers)


@pytest.mark.parametrize("env, push, no_proxy, pinned", [
    ({}, None, False, True),
    ({"https": "http://proxy.lan:3128"}, None, False, False),
    ({"http": "http://proxy.lan:3128"}, None, False, True),
    ({"socks": "socks5://proxy.lan:1080"}, None, False, True),
    ({}, "http://push.lan:3128", False, False),
    ({}, "http://push.lan:3128", True, True),
    ({"https": "http://proxy.lan:3128"}, None, True, True),
])
def test_an_https_fast_model_is_pinned_unless_a_proxy_takes_it(monkeypatch, env, push, no_proxy, pinned):
    built = []
    answer = types.SimpleNamespace(open=lambda *_a, **_k: _FrontResponse([_front_line({"content": "Yes"}),
                                                                          _front_line(reason="stop")]))
    monkeypatch.setattr(api.speech_server, "_speech_server_check_resolved_host", lambda url: ["10.0.0.9"])
    monkeypatch.setattr(api.speech_server, "_speech_server_pinned_opener",
                        lambda addresses, *handlers: built.append(addresses) or answer)
    monkeypatch.setattr(api.speech_server.urllib.request, "getproxies", lambda: env)
    monkeypatch.setattr(api.speech_server.urllib.request, "proxy_bypass", lambda host: no_proxy)
    module = None if push is None else types.SimpleNamespace(
        proxies=lambda scheme, host: not no_proxy, opener=lambda default, build: answer)
    monkeypatch.setattr(api.core, "_push_proxy", lambda: module)
    monkeypatch.setattr(api.local_live_agent, "_local_live_front_opener", answer)

    async def run():
        return [item async for item in api.local_live_agent._local_live_front_stream(
            ("https://front.example/v1/chat/completions", "fast-1", "", None, {}), [], [])]

    assert asyncio.run(run()) == [("text", "Yes")]
    assert built == ([["10.0.0.9"]] if pinned else [])


def test_unreadable_platform_proxy_settings_count_as_proxied(monkeypatch):
    def unreadable(host):
        raise OSError("can't read the system proxy settings")

    monkeypatch.setattr(api.speech_server.urllib.request, "getproxies", lambda: {"https": "http://proxy.lan:3128"})
    monkeypatch.setattr(api.speech_server.urllib.request, "proxy_bypass", unreadable)
    assert api.speech_server._speech_server_https_proxied("https://front.example/v1") is True


def test_a_tool_call_runs_on_the_phone_and_the_model_goes_on(client, hermes, front):
    front.answers = [
        [{"content": "On it. "},
         {"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "start_job", "arguments": '{"instr'}}]},
         {"tool_calls": [{"index": 0, "function": {"arguments": 'uctions": "check mail"}'}}]}],
        [{"content": "Hermes is checking your mail."}],
        [{"content": "You said thanks."}],
    ]
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        thread, result = _ask_in_background(client, headers, _completion("Check my mail", stream=True))
        call = json.loads(ws.receive_text())
        assert call == {"type": "conduit.tool.call", "call_id": "ll1", "name": "start_job",
                        "arguments": '{"instructions": "check mail"}'}
        ws.send_text(json.dumps({"type": "conduit.tool.result", "call_id": "ll1",
                                 "output": '{"status":"started","job":"1"}'}))
        thread.join(10)
        client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion("Thanks"), headers=headers)
        ws.send_text("finish")
    assert _sse_text(result["response"].text) == "On it. Hermes is checking your mail."
    second = front.requests[1]["body"]["messages"][1:]
    assert second == [
        {"role": "user", "content": "Check my mail"},
        {"role": "assistant", "content": "On it. ", "tool_calls": [
            {"id": "call_a", "type": "function",
             "function": {"name": "start_job", "arguments": '{"instructions": "check mail"}'}}]},
        {"role": "tool", "tool_call_id": "call_a", "content": '{"status":"started","job":"1"}'},
    ]
    # The next utterance carries the whole exchange.
    assert front.requests[2]["body"]["messages"][-2:] == [
        {"role": "assistant", "content": "Hermes is checking your mail."}, {"role": "user", "content": "Thanks"}]


def test_without_a_fast_model_hermes_answers_each_turn(client, hermes):
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        thread, result = _ask_in_background(client, headers, _completion("Hello"))
        assert json.loads(ws.receive_text())["type"] == "conduit.turn"
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": "t1", "text": "Hi."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": "t1"}))
        thread.join(10)
        ws.send_text("finish")
    assert result["response"].json()["choices"][0]["message"]["content"] == "Hi."


def test_the_readiness_check_is_still_the_phones_turn(client, hermes, front):
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        thread, result = _ask_in_background(client, headers, _completion("conduit-ready-1234"))
        assert json.loads(ws.receive_text())["text"] == "conduit-ready-1234"
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": "t1"}))
        thread.join(10)
        ws.send_text("finish")
    assert front.requests == []


@pytest.mark.parametrize("answer", [500, [], ["x", {"tool_calls": "x"}]], ids=["refused", "empty", "misshapen"])
def test_a_fast_model_that_is_down_hands_the_utterance_to_hermes(client, hermes, front, answer):
    front.answers = [answer]
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        thread, result = _ask_in_background(client, headers, _completion("Hello"))
        assert json.loads(ws.receive_text())["text"] == "Hello"
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": "t1", "text": "Hi from Hermes."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": "t1"}))
        thread.join(10)
        ws.send_text("finish")
    assert result["response"].json()["choices"][0]["message"]["content"] == \
        api.local_live_agent.LOCAL_LIVE_FRONT_UNREACHABLE_REPLY + " Hi from Hermes."


# Agent mode on a read-back speech server: the plugin drives the turns, and
# the fast model answers them.

def _agent_on_read_back(ws, upstream):
    _ready(ws, upstream)
    _agent(ws)


def test_on_a_read_back_server_the_fast_model_answers_and_its_reply_is_read_back(client, hermes, server, front):
    front.answers = [[{"content": "<think>hmm</think>It's noon. "}, {"content": "Anything else you need today?"}]]
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        _heard(upstream, "What time is it?")
        done, seen = _next(ws, "response.done")
        _finish(ws)
    # No Hermes turn: the fast model's words, read back a sentence at a time.
    assert not any(frame["type"] == "conduit.turn" for frame in seen)
    assert upstream.spoken() == ["It's noon.", "Anything else you need today?"]
    assert done["response"]["status"] == "completed"
    assert "".join(frame["delta"] for frame in seen if frame["type"] == "response.output_audio_transcript.delta") == \
        "It's noon. Anything else you need today?"
    assert front.requests[0]["body"]["messages"][1:] == [{"role": "user", "content": "What time is it?"}]


def test_on_a_read_back_server_the_readiness_check_stays_the_phones_turn(client, hermes, server, front):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        # _ready asserts the check's marker reached the phone as a turn.
        _ready(ws, upstream, greeting="Hi.")
        _finish(ws)
    assert front.requests == []
    assert upstream.spoken() == ["Hi."]


def test_on_a_read_back_server_a_fast_model_tool_runs_on_the_phone(client, hermes, server, front):
    front.answers = [
        [{"content": "On it. "},
         {"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "start_job",
                                                                    "arguments": '{"instructions": "check mail"}'}}]}],
        [{"content": "Hermes is checking your mail."}],
    ]
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        _heard(upstream, "Check my mail")
        call, _ = _next(ws, "conduit.tool.call")
        assert call["name"] == "start_job"
        ws.send_text(json.dumps({"type": "conduit.tool.result", "call_id": call["call_id"],
                                 "output": '{"status":"started","job":"1"}'}))
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == ["On it.", "Hermes is checking your mail."]
    assert done["response"]["status"] == "completed"


@pytest.mark.parametrize("answer", [503, []])
def test_on_a_read_back_server_a_fast_model_that_is_down_hands_the_words_to_hermes(client, hermes, server, front, answer):
    front.answers = [answer]
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        _heard(upstream, "What's on my plate today?")
        turn, _ = _next(ws, "conduit.turn")
        assert turn["text"] == "What's on my plate today?"
        _say(ws, turn, "Two meetings.")
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == [api.local_live_agent.LOCAL_LIVE_FRONT_UNREACHABLE_REPLY, "Two meetings."]
    assert done["response"]["status"] == "completed"


def test_on_a_read_back_server_speech_over_the_fast_models_reply_stops_it(client, hermes, server, front):
    front.answers = [[{"content": "Once upon a time, there was a fox. "}], [{"content": "Okay."}]]
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        upstream.hold = True
        _heard(upstream, "Tell me a story")
        _next(ws, "response.created")
        upstream.push({"type": "input_audio_buffer.speech_started", "item_id": "item2"})
        done, _ = _next(ws, "response.done")
        assert done["response"]["status"] == "cancelled"
        upstream.hold = False
        _heard(upstream, "Stop")
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert {"type": "response.cancel"} in upstream.sent
    assert upstream.spoken() == ["Once upon a time, there was a fox.", "Okay."]
    # What was said stays in the fast model's conversation.
    assert front.requests[1]["body"]["messages"][1:] == [
        {"role": "user", "content": "Tell me a story"},
        {"role": "assistant", "content": "Once upon a time, there was a fox. "},
        {"role": "user", "content": "Stop"}]


def test_on_a_read_back_server_new_words_let_the_fast_model_go_with_its_fallback(client, hermes, server, front):
    # The first answer fails late: a fast model still at work on words the
    # user moved on from must never hand those old words to Hermes.
    front.answers = [{"delay": 1.0, "answer": 503}, [{"content": "Okay."}]]
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        _heard(upstream, "Tell me a story")
        # The first words reach the fast model before the new ones, so each
        # gets its own scripted answer however loaded the runner is.
        deadline = time.monotonic() + 10
        while not front.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        assert front.requests
        # New words, with no speech_started first.
        _heard(upstream, "Never mind")
        done, seen = _next(ws, "response.done")
        # Past the first answer's late failure, then everything the call got.
        time.sleep(1.5)
        ws.send_text("finish")
        with contextlib.suppress(Exception):
            while True:
                seen.append(json.loads(ws.receive_text()))
    assert not any(frame["type"] == "conduit.turn" for frame in seen)
    assert upstream.spoken() == ["Okay."]


def test_on_a_read_back_server_talking_over_the_fallback_lets_its_hermes_turn_go(client, hermes, server, front):
    front.answers = [503, [{"content": "Okay."}]]
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        upstream.hold = True
        _heard(upstream, "Tell me a story")
        turn, _ = _next(ws, "conduit.turn")
        _say(ws, turn, "Once upon a time, there was a fox. ", done=False)
        _next(ws, "response.created")
        upstream.push({"type": "input_audio_buffer.speech_started", "item_id": "item2"})
        done, _ = _next(ws, "response.done")
        assert done["response"]["status"] == "cancelled"
        upstream.hold = False
        _heard(upstream, "Stop")
        cancel, _ = _next(ws, "conduit.turn.cancel")
        assert cancel["turn_id"] == turn["turn_id"]
        # The words get their own answer.
        _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == [api.local_live_agent.LOCAL_LIVE_FRONT_UNREACHABLE_REPLY, "Okay."]


def test_on_a_read_back_server_words_over_an_open_phone_turn_let_it_go(client, hermes, server, front):
    front.answers = [[{"content": "It's noon."}]]
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        ws.send_text(json.dumps(LIVE_UPDATE))
        _next(ws, "session.updated")
        # The readiness check's turn is never answered.
        ws.send_text(json.dumps(_check("conduit-ready-1234")))
        ask, _ = _next(ws, "conduit.turn")
        _heard(upstream, "What time is it?")
        cancel, before = _next(ws, "conduit.turn.cancel")
        assert cancel["turn_id"] == ask["turn_id"]
        # The check's reply ended, cancelled, before the fast model's began.
        assert [frame["response"]["status"] for frame in before if frame["type"] == "response.done"] == ["cancelled"]
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert not any(frame["type"] == "conduit.turn" for frame in seen)
    assert upstream.spoken() == ["It's noon."]
    assert done["response"]["status"] == "completed"


def test_on_a_read_back_server_a_typed_turn_goes_to_the_fast_model(client, hermes, server, front):
    front.answers = [[{"content": "Your job found three new emails."}]]
    server.upstream = upstream = ReadBackUpstream()
    item = {"type": "conversation.item.create",
            "item": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "Job 1 finished: three new emails."}]}}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        ws.send_text(json.dumps(item))
        ws.send_text(json.dumps({"type": "response.create"}))
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert not any(frame["type"] == "conduit.turn" for frame in seen)
    assert upstream.spoken() == ["Your job found three new emails."]
    assert front.requests[0]["body"]["messages"][-1] == {"role": "user",
                                                         "content": "Job 1 finished: three new emails."}
    assert not any(frame["type"] == "conversation.item.create" for frame in upstream.sent)


def test_a_start_overtaken_while_it_stops_the_last_reply_opens_no_turn():
    # The second start's stop runs while the first one's still waits on the
    # call: only the second words get a turn.
    async def scenario():
        started = []

        class Call:
            agent = None
            turns = {}
            turn_lock = asyncio.Lock()

            async def start_turn(self, words):
                started.append(words)
                return types.SimpleNamespace(frames=asyncio.Queue())

            async def cancel_turn(self, turn):
                pass

        gate = asyncio.Event()
        told = []

        async def to_phone(frame):
            told.append(frame)
            if len(told) == 1:
                await gate.wait()

        async def fail(reason):
            pass

        relay = api.local_live_read_back._LocalLiveReadBack(Call(), to_phone, fail)
        relay.reply_open = True
        first = asyncio.ensure_future(relay._start("Tell me a story"))
        await asyncio.sleep(0)
        await relay._start("Never mind")
        gate.set()
        await first
        relay.close()
        return started

    assert asyncio.run(scenario()) == ["Never mind"]


def test_a_start_overtaken_by_a_stop_lets_the_phone_turn_it_took_go():
    # A start's stop takes the open phone turn, leaving it for start_turn to
    # let go; a bare stop (Interrupt) overtakes the start while it waits on
    # the call, so the start lets that turn go itself.
    async def scenario():
        started, cancelled = [], []

        class Call:
            agent = None
            turns = {}
            turn_lock = asyncio.Lock()

            async def start_turn(self, words):
                started.append(words)
                return types.SimpleNamespace(frames=asyncio.Queue())

            async def cancel_turn(self, turn):
                cancelled.append(turn)

        gate = asyncio.Event()
        told = []

        async def to_phone(frame):
            told.append(frame)
            if len(told) == 1:
                await gate.wait()

        async def fail(reason):
            pass

        relay = api.local_live_read_back._LocalLiveReadBack(Call(), to_phone, fail)
        old = types.SimpleNamespace(frames=asyncio.Queue())
        relay.turn = old
        relay.reply_open = True
        start = asyncio.ensure_future(relay._start("Never mind"))
        await asyncio.sleep(0)
        await relay._stop(cancel_turn=True)
        gate.set()
        await start
        relay.close()
        return started, cancelled, old

    started, cancelled, old = asyncio.run(scenario())
    assert started == []
    assert cancelled == [old]


def test_on_a_read_back_server_without_a_fast_model_hermes_answers(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        _heard(upstream, "Hello")
        turn, _ = _next(ws, "conduit.turn")
        _say(ws, turn, "Hi there.")
        _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == ["Hi there."]


def test_a_server_without_tool_support_is_asked_again_without_tools(client, hermes, front):
    front.answers = [400, [{"content": "Hello."}]]
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        body = client.post(f"{BASE}/local-live/v1/chat/completions", json=_completion("Hi"), headers=headers).json()
        ws.send_text("finish")
    assert body["choices"][0]["message"]["content"] == "Hello."
    assert "tools" in front.requests[0]["body"] and "tools" not in front.requests[1]["body"]


def test_an_engine_with_its_own_front_model_uses_the_calls_tools(client, hermes):
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    assert client.post(f"{BASE}/local-live/v1/tools/call", json={"name": "start_job"},
                       headers=headers).status_code == 409
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        listed = client.get(f"{BASE}/local-live/v1/tools", headers=headers).json()
        assert listed["in_call"] is True
        assert [tool["function"]["name"] for tool in listed["tools"]] == ["start_job", "list_jobs"]
        assert client.post(f"{BASE}/local-live/v1/tools/call", json={"name": "nope"},
                           headers=headers).status_code == 404
        result = {}

        def run():
            result["response"] = client.post(f"{BASE}/local-live/v1/tools/call",
                                             json={"name": "start_job", "arguments": {"instructions": "x"}},
                                             headers=headers)

        thread = threading.Thread(target=run)
        thread.start()
        call = json.loads(ws.receive_text())
        assert call["name"] == "start_job" and json.loads(call["arguments"]) == {"instructions": "x"}
        ws.send_text(json.dumps({"type": "conduit.tool.result", "call_id": call["call_id"], "output": "started"}))
        thread.join(10)
        ws.send_text("finish")
    assert result["response"].json() == {"output": "started"}
    assert client.get(f"{BASE}/local-live/v1/tools").status_code == 401


def test_an_answer_nobody_waits_for_is_handed_back_as_late(client, hermes):
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        ws.send_text(json.dumps({"type": "conduit.tool.result", "call_id": "ll9", "output": "x", "speak": True}))
        assert json.loads(ws.receive_text()) == {"type": "conduit.tool.late", "call_id": "ll9"}
        ws.send_text("finish")


def test_tool_calls_the_user_talked_over_get_stand_in_results():
    agent = api.local_live_agent._LocalLiveAgent("Be brief.", [])
    agent.history = [{"role": "user", "content": "a"},
                     {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}, {"id": "c2"}]},
                     {"role": "tool", "tool_call_id": "c1", "content": "done"},
                     {"role": "user", "content": "b"},
                     {"role": "tool", "tool_call_id": "c2", "content": "late"}]
    messages = agent.messages()
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool", "tool", "user"]
    assert messages[4]["tool_call_id"] == "c2" and "interrupted" in messages[4]["content"]


def test_history_stays_bounded_and_starts_with_the_user(monkeypatch):
    monkeypatch.setattr(api.local_live_agent, "LOCAL_LIVE_AGENT_MAX_HISTORY", 3)
    agent = api.local_live_agent._LocalLiveAgent("", [])
    agent._append({"role": "user", "content": "1"})
    agent._append({"role": "assistant", "content": "", "tool_calls": [{"id": "c"}]})
    agent._append({"role": "tool", "tool_call_id": "c", "content": "x"})
    agent._append({"role": "user", "content": "2"})
    assert agent.history == [{"role": "user", "content": "2"}]


def test_a_reconnect_mid_request_leaves_no_unanswered_user_message(monkeypatch):
    agent = api.local_live_agent._LocalLiveAgent("", [])

    async def stream(target, messages, tools):
        agent.close()  # the phone reconnected while the model was thinking
        yield "text", "too late"

    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", stream)

    async def run():
        return [piece async for piece in agent.reply(None, "Hello", ("http://box/v1", "m", "", None, {}))]

    assert asyncio.run(run()) == []
    assert agent.history == []


def test_thinking_is_never_spoken():
    think = api.local_live_agent._ThinkFilter()
    out = "".join(think.feed(piece) for piece in ["Hel", "lo <th", "ink>secret", " stuff</thi", "nk> there", "<"])
    assert out + think.flush() == "Hello  there<"


# --- Another profile, served by this dashboard (hermes-conduit#1336) ----------------
#
# Hermes 0.22.3+ sends ?profile=<another profile> to that profile's plugin host,
# which has no sockets and none of this process's calls; ?conduit_profile= keeps
# the request here, scoped to that profile.

def test_conduit_profile_status_and_key_are_that_profiles(client, hermes):
    body = client.get(f"{BASE}/local-live/status?conduit_profile=work").json()
    assert api.local_live.local_live_profile_for_key(body["api_key"]) == "work"
    new = client.post(f"{BASE}/local-live/key?conduit_profile=work").json()["api_key"]
    assert api.local_live.local_live_profile_for_key(new) == "work"
    assert api.local_live.local_live_profile_for_key(body["api_key"]) is None


def test_conduit_profile_call_takes_that_profiles_turns(client, hermes, server):
    headers = {"Authorization": f"Bearer {_key(hermes, 'work')}"}
    with client.websocket_connect(f"{BASE}/local-live/socket?conduit_profile=work") as ws:
        thread, result = _ask_in_background(client, headers, _completion("Turn on the lights"))
        assert json.loads(ws.receive_text())["text"] == "Turn on the lights"
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": "t1", "text": "Done."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": "t1"}))
        thread.join(10)
        ws.send_text("finish")
    assert result["response"].json()["choices"][0]["message"]["content"] == "Done."


def test_conduit_profile_is_refused_where_the_profile_turned_the_plugin_off(client, hermes, monkeypatch):
    dashboard = types.ModuleType("hermes_cli.web_server_dashboard")

    async def refused(name):
        assert name == api.core.PLUGIN_NAME
        return hermes.profile == "off"

    dashboard._plugin_api_request_refused = refused
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_dashboard", dashboard)
    assert client.get(f"{BASE}/local-live/status?conduit_profile=off").status_code == 404
    assert client.get(f"{BASE}/local-live/status?conduit_profile=work").status_code == 200
    with client.websocket_connect(f"{BASE}/speech-server/socket?conduit_profile=off") as ws:
        while (message := ws.receive())["type"] != "websocket.close":
            pass
    assert message["code"] == api.speech_server.SPEECH_SERVER_CLOSE_REFUSED


def test_a_failing_consent_check_closes_the_socket_as_retryable(client, hermes, monkeypatch):
    dashboard = types.ModuleType("hermes_cli.web_server_dashboard")

    async def failing(name):
        raise OSError("config.yaml unreadable")

    dashboard._plugin_api_request_refused = failing
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_dashboard", dashboard)
    response = client.get(f"{BASE}/local-live/status?conduit_profile=work")
    assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
    with client.websocket_connect(f"{BASE}/speech-server/socket?conduit_profile=work") as ws:
        while (message := ws.receive())["type"] != "websocket.close":
            pass
    assert message["code"] == api.speech_server.SPEECH_SERVER_CLOSE_FAILED


def test_conduit_profile_must_match_profile(client, hermes):
    response = client.get(f"{BASE}/local-live/status?profile=home&conduit_profile=work")
    assert response.status_code == 400
    assert response.headers["cache-control"] == "no-store"
    assert client.get(f"{BASE}/local-live/status?profile=work&conduit_profile=work").status_code == 200
    # A repeated conduit_profile naming two profiles is refused, as the forward check refuses it.
    assert client.get(f"{BASE}/local-live/status?conduit_profile=work&conduit_profile=home").status_code == 400
    assert client.get(f"{BASE}/local-live/status?conduit_profile=work&conduit_profile=work").status_code == 200


def test_conduit_profile_takes_a_desktop_ticket_only_for_its_own_profile(hermes, monkeypatch, tmp_path):
    monkeypatch.setattr(api.core, "_profile_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(api.core, "_plugin_refused_on", lambda name: asyncio.sleep(0, False))
    state = types.SimpleNamespace(native_http_principal={"profile_id": str(tmp_path / "work")})
    own = types.SimpleNamespace(query_params={"conduit_profile": "work"}, state=state)
    assert asyncio.run(api.core._conduit_route_profile(own, None)) == "work"
    for name, principal in (("home", state.native_http_principal), ("work", {})):
        conn = types.SimpleNamespace(query_params={"conduit_profile": name},
                                     state=types.SimpleNamespace(native_http_principal=principal))
        with pytest.raises(api.local_live.HTTPException) as refused:
            asyncio.run(api.core._conduit_route_profile(conn, None))
        assert refused.value.status_code == 403
    assert asyncio.run(api.core._conduit_route_profile(own, "work")) == "work"


def test_profile_takes_a_desktop_ticket_only_for_its_own_profile(monkeypatch, tmp_path):
    """?profile= is held as ?conduit_profile= is, whatever Hermes checked before the route."""
    monkeypatch.setattr(api.core, "_profile_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path / "work")

    def asked(profile, **state):
        conn = types.SimpleNamespace(query_params={}, state=types.SimpleNamespace(**state))
        return asyncio.run(api.core._conduit_route_profile(conn, profile))

    work, home = ({"profile_id": str(tmp_path / name)} for name in ("work", "home"))
    # Its own profile, by name, as the one it's in, or left out.
    for profile in ("work", " work ", "current", "", None):
        assert asked(profile, native_http_principal=work) == profile
    # Another one, or a ticket that names no home it could match.
    for profile, principal in (("home", work), ("work", home), ("current", home), ("work", {}), ("work", None)):
        with pytest.raises(api.local_live.HTTPException) as refused:
            asked(profile, native_http_principal=principal)
        assert refused.value.status_code == 403
        assert refused.value.detail == api.core.CONDUIT_PROFILE_TICKET_REASON
    # The dashboard's owner names any.
    for profile in ("home", "work", "current", None):
        assert asked(profile) == profile


def test_a_native_ticket_profile_scope_applies_to_websocket_routes(client, monkeypatch, tmp_path):
    monkeypatch.setattr(api.core, "_profile_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: str(tmp_path / "work"))
    monkeypatch.setattr(api.terminals, "_why_not", lambda profile: (403, f"reached {profile}"))
    with client.websocket_connect(f"{BASE}/terminals/socket?profile=home") as ws:
        refused = ws.receive()
    assert refused["type"] == "websocket.close"
    assert refused["code"] == api.terminals.CLOSE_REFUSED
    assert api.core.CONDUIT_PROFILE_TICKET_REASON in refused["reason"]
    with client.websocket_connect(f"{BASE}/terminals/socket?profile=work") as ws:
        reached = ws.receive()
    assert reached["reason"] == "reached work"
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: None)
    with client.websocket_connect(f"{BASE}/terminals/socket?profile=home") as ws:
        owner = ws.receive()
    assert owner["reason"] == "reached home"


def test_dashboard_profiles_is_a_capability():
    assert "dashboard-profiles" in api.capabilities.ROUTE_CAPABILITIES


def test_in_a_plugin_host_local_live_says_so(hermes, monkeypatch):
    monkeypatch.delitem(sys.modules, "hermes_cli.web_server", raising=False)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_host_child", types.ModuleType("hermes_cli.plugin_host_child"))
    api.local_live._local_live_auth_state.update(ready=False, started=False)
    api.local_live._local_live_start_auth()
    assert api.local_live._local_live_auth_state["reason"] == api.local_live.LOCAL_LIVE_PLUGIN_HOST_REASON


@pytest.mark.parametrize("method,route", [
    ("get", "/local-live/status"), ("post", "/local-live/key"), ("post", "/watch-tools/grant"),
    ("post", "/watch-tools/memory-off"),
    ("post", "/watch-tools/revoke"), ("get", "/watch-audio/status"), ("post", "/sessions/takeover"),
    ("get", "/sessions/desktop-views"), ("get", "/sessions/usage"), ("get", "/predict"), ("post", "/predict"),
    ("post", "/rooms/drafts"), ("get", "/rooms/setup"), ("post", "/rooms/setup"),
])
def test_every_dashboard_route_takes_conduit_profile(client, hermes, method, route):
    # Each route that needs this process reads ?conduit_profile=, so a
    # mismatch with ?profile= is refused before anything else runs.
    response = getattr(client, method)(f"{BASE}{route}?profile=home&conduit_profile=work",
                                       **({"json": {}} if method == "post" else {}))
    assert response.status_code == 400
    assert response.json()["detail"] == "profile and conduit_profile name different profiles"


# --- The plugin runs the turns (voice.speech_server.drive_turns) ---------------

SAY = api.speech_server.SPEECH_SERVER_SAY_INSTRUCTIONS


def _drive(hermes, **more):
    hermes.config["voice"]["speech_server"].update({"drive_turns": True, **more})


def test_a_driven_server_gets_automatic_responses_off_from_the_first_update(client, hermes, server):
    # A hosted model never refuses automatic responses, so nothing waits for
    # a refusal: the call's first session.update already has them off, and
    # tells the server it is the voice.
    _drive(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream, greeting="Hi, I'm listening.")
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Turn on the lights"})
        turn, _ = _next(ws, "conduit.turn")
        assert turn["text"] == "Turn on the lights"
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"],
                                 "text": "Done, the lights are on in the kitchen."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
        _next(ws, "response.done")
        _finish(ws)
    updates = [frame for frame in upstream.sent if frame["type"] == "session.update"]
    assert len(updates) == 1
    session = updates[0]["session"]
    assert session["audio"]["input"]["turn_detection"] == {"type": "server_vad", "create_response": False,
                                                           "interrupt_response": False}
    assert session["instructions"] == SAY
    assert "transcription" not in session["audio"]["input"]
    assert upstream.spoken() == ["Hi, I'm listening.", "Done, the lights are on in the kitchen."]
    assert all(frame["response"]["instructions"] == SAY and frame["response"]["conversation"] == "none"
               for frame in upstream.creates())


def test_a_driven_server_is_asked_for_transcripts_with_the_model_named(client, hermes, server):
    _drive(hermes, transcription_model="gpt-4o-transcribe")
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        _finish(ws)
    update = next(frame for frame in upstream.sent if frame["type"] == "session.update")
    assert update["session"]["audio"]["input"]["transcription"] == {"model": "gpt-4o-transcribe"}


def test_a_response_a_driven_server_starts_by_itself_is_cancelled_and_never_heard(client, hermes, server):
    # A server that doesn't honour create_response false answers the user
    # with its own model: that reply is cancelled, nothing of it reaches the
    # call, and Hermes' sentence is said once it has ended.
    _drive(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.push({"type": "response.created", "response": {"id": "own1", "status": "in_progress"}})
        upstream.push({"type": "response.output_audio_transcript.delta", "response_id": "own1", "delta": "Sure, I can"})
        upstream.push({"type": "response.output_audio.delta", "response_id": "own1", "delta": PCM})
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "What time is it"})
        turn, seen = _next(ws, "conduit.turn")
        assert [frame["type"] for frame in seen] == ["conversation.item.input_audio_transcription.completed", "conduit.turn"]
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"],
                                 "text": "It is a quarter past nine in the evening."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
        _wait_for(lambda: {"type": "response.cancel"} in upstream.sent)
        # Its sentence waits for the server's own response to end.
        assert upstream.creates() == []
        upstream.push({"type": "response.done", "response": {"id": "own1", "status": "cancelled"}})
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == ["It is a quarter past nine in the evening."]
    assert "".join(frame["delta"] for frame in seen if frame["type"] == "response.output_audio_transcript.delta") == \
        "It is a quarter past nine in the evening."
    assert done["response"]["status"] == "completed"


def test_a_driven_servers_own_response_that_beat_a_sentence_is_cancelled_and_the_sentence_said_after(client, hermes, server):
    # The server's own response started while the sentence was on its way:
    # the server answers the sentence with busy, which tells the two apart.
    _drive(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.unstarted = True
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "What time is it"})
        turn, _ = _next(ws, "conduit.turn")
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"],
                                 "text": "It is a quarter past nine in the evening."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
        _wait_for(lambda: len(upstream.creates()) == 1)
        upstream.unstarted = False
        upstream.push({"type": "response.created", "response": {"id": "own1", "status": "in_progress"}})
        upstream.push({"type": "error", "error": {"code": "conversation_already_has_active_response"}})
        _wait_for(lambda: {"type": "response.cancel"} in upstream.sent)
        upstream.push({"type": "response.output_audio.delta", "response_id": "own1", "delta": PCM})
        upstream.push({"type": "response.done", "response": {"id": "own1", "status": "cancelled"}})
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert upstream.spoken() == ["It is a quarter past nine in the evening."] * 2
    assert [frame["type"] for frame in seen].count("response.output_audio.delta") == 1
    assert done["response"]["status"] == "completed"


def test_a_driven_server_that_answers_instead_of_reading_ends_the_call(client, hermes, server):
    _drive(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False, says="I am sorry, I cannot help with that request today.")
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Tell me a story"})
        turn, _ = _next(ws, "conduit.turn")
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"],
                                 "text": "Once upon a time, there was a small red fox. It lived at the edge of a quiet wood. "}))
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                ws.receive_text()
    assert closed.value.code == api.speech_server.SPEECH_SERVER_CLOSE_REFUSED
    assert closed.value.reason == api.local_live_read_back.LOCAL_LIVE_NOT_READ_BACK


def test_classics_speak_socket_tells_a_driven_server_to_read_its_words_aloud(client, hermes, server):
    _drive(hermes)
    update = {"type": "session.update", "session": {"type": "realtime", "audio": {"input": {
        "turn_detection": {"type": "server_vad", "create_response": False}}}}}
    with client.websocket_connect(f"{BASE}/local-live/socket?mode=speak") as ws:
        ws.send_text(json.dumps(update))
        ws.send_text(json.dumps({"type": "response.create"}))
        ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": PCM}))
        ws.send_text("finish")
        with contextlib.suppress(Exception):
            while True:
                ws.receive_text()
    sent = [json.loads(frame) for frame in server.upstream.sent if frame != "finish"]
    assert sent[0]["session"]["instructions"] == SAY
    assert sent[0]["session"]["audio"] == update["session"]["audio"]
    assert sent[1] == {"type": "response.create", "response": {"instructions": SAY}}
    assert sent[2] == {"type": "input_audio_buffer.append", "audio": PCM}


def test_the_set_voice_goes_on_every_session_driven_or_not(client, hermes, server):
    # Left to itself, the server still gets the profile's voice; the frame
    # is otherwise what Conduit sent, and a response.create is untouched.
    hermes.config["voice"]["speech_server"]["voice"] = "marin"
    update = {"type": "session.update", "session": {"type": "realtime", "audio": {"input": {
        "turn_detection": {"type": "server_vad", "create_response": False}}}}}
    with client.websocket_connect(f"{BASE}/local-live/socket?mode=speak") as ws:
        ws.send_text(json.dumps(update))
        ws.send_text(json.dumps({"type": "response.create"}))
        ws.send_text("finish")
        with contextlib.suppress(Exception):
            while True:
                ws.receive_text()
    sent = [json.loads(frame) for frame in server.upstream.sent if frame != "finish"]
    assert sent[0]["session"]["audio"]["output"] == {"voice": "marin"}
    assert "instructions" not in sent[0]["session"]
    assert sent[1] == {"type": "response.create"}

    # A server that refuses automatic responses: the first update and the
    # one the plugin sends when it takes the turns over both name the voice.
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        _finish(ws)
    sessions = [frame["session"] for frame in upstream.sent if frame["type"] == "session.update"]
    assert len(sessions) == 2
    assert all(s["audio"]["output"]["voice"] == "marin" and "instructions" not in s for s in sessions)

    _drive(hermes, voice="cedar")
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        _finish(ws)
    session = next(frame for frame in upstream.sent if frame["type"] == "session.update")["session"]
    assert session["audio"]["output"]["voice"] == "cedar" and session["instructions"] == SAY


def test_a_voice_the_frame_names_or_a_beta_session_keeps_its_shape():
    setup = api.speech_server.SpeechServerSetup("marin")
    named = {"type": "session.update", "session": {"audio": {"output": {"voice": "ash"}}}}
    assert setup.update(named)["session"]["audio"]["output"]["voice"] == "ash"
    assert setup.update({"type": "session.update", "session": {"modalities": ["audio"]}})["session"]["voice"] == "marin"
    assert api.speech_server.speech_server_drive({"voice": "two words"}) is None


def test_without_the_setting_a_socket_s_frames_go_on_unchanged(client, hermes, server):
    with client.websocket_connect(f"{BASE}/local-live/socket?mode=speak") as ws:
        ws.send_text(json.dumps({"type": "response.create"}))
        ws.send_text("finish")
        with contextlib.suppress(Exception):
            while True:
                ws.receive_text()
    assert server.upstream.sent[0] == json.dumps({"type": "response.create"})


def test_status_says_when_the_server_answered_a_call_by_itself(client, hermes, server):
    # A response ended with the model address never asked: the server has a
    # model of its own, and Hermes got no turn.
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    assert client.get(f"{BASE}/local-live/status").json()["answers_alone"] is False
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        ws.send_text(json.dumps(LIVE_UPDATE))
        _next(ws, "session.updated")
        upstream.push({"type": "response.created", "response": {"id": "own1"}})
        upstream.push({"type": "response.done", "response": {"id": "own1", "status": "completed"}})
        _next(ws, "response.done")
        _finish(ws)
    status = client.get(f"{BASE}/local-live/status").json()
    assert status["answers_alone"] is True and status["speech_server"]["drive_turns"] is False
    # Once the plugin runs the turns, it no longer does.
    _drive(hermes)
    status = client.get(f"{BASE}/local-live/status").json()
    assert status["answers_alone"] is False and status["speech_server"]["drive_turns"] is True


def test_a_server_that_asks_the_model_address_isnt_one_that_answers_by_itself(client, hermes, server):
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    api.local_live._local_live_answered_alone["default"] = 1.0
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        ws.send_text(json.dumps(LIVE_UPDATE))
        _next(ws, "session.updated")
        api.local_live._local_live_last_request[api.local_live._local_live_profile_key(None)] = time.time() + 1
        upstream.push({"type": "response.done", "response": {"id": "r1", "status": "completed"}})
        _next(ws, "response.done")
        _finish(ws)
    assert client.get(f"{BASE}/local-live/status").json()["answers_alone"] is False


@pytest.mark.parametrize("value,drives", [(True, True), ("true", True), ("On", True), ("yes", True),
                                          (False, False), ("false", False), ("", False), (None, False), (1, False)])
def test_drive_turns_reads_a_switch_however_it_was_saved(value, drives):
    assert api.speech_server.speech_server_drives({"drive_turns": value}) is drives


def test_a_transcription_model_name_with_control_characters_is_ignored():
    assert api.speech_server.speech_server_transcription_model({"transcription_model": " whisper-1 "}) == "whisper-1"
    assert api.speech_server.speech_server_transcription_model({"transcription_model": "a\nb"}) == ""
    assert api.speech_server.speech_server_transcription_model({"transcription_model": 5}) == ""


def test_once_a_driven_server_echoes_the_mark_its_own_response_is_never_heard_over_a_waiting_sentence(client, hermes, server):
    # The server echoes each sentence's mark on the response it starts for
    # it, so one that starts without the mark while a sentence waits is the
    # server's own: its audio stays here from the first frame.
    _drive(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    upstream.echo = True
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream, greeting="Hi, I'm listening.")
        upstream.unstarted = True
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "What time is it"})
        turn, _ = _next(ws, "conduit.turn")
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn["turn_id"],
                                 "text": "It is a quarter past nine in the evening."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
        _wait_for(lambda: len(upstream.creates()) == 2)
        upstream.unstarted = False
        upstream.push({"type": "response.created", "response": {"id": "own1", "status": "in_progress", "metadata": None}})
        upstream.push({"type": "response.output_audio_transcript.delta", "response_id": "own1", "delta": "Sure, it's"})
        upstream.push({"type": "response.output_audio.delta", "response_id": "own1", "delta": PCM})
        _wait_for(lambda: {"type": "response.cancel"} in upstream.sent)
        upstream.push({"type": "response.done", "response": {"id": "own1", "status": "cancelled"}})
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert upstream.creates()[0]["response"]["metadata"] == {"conduit": "say"}
    assert "".join(frame["delta"] for frame in seen if frame["type"] == "response.output_audio_transcript.delta") == \
        "It is a quarter past nine in the evening."
    assert [frame["type"] for frame in seen].count("response.output_audio.delta") == 1
    assert done["response"]["status"] == "completed"


def test_a_driven_server_that_refuses_the_mark_gets_its_sentences_without_it(client, hermes, server):
    _drive(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    upstream.refuses_metadata = True
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        seen = _ready(ws, upstream, greeting="Hi, I'm listening.")
        _finish(ws)
    assert upstream.spoken() == ["Hi, I'm listening."] * 2
    assert "metadata" in upstream.creates()[0]["response"] and "metadata" not in upstream.creates()[1]["response"]
    assert [frame["type"] for frame in seen].count("response.output_audio.delta") == 1


# --- The server's own model answers (voice.speech_server.own_model) ------------


def _own_model(hermes, **more):
    hermes.config["voice"]["speech_server"].update({"own_model": True, **more})


def _own_ready(ws, upstream, greeting=None):
    """An agent call's start, as the phone sends it: the agent's setup, the
    session.update, then the readiness check."""
    _agent(ws)
    ws.send_text(json.dumps(LIVE_UPDATE))
    _next(ws, "session.updated")
    ws.send_text(json.dumps(_check("conduit-ready-1234")))
    ask, _ = _next(ws, "conduit.turn")
    if greeting:
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": ask["turn_id"], "text": greeting}))
    ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": ask["turn_id"]}))
    _, seen = _next(ws, "response.done")
    return seen


def _function_call(upstream, call_id="call_1", name="start_job", arguments='{"instructions": "Check my email"}'):
    upstream.push({"type": "response.created", "response": {"id": "fc"}})
    upstream.push({"type": "response.output_item.added", "item": {"type": "function_call", "call_id": call_id, "name": name}})
    upstream.push({"type": "response.function_call_arguments.delta", "call_id": call_id, "delta": arguments})
    upstream.push({"type": "response.function_call_arguments.done", "call_id": call_id, "name": name, "arguments": arguments})
    item = {"type": "function_call", "call_id": call_id, "name": name, "arguments": arguments}
    upstream.push({"type": "response.output_item.done", "item": item})
    upstream.push({"type": "response.done", "response": {"id": "fc", "status": "completed", "output": [item]}})


def test_an_agent_call_is_answered_by_the_servers_own_model_with_the_calls_instructions_and_tools(client, hermes, server):
    _own_model(hermes, voice="marin", transcription_model="gpt-4o-mini-transcribe")
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        seen = _own_ready(ws, upstream, greeting="Hi, I'm listening.")
        # The greeting is the server's to read aloud, and the call hears it.
        assert "response.output_audio.delta" in [frame["type"] for frame in seen]
        # What the server says and hears goes to the call as it is.
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Check my email"})
        heard, _ = _next(ws, "conversation.item.input_audio_transcription.completed")
        assert heard["transcript"] == "Check my email"
        # Its function call runs on the phone, once, and the call never
        # sees the server's own events for it.
        _function_call(upstream)
        call, seen = _next(ws, "conduit.tool.call")
        assert call == {"type": "conduit.tool.call", "call_id": "call_1", "name": "start_job",
                        "arguments": '{"instructions": "Check my email"}'}
        assert not [frame for frame in seen if "function_call" in json.dumps(frame) and frame["type"] != "response.done"
                    and frame["type"] != "conduit.tool.call"]
        ws.send_text(json.dumps({"type": "conduit.tool.result", "call_id": "call_1",
                                 "output": '{"status": "started"}', "speak": True}))
        # The answer goes back as the call's output, and the server is asked to speak.
        _wait_for(lambda: upstream.sent[-1] == {"type": "response.create"})
        # A note is context the model keeps.
        ws.send_text(json.dumps({"type": "conduit.agent.note", "text": "Typed in the chat: thanks"}))
        _wait_for(lambda: upstream.sent[-1].get("item", {}).get("role") == "user")
        _finish(ws)
    updates = [frame for frame in upstream.sent if frame["type"] == "session.update"]
    assert len(updates) == 1
    session = updates[0]["session"]
    assert session["instructions"] == "You are Hermes' voice."
    assert [tool["name"] for tool in session["tools"]] == ["start_job", "list_jobs"]
    assert all(tool["type"] == "function" and "function" not in tool for tool in session["tools"])
    assert session["tool_choice"] == "auto"
    assert session["audio"]["input"]["turn_detection"] == LIVE_UPDATE["session"]["audio"]["input"]["turn_detection"]
    assert session["audio"]["output"]["voice"] == "marin"
    assert session["audio"]["input"]["transcription"] == {"model": "gpt-4o-mini-transcribe"}
    greeting = next(frame for frame in upstream.sent if frame["type"] == "response.create")
    assert greeting["response"]["instructions"] == SAY and greeting["response"]["conversation"] == "none"
    assert greeting["response"]["tool_choice"] == "none"
    assert api.local_live_read_back._local_live_item_words(greeting["response"]["input"][0]) == "Hi, I'm listening."
    outputs = [frame["item"] for frame in upstream.sent if frame.get("item", {}).get("type") == "function_call_output"]
    assert outputs == [{"type": "function_call_output", "call_id": "call_1", "output": '{"status": "started"}'}]
    assert [frame for frame in upstream.sent if frame == {"type": "response.create"}] == [{"type": "response.create"}]
    assert upstream.sent[-1]["item"]["content"] == [{"type": "input_text", "text": "Typed in the chat: thanks"}]
    # Answering by itself is the point here: Settings has nothing to warn of.
    status = client.get(f"{BASE}/local-live/status").json()
    assert status["answers_alone"] is False and status["speech_server"]["own_model"] is True


@pytest.mark.parametrize("bind_at_setup", [True, False])
def test_own_model_socket_follows_only_its_bound_canvas_chat(client, hermes, server, tmp_path, bind_at_setup):
    _own_model(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    cs = api.core._plugin_package_module("canvas_store")
    store = cs.CanvasStore(tmp_path / "work")
    other = cs.CanvasStore(tmp_path / "default")
    foreign = other.open_canvas("Elsewhere", session_id="chat")["id"]
    shared = store.open_canvas("Shared", session_id="original")["id"]
    store.commit(shared, [], actor="hermes", session_id="chat", summary="Before the call")

    def notes():
        return [api.local_live_read_back._local_live_item_words(frame["item"]) for frame in upstream.sent
                if frame.get("item", {}).get("role") == "user"]

    with client.websocket_connect(f"{BASE}/local-live/socket?profile=work") as ws:
        _agent(ws)
        bind = json.dumps({"type": "conduit.canvas.bind", "session_id": "chat"})
        if bind_at_setup:
            ws.send_text(bind)
        ws.send_text(json.dumps(LIVE_UPDATE))
        _next(ws, "session.updated")
        if not bind_at_setup:
            ws.send_text(bind)
        # Another chat opened in the UI cannot retarget this call. A normal
        # note after the bind confirms the relay has processed both frames.
        ws.send_text(json.dumps({"type": "conduit.canvas.bind", "session_id": "original"}))
        ws.send_text(json.dumps({"type": "conduit.agent.note", "text": "Ready"}))
        _wait_for(lambda: notes() == ["Ready"])
        other.commit(foreign, [], actor="hermes", session_id="chat", summary="Wrong profile")
        store.commit(shared, [], actor="hermes", session_id="original", summary="Other chat")
        store.commit(shared, [], actor="live", session_id="chat", summary="Own edit")
        first = store.commit(shared, [], actor="hermes", session_id="chat", summary="First")
        # Even a repeated event for this revision is delivered just once.
        events, _ = cs.read_events_since(store.home, 0)
        cs._emit(events[-1])
        created = store.open_canvas("Created mid-call", session_id="chat")["id"]
        second = store.commit(created, [], actor="hermes", session_id="chat", summary="Second")
        _wait_for(lambda: any(second["digest"] in text for text in notes()))
        _finish(ws)
    assert notes() == ["Ready", f"{first['digest']} canvas_id={shared}", f"{second['digest']} canvas_id={created}"]
    assert not upstream.creates()


def test_canvas_note_cannot_split_a_front_model_tool_from_its_result(monkeypatch):
    async def stream(target, messages, tools):
        if len(messages) == 2:
            yield "tool_call", {"index": 0, "id": "tool", "name": "start_job", "arguments": "{}"}
        else:
            yield "text", "Started"

    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", stream)

    async def run():
        call = api.local_live._LocalLiveCall(None, "")
        agent = call.agent = api.local_live_agent._LocalLiveAgent("", [])
        sent = asyncio.Event()

        async def send(frame):
            sent.set()
            return True

        async def reply():
            return [item async for item in agent.reply(call, "Start it", ("", "", "", None, {}))]

        call.send = send
        task = asyncio.create_task(reply())
        await asyncio.wait_for(sent.wait(), 2)
        assert agent.resolve("ll1", "actual result")
        # The result has arrived but run_tool hasn't resumed yet.
        await asyncio.wait_for(call._canvas_agent_note("revision note"), 2)
        assert await task == ["Started"]
        assert [m["content"] for m in agent.messages()[-3:]] == ["actual result", "Started", "revision note"]
        call.close()

    asyncio.run(run())


def test_cancelled_tool_send_does_not_block_future_canvas_notes():
    async def run():
        call = api.local_live._LocalLiveCall(None, "")
        agent = call.agent = api.local_live_agent._LocalLiveAgent("", [])
        sending = asyncio.Event()

        async def send(frame):
            sending.set()
            await asyncio.Future()

        call.send = send
        task = asyncio.create_task(agent.run_tool(call, "start_job", "{}"))
        await asyncio.wait_for(sending.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not agent.waiters
        await asyncio.wait_for(call._canvas_agent_note("after cancellation"), 2)
        assert agent.history[-1]["content"] == "after cancellation"
        call.close()

    asyncio.run(run())


def test_an_own_model_server_that_names_each_reply_frame_twice_is_heard_and_captioned_once(client, hermes, server):
    # Issue 2783: the server sends each frame under OpenAI's beta name and the
    # GA's; the call plays and captions what reaches it, so only one goes on.
    _own_model(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _own_ready(ws, upstream)
        upstream.push({"type": "response.created", "response": {"id": "talk"}})
        for kind, payload in (("audio_transcript.delta", {"delta": "Hello"}), ("audio.delta", {"delta": PCM}),
                              ("audio_transcript.done", {"transcript": "Hello"}), ("audio.done", {})):
            upstream.push({"type": f"response.{kind}", "response_id": "talk", **payload})
            upstream.push({"type": f"response.output_{kind}", "response_id": "talk", **payload})
        upstream.push({"type": "response.done", "response": {"id": "talk", "status": "completed", "output": []}})
        while True:
            done, seen = _next(ws, "response.done")
            if done["response"]["id"] == "talk":
                break
        _finish(ws)
    kinds = [frame["type"] for frame in seen if frame["type"] != "response.created"]
    assert kinds == ["response.audio_transcript.delta", "response.audio.delta",
                     "response.audio_transcript.done", "response.audio.done", "response.done"]


@pytest.mark.parametrize("own_model", [False, True])
def test_a_server_frame_nested_past_the_parsers_depth_is_passed_on_not_the_calls_end(client, hermes, server, own_model):
    # The read-back and the own model read the frames they care about; one
    # too deep to parse goes on as it came, and the call carries on (#902).
    if own_model:
        _own_model(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=not own_model)
    deep = '{"type":"response.done","x":' + "[" * 100000 + "]" * 100000 + "}"
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _own_ready(ws, upstream) if own_model else _ready(ws, upstream)
        upstream.events.put(deep)
        upstream.push({"type": "conversation.item.created", "item": {"id": "after"}})
        frames = []
        while True:
            text = ws.receive_text()
            frames.append(text)
            if '"after"' in text:
                break
        _finish(ws)
    assert deep in frames


@pytest.mark.parametrize("kind", ["session.update", "conduit.turn.delta"])
@pytest.mark.parametrize("own_model", [False, True])
def test_a_client_frame_nested_past_the_parsers_depth_reaches_the_server_as_it_came(client, hermes, server, own_model, kind):
    # The read-back's from_client, the own model's frame reader and its turn
    # frames' intercept take a client frame too deep to parse as unreadable:
    # it goes on, the call carries on (notifier 903).
    if own_model:
        _own_model(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=not own_model)
    deep = '{"type":"' + kind + '","session":' + "[" * 100000 + "]" * 100000 + "}"
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _own_ready(ws, upstream) if own_model else _ready(ws, upstream)
        ws.send_text(deep)
        ws.send_text(json.dumps({"type": "input_audio_buffer.commit"}))
        _wait_for(lambda: {"type": "input_audio_buffer.commit"} in upstream.sent)
        _finish(ws)
    assert deep in upstream.sent
    assert upstream.sent.index(deep) < upstream.sent.index({"type": "input_audio_buffer.commit"})


def test_a_tools_answer_waits_for_the_servers_response_to_end(client, hermes, server):
    _own_model(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _own_ready(ws, upstream)
        _function_call(upstream)
        _next(ws, "conduit.tool.call")
        # The user spoke meanwhile, and the server is answering that.
        upstream.push({"type": "response.created", "response": {"id": "talk"}})
        while _next(ws, "response.created")[0]["response"]["id"] != "talk":
            pass
        ws.send_text(json.dumps({"type": "conduit.tool.result", "call_id": "call_1", "output": "{}", "speak": False}))
        _wait_for(lambda: upstream.sent[-1].get("item", {}).get("type") == "function_call_output")
        time.sleep(0.1)
        assert {"type": "response.create"} not in upstream.sent
        upstream.push({"type": "response.done", "response": {"id": "talk", "status": "completed"}})
        _wait_for(lambda: upstream.sent[-1] == {"type": "response.create"})
        _finish(ws)


def test_a_refused_ask_for_the_tools_reply_is_made_again_when_the_server_is_free(client, hermes, server):
    # The server had started answering new speech before the relay knew.
    _own_model(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _own_ready(ws, upstream)
        _function_call(upstream)
        _next(ws, "conduit.tool.call")
        upstream.busy = 1
        ws.send_text(json.dumps({"type": "conduit.tool.result", "call_id": "call_1", "output": "{}", "speak": False}))
        # Refused as busy, then asked again once that response ended.
        _wait_for(lambda: upstream.sent.count({"type": "response.create"}) == 2)
        # A setup sent again with no tools takes them away.
        ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "No tools now.", "tools": []}))
        _wait_for(lambda: upstream.sent[-1].get("type") == "session.update")
        assert upstream.sent[-1]["session"]["tools"] == [] and upstream.sent[-1]["session"]["tool_choice"] == "none"
        _finish(ws)


def test_a_refusal_that_follows_the_servers_own_response_start_still_has_the_reply_asked_again(client, hermes, server):
    _own_model(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _own_ready(ws, upstream)
        _function_call(upstream)
        _next(ws, "conduit.tool.call")
        upstream.busy, upstream.busy_created_first = 1, True
        ws.send_text(json.dumps({"type": "conduit.tool.result", "call_id": "call_1", "output": "{}", "speak": False}))
        _wait_for(lambda: upstream.sent.count({"type": "response.create"}) == 2)
        _finish(ws)


def test_an_error_that_is_not_the_busy_one_has_the_tools_reply_asked_for_once(client, hermes, server):
    _own_model(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _own_ready(ws, upstream)
        _function_call(upstream)
        _next(ws, "conduit.tool.call")
        # The ask is taken, and its response hasn't started when another
        # frame is refused.
        upstream.unstarted = True
        ws.send_text(json.dumps({"type": "conduit.tool.result", "call_id": "call_1", "output": "{}", "speak": False}))
        _wait_for(lambda: upstream.sent[-1] == {"type": "response.create"})
        upstream.push({"type": "error", "error": {"code": "invalid_value"}})
        while _next(ws, "error")[0]["error"].get("code") != "invalid_value":
            pass
        upstream.push({"type": "response.created", "response": {"id": "spoken"}})
        upstream.push({"type": "response.done", "response": {"id": "spoken", "status": "completed"}})
        while _next(ws, "response.done")[0]["response"]["id"] != "spoken":
            pass
        time.sleep(0.1)
        assert upstream.sent.count({"type": "response.create"}) == 1
        _finish(ws)


def test_a_greeting_refused_by_a_busy_server_is_read_when_it_is_free(client, hermes, server):
    _own_model(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    upstream.busy = 1
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _own_ready(ws, upstream, greeting="Hi, I'm listening.")
        _wait_for(lambda: len([frame for frame in upstream.sent if frame["type"] == "response.create"]) == 2)
        _next(ws, "response.output_audio.delta")
        _finish(ws)
    first, second = [frame for frame in upstream.sent if frame["type"] == "response.create"]
    assert first == second and first["response"]["conversation"] == "none"


def test_an_agent_setup_that_comes_after_the_session_update_still_hands_the_call_to_the_server(client, hermes, server):
    # An older Conduit sends the session.update first.
    _own_model(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        ws.send_text(json.dumps(LIVE_UPDATE))
        _agent(ws)
        _wait_for(lambda: len([frame for frame in upstream.sent if frame["type"] == "session.update"]) == 2)
        _finish(ws)
    first, second = [frame["session"] for frame in upstream.sent if frame["type"] == "session.update"]
    assert first["instructions"] == SAY and first["audio"]["input"]["turn_detection"]["create_response"] is False
    assert second["instructions"] == "You are Hermes' voice."
    assert second["audio"]["input"]["turn_detection"]["create_response"] is True


def test_a_call_with_no_agent_keeps_hermes_turns_on_a_server_with_its_own_model(client, hermes, server):
    # Classic's hands-free option and the Watch bring no instructions or
    # tools: the plugin runs their turns, as with drive_turns.
    _own_model(hermes)
    server.upstream = upstream = ReadBackUpstream(refuses=False)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _ready(ws, upstream)
        upstream.push({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Turn on the lights"})
        turn, _ = _next(ws, "conduit.turn")
        assert turn["text"] == "Turn on the lights"
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn["turn_id"]}))
        _finish(ws)
    session = next(frame for frame in upstream.sent if frame["type"] == "session.update")["session"]
    assert session["instructions"] == SAY and "tools" not in session
    assert session["audio"]["input"]["turn_detection"]["create_response"] is False
    assert isinstance(api.speech_server.speech_server_drive({"own_model": "yes"}), api.speech_server.SpeechServerOwnModel)
    assert api.speech_server.speech_server_own_model({"own_model": 1}) is False


def test_a_speak_sockets_item_too_deep_to_parse_notes_no_words_and_goes_on():
    # notifier 910 (#907 leftovers): on a speak socket, a conversation.item.create
    # nested past the parser's depth skips the words note (notifier 903)
    # instead of ending the relay; the next item is noted as before.
    call = api.local_live._LocalLiveCall(None, "default", speaks=True)
    deep = '{"type":"conversation.item.create","item":' + "[" * 100000 + "]" * 100000 + "}"
    assert asyncio.run(call.intercept(deep)) is False
    assert list(call.to_read) == []
    item = {"type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Read  this"}]}}
    assert asyncio.run(call.intercept(json.dumps(item))) is False
    assert list(call.to_read) == ["Read this"]


# An unfinished fast-model reply is a failure, never a finished short one,
# and never handed to Hermes once something was said or done (notifier 1291).

def _front_line(delta=None, reason=None):
    return b"data: " + json.dumps({"choices": [{"delta": delta or {}, "finish_reason": reason}]}).encode() + b"\n\n"


class _FrontResponse:
    headers = {"Content-Type": "text/event-stream"}

    def __init__(self, lines, body=b""):
        self.lines = iter(lines)
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self, _limit):
        return self.body

    def readline(self, _limit):
        value = next(self.lines, b"")
        if isinstance(value, Exception):
            raise value
        return value


def _front_items(monkeypatch, response):
    opener = types.SimpleNamespace(open=lambda *_a, **_k: response)
    monkeypatch.setattr(api.local_live_agent, "_local_live_front_direct_opener", opener)
    # front.invalid "resolves" for the dial-time check, and the pinned dial answers with `response`.
    monkeypatch.setattr(api.speech_server, "_speech_server_check_resolved_host", lambda url: ["10.0.0.9"])
    monkeypatch.setattr(api.speech_server, "_speech_server_pinned_opener", lambda pinned, *handlers: opener)

    async def run():
        return [item async for item in api.local_live_agent._local_live_front_stream(
            ("http://front.invalid/v1/chat/completions", "fast-1", "", None, {}), [], [])]

    return asyncio.run(run())


def test_a_fast_model_stream_that_closes_mid_reply_is_broken(monkeypatch):
    with pytest.raises(api.local_live_agent._LocalLiveFrontUnavailable):
        _front_items(monkeypatch, _FrontResponse([_front_line({"content": "Of"})]))


@pytest.mark.parametrize("ending", [
    [_front_line(reason="stop")],
    [b"data: [DONE]\n\n"],
    [_front_line(reason="stop"), b'data: {"choices":[],"usage":{"completion_tokens":1}}\n\n'],
    [_front_line(reason="stop"), TimeoutError("after the reply's end")],
    [b"data: not json\n\n", b"data: [DONE]\n\n"],
])
def test_a_one_word_reply_that_finished_is_a_reply(monkeypatch, ending):
    assert _front_items(monkeypatch, _FrontResponse([_front_line({"content": "Yes"}), *ending])) == [("text", "Yes")]


@pytest.mark.parametrize("ending", [
    [_front_line(reason="length"), b"data: [DONE]\n\n"],
    [_front_line(reason="content_filter"), b"data: [DONE]\n\n"],
    [b'data: {"error":{"code":"server_error"}}\n\n'],
])
def test_a_reply_the_server_cut_off_is_broken(monkeypatch, ending):
    with pytest.raises(api.local_live_agent._LocalLiveFrontUnavailable):
        _front_items(monkeypatch, _FrontResponse([_front_line({"content": "Of"}), *ending]))


@pytest.mark.parametrize("reason", ["tool_calls", "function_call"])
def test_a_tool_call_that_finished_without_done_is_used(monkeypatch, reason):
    call = {"index": 0, "id": "c1", "function": {"name": "start_job", "arguments": "{}"}}
    assert _front_items(monkeypatch, _FrontResponse([_front_line({"tool_calls": [call]}), _front_line(reason=reason)])) \
        == [("tool_call", {"index": 0, "id": "c1", "name": "start_job", "arguments": "{}"})]


@pytest.mark.parametrize("reason,broken", [("stop", False), (None, False), ("length", True)])
def test_a_whole_answer_keeps_its_finish_reason(monkeypatch, reason, broken):
    response = _FrontResponse([], json.dumps({"choices": [{"message": {"content": "Yes"},
                                                           "finish_reason": reason}]}).encode())
    response.headers = {"Content-Type": "application/json"}
    if broken:
        with pytest.raises(api.local_live_agent._LocalLiveFrontUnavailable):
            _front_items(monkeypatch, response)
    else:
        assert _front_items(monkeypatch, response) == [("text", "Yes")]


def test_a_tool_call_cut_off_mid_arguments_never_runs(monkeypatch):
    lines = [_front_line({"tool_calls": [{"index": 0, "id": "c1",
                                          "function": {"name": "start_job", "arguments": '{"instructions": "Book'}}]})]
    opener = types.SimpleNamespace(open=lambda *_a, **_k: _FrontResponse(lines))
    monkeypatch.setattr(api.speech_server, "_speech_server_check_resolved_host", lambda url: ["10.0.0.9"])
    monkeypatch.setattr(api.speech_server, "_speech_server_pinned_opener", lambda pinned, *handlers: opener)
    agent = api.local_live_agent._LocalLiveAgent("Be helpful.", [])
    ran = []

    async def tool(*args):
        ran.append(args)
        return "{}"

    monkeypatch.setattr(agent, "run_tool", tool)

    async def run():
        return [text async for text in agent.reply(None, "Book it.", ("http://front.invalid/v1/chat/completions", "fast-1", "", None, {}))]

    # Nothing said or done: Hermes may take the words, as before.
    with pytest.raises(api.local_live_agent._LocalLiveFrontUnavailable):
        asyncio.run(run())
    assert ran == []
    assert agent.history == []


async def _breaks_after_a_word(*_):
    yield "text", "It's noon. Of"
    raise api.local_live_agent._LocalLiveFrontUnavailable("dropped")


def test_a_reply_that_broke_off_is_failed_and_marked_in_the_conversation(monkeypatch):
    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", _breaks_after_a_word)
    agent = api.local_live_agent._LocalLiveAgent("Be helpful.", [])
    said = []

    async def run():
        with pytest.raises(api.local_live_agent._LocalLiveReplyFailed):
            async for text in agent.reply(None, "What time is it?", ("", "", "", None, {})):
                said.append(text)

    asyncio.run(run())
    assert said == ["It's noon. Of"]
    assert agent.history[-1] == {"role": "assistant",
                                 "content": "It's noon. Of" + api.local_live_agent.LOCAL_LIVE_AGENT_CUT_OFF}
    # The system message never changes, so a local server's prompt cache holds.
    assert agent.messages()[0]["content"] == api.local_live_agent._LocalLiveAgent("Be helpful.", []).messages()[0]["content"]


def test_a_reply_talked_over_is_not_marked_cut_off(monkeypatch):
    async def stream(*_):
        yield "text", "A beginning"
        await asyncio.Event().wait()

    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", stream)
    agent = api.local_live_agent._LocalLiveAgent("Be helpful.", [])

    async def run():
        reply = agent.reply(None, "Tell me a story.", ("", "", "", None, {}))
        assert await reply.__anext__() == "A beginning"
        await reply.aclose()

    asyncio.run(run())
    assert agent.history[-1] == {"role": "assistant", "content": "A beginning"}


def test_a_failure_after_a_tool_ran_is_never_handed_to_hermes(monkeypatch):
    rounds, ran = [], []

    async def stream(*_):
        rounds.append(True)
        if len(rounds) == 1:
            yield "tool_call", {"index": 0, "id": "c1", "name": "start_job", "arguments": "{}"}
        else:
            raise api.local_live_agent._LocalLiveFrontUnavailable("dropped")

    async def tool(*args):
        ran.append(args)
        return '{"status":"started"}'

    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", stream)
    agent = api.local_live_agent._LocalLiveAgent("Be helpful.", [])
    monkeypatch.setattr(agent, "run_tool", tool)

    async def run():
        return [text async for text in agent.reply(None, "Start the job.", ("", "", "", None, {}))]

    with pytest.raises(api.local_live_agent._LocalLiveReplyFailed):
        asyncio.run(run())
    assert len(ran) == 1 and len(rounds) == 2


def test_a_streamed_reply_that_broke_off_ends_in_an_error_not_stop(client, hermes, server, front, monkeypatch):
    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", _breaks_after_a_word)
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        response = client.post(f"{BASE}/local-live/v1/chat/completions",
                               json=_completion("What time is it?", stream=True), headers=headers)
        ws.send_text("finish")
        # No Hermes turn: the phone hears nothing before the socket closes.
        from starlette.websockets import WebSocketDisconnect
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    chunks = [json.loads(line[6:]) for line in response.text.splitlines()
              if line.startswith("data: ") and line != "data: [DONE]"]
    assert "".join(choice["delta"].get("content", "") for chunk in chunks
                   for choice in chunk.get("choices", [])) == "It's noon. Of"
    assert chunks[-1]["error"]["code"] == "local_live_reply_failed"
    assert not any(choice.get("finish_reason") == "stop" for chunk in chunks for choice in chunk.get("choices", []))
    assert response.text.rstrip().endswith("data: [DONE]")


def test_a_whole_reply_that_broke_off_is_a_502(client, hermes, server, front, monkeypatch):
    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", _breaks_after_a_word)
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent(ws)
        response = client.post(f"{BASE}/local-live/v1/chat/completions",
                               json=_completion("What time is it?"), headers=headers)
        ws.send_text("finish")
    assert response.status_code == 502
    assert response.json()["detail"] == api.local_live.LOCAL_LIVE_REPLY_FAILED


def test_a_hermes_turn_that_goes_quiet_is_not_a_finished_reply(client, hermes, server, monkeypatch):
    monkeypatch.setattr(api.local_live, "LOCAL_LIVE_TURN_IDLE_S", 0.5)
    headers = {"Authorization": f"Bearer {_key(hermes)}"}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        thread, result = _ask_in_background(client, headers, _completion())
        turn_id = json.loads(ws.receive_text())["turn_id"]
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn_id, "text": "It's"}))
        thread.join(10)
        ws.send_text("finish")
    assert result["response"].status_code == 502


def test_on_a_read_back_server_a_reply_that_broke_off_says_its_sentences_and_fails(client, hermes, server, front,
                                                                                  monkeypatch):
    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", _breaks_after_a_word)
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        _heard(upstream, "What time is it?")
        done, seen = _next(ws, "response.done")
        _finish(ws)
    assert done["response"]["status"] == "failed"
    assert not any(frame["type"] == "conduit.turn" for frame in seen)
    # The finished sentence is said; the fragment after it isn't.
    assert upstream.spoken() == ["It's noon."]


def test_on_a_read_back_server_a_reply_that_goes_quiet_says_its_sentences_and_fails(client, hermes, server, front,
                                                                                   monkeypatch):
    async def goes_quiet(*_):
        yield "text", "It's noon. Of"
        await asyncio.Event().wait()

    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", goes_quiet)
    monkeypatch.setattr(api.local_live, "LOCAL_LIVE_TURN_IDLE_S", 0.5)
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        _heard(upstream, "What time is it?")
        done, _ = _next(ws, "response.done")
        _finish(ws)
    assert done["response"]["status"] == "failed"
    assert upstream.spoken() == ["It's noon."]


def test_on_a_read_back_server_a_sentence_finished_by_the_last_words_is_said(client, hermes, server, front,
                                                                            monkeypatch):
    async def breaks_on_a_period(*_):
        yield "text", "It's noon. Anything else"
        yield "text", " today? She said “noon.”"
        raise api.local_live_agent._LocalLiveFrontUnavailable("dropped")

    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", breaks_on_a_period)
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        _heard(upstream, "What time is it?")
        done, _ = _next(ws, "response.done")
        _finish(ws)
    assert done["response"]["status"] == "failed"
    # Short sentences join the next one, as always; the quoted one is said too.
    assert upstream.spoken() == ["It's noon.", "Anything else today? She said “noon.”"]


def test_on_a_read_back_server_a_curly_quoted_sentence_before_a_fragment_is_said(client, hermes, server, front,
                                                                                 monkeypatch):
    async def breaks_after_a_quote(*_):
        yield "text", "It's noon. He said “hi.” Then"
        raise api.local_live_agent._LocalLiveFrontUnavailable("dropped")

    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", breaks_after_a_quote)
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        _heard(upstream, "What time is it?")
        done, _ = _next(ws, "response.done")
        _finish(ws)
    assert done["response"]["status"] == "failed"
    # The curly closer ends the sentence (notifier 1301); the fragment isn't said.
    assert upstream.spoken() == ["It's noon.", "He said “hi.”"]


def test_on_a_read_back_server_a_reply_past_the_turn_limit_says_its_sentences_and_fails(client, hermes, server, front,
                                                                                       monkeypatch):
    async def never_ends(*_):
        yield "text", "It's noon. Of"
        while True:
            await asyncio.sleep(0.05)
            yield "text", " and"

    monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", never_ends)
    monkeypatch.setattr(api.local_live, "LOCAL_LIVE_TURN_MAX_S", 0.5)
    server.upstream = upstream = ReadBackUpstream()
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        _agent_on_read_back(ws, upstream)
        _heard(upstream, "What time is it?")
        done, _ = _next(ws, "response.done")
        _finish(ws)
    assert done["response"]["status"] == "failed"
    assert upstream.spoken() == ["It's noon."]


def test_local_live_front_stream_names_proxy_when_proxy_unavailable(monkeypatch):
    monkeypatch.setattr(api.speech_server, "_speech_server_check_resolved_host", lambda _url: ["93.184.216.34"])

    def fail_opener(*_args, **_kwargs):
        raise api.core.ProxyUnavailableError("CONDUIT_PUSH_PROXY could not be applied")

    monkeypatch.setattr(api.core, "_proxy_opener", fail_opener)

    async def collect():
        async for _ in api.local_live_agent._local_live_front_stream(
            ("https://front.example.test/v1/chat/completions", "fast", "sk-test", None, {}), [], []
        ):
            pass

    with pytest.raises(api.local_live_agent._LocalLiveFrontUnavailable) as exc:
        asyncio.run(collect())
    assert "CONDUIT_PUSH_PROXY" in str(exc.value)

