"""Routes that follow the chats to the gateway a standalone dashboard relays
them to (notifier#1394, dashboard/api/core.py's follows_chats)."""

import importlib.util
import os
import pathlib
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants

_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_chats_gateway", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)
core = api.core

# Every route that answers from the chats themselves. One added to the plugin
# that reads or drives a live chat belongs here, marked follows_chats.
FOLLOWS_CHATS = {
    ("POST", "/canvas/{canvas_id}/commit"), ("POST", "/canvas/{canvas_id}/delegate"),
    ("POST", "/sessions/takeover"), ("POST", "/turn-surface"), ("POST", "/turn-surface/discard"),
    ("POST", "/browser/closed"), ("GET", "/predict"), ("POST", "/predict"), ("POST", "/side-question"),
    ("GET", "/sessions/desktop-views"), ("POST", "/sessions/replaced"),
    ("POST", "/watch-tools/memory-off"),
    ("POST", "/watch-tools/grant"), ("POST", "/watch-tools/revoke"),
    ("GET", "/watch-audio/status"), ("POST", "/watch-audio/prepare"),
    ("GET", "/workstreams"), ("GET", "/workstreams/settings"), ("POST", "/workstreams/settings"),
    ("POST", "/workstreams/test-model"),
    ("POST", "/workstreams/adopt"), ("POST", "/workstreams/call-ended"), ("POST", "/workstreams/{ref}/{action}"),
    ("POST", "/voice/sessions"), ("GET", "/voice/chat-calls"), ("GET", "/voice/tags"), ("POST", "/voice/tags"),
    ("POST", "/voice/archive"), ("GET", "/voice/summary"), ("POST", "/voice/summary"),
    ("POST", "/voice-messages"), ("GET", "/voice-messages/{message_id}"),
}


def test_the_routes_that_follow_the_chats_are_the_ones_listed():
    marked = {(method, route.path) for route in api.router.routes if isinstance(route, APIRoute)
              and getattr(route.endpoint, "_conduit_follows_chats", False) for method in route.methods}
    assert marked == FOLLOWS_CHATS


def test_every_route_takes_the_plugins_route_class():
    assert all(isinstance(route, core._ConduitRoute) for route in api.router.routes if isinstance(route, APIRoute))


class Gateway:
    """Stands in for the gateway's listener: what each forwarded call carried."""

    def __init__(self, status=200, content=b'{"ok":true,"recorded":true}', headers=None, ticket="T1",
                 origin="http://127.0.0.1:4242"):
        self.calls = []
        self.status = status
        self.content = content
        self.headers = headers if headers is not None else {"Content-Type": "application/json",
                                                             "Cache-Control": "no-store", "Set-Cookie": "x=1"}
        self.ticket = ticket
        self.origin = origin
        self.homes = []

    def ticket_for(self, home):
        self.homes.append(home)
        return self.origin, self.ticket

    def call(self, url, method, body, headers):
        self.calls.append({"url": url, "method": method, "body": body, "headers": headers})
        return self.status, self.headers, self.content


@pytest.fixture()
def relaying(monkeypatch, tmp_path):
    gateway = Gateway()
    monkeypatch.setattr(core, "_relays_chats", lambda: True)
    monkeypatch.setattr(core, "_chats_gateway_ticket", gateway.ticket_for)
    monkeypatch.setattr(core, "_chats_gateway_call", gateway.call)
    monkeypatch.setattr(core, "_forward_key_path", lambda: tmp_path / "plugin-data" / "conduit_push" / "dashboard-forward.key")
    return gateway


def _client():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_a_dashboard_that_keeps_its_chats_answers_itself(monkeypatch):
    monkeypatch.setattr(core, "_relays_chats", lambda: False)
    monkeypatch.setattr(core, "_chats_gateway_ticket", lambda home: pytest.fail("forwarded"))
    answer = _client().post(f"{BASE}/turn-surface", json={"session_id": "s1", "text_sha256": "a" * 64,
                                                          "surface": "iphone"})
    assert answer.status_code == 200
    assert answer.json() == {"ok": True, "recorded": False}


