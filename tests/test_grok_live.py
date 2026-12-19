import asyncio
import contextlib
import importlib.util
import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_grok_live", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()


@pytest.fixture
def hermes(monkeypatch):
    """Stub Hermes: config, .env, xAI credential resolver, profile scope, dashboard WS auth."""
    state = types.SimpleNamespace(config={}, env={}, credentials={"provider": "xai-oauth", "api_key": "oauth-token"},
                                  resolver_error=None, ws_auth=True, ws_allowed=True, entered=[])

    def resolve():
        if state.resolver_error:
            raise state.resolver_error
        return state.credentials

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
    xai_http = types.ModuleType("tools.xai_http")
    xai_http.resolve_xai_http_credentials = resolve
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_profiles", profiles)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_chat", chat)
    monkeypatch.setitem(sys.modules, "tools", types.ModuleType("tools"))
    monkeypatch.setitem(sys.modules, "tools.xai_http", xai_http)
    monkeypatch.setattr(api.grok_live, "_grok_live_limiter", api.core._MintLimiter(api.grok_live.GROK_LIVE_LIMIT, api.grok_live.GROK_LIVE_WINDOW_S))
    monkeypatch.setattr(api.grok_live, "_grok_live_host_limiter", api.core._MintLimiter(api.grok_live.GROK_LIVE_HOST_LIMIT, api.grok_live.GROK_LIVE_WINDOW_S))
    monkeypatch.setattr(api.grok_live, "_grok_live_status_limiter", api.core._MintLimiter(api.grok_live.GROK_LIVE_STATUS_LIMIT, api.grok_live.GROK_LIVE_WINDOW_S))
    monkeypatch.setattr(api.grok_live, "_grok_live_auth_failure_limiter",
                        api.core._MintLimiter(api.grok_live.GROK_LIVE_AUTH_FAILURE_LIMIT, api.grok_live.GROK_LIVE_WINDOW_S))
    return state


class FakeUpstream:
    """xAI's side of the relay: records what Conduit sent, replays scripted frames, then closes."""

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

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for frame in self.frames:
            yield frame
        await self.release.wait()

    async def close(self):
        self.closed = True


@pytest.fixture
def xai(monkeypatch):
    state = types.SimpleNamespace(connects=[], upstream=FakeUpstream(), error=None)

    async def connect(url, headers):
        state.connects.append((url, headers))
        if state.error:
            raise state.error
        return state.upstream

    monkeypatch.setattr(api.grok_live, "_connect_xai", connect)
    return state


@pytest.fixture
def client(hermes, xai):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def _wait_close(ws):
    """The close frame the relay sent, skipping any data frames before it."""
    while True:
        message = ws.receive()
        if message["type"] == "websocket.close":
            return types.SimpleNamespace(code=message.get("code"), reason=message.get("reason") or "")


def _close_of(client, path=f"{BASE}/grok-live/socket"):
    with client.websocket_connect(path) as ws:
        return _wait_close(ws)


# --- status -----------------------------------------------------------------

def test_status_reports_subscription(client, hermes):
    body = client.get(f"{BASE}/grok-live/status?profile=work").json()
    assert body == {"ok": True, "available": True, "auth": "subscription", "reason": None,
                    "model": "grok-voice-latest", "voice": "eve", "transport": "relay"}
    assert hermes.entered == ["work"]


def test_status_reports_api_key_and_config(client, hermes):
    hermes.credentials = {"provider": "xai", "api_key": "xai-key"}
    hermes.config = {"voice": {"grok_live": {"model": "grok-voice-2", "voice": "Ara"}}}
    body = client.get(f"{BASE}/grok-live/status").json()
    assert (body["auth"], body["model"], body["voice"]) == ("api_key", "grok-voice-2", "Ara")


def test_status_model_env_override_and_bad_names_fall_back(client, hermes):
    hermes.env[api.grok_live.GROK_LIVE_MODEL_ENV_VAR] = "grok-voice-beta"
    hermes.config = {"voice": {"grok_live": {"voice": "eve; drop"}}}
    body = client.get(f"{BASE}/grok-live/status").json()
    assert (body["model"], body["voice"]) == ("grok-voice-beta", "eve")


