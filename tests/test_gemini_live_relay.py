import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"


def _load_plugin_api():
    import importlib.util
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_gemini_live_relay", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()
GOOGLE = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContentConstrained"


class FakeUpstream:
    def __init__(self, frames=(), close_code=1000, close_reason=""):
        self.sent, self.frames, self.close_code, self.close_reason, self.closed = [], list(frames), close_code, close_reason, False
        self.release = (__import__("asyncio")).Event()

    async def send(self, frame):
        self.sent.append(frame)
        if frame == "finish":
            self.release.set()

    async def _iterate(self):
        for frame in self.frames:
            yield frame
        await self.release.wait()

    def __aiter__(self):
        return self._iterate()

    async def close(self):
        self.closed = True


@pytest.fixture
def hermes(monkeypatch):
    import contextlib
    import sys
    state = types.SimpleNamespace(env={"GEMINI_API_KEY": "test-key"}, entered=[])

    @contextlib.contextmanager
    def scope(profile):
        state.entered.append(profile)
        yield

    config = types.ModuleType("hermes_cli.config")
    config.get_env_value = lambda key: state.env.get(key)
    config.load_config = lambda: {}
    profiles = types.ModuleType("hermes_cli.web_server_profiles")
    profiles._config_profile_scope = scope
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_profiles", profiles)
    posts = []

    def post(url, api_key, body):
        posts.append((url, api_key))
        return {"name": "auth_tokens/google-secret", "expireTime": body["expireTime"], "newSessionExpireTime": body["newSessionExpireTime"]}

    monkeypatch.setattr(api.gemini_qwen_live, "_post_json", post)
    state.posts = posts
    monkeypatch.setattr(api.gemini_live_relay, "_relay_auth_failure_limiter",
                        api.core._MintLimiter(api.gemini_live_relay.RELAY_AUTH_FAILURE_LIMIT, api.gemini_live_relay.RELAY_WINDOW_S))
    return state


@pytest.fixture
def google(monkeypatch):
    state = types.SimpleNamespace(connects=[], upstream=FakeUpstream(), error=None)

    async def connect(url, token):
        state.connects.append((url, token))
        if state.error:
            raise state.error
        return state.upstream

    monkeypatch.setattr(api.gemini_live_relay, "_connect_google", connect)
    return state


@pytest.fixture
def client(hermes, google):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def _ticket(client, **params):
    response = client.post(f"{BASE}/gemini-live/token", params=params, headers={"Host": "hermes.example", "X-Forwarded-Proto": "https"})
    assert response.status_code == 200, response.text
    return response.json()


def _closed(ws):
    while True:
        message = ws.receive()
        if message["type"] == "websocket.close":
            return types.SimpleNamespace(code=message.get("code"), reason=message.get("reason") or "")


def test_relay_off_answers_google_unchanged(client, hermes, monkeypatch):
    hermes.env["CONDUIT_GEMINI_LIVE_RELAY"] = "0"
    body = _ticket(client, profile="work")
    assert body["websocket_url"] == GOOGLE
    assert body["token"] == "auth_tokens/google-secret"
    assert client.get(f"{BASE}/gemini-live/status", params={"profile": "work"}).json()["transport"] == "direct"


def test_token_route_answers_with_a_relay_ticket_and_this_host(client, hermes):
    hermes.env["CONDUIT_GEMINI_LIVE_RELAY"] = "1"
    body = _ticket(client, profile="work")
    assert body["websocket_url"] == "wss://hermes.example/api/plugins/conduit_push/gemini-live/relay"
    assert body["token"] and "google-secret" not in str(body), "Google's token stays on the host"
    assert body["model"] == api.gemini_qwen_live.DEFAULT_MODEL
    assert hermes.entered == ["work"] and hermes.posts, "the mint ran in the profile's scope"
    assert client.get(f"{BASE}/gemini-live/status", params={"profile": "work"}).json()["transport"] == "relay"


def test_relay_forwards_both_ways_with_googles_token_upstream(client, hermes, google):
    hermes.env["CONDUIT_GEMINI_LIVE_RELAY"] = "1"
    google.upstream = FakeUpstream(frames=['{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"data":"AA=="}}]}}}'])
    ticket = _ticket(client, profile="work")["token"]
    with client.websocket_connect(f"{BASE}/gemini-live/relay?access_token={ticket}") as ws:
        assert "modelTurn" in ws.receive_text()
        ws.send_text('{"setup":{"model":"models/gemini-4-live"}}')
        ws.send_bytes(b"\x01\x02")
        ws.send_text("finish")
        closed = _closed(ws)
    url, token = google.connects[0]
    assert url == GOOGLE and token == "auth_tokens/google-secret", "the relay opens Google the way the phone would"
    assert google.upstream.sent == ['{"setup":{"model":"models/gemini-4-live"}}', b"\x01\x02", "finish"]
    assert google.upstream.closed and closed.code == 1000


def test_relay_ticket_is_single_use(client, hermes, google):
    hermes.env["CONDUIT_GEMINI_LIVE_RELAY"] = "1"
    ticket = _ticket(client)["token"]
    with client.websocket_connect(f"{BASE}/gemini-live/relay?access_token={ticket}") as ws:
        ws.send_text("finish")
        _closed(ws)
    with client.websocket_connect(f"{BASE}/gemini-live/relay?access_token={ticket}") as ws:
        assert _closed(ws).code == api.gemini_live_relay.RELAY_CLOSE_UNAUTHORIZED
    assert len(google.connects) == 1