def test_a_relaying_dashboard_hands_the_request_to_its_gateway(relaying, tmp_path):
    body = {"session_id": "s1", "text_sha256": "a" * 64, "surface": "iphone"}
    answer = _client().post(f"{BASE}/turn-surface?conduit_profile=second", json=body,
                            headers={"X-Conduit-Client": "conduit", "X-Conduit-Platform": "ios",
                                     "X-Hermes-Session-Token": "secret", "Cookie": "a=b",
                                     "X-Conduit-Dashboard-Forward": "forged"})
    assert answer.status_code == 200
    assert answer.json() == {"ok": True, "recorded": True}
    assert answer.headers["cache-control"] == "no-store"
    assert "set-cookie" not in answer.headers
    [call] = relaying.calls
    assert call["url"] == f"http://127.0.0.1:4242{BASE}/turn-surface?conduit_profile=second"
    assert call["method"] == "POST"
    assert call["body"] == answer.request.content
    headers = call["headers"]
    assert headers["x-hermes-gateway-ticket"] == "T1"
    assert headers["x-conduit-client"] == "conduit" and headers["x-conduit-platform"] == "ios"
    assert headers["content-type"] == "application/json"
    # The dashboard's own credentials stay here; the key is this host's, never the client's.
    assert not {"x-hermes-session-token", "cookie", "authorization"} & set(headers)
    key = (tmp_path / "plugin-data" / "conduit_push" / "dashboard-forward.key").read_text()
    assert headers["x-conduit-dashboard-forward"] == key != "forged"
    assert relaying.homes == [pathlib.Path(os.environ["HERMES_HOME"])]


def test_the_gateways_refusal_is_the_answer(relaying):
    relaying.status, relaying.content = 404, b'{"detail":"That chat isn\'t open on the host"}'
    answer = _client().post(f"{BASE}/side-question", json={"session_id": "s1", "question": "why?"})
    assert answer.status_code == 404
    assert answer.json() == {"detail": "That chat isn't open on the host"}


def test_a_get_goes_with_its_query_and_no_body(relaying):
    relaying.content = b'{"ok":true,"observing":false,"reason":"gateway-authority","views":{}}'
    answer = _client().get(f"{BASE}/sessions/desktop-views?profile=default")
    assert answer.json()["reason"] == "gateway-authority"
    [call] = relaying.calls
    assert call["method"] == "GET" and call["body"] == b""
    assert call["url"].endswith("/sessions/desktop-views?profile=default")


def test_an_unmarked_route_is_never_forwarded(relaying):
    _client().get(f"{BASE}/capabilities")
    assert relaying.calls == []


def test_a_gateway_that_cant_be_reached_says_so(relaying, monkeypatch):
    monkeypatch.setattr(core, "_chats_gateway_ticket", lambda home: (None, "absent:not_ready"))
    answer = _client().post(f"{BASE}/turn-surface", json={"session_id": "s1", "text_sha256": "a" * 64,
                                                          "surface": "iphone"})
    assert answer.status_code == 503
    assert "gateway" in answer.json()["detail"] and "absent:not_ready" in answer.json()["detail"]
    assert answer.headers["cache-control"] == "no-store"


def test_a_ticket_that_fails_is_a_503_not_a_500(relaying, monkeypatch):
    def refused(home):
        raise PermissionError("bootstrap binding rejected")
    monkeypatch.setattr(core, "_chats_gateway_ticket", refused)
    answer = _client().get(f"{BASE}/predict")
    assert answer.status_code == 503
    assert "PermissionError" in answer.json()["detail"]


def test_an_answer_past_the_cap_is_a_502(relaying, monkeypatch):
    monkeypatch.setattr(core, "CHATS_GATEWAY_MAX_ANSWER_BYTES", 4)

    class Answer:
        def read(self, n):
            return b"0123456789"[:n]

    def too_much(url, method, body, headers):
        return 200, {}, core._capped_answer(Answer())

    monkeypatch.setattr(core, "_chats_gateway_call", too_much)
    answer = _client().post(f"{BASE}/turn-surface", json={"session_id": "s1", "text_sha256": "a" * 64})
    assert answer.status_code == 502


def test_a_gateway_gone_mid_request_is_a_503(relaying, monkeypatch):
    def gone(*args):
        raise ConnectionResetError()
    monkeypatch.setattr(core, "_chats_gateway_call", gone)
    answer = _client().get(f"{BASE}/predict")
    assert answer.status_code == 503
    assert "ConnectionResetError" in answer.json()["detail"]


def test_the_homes_own_chat_owner_answers_itself(relaying, monkeypatch):
    # An attach-only host with no gateway running: the relay keeps the chats here too.
    monkeypatch.setattr(core, "_chats_gateway_ticket", lambda home: (None, None))
    answer = _client().post(f"{BASE}/turn-surface", json={"session_id": "s1", "text_sha256": "a" * 64,
                                                          "surface": "iphone"})
    assert answer.status_code == 200
    assert answer.json() == {"ok": True, "recorded": False}