def test_status_without_credentials(client, hermes):
    hermes.credentials = {"provider": "xai-oauth", "api_key": ""}
    body = client.get(f"{BASE}/grok-live/status").json()
    assert body["available"] is False
    assert "SuperGrok" in body["reason"] and "XAI_API_KEY" in body["reason"]


def test_status_never_swaps_a_failed_sign_in_for_the_billed_key(client, hermes):
    hermes.resolver_error = RuntimeError("refresh failed")
    hermes.env["XAI_API_KEY"] = "env-key"
    body = client.get(f"{BASE}/grok-live/status").json()
    assert (body["available"], body["reason"]) == (False, api.grok_live.GROK_LIVE_SIGN_IN_FAILED)
    assert "refresh failed" not in json.dumps(body)


def test_socket_refuses_when_the_sign_in_fails(client, hermes, xai):
    hermes.resolver_error = RuntimeError("refresh failed")
    hermes.env["XAI_API_KEY"] = "env-key"
    closed = _close_of(client)
    assert closed.code == api.grok_live.GROK_CLOSE_NO_CREDENTIAL
    assert xai.connects == []


def test_socket_setup_that_hangs_closes_as_retryable(client, hermes, xai, monkeypatch):
    released = threading.Event()

    def stuck():
        released.wait(5)
        return hermes.credentials

    sys.modules["tools.xai_http"].resolve_xai_http_credentials = stuck
    monkeypatch.setattr(api.grok_live, "GROK_LIVE_SETUP_TIMEOUT_S", 0.2)
    try:
        closed = _close_of(client)
    finally:
        released.set()
    assert closed.code == api.grok_live.GROK_CLOSE_UNREACHABLE
    assert xai.connects == []


def test_status_has_its_own_workers():
    # A stuck socket setup holds the socket pool, never the readiness check.
    assert api.grok_live._grok_live_status_executor is not api.grok_live._grok_live_executor


def test_hermes_0_23_6s_resolver_in_hermes_cli_auth_xai_is_read(client, hermes, monkeypatch):
    # Hermes 0.23.6 moved the resolver to hermes_cli/auth_xai.py and dropped tools/xai_http.py.
    auth_xai = types.ModuleType("hermes_cli.auth_xai")
    auth_xai.resolve_xai_http_credentials = lambda: {"provider": "xai-oauth", "api_key": "oauth-token"}
    monkeypatch.setitem(sys.modules, "hermes_cli.auth_xai", auth_xai)
    monkeypatch.setitem(sys.modules, "tools.xai_http", None)
    hermes.env["XAI_API_KEY"] = "env-key"
    body = client.get(f"{BASE}/grok-live/status").json()
    assert body["available"] is True and body["auth"] != "api_key", body


def test_status_without_hermes_resolver_uses_env_key(client, hermes, monkeypatch):
    monkeypatch.setitem(sys.modules, "tools.xai_http", None)
    assert client.get(f"{BASE}/grok-live/status").json()["available"] is False
    hermes.env["XAI_API_KEY"] = "env-key"
    assert client.get(f"{BASE}/grok-live/status").json()["auth"] == "api_key"


# --- relay ------------------------------------------------------------------

def test_socket_relays_both_ways_with_host_bearer(client, xai, hermes):
    xai.upstream = FakeUpstream(frames=['{"type":"session.created"}', b"\x01\x02"], close_code=1000)
    with client.websocket_connect(f"{BASE}/grok-live/socket?profile=work") as ws:
        assert ws.receive_text() == '{"type":"session.created"}'
        assert ws.receive_bytes() == b"\x01\x02"
        ws.send_text('{"type":"session.update"}')
        ws.send_bytes(b"\x03")
        ws.send_text("finish")
        closed = _wait_close(ws)
    assert closed.code == 1000
    url, headers = xai.connects[0]
    assert url == "wss://api.x.ai/v1/realtime?model=grok-voice-latest"
    assert headers == {"Authorization": "Bearer oauth-token"}
    assert xai.upstream.sent == ['{"type":"session.update"}', b"\x03", "finish"]
    assert xai.upstream.closed
    assert hermes.entered == ["work"]


def test_socket_forwards_xai_close_reason(client, xai):
    xai.upstream = FakeUpstream(close_code=1008, close_reason="bad session")
    xai.upstream.release.set()
    closed = _close_of(client)
    assert (closed.code, closed.reason) == (1008, "bad session")


