"""Sockets that carry a key keep it on their own origin, and a socket changes
nothing before the dashboard's sign-in (notifier issues 1392 and 1391)."""

import asyncio
import contextlib
import importlib.util
import os
import pathlib
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"
CONDUIT = {"x-conduit-client": "conduit", "x-conduit-platform": "ios"}

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["CONDUIT_TESTS_NO_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load("conduit_plugin_api_socket_hardening", ROOT / "dashboard" / "plugin_api.py")


# --- Redirects (1392) ------------------------------------------------------------


@contextlib.asynccontextmanager
async def _servers(location):
    """Two socket servers on their own ports. The first answers the upgrade at
    /moved with a redirect to ``location(first_port, second_port)``; each
    lists the (path, Authorization) of the requests that reached it."""
    from websockets.asyncio.server import serve

    seen = ([], [])
    ports = []

    def handshake(index):
        def process_request(connection, request):
            seen[index].append((request.path, request.headers.get("Authorization")))
            if index == 0 and request.path == "/moved":
                response = connection.respond(302, "moved\n")
                response.headers["Location"] = location(*ports)
                return response
            return None
        return process_request

    async def handler(connection):
        await connection.wait_closed()

    async with serve(handler, "127.0.0.1", 0, process_request=handshake(0)) as first, \
            serve(handler, "127.0.0.1", 0, process_request=handshake(1)) as second:
        ports.extend(server.sockets[0].getsockname()[1] for server in (first, second))
        yield ports, seen


def test_a_realtime_socket_refuses_a_redirect_to_another_origin():
    async def run():
        async with _servers(lambda first, second: f"ws://127.0.0.1:{second}/elsewhere") as (ports, seen):
            with pytest.raises(api.grok_live.RealtimeUpstreamRefused) as refused:
                await api.grok_live._connect_realtime(
                    f"ws://127.0.0.1:{ports[0]}/moved", {"Authorization": "Bearer xai-key"}, 1 << 20, 5.0)
            assert refused.value.status == 302
            # Nothing went to the other origin: no key, and no request either.
            assert seen[1] == []

    asyncio.run(run())


def test_a_realtime_socket_follows_a_redirect_on_its_own_origin():
    async def run():
        async with _servers(lambda first, second: "/realtime") as (ports, seen):
            socket = await api.grok_live._connect_realtime(
                f"ws://127.0.0.1:{ports[0]}/moved", {"Authorization": "Bearer speech-key"}, 1 << 20, 5.0)
            await socket.close()
            assert seen[0] == [("/moved", "Bearer speech-key"), ("/realtime", "Bearer speech-key")]
            assert seen[1] == []

    asyncio.run(run())


def test_the_watch_audio_bridge_refuses_a_redirect_to_another_origin():
    async def run():
        async with _servers(lambda first, second: f"ws://127.0.0.1:{second}/v1/watch-audio/g/host") as (ports, seen):
            with pytest.raises(api.watch_audio.WatchAudioRelayRefused) as refused:
                await api.watch_audio._connect_watch_audio_relay(f"ws://127.0.0.1:{ports[0]}/moved", "relay-bearer")
            assert refused.value.status == 302
            assert seen[1] == []

    asyncio.run(run())


def test_the_older_client_refuses_a_redirect_to_another_origin():
    legacy = pytest.importorskip("websockets.legacy.client")

    async def run():
        async with _servers(lambda first, second: f"ws://127.0.0.1:{second}/elsewhere") as (ports, seen):
            connect = api.core._same_origin_websocket_connect(legacy.connect)
            with pytest.raises(api.core.WebSocketRedirectRefused) as refused:
                await connect(f"ws://127.0.0.1:{ports[0]}/moved", extra_headers={"Authorization": "Bearer xai-key"},
                              open_timeout=5.0)
            assert refused.value.status == 302
            assert seen[1] == []

    asyncio.run(run())


@pytest.mark.parametrize("old,new,same", [
    ("wss://api.x.ai/v1/realtime", "wss://api.x.ai/v2/realtime?model=a", True),
    ("wss://api.x.ai/v1/realtime", "wss://api.x.ai:443/v1", True),
    ("wss://api.x.ai/v1/realtime", "wss://API.X.AI/v1", True),
    ("wss://api.x.ai/v1/realtime", "wss://api.x.ai:8443/v1", False),
    ("wss://api.x.ai/v1/realtime", "wss://x.ai/v1", False),
    ("wss://api.x.ai/v1/realtime", "ws://api.x.ai/v1", False),
    ("ws://10.0.0.5:8000/v1", "wss://10.0.0.5:8000/v1", False),
    ("ws://10.0.0.5:8000/v1", "ws://10.0.0.5/v1", False),
])
def test_an_origin_is_the_scheme_host_and_port(old, new, same):
    assert (api.core._websocket_origin(old) == api.core._websocket_origin(new)) is same


# --- Nothing before sign-in (1391) -----------------------------------------------


@pytest.fixture
def sockets(monkeypatch):
    """The plugin's routes with the dashboard's socket check answering ``state.ok``."""
    state = types.SimpleNamespace(ok=False, patches=[])
    chat = types.ModuleType("hermes_cli.web_server_chat")
    chat._ws_auth_ok = lambda ws: state.ok
    chat._ws_request_is_allowed = lambda ws: True
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_chat", chat)
    monkeypatch.setattr(api.session_route, "ensure_installed", lambda: state.patches.append("session_route"))
    monkeypatch.setattr(api.bot_toolsets, "ensure_installed", lambda: state.patches.append("bot_toolsets"))
    api.link_status._link_app_noted.clear()
    api.link_status._link_client_noted.clear()
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    state.client = TestClient(app)
    yield state
    api.link_status._link_app_noted.clear()
    api.link_status._link_client_noted.clear()


SOCKETS = ["/grok-live/socket", "/speech-server/socket", "/local-live/socket", "/terminals/socket"]


@pytest.mark.parametrize("path", SOCKETS)
def test_a_socket_without_sign_in_changes_nothing(sockets, path):
    with pytest.raises(WebSocketDisconnect):
        with sockets.client.websocket_connect(f"{BASE}{path}?profile=work", headers=CONDUIT) as ws:
            ws.receive_text()
    assert api.link_status._link_app_noted == {} and api.link_status._link_client_noted == {}
    assert sockets.patches == []


def test_a_signed_in_socket_counts_as_the_app_being_seen(sockets, monkeypatch):
    sockets.ok = True

    async def no_profile(ws, profile):
        raise api.core.HTTPException(status_code=404, detail="No such profile")

    monkeypatch.setattr(api.core, "_conduit_route_profile", no_profile)
    with pytest.raises(WebSocketDisconnect):
        with sockets.client.websocket_connect(f"{BASE}/grok-live/socket?profile=work", headers=CONDUIT) as ws:
            ws.receive_text()
    assert list(api.link_status._link_app_noted) == [api.core._limiter_key("work")]
    assert list(api.link_status._link_client_noted) == ["ios"]
    assert sockets.patches == ["session_route", "bot_toolsets"]


def test_a_signed_in_request_still_counts(sockets):
    sockets.client.get(f"{BASE}/no-such-route", headers=CONDUIT)
    assert sockets.patches == []
    sockets.client.get(f"{BASE}/terminals", headers=CONDUIT)
    assert sockets.patches == ["session_route", "bot_toolsets"]
    assert list(api.link_status._link_client_noted) == ["ios"]


def test_unauthenticated_local_live_socket_does_not_start_auth(sockets, monkeypatch):
    started = []
    monkeypatch.setattr(api.local_live, "_local_live_start_auth", lambda: started.append(True))
    with pytest.raises(WebSocketDisconnect):
        with sockets.client.websocket_connect(f"{BASE}/local-live/socket", headers=CONDUIT) as ws:
            ws.receive_text()
    assert started == []

    # Even when signed in, a refused profile must not mutate auth state before relay.
    sockets.ok = True

    async def refused(name):
        return name == "off"

    monkeypatch.setattr(api.core, "_plugin_refused_on", refused)
    with pytest.raises(WebSocketDisconnect):
        with sockets.client.websocket_connect(f"{BASE}/local-live/socket?profile=off", headers=CONDUIT) as ws:
            ws.receive_text()
    assert started == []