def test_a_large_body_is_refused_before_it_goes(relaying, monkeypatch):
    monkeypatch.setattr(core, "CHATS_GATEWAY_MAX_BODY_BYTES", 10)
    answer = _client().post(f"{BASE}/side-question", json={"session_id": "s1", "question": "why?"})
    assert answer.status_code == 413
    assert relaying.calls == []


def test_a_large_chunked_body_is_refused_without_reading_it_all(relaying, monkeypatch):
    monkeypatch.setattr(core, "CHATS_GATEWAY_MAX_BODY_BYTES", 10)
    def chunks():
        for _ in range(100):
            yield b"x" * 8

    answer = _client().post(f"{BASE}/side-question", content=chunks(),
                            headers={"Content-Type": "application/json"})
    assert answer.status_code == 413
    assert relaying.calls == []


def test_a_large_declared_body_is_refused_before_it_is_read(relaying, monkeypatch):
    monkeypatch.setattr(core, "CHATS_GATEWAY_MAX_BODY_BYTES", 10)
    answer = _client().post(f"{BASE}/side-question", content=b"{}",
                            headers={"Content-Type": "application/json", "Content-Length": "999"})
    assert answer.status_code == 413
    assert relaying.calls == []


def test_a_sender_gone_mid_body_is_a_400_and_nothing_goes(relaying, monkeypatch):
    from starlette.requests import ClientDisconnect, Request as StarletteRequest

    async def gone(self):
        yield b'{"session_id":"s1",'
        raise ClientDisconnect()

    monkeypatch.setattr(StarletteRequest, "stream", gone)
    answer = _client().post(f"{BASE}/side-question", json={"session_id": "s1", "question": "why?"})
    assert answer.status_code == 400
    assert relaying.calls == []


def test_two_dashboards_making_the_key_at_once_keep_one(monkeypatch, tmp_path):
    path = tmp_path / "plugin-data" / "dashboard-forward.key"
    monkeypatch.setattr(core, "_forward_key_path", lambda: path)
    real_link = core.os.link

    def first_won(src, dst):
        # Another dashboard published its key between our read and our link.
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("theirs", encoding="utf-8")
        return real_link(src, dst)

    monkeypatch.setattr(core.os, "link", first_won)
    assert core._forward_key(create=True) == "theirs"
    assert [p.name for p in path.parent.iterdir()] == ["dashboard-forward.key"]


class _State:
    pass


class _Request:
    def __init__(self, grant, headers=None):
        self.state = _State()
        self.state.native_http_principal = grant
        self.headers = headers or {}


def test_the_dashboards_forward_acts_as_the_owner_not_as_a_ticket(monkeypatch, tmp_path):
    path = tmp_path / "dashboard-forward.key"
    monkeypatch.setattr(core, "_forward_key_path", lambda: path)
    home = str(tmp_path / "home")
    grant = {"profile_id": home}
    assert core._native_ticket_home(_Request(grant)) == home
    assert core._native_ticket_home(_Request(grant, {core.FORWARD_KEY_HEADER: "guess"})) == home
    key = core._forward_key(create=True)
    assert key and oct(path.stat().st_mode & 0o777) == "0o600"
    assert core._forward_key(create=True) == key
    assert core._native_ticket_home(_Request(grant, {core.FORWARD_KEY_HEADER: key})) is None
    assert core._native_ticket_home(_Request(grant, {core.FORWARD_KEY_HEADER: key + "x"})) == home


def test_a_damaged_key_file_reads_as_no_key(monkeypatch, tmp_path):
    path = tmp_path / "dashboard-forward.key"
    path.write_bytes(b"\xff\xfe\x00")
    monkeypatch.setattr(core, "_forward_key_path", lambda: path)
    assert core._forward_key(create=False) is None
    assert core._forward_key(create=True) is None
    assert core._forwarded_by_dashboard(_Request({}, {core.FORWARD_KEY_HEADER: "x"})) is False


def test_a_forward_key_alone_is_no_principal(monkeypatch, tmp_path):
    # Without Hermes' own same-user ticket the key changes nothing: no principal, no owner reach.
    monkeypatch.setattr(core, "_forward_key_path", lambda: tmp_path / "k")
    key = core._forward_key(create=True)
    request = _Request(None, {core.FORWARD_KEY_HEADER: key})
    del request.state.native_http_principal
    assert core._native_ticket_home(request) is None