def test_socket_reports_xai_dropping_while_conduit_sends_as_retryable(client, xai):
    from websockets.exceptions import ConnectionClosed

    async def gone(frame):
        raise ConnectionClosed(None, None)

    xai.upstream.close_code = None
    xai.upstream.send = gone
    with client.websocket_connect(f"{BASE}/grok-live/socket") as ws:
        ws.send_text("hello")
        closed = _wait_close(ws)
    assert closed.code == api.grok_live.GROK_CLOSE_UNREACHABLE


def test_resolver_with_no_sign_in_is_final_even_with_a_key_in_env(client, hermes):
    # The resolver already checks XAI_API_KEY; reading it past the resolver
    # could only reach a key the resolver chose not to use.
    hermes.credentials = {"provider": "xai-oauth", "api_key": "  "}
    hermes.env["XAI_API_KEY"] = "env-key"
    body = client.get(f"{BASE}/grok-live/status").json()
    assert (body["available"], body["reason"]) == (False, api.grok_live.GROK_LIVE_NO_CREDENTIAL)


def test_broken_resolver_import_is_a_failed_sign_in_not_a_missing_one(client, hermes, monkeypatch):
    class Broken(types.ModuleType):
        def __getattr__(self, name):
            raise ImportError("No module named 'httpx'", name="httpx")

    monkeypatch.setitem(sys.modules, "tools.xai_http", Broken("tools.xai_http"))
    hermes.env["XAI_API_KEY"] = "env-key"
    body = client.get(f"{BASE}/grok-live/status").json()
    assert (body["available"], body["reason"]) == (False, api.grok_live.GROK_LIVE_SIGN_IN_FAILED)


def test_host_scoping_failure_is_not_reported_as_a_missing_credential(client, xai, monkeypatch):
    def unscoped(profile):
        raise api.core.TokenError(503, "This Hermes version can't resolve per-profile keys")

    monkeypatch.setattr(api.core, "_profile_scope", unscoped)
    closed = _close_of(client, f"{BASE}/grok-live/socket?profile=work")
    assert closed.code == api.grok_live.GROK_CLOSE_FAILED
    assert "per-profile" in closed.reason


def test_socket_forwards_xais_try_again_later(client, xai):
    xai.upstream = FakeUpstream(close_code=1013, close_reason="busy")
    xai.upstream.release.set()
    closed = _close_of(client)
    assert (closed.code, closed.reason) == (1013, "busy")


def test_refused_upgrades_past_the_cap_are_turned_away_early(client, hermes, xai, monkeypatch):
    monkeypatch.setattr(api.grok_live, "_grok_live_auth_failure_limiter", api.core._MintLimiter(1, 60))
    hermes.ws_auth = False
    assert _close_of(client).code == api.grok_live.GROK_CLOSE_UNAUTHORIZED
    with pytest.raises(Exception):
        with client.websocket_connect(f"{BASE}/grok-live/socket") as ws:
            ws.receive()
    assert xai.connects == []


def test_unrecognized_resolver_result_is_refused_not_swapped_for_the_key(client, hermes, xai):
    hermes.credentials = ("oauth-token", "xai-oauth")
    hermes.env["XAI_API_KEY"] = "env-key"
    assert _close_of(client).code == api.grok_live.GROK_CLOSE_NO_CREDENTIAL
    assert xai.connects == []


def test_status_is_rate_limited_across_profiles(client, monkeypatch):
    monkeypatch.setattr(api.grok_live, "_grok_live_status_limiter", api.core._MintLimiter(1, 60))
    assert client.get(f"{BASE}/grok-live/status?profile=a").status_code == 200
    assert client.get(f"{BASE}/grok-live/status?profile=b").status_code == 429


def test_socket_starts_are_capped_across_profiles(client, xai, monkeypatch):
    monkeypatch.setattr(api.grok_live, "_grok_live_host_limiter", api.core._MintLimiter(1, 60))
    xai.upstream.release.set()
    _close_of(client, f"{BASE}/grok-live/socket?profile=a")
    assert _close_of(client, f"{BASE}/grok-live/socket?profile=b").code == api.grok_live.GROK_CLOSE_RATE_LIMITED


def test_close_reason_survives_unencodable_text():
    assert api.grok_live._close_reason("bad \udc80 reason").startswith("bad ")