def test_relay_refuses_without_a_ticket_and_touches_nothing(client, hermes, google):
    hermes.env["CONDUIT_GEMINI_LIVE_RELAY"] = "1"
    with client.websocket_connect(f"{BASE}/gemini-live/relay") as ws:
        closed = _closed(ws)
    assert closed.code == api.gemini_live_relay.RELAY_CLOSE_UNAUTHORIZED
    assert google.connects == []


def test_relay_closes_1009_on_an_oversize_client_frame(client, hermes, google, monkeypatch):
    hermes.env["CONDUIT_GEMINI_LIVE_RELAY"] = "1"
    monkeypatch.setattr(api.gemini_live_relay, "RELAY_MAX_CLIENT_FRAME_BYTES", 16)
    ticket = _ticket(client)["token"]
    with client.websocket_connect(f"{BASE}/gemini-live/relay?access_token={ticket}") as ws:
        ws.send_text("x" * 17)
        closed = _closed(ws)
    assert closed.code == 1009 and closed.reason == "Frame too large"


def test_relay_closes_1000_when_idle(client, hermes, google, monkeypatch):
    hermes.env["CONDUIT_GEMINI_LIVE_RELAY"] = "1"
    monkeypatch.setattr(api.gemini_live_relay, "RELAY_IDLE_S", 0.3)
    ticket = _ticket(client)["token"]
    with client.websocket_connect(f"{BASE}/gemini-live/relay?access_token={ticket}") as ws:
        closed = _closed(ws)
    assert closed.code == 1000 and closed.reason == "Idle for too long"
    assert google.upstream.closed


def test_relay_maps_a_refused_google_upgrade(client, hermes, google):
    hermes.env["CONDUIT_GEMINI_LIVE_RELAY"] = "1"
    google.error = api.gemini_live_relay.GoogleRefused(401)
    ticket = _ticket(client)["token"]
    with client.websocket_connect(f"{BASE}/gemini-live/relay?access_token={ticket}") as ws:
        closed = _closed(ws)
    assert closed.code == api.gemini_live_relay.RELAY_CLOSE_REFUSED
    assert closed.reason == "Google refused the call (HTTP 401)"


def test_relay_token_embeds_a_dashboard_ticket_when_asked(hermes, google, monkeypatch):
    import sys
    hermes.env["CONDUIT_GEMINI_LIVE_RELAY"] = "1"
    hermes.env["CONDUIT_GEMINI_LIVE_RELAY_DASHBOARD_TICKET"] = "1"
    minted = []
    ws_tickets = types.ModuleType("hermes_cli.dashboard_auth.ws_tickets")

    def mint_ticket(*, user_id, provider, issuer="", extra=None):
        minted.append((user_id, provider, issuer, dict(extra or {})))
        return "gate-ticket-1"

    ws_tickets.mint_ticket = mint_ticket
    auth = types.ModuleType("hermes_cli.dashboard_auth")
    auth.ws_tickets = ws_tickets
    monkeypatch.setitem(sys.modules, "hermes_cli.dashboard_auth", auth)
    monkeypatch.setitem(sys.modules, "hermes_cli.dashboard_auth.ws_tickets", ws_tickets)

    app = FastAPI()

    @app.middleware("http")
    async def stamp_session(request, call_next):
        if request.url.path.endswith("/gemini-live/token"):
            request.state.session = types.SimpleNamespace(
                user_id="owner-1", provider="self-hosted", issuer="https://auth.example")
        return await call_next(request)

    app.include_router(api.router, prefix=BASE)
    body = _ticket(TestClient(app), profile="work")
    assert body["websocket_url"] == (
        "wss://hermes.example/api/plugins/conduit_push/gemini-live/relay?ticket=gate-ticket-1")
    assert minted == [("owner-1", "self-hosted", "https://auth.example", {"plugin": "conduit_push"})]


def test_relay_token_without_the_switch_carries_no_dashboard_ticket(hermes, google, monkeypatch):
    import sys
    hermes.env["CONDUIT_GEMINI_LIVE_RELAY"] = "1"
    minted = []
    ws_tickets = types.ModuleType("hermes_cli.dashboard_auth.ws_tickets")
    ws_tickets.mint_ticket = lambda **kw: minted.append(kw) or "gate-ticket-1"
    auth = types.ModuleType("hermes_cli.dashboard_auth")
    auth.ws_tickets = ws_tickets
    monkeypatch.setitem(sys.modules, "hermes_cli.dashboard_auth", auth)
    monkeypatch.setitem(sys.modules, "hermes_cli.dashboard_auth.ws_tickets", ws_tickets)

    app = FastAPI()

    @app.middleware("http")
    async def stamp_session(request, call_next):
        request.state.session = types.SimpleNamespace(user_id="owner-1", provider="self-hosted", issuer="")
        return await call_next(request)

    app.include_router(api.router, prefix=BASE)
    body = _ticket(TestClient(app), profile="work")
    assert body["websocket_url"] == "wss://hermes.example/api/plugins/conduit_push/gemini-live/relay"
    assert minted == []