def test_relaying_is_hermes_session_relay_on_a_dashboard_without_a_gateway(monkeypatch):
    web_server = types.ModuleType("hermes_cli.web_server")
    web_server.app = types.SimpleNamespace(state=types.SimpleNamespace(session_relay=object()))
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", web_server)
    monkeypatch.setattr(core, "_gateway_runner", lambda: None)
    assert core._relays_chats()
    web_server.app.state.session_relay = None
    assert not core._relays_chats()
    web_server.app.state.session_relay = object()
    monkeypatch.setattr(core, "_gateway_runner", lambda: object())
    assert not core._relays_chats()


def _client_with_ticket(grant):
    app = FastAPI()

    @app.middleware("http")
    async def stamp_ticket(request, call_next):
        request.state.native_http_principal = grant
        return await call_next(request)

    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_native_ticket_forward_blocks_cross_profile_and_omits_forward_key(relaying, monkeypatch, tmp_path):
    default_home = tmp_path / "default"
    other_home = tmp_path / "profiles" / "other"
    default_home.mkdir(parents=True)
    other_home.mkdir(parents=True)
    monkeypatch.setattr(core, "_chats_gateway_home", lambda: default_home)
    monkeypatch.setattr(core, "_profile_dir", lambda name: default_home if name == "default" else tmp_path / "profiles" / name)
    noted = []
    monkeypatch.setattr(core.link_status, "_note_app_request", lambda req: noted.append(req))

    # Ticket for default_home cannot forward to another profile via ?conduit_profile= or ?profile=.
    client = _client_with_ticket({"profile_id": str(default_home)})
    for query in ("?conduit_profile=other", "?profile=other"):
        ans = client.post(f"{BASE}/turn-surface{query}", json={"session_id": "s1", "text_sha256": "a" * 64})
        assert ans.status_code == 403
        assert ans.headers["cache-control"] == "no-store"
    assert relaying.calls == [] and relaying.homes == [] and noted == []

    # Mismatched or duplicate conflicting ?profile= / ?conduit_profile= is refused with 400 before gateway/link note.
    for query in (
        "?profile=default&conduit_profile=other",
        "?profile=default&profile=other",
        "?conduit_profile=default&conduit_profile=other",
    ):
        bad = client.post(f"{BASE}/turn-surface{query}", json={"session_id": "s1", "text_sha256": "a" * 64})
        assert bad.status_code == 400
    assert relaying.calls == [] and relaying.homes == [] and noted == []

    # Unreadable ticket principal is refused with 403 before gateway/link note.
    bad_ticket_client = _client_with_ticket({})
    assert bad_ticket_client.post(f"{BASE}/turn-surface", json={"session_id": "s1", "text_sha256": "a" * 64}).status_code == 403
    assert relaying.calls == [] and relaying.homes == [] and noted == []

    # Ticket for another profile cannot forward through default_home's gateway ticket, and never starts the gateway.
    other_client = _client_with_ticket({"profile_id": str(other_home)})
    for query in ("", "?conduit_profile=other", "?profile=default"):
        ans = other_client.post(f"{BASE}/turn-surface{query}", json={"session_id": "s1", "text_sha256": "a" * 64})
        assert ans.status_code == 403
    assert relaying.calls == [] and relaying.homes == [] and noted == []

    # When gateway_profile_home(home) differs from ticket_home, refuse BEFORE starting gateway / minting ticket.
    gw_rt = types.ModuleType("hermes_cli.gateway_runtime")
    gw_rt.gateway_profile_home = lambda h: other_home
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.gateway_runtime", gw_rt)
    assert client.post(f"{BASE}/turn-surface", json={"session_id": "s1", "text_sha256": "a" * 64}).status_code == 403
    assert relaying.calls == [] and relaying.homes == [] and noted == []
    gw_rt.gateway_profile_home = lambda h: default_home

    # Ticket for default_home forwarding to its own profile succeeds WITHOUT FORWARD_KEY_HEADER.
    for query in ("", "?profile=default", "?conduit_profile=default"):
        ans = client.post(f"{BASE}/turn-surface{query}", json={"session_id": "s1", "text_sha256": "a" * 64},
                          headers={"X-Conduit-Dashboard-Forward": "forged", "X-Conduit-Client": "conduit"})
        assert ans.status_code == 200
    assert len(relaying.calls) == 3
    assert len(relaying.homes) == 3
    for call in relaying.calls:
        headers = {k.lower(): v for k, v in call["headers"].items()}
        assert headers["x-hermes-gateway-ticket"] == "T1"
        assert core.FORWARD_KEY_HEADER not in headers