def test_socket_never_forwards_xai_codes_that_look_like_the_plugins(client, xai):
    xai.upstream = FakeUpstream(close_code=4503, close_reason="quota")
    xai.upstream.release.set()
    closed = _close_of(client)
    assert (closed.code, closed.reason) == (api.grok_live.GROK_CLOSE_REFUSED, "xAI closed the call (4503): quota")


def test_socket_auth_awaits_async_checks(client, hermes, xai):
    chat = sys.modules["hermes_cli.web_server_chat"]

    async def denied(ws):
        return False

    chat._ws_auth_ok = denied
    assert _close_of(client).code == api.grok_live.GROK_CLOSE_UNAUTHORIZED, "a coroutine is not a yes"
    assert xai.connects == []


def test_socket_caps_open_relays_per_profile_and_frees_them(client, xai, monkeypatch):
    monkeypatch.setattr(api.grok_live, "GROK_LIVE_MAX_OPEN_PER_PROFILE", 1)
    with client.websocket_connect(f"{BASE}/grok-live/socket") as first:
        first.send_text("hello")
        # The upgrade is accepted before the relay takes its place: wait for it.
        deadline = time.monotonic() + 10
        while not api.grok_live._grok_live_open:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert _close_of(client).code == api.grok_live.GROK_CLOSE_RATE_LIMITED
        assert len(xai.connects) == 1
        first.send_text("finish")
        _wait_close(first)
    assert api.grok_live._grok_live_open == {}
    xai.upstream = FakeUpstream()
    xai.upstream.release.set()
    assert _close_of(client).code == 1000, "a closed relay frees its place"


def test_socket_maps_a_dropped_xai_connection_to_retryable(client, xai):
    xai.upstream = FakeUpstream(close_code=1006)
    xai.upstream.release.set()
    assert _close_of(client).code == api.grok_live.GROK_CLOSE_UNREACHABLE


def test_socket_refuses_without_dashboard_auth(client, hermes, xai):
    hermes.ws_auth = False
    # Accepted first, so Conduit reads 4401 rather than a bare HTTP 403.
    assert _close_of(client).code == api.grok_live.GROK_CLOSE_UNAUTHORIZED
    assert xai.connects == []
    assert hermes.entered == [], "no host work before auth"


def test_socket_refuses_a_disallowed_origin(client, hermes, xai):
    hermes.ws_allowed = False
    assert _close_of(client).code == api.grok_live.GROK_CLOSE_UNAUTHORIZED
    assert xai.connects == []


def test_socket_fails_closed_without_hermes_ws_auth(client, xai, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_chat", None)
    assert _close_of(client).code == api.grok_live.GROK_CLOSE_UNAUTHORIZED
    assert xai.connects == []


def test_socket_without_credentials_says_why(client, hermes, xai):
    hermes.credentials = {"provider": "xai-oauth", "api_key": ""}
    closed = _close_of(client)
    assert closed.code == api.grok_live.GROK_CLOSE_NO_CREDENTIAL
    assert "SuperGrok" in closed.reason
    assert len(closed.reason.encode()) <= 123
    assert xai.connects == []


@pytest.mark.parametrize("status,code,text", [
    (403, api.grok_live.GROK_CLOSE_REFUSED, "xAI refused the SuperGrok sign-in (HTTP 403)"),
    (429, api.grok_live.GROK_CLOSE_RATE_LIMITED, "xAI is rate limiting voice (HTTP 429)"),
    (404, api.grok_live.GROK_CLOSE_REFUSED, "xAI refused the call (HTTP 404)"),
    (503, api.grok_live.GROK_CLOSE_UNREACHABLE, "xAI voice is unavailable (HTTP 503)"),
])
def test_socket_reports_xai_refusal(client, xai, status, code, text):
    xai.error = api.grok_live.GrokUpstreamRefused(status)
    closed = _close_of(client)
    assert (closed.code, closed.reason) == (code, text)


def test_socket_names_the_api_key_when_it_was_refused(client, hermes, xai):
    hermes.credentials = {"provider": "xai", "api_key": "k"}
    xai.error = api.grok_live.GrokUpstreamRefused(401)
    assert _close_of(client).reason == "xAI refused XAI_API_KEY (HTTP 401)"


def test_socket_unreachable_xai_never_echoes_the_error(client, xai):
    xai.error = OSError("connect to wss://api.x.ai?token=secret failed")
    closed = _close_of(client)
    assert (closed.code, closed.reason) == (api.grok_live.GROK_CLOSE_UNREACHABLE, "Could not reach xAI")


def test_socket_rate_limits_per_profile(client, xai, monkeypatch):
    monkeypatch.setattr(api.grok_live, "_grok_live_limiter", api.core._MintLimiter(1, 60))
    xai.upstream.release.set()
    _close_of(client)
    assert _close_of(client).code == api.grok_live.GROK_CLOSE_RATE_LIMITED
    assert len(xai.connects) == 1


def test_socket_refuses_oversized_frames(client, xai):
    with client.websocket_connect(f"{BASE}/grok-live/socket") as ws:
        ws.send_text("x" * (api.grok_live.GROK_LIVE_MAX_CLIENT_FRAME_BYTES + 1))
        closed = _wait_close(ws)
    assert closed.code == 1009
    assert xai.upstream.sent == []


def test_session_update_text_is_never_rewritten(client, xai):
    update = json.dumps({"type": "session.update", "session": {"instructions": "é" * 1000}})
    with client.websocket_connect(f"{BASE}/grok-live/socket") as ws:
        ws.send_text(update)
        ws.send_text("finish")
        _wait_close(ws)
    assert xai.upstream.sent[0] == update


def test_socket_takes_another_profile_as_conduit_profile(client, xai, hermes):
    # Hermes 0.22.3+ sends ?profile=<another profile> to that profile's plugin
    # host, which has no sockets (hermes-conduit#1336).
    xai.upstream = FakeUpstream(frames=[], close_code=1000)
    with client.websocket_connect(f"{BASE}/grok-live/socket?conduit_profile=work") as ws:
        ws.send_text("finish")
        _wait_close(ws)
    assert hermes.entered == ["work"]


def test_socket_reports_proxy_unavailable_clearly(client, xai, monkeypatch):
    async def broken_connect(url, headers):
        raise api.core.ProxyUnavailableError("CONDUIT_PUSH_PROXY requires websockets 15")

    monkeypatch.setattr(api.grok_live, "_connect_xai", broken_connect)
    closed = _close_of(client)
    assert closed.code == api.grok_live.GROK_CLOSE_REFUSED
    assert "CONDUIT_PUSH_PROXY" in closed.reason


# --- idle (notifier issue 1737) -------------------------------------------------

class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _audio_delta(seconds, rate=24000, sample_bytes=2, kind="response.output_audio.delta"):
    import base64
    pcm = b"\x00" * int(seconds * rate * sample_bytes)
    return json.dumps({"type": kind, "delta": base64.b64encode(pcm).decode()})


def test_idle_watch_counts_conduits_frames_and_the_services_but_not_its_pings():
    clock = _Clock()
    watch = api.grok_live.RealtimeIdleWatch(60, clock=clock)
    clock.now += 50
    watch.from_server('{"type":"ping"}')
    assert watch.idle_in() == pytest.approx(10)
    watch.from_server('{"type":"response.created"}')
    assert watch.idle_in() == pytest.approx(60)
    clock.now += 30
    watch.from_client('{"type":"input_audio_buffer.append","audio":""}')
    assert watch.idle_in() == pytest.approx(60)
    watch.from_server(None)
    assert watch.idle_in() == pytest.approx(60)


def test_idle_watch_waits_for_the_reply_sent_ahead_to_finish_playing():
    clock = _Clock()
    watch = api.grok_live.RealtimeIdleWatch(60, clock=clock)
    # xAI sends a 300 s story in the first few seconds, then only pings.
    for _ in range(30):
        watch.from_server(_audio_delta(10))
    assert watch.idle_in() == pytest.approx(360)
    clock.now += 330
    watch.from_server('{"type":"ping"}')
    assert watch.idle_in() == pytest.approx(30)
    clock.now += 31
    assert watch.idle_in() < 0


def test_idle_watch_barge_in_ends_the_playback_estimate():
    clock = _Clock()
    watch = api.grok_live.RealtimeIdleWatch(60, clock=clock)
    watch.from_server(_audio_delta(120))
    clock.now += 5
    watch.from_server('{"type":"input_audio_buffer.speech_started"}')
    assert watch.idle_in() == pytest.approx(60)


def test_idle_watch_sizes_audio_from_the_sessions_output_format():
    clock = _Clock()
    watch = api.grok_live.RealtimeIdleWatch(0, clock=clock)
    watch.from_server(json.dumps({"type": "session.updated", "session": {
        "audio": {"output": {"format": {"type": "audio/pcm", "rate": 16000}}}}}))
    watch.from_server(_audio_delta(10, rate=16000))
    assert watch.idle_in() == pytest.approx(10)
    # The beta's name, and a format Conduit asks for in its own session.update.
    watch = api.grok_live.RealtimeIdleWatch(0, clock=clock)
    watch.from_client(json.dumps({"type": "session.update", "session": {"output_audio_format": "g711_ulaw"}}))
    watch.from_server(_audio_delta(10, rate=8000, sample_bytes=1, kind="response.audio.delta"))
    assert watch.idle_in() == pytest.approx(10)
    # Unnamed: xAI's and OpenAI's 24 kHz PCM16.
    watch = api.grok_live.RealtimeIdleWatch(0, clock=clock)
    watch.from_server('{"type":"session.created","session":{"audio":{"output":{"format":{"type":"nonsense"}}}}}')
    watch.from_server(_audio_delta(10))
    assert watch.idle_in() == pytest.approx(10)


class _PacedUpstream(FakeUpstream):
    """xAI sending a reply's audio at once, then only its keepalive pings."""

    def __init__(self, frames, ping_every):
        super().__init__(frames=frames)
        self.ping_every = ping_every

    async def _iterate(self):
        for frame in self.frames:
            yield frame
        while True:
            await asyncio.sleep(self.ping_every)
            yield '{"type":"ping"}'


def _close_with_timing(client):
    import time
    with client.websocket_connect(f"{BASE}/grok-live/socket") as ws:
        started = time.monotonic()
        close = _wait_close(ws)
        return close, time.monotonic() - started


def test_socket_keeps_a_call_whose_reply_is_still_playing(client, xai, monkeypatch):
    monkeypatch.setattr(api.grok_live, "GROK_LIVE_IDLE_S", 0.3)
    xai.upstream = _PacedUpstream([_audio_delta(0.6)], ping_every=0.05)
    close, waited = _close_with_timing(client)
    assert (close.code, close.reason) == (1000, "Idle for too long")
    # Not while the 0.6 s reply plays, and pings never hold it after.
    assert 0.85 <= waited < 3
    assert xai.upstream.closed


def test_socket_closes_a_call_that_only_hears_pings(client, xai, monkeypatch):
    monkeypatch.setattr(api.grok_live, "GROK_LIVE_IDLE_S", 0.2)
    xai.upstream = _PacedUpstream([], ping_every=0.05)
    close, waited = _close_with_timing(client)
    assert (close.code, close.reason) == (1000, "Idle for too long")
    assert waited < 2


def test_idle_watch_drops_audio_the_relay_wont_play():
    clock = _Clock()
    watch = api.grok_live.RealtimeIdleWatch(60, clock=clock)
    clock.now += 30
    watch.from_server(_audio_delta(120), plays=False)
    assert watch.idle_in() == pytest.approx(60)


def test_idle_watch_wakes_a_waiting_watchdog_when_a_barge_in_ends_playback():
    async def run():
        watch = api.grok_live.RealtimeIdleWatch(0.1)
        watch.from_server(_audio_delta(300))
        waiting = asyncio.create_task(watch.wait_idle())
        await asyncio.sleep(0.05)
        assert not waiting.done()
        watch.from_server('{"type":"input_audio_buffer.speech_started"}')
        await asyncio.wait_for(waiting, timeout=1)

    asyncio.run(run())


def test_idle_watch_tells_a_long_ping_apart_and_ignores_a_malformed_format():
    clock = _Clock()
    watch = api.grok_live.RealtimeIdleWatch(60, clock=clock)
    clock.now += 50
    watch.from_server(json.dumps({"type": "ping", "event_id": "e" * 400}))
    assert watch.idle_in() == pytest.approx(10)
    # A format whose type isn't a string is ignored, not raised.
    watch.from_server('{"type":"session.created","session":{"audio":{"output":{"format":{"type":[]}}}}}')
    watch.from_client('{"type":"session.update","session":{"audio":{"output":{"format":{"type":{}}}}}}')
    assert (watch.rate, watch.sample_bytes) == (24000, 2)
