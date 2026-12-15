import importlib.util
import json
import os
import pathlib
import sys
import threading
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

ELECTRON = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Hermes/1.4.0 Chrome/138.0.0.0 Electron/37.2.0 Safari/537.36")
CHROME = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
CONDUIT = "Conduit/212 CFNetwork/3826.500.1 Darwin/25.0.0"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_desktop_views", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()


class WSTransport:
    """Named like Hermes' tui_gateway.ws.WSTransport; carries the upgrade headers."""

    def __init__(self, headers):
        self._ws = types.SimpleNamespace(headers=headers)
        self.closed = False


class StdioTransport:
    pass


class FakeGateway:
    """tui_gateway.server and tui_gateway.transport as far as the hook reads them."""

    def __init__(self, home, transport=None):
        self.home = Path(home)
        self.transport = transport
        self.calls = []
        self.server = types.ModuleType("tui_gateway.server")
        self.server._sessions = {"rt-1": {"profile_home": str(self.home)}}
        self.server._session_home = lambda session: Path(session.get("profile_home"))
        self.server._hermes_home = self.home
        self.server._methods = {
            "session.activate": self._handler("session.activate"),
            "session.resume": self._handler("session.resume"),
            "session.list": self._handler("session.list"),
        }
        self.transports = types.ModuleType("tui_gateway.transport")
        self.transports.current_transport = lambda: self.transport
        self.ws = types.ModuleType("tui_gateway.ws")
        self.ws.WSTransport = WSTransport

    def _handler(self, name):
        def handler(rid, params):
            self.calls.append((name, rid, params))
            if params.get("fail"):
                return {"jsonrpc": "2.0", "id": rid, "error": {"code": 4004, "message": "no such session"}}
            return {"jsonrpc": "2.0", "id": rid,
                    "result": {"session_id": "rt-1", "session_key": params.get("key", "stored-1")}}
        return handler

    def install(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "tui_gateway.server", self.server)
        monkeypatch.setitem(sys.modules, "tui_gateway.transport", self.transports)
        monkeypatch.setitem(sys.modules, "tui_gateway.ws", self.ws)

    def call(self, method, **params):
        return self.server._methods[method](7, params)


def _hook(flush_delay=3600.0):
    return api.desktop_views._DesktopViewHook(api.desktop_views._DesktopViewStore(flush_delay=flush_delay))


@pytest.mark.parametrize("headers, expected", [
    ({"user-agent": ELECTRON}, "desktop"),
    ({"user-agent": CHROME}, "browser"),
    ({"user-agent": CONDUIT}, None),
    ({"user-agent": ELECTRON, "x-conduit-client": "ios"}, None),
    ({}, None),
])
def test_only_browser_engine_sockets_count(headers, expected):
    assert api.desktop_views.desktop_view_client(WSTransport(headers)) == expected


def test_non_websocket_transports_never_count():
    assert api.desktop_views.desktop_view_client(StdioTransport()) is None
    assert api.desktop_views.desktop_view_client(None) is None


def test_a_desktop_open_is_recorded_and_the_response_is_untouched(monkeypatch, tmp_path):
    gateway = FakeGateway(tmp_path, WSTransport({"user-agent": ELECTRON}))
    gateway.install(monkeypatch)
    hook = _hook()
    assert hook.try_install()
    assert hook.observing and hook.reason is None

    response = gateway.call("session.activate", key="stored-1")
    assert response == {"jsonrpc": "2.0", "id": 7, "result": {"session_id": "rt-1", "session_key": "stored-1"}}
    gateway.call("session.resume", key="stored-2")
    views = hook.store.read(tmp_path)
    assert set(views) == {"stored-1", "stored-2"}
    assert views["stored-1"]["client"] == "desktop"
    # Methods it doesn't watch stay as they were.
    assert not hasattr(gateway.server._methods["session.list"], api.desktop_views._DESKTOP_VIEW_MARKER)


def test_conduit_and_failed_opens_are_not_recorded(monkeypatch, tmp_path):
    gateway = FakeGateway(tmp_path, WSTransport({"user-agent": CONDUIT}))
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()
    gateway.call("session.activate")
    gateway.transport = WSTransport({"user-agent": ELECTRON})
    gateway.call("session.activate", fail=True)
    assert hook.store.read(tmp_path) == {}


def test_the_wrapper_never_fails_the_call(monkeypatch, tmp_path):
    gateway = FakeGateway(tmp_path, WSTransport({"user-agent": ELECTRON}))
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()

    class Broken(dict):
        def get(self, *args):
            raise RuntimeError("registry moved")

    gateway.server._sessions = Broken()
    response = gateway.call("session.activate")
    assert response["result"]["session_key"] == "stored-1"
    assert gateway.calls == [("session.activate", 7, {})]


def test_installing_twice_never_wraps_a_wrapper(monkeypatch, tmp_path):
    gateway = FakeGateway(tmp_path, WSTransport({"user-agent": ELECTRON}))
    gateway.install(monkeypatch)
    first = _hook()
    first.try_install()
    wrapped = gateway.server._methods["session.activate"]
    second = _hook()
    assert second.try_install()
    assert gateway.server._methods["session.activate"] is wrapped

    # The newer load observes, so the route it serves sees the live selection.
    gateway.call("session.activate", key="a")
    assert second.read(tmp_path)["a"]["open"] is True
    assert first.read(tmp_path) == {}


def test_a_newer_load_takes_the_chats_already_open(monkeypatch, tmp_path):
    # Hermes 1.0.4 loads the files again in place: a chat Desktop had open before it stays
    # selected from the new load, whose sweep keeps publishing it once the old watcher stops.
    gateway = FakeGateway(tmp_path, WSTransport({"user-agent": ELECTRON}))
    gateway.install(monkeypatch)
    first = _hook()
    first.try_install()
    gateway.call("session.activate", key="a")
    second = _hook()
    assert second.try_install()
    assert set(second._focus) == set(first._focus) and second._focus
    published = []
    monkeypatch.setattr(second, "_publish_selection", lambda selection, now: published.append(selection))
    second.sweep()
    assert published and any("a" in chats for chats in published[-1].values())


def test_an_open_the_earlier_load_sees_while_the_newer_one_installs_comes_along(monkeypatch, tmp_path):
    # #1612 review: the focus is taken once both methods come here, so an open the earlier
    # load handles between the two handovers is in it too.
    gateway = FakeGateway(tmp_path, WSTransport({"user-agent": ELECTRON}))
    gateway.install(monkeypatch)
    first = _hook()
    first.try_install()
    gateway.call("session.activate", key="a")
    owner = api.desktop_views._DESKTOP_VIEW_OWNER
    opened = []

    def handover(target, name, value):
        setattr(target, name, value)
        if name == owner and value is not first and not opened:
            # The first method is this load's now; the second is still the earlier one's.
            opened.append(1)
            gateway.call("session.resume", key="b")

    monkeypatch.setattr(api.desktop_views, "setattr", handover, raising=False)
    second = _hook()
    assert second.try_install()
    assert opened and set(second._focus) == set(first._focus)
    published = []
    monkeypatch.setattr(second, "_publish_selection", lambda selection, now: published.append(selection))
    second.sweep()
    assert published and any("b" in chats for chats in published[-1].values())


def test_a_subclass_of_the_gateway_socket_still_counts(monkeypatch, tmp_path):
    class TLSSocket(WSTransport):
        pass

    gateway = FakeGateway(tmp_path, TLSSocket({"user-agent": ELECTRON}))
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()
    gateway.call("session.activate", key="a")
    assert hook.store.read(tmp_path)["a"]["client"] == "desktop"


def test_header_names_are_matched_in_any_case():
    assert api.desktop_views.desktop_view_client(WSTransport({"User-Agent": ELECTRON})) == "desktop"
    assert api.desktop_views.desktop_view_client(WSTransport({"User-Agent": ELECTRON, "X-Conduit-Client": "conduit"})) is None


def test_a_socket_type_that_isnt_a_class_falls_back_to_the_name():
    assert api.desktop_views.desktop_view_client(WSTransport({"user-agent": CHROME}), socket_type=(WSTransport,)) == "browser"


def test_raw_header_names_are_decoded():
    class RawHeaders:
        def items(self):
            return [(b"User-Agent", ELECTRON.encode("latin-1"))]

    socket = WSTransport({})
    socket._ws = types.SimpleNamespace(headers=RawHeaders())
    assert api.desktop_views.desktop_view_client(socket) == "desktop"


def test_a_reloaded_socket_module_is_followed(monkeypatch, tmp_path):
    gateway = FakeGateway(tmp_path)
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()

    class ReloadedWSTransport(WSTransport):
        pass

    ReloadedWSTransport.__name__ = "WSTransport"
    gateway.ws.WSTransport = ReloadedWSTransport
    hook.verify()
    assert hook.socket_type is ReloadedWSTransport
    # A socket opened before the reload still counts.
    assert api.desktop_views.desktop_view_client(WSTransport({"user-agent": ELECTRON}), hook.socket_type) == "desktop"


def test_an_open_at_the_same_moment_takes_the_newer_client():
    merged = api.desktop_views._merge_desktop_view({"opened_at": 5.0, "seen_through": 5.0, "client": "browser"},
                                     {"opened_at": 5.0, "seen_through": 5.0, "client": "desktop"})
    assert merged["client"] == "desktop"


def test_a_blank_conduit_header_still_marks_conduit():
    assert api.desktop_views.desktop_view_client(WSTransport({"user-agent": ELECTRON, "x-conduit-client": ""})) is None


def test_an_absurdly_nested_file_reads_as_empty(tmp_path):
    (tmp_path / api.desktop_views.DESKTOP_VIEWS_FILE).write_text("[" * 100000)
    assert api.desktop_views._DesktopViewStore(flush_delay=3600.0).read(tmp_path) == {}


def test_reports_why_it_is_not_observing(monkeypatch, tmp_path):
    monkeypatch.delitem(sys.modules, "tui_gateway.server", raising=False)
    hook = _hook()
    assert not hook.try_install()
    assert hook.reason == "gateway-not-in-process"

    gateway = FakeGateway(tmp_path)
    del gateway.server._methods["session.resume"]
    gateway.install(monkeypatch)
    assert not hook.try_install()
    assert hook.reason == "gateway-unsupported" and not hook.observing


def test_on_the_gateways_listener_it_says_the_authority_runs_the_chats(monkeypatch, tmp_path):
    # hermes-conduit#1618: the listener's chats open on the session authority.
    FakeGateway(tmp_path).install(monkeypatch)
    run_api = types.ModuleType("gateway.run_api")
    run_api._ACTIVE_RUNNER = types.SimpleNamespace()
    monkeypatch.setitem(sys.modules, "gateway.run_api", run_api)
    hook = _hook()
    assert not hook.try_install()
    assert hook.reason == "gateway-authority" and not hook.observing


def test_flush_merges_newest_wins_with_the_file_and_keeps_it_private(tmp_path):
    path = tmp_path / api.desktop_views.DESKTOP_VIEWS_FILE
    path.write_text(json.dumps({"version": 1, "views": {
        "a": {"opened_at": 100.0, "seen_through": 150.0, "client": "browser"},
        "b": {"opened_at": 300.0, "seen_through": 400.0, "client": "browser"},
        "junk": {"opened_at": "soon", "seen_through": 1.0},
        "flag": {"opened_at": True, "seen_through": 1.0},
        "huge": {"opened_at": 10**400, "seen_through": 1.0},
        "negative": {"opened_at": -5, "seen_through": 1.0},
        "odd": {"opened_at": 1.0, "seen_through": 2.0, "client": 7},
    }}))
    store = api.desktop_views._DesktopViewStore(flush_delay=3600.0)
    store.record(tmp_path, "a", "desktop", 210.0, opened_at=200.0)
    store.record(tmp_path, "b", "desktop", 350.0, opened_at=250.0)
    store.flush()

    views = json.loads(path.read_text())["views"]
    assert views == {"a": {"opened_at": 200.0, "seen_through": 210.0, "client": "desktop"},
                     "b": {"opened_at": 300.0, "seen_through": 400.0, "client": "browser"},
                     "odd": {"opened_at": 1.0, "seen_through": 2.0, "client": "desktop"}}
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    assert not [name for name in os.listdir(tmp_path) if name.endswith(".tmp")]


def test_the_store_keeps_only_the_newest_chats(monkeypatch, tmp_path):
    monkeypatch.setattr(api.desktop_views, "DESKTOP_VIEWS_MAX", 2)
    store = api.desktop_views._DesktopViewStore(flush_delay=3600.0)
    for index, stored_id in enumerate(["old", "mid", "new"]):
        store.record(tmp_path, stored_id, "desktop", 100.0 + index, opened_at=100.0 + index)
    store.flush()
    assert set(store.read(tmp_path)) == {"mid", "new"}


def test_route_returns_views_for_the_profile_home(monkeypatch, tmp_path):
    hook = _hook()
    monkeypatch.setattr(hook, "ensure_started", lambda: None)
    monkeypatch.setattr(api.desktop_views, "_desktop_view_hook", hook)
    monkeypatch.setattr(api.desktop_views, "_desktop_view_store", hook.store)
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.delitem(sys.modules, "tui_gateway.server", raising=False)
    hook.store.record(tmp_path, "a", "desktop", 120.0, opened_at=100.0)
    hook.store.record(tmp_path, "b", "browser", 200.0, opened_at=180.0)

    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    response = client.get(f"{BASE}/sessions/desktop-views")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["ok"] is True and body["observing"] is False and body["reason"] == "gateway-not-in-process"
    assert set(body["views"]) == {"a", "b"}

    newer = client.get(f"{BASE}/sessions/desktop-views", params={"since": 150}).json()
    assert newer["views"] == {"b": {"opened_at": 180.0, "seen_through": 200.0, "client": "browser"}}


def test_a_half_loaded_gateway_never_fails_the_route(monkeypatch, tmp_path):
    hook = _hook()
    monkeypatch.setattr(hook, "ensure_started", lambda: None)

    def broken():
        raise ValueError("wrapper loop")

    monkeypatch.setattr(hook, "try_install", broken)
    monkeypatch.setattr(api.desktop_views, "_desktop_view_hook", hook)
    monkeypatch.setattr(api.desktop_views, "_desktop_view_store", hook.store)
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    hook.store.record(tmp_path, "a", "desktop", 120.0, opened_at=100.0)

    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    response = TestClient(app).get(f"{BASE}/sessions/desktop-views")
    assert response.status_code == 200
    assert set(response.json()["views"]) == {"a"}


def test_a_watcher_that_cant_start_is_retried(monkeypatch):
    hook = _hook()

    class Unstartable:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(api.desktop_views.threading, "Thread", Unstartable)
    hook.ensure_started()
    assert hook._thread is None


class Clock:
    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now


def test_a_chat_stays_seen_while_its_desktop_has_it_selected(monkeypatch, tmp_path):
    clock = Clock(1000.0)
    monkeypatch.setattr(api.desktop_views, "time", types.SimpleNamespace(time=clock.time, monotonic=clock.time, sleep=lambda _: None))
    desktop = WSTransport({"user-agent": ELECTRON})
    gateway = FakeGateway(tmp_path, desktop)
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()

    gateway.call("session.activate", key="a")
    clock.now = 1060.0
    views = hook.read(tmp_path)
    assert views["a"] == {"opened_at": 1000.0, "seen_through": 1060.0, "client": "desktop", "open": True}

    # Switching to b ends a's selection there.
    clock.now = 1100.0
    gateway.call("session.activate", key="b")
    clock.now = 1200.0
    views = hook.read(tmp_path)
    assert views["a"] == {"opened_at": 1000.0, "seen_through": 1100.0, "client": "desktop"}
    assert views["b"]["seen_through"] == 1200.0 and views["b"]["open"] is True

    # Closing Desktop ends b's at the last check that found it connected.
    desktop.closed = True
    clock.now = 1300.0
    views = hook.read(tmp_path)
    assert views["b"] == {"opened_at": 1100.0, "seen_through": 1200.0, "client": "desktop"}


def test_each_desktop_connection_keeps_its_own_selection(monkeypatch, tmp_path):
    clock = Clock(1000.0)
    monkeypatch.setattr(api.desktop_views, "time", types.SimpleNamespace(time=clock.time, monotonic=clock.time, sleep=lambda _: None))
    laptop, browser = WSTransport({"user-agent": ELECTRON}), WSTransport({"user-agent": CHROME})
    gateway = FakeGateway(tmp_path, laptop)
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()

    gateway.call("session.activate", key="a")
    gateway.transport = browser
    clock.now = 1010.0
    gateway.call("session.activate", key="b")
    clock.now = 1050.0
    views = hook.read(tmp_path)
    assert views["a"]["open"] and views["a"]["seen_through"] == 1050.0
    assert views["b"]["open"] and views["b"]["client"] == "browser"


def test_a_bad_profile_keeps_hermes_own_status(monkeypatch):
    from fastapi import HTTPException

    def unknown_profile(profile):
        raise HTTPException(status_code=404, detail="Unknown profile")

    hook = _hook()
    monkeypatch.setattr(hook, "ensure_started", lambda: None)
    monkeypatch.setattr(api.desktop_views, "_desktop_view_hook", hook)
    monkeypatch.setattr(api.core, "_profile_scope", unknown_profile)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    response = TestClient(app).get(f"{BASE}/sessions/desktop-views", params={"profile": "nope"})
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"


def test_replaced_handlers_are_wrapped_again(monkeypatch, tmp_path):
    gateway = FakeGateway(tmp_path, WSTransport({"user-agent": ELECTRON}))
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()
    gateway.server._methods["session.activate"] = gateway._handler("session.activate")  # a gateway reload
    hook.verify()
    assert hook.observing
    gateway.call("session.activate", key="after-reload")
    assert "after-reload" in hook.store.read(tmp_path)


def test_coroutine_handlers_are_not_wrapped(monkeypatch, tmp_path):
    gateway = FakeGateway(tmp_path)

    async def resume(rid, params):
        return {}

    gateway.server._methods["session.resume"] = resume
    gateway.install(monkeypatch)
    hook = _hook()
    assert not hook.try_install()
    assert hook.reason == "gateway-unsupported"
    assert gateway.server._methods["session.resume"] is resume


def test_a_watcher_that_gave_up_can_start_again(monkeypatch):
    monkeypatch.setattr(api.desktop_views, "DESKTOP_VIEWS_INSTALL_WINDOW_S", 0.0)
    monkeypatch.delitem(sys.modules, "tui_gateway.server", raising=False)
    hook = _hook()
    hook._thread = threading.current_thread()
    hook._run()
    assert hook._thread is None


def test_a_newer_load_of_the_files_ends_this_loads_watcher(monkeypatch, tmp_path):
    # Hermes 1.0.4 loads an updated plugin's dashboard files again in the running dashboard: the
    # new load's watcher takes over, so this one stops, waiting to install or sweeping.
    sweeps = []
    monkeypatch.setattr(api.core, "superseded", lambda: True)
    hook = _hook()
    monkeypatch.setattr(hook, "try_install_quietly", lambda: False)
    hook._thread = threading.current_thread()
    hook._run()
    assert hook._thread is None
    hook = _hook()
    monkeypatch.setattr(hook, "try_install_quietly", lambda: True)
    monkeypatch.setattr(hook, "sweep", lambda: sweeps.append(1))
    hook._thread = threading.current_thread()
    hook._run()
    assert hook._thread is None and sweeps == []


def test_a_failing_install_attempt_keeps_the_watcher_restartable(monkeypatch):
    monkeypatch.setattr(api.desktop_views, "DESKTOP_VIEWS_INSTALL_WINDOW_S", 0.0)
    hook = _hook()
    attempts = []

    def broken():
        attempts.append(1)
        raise RuntimeError("gateway half-loaded")

    monkeypatch.setattr(hook, "try_install", broken)
    hook._thread = threading.current_thread()
    hook._run()
    assert attempts and hook._thread is None


def test_an_open_whose_profile_is_unknown_is_not_recorded(monkeypatch, tmp_path):
    gateway = FakeGateway(tmp_path, WSTransport({"user-agent": ELECTRON}))
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()
    # The live session is gone by the time the open is seen: the default
    # profile is not assumed.
    gateway.server._sessions = {}
    gateway.call("session.activate")
    assert hook.store.read(tmp_path) == {}


def test_a_gateway_that_cant_name_a_sessions_profile_is_unsupported(monkeypatch, tmp_path):
    gateway = FakeGateway(tmp_path)
    del gateway.server._session_home
    gateway.install(monkeypatch)
    hook = _hook()
    assert not hook.try_install()
    assert hook.reason == "gateway-unsupported"


def test_a_socket_whose_state_cant_be_read_ends_its_selection(monkeypatch, tmp_path):
    clock = Clock(1000.0)
    monkeypatch.setattr(api.desktop_views, "time", types.SimpleNamespace(time=clock.time, monotonic=clock.time, sleep=lambda _: None))
    desktop = WSTransport({"user-agent": ELECTRON})
    del desktop.closed
    gateway = FakeGateway(tmp_path, desktop)
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()
    gateway.call("session.activate", key="a")
    clock.now = 1100.0
    assert "open" not in hook.read(tmp_path)["a"]


def test_unreadable_socket_headers_are_reported_not_ignored(monkeypatch, tmp_path):
    desktop = WSTransport({"user-agent": ELECTRON})
    desktop._ws = types.SimpleNamespace()
    gateway = FakeGateway(tmp_path, desktop)
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()
    gateway.call("session.activate")
    assert hook.status() == (False, "gateway-unsupported")
    assert hook.store.read(tmp_path) == {}

    gateway.transport = WSTransport({"user-agent": ELECTRON})
    gateway.call("session.activate")
    assert hook.status() == (True, None)


def test_a_gateway_without_its_websocket_transport_is_unsupported(monkeypatch, tmp_path):
    gateway = FakeGateway(tmp_path)
    gateway.install(monkeypatch)
    monkeypatch.setitem(sys.modules, "tui_gateway.ws", types.ModuleType("tui_gateway.ws"))
    hook = _hook()
    assert not hook.try_install()
    assert hook.reason == "gateway-unsupported"


def test_a_selection_end_merges_into_any_stored_entry():
    merged = api.desktop_views._merge_desktop_view({"opened_at": 0.0, "seen_through": 5.0, "client": "browser"},
                                     {"seen_through": 9.0, "client": "desktop"})
    assert merged == {"opened_at": 0.0, "seen_through": 9.0, "client": "browser"}


def test_reads_are_rate_limited(monkeypatch, tmp_path):
    hook = _hook()
    monkeypatch.setattr(hook, "ensure_started", lambda: None)
    monkeypatch.setattr(api.desktop_views, "_desktop_view_hook", hook)
    monkeypatch.setattr(api.desktop_views, "_desktop_views_limiter", api.core._MintLimiter(1, 60.0, message="slow down"))
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    assert client.get(f"{BASE}/sessions/desktop-views").status_code == 200
    assert client.get(f"{BASE}/sessions/desktop-views").status_code == 429


# --- Selected chats for the reply-ready push (#87) -----------------------------

_selected_spec = importlib.util.spec_from_file_location("conduit_desktop_selected_views_test", ROOT / "desktop_selected.py")
desktop_selected = importlib.util.module_from_spec(_selected_spec)
_selected_spec.loader.exec_module(desktop_selected)


def test_the_selection_is_published_for_the_turn_hooks(monkeypatch, tmp_path):
    clock = Clock(1000.0)
    monkeypatch.setattr(api.desktop_views, "time", types.SimpleNamespace(time=clock.time, monotonic=clock.time, sleep=lambda _: None))
    desktop = WSTransport({"user-agent": ELECTRON})
    gateway = FakeGateway(tmp_path, desktop)
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()

    gateway.call("session.activate", key="a")
    assert hook._wake.is_set()  # the sweep publishes it now, not in 5 s
    hook.sweep()
    assert desktop_selected.selected(tmp_path, "a", now=1000.0)
    assert not desktop_selected.selected(tmp_path, "b", now=1000.0)
    if os.name == "posix":
        assert ((tmp_path / desktop_selected.FILE_NAME).stat().st_mode & 0o777) == 0o600

    # Switching chats moves it.
    clock.now = 1010.0
    gateway.call("session.activate", key="b")
    hook.sweep()
    assert not desktop_selected.selected(tmp_path, "a", now=1010.0)
    assert desktop_selected.selected(tmp_path, "b", now=1010.0)

    # Renewed while it stays selected, so it never goes stale.
    clock.now = 1010.0 + desktop_selected.RENEW_S
    hook.sweep()
    assert desktop_selected.selected(tmp_path, "b", now=clock.now + desktop_selected.STALE_S - 1)

    # Closing Desktop clears it.
    desktop.closed = True
    hook.sweep()
    assert not (tmp_path / desktop_selected.FILE_NAME).exists()


def test_an_unchanged_selection_is_not_rewritten_every_sweep(monkeypatch, tmp_path):
    clock = Clock(1000.0)
    monkeypatch.setattr(api.desktop_views, "time", types.SimpleNamespace(time=clock.time, monotonic=clock.time, sleep=lambda _: None))
    gateway = FakeGateway(tmp_path, WSTransport({"user-agent": ELECTRON}))
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()
    gateway.call("session.activate", key="a")
    hook.sweep()
    writes = []
    monkeypatch.setattr(api.desktop_views._desktop_selected(), "publish", lambda *args, **kwargs: writes.append(args))
    clock.now = 1005.0
    hook.sweep()
    assert writes == []


def test_a_failed_publish_is_retried_on_the_next_sweep(monkeypatch, tmp_path):
    clock = Clock(1000.0)
    monkeypatch.setattr(api.desktop_views, "time", types.SimpleNamespace(time=clock.time, monotonic=clock.time, sleep=lambda _: None))
    gateway = FakeGateway(tmp_path, WSTransport({"user-agent": ELECTRON}))
    gateway.install(monkeypatch)
    hook = _hook()
    hook.try_install()
    gateway.call("session.activate", key="a")
    module = api.desktop_views._desktop_selected()
    real = module.publish

    def broken(*_args, **_kwargs):
        raise OSError("disk")

    monkeypatch.setattr(module, "publish", broken)
    hook.sweep()  # never raises
    monkeypatch.setattr(module, "publish", real)
    hook.sweep()
    assert desktop_selected.selected(tmp_path, "a", now=1000.0)


def test_a_selection_file_that_is_not_renewed_goes_stale(tmp_path):
    desktop_selected.publish(tmp_path, ["a"], now=1000.0)
    assert desktop_selected.selected(tmp_path, "a", now=1000.0 + desktop_selected.STALE_S)
    assert not desktop_selected.selected(tmp_path, "a", now=1000.0 + desktop_selected.STALE_S + 1)


@pytest.mark.parametrize("content", ["{not json", json.dumps([]), json.dumps({"selected": "a", "at": 1000.0}),
                                     json.dumps({"selected": ["a"], "at": "now"}),
                                     json.dumps({"selected": ["a"], "at": True})])
def test_an_unreadable_selection_counts_as_nothing_selected(tmp_path, content):
    (tmp_path / desktop_selected.FILE_NAME).write_text(content)
    assert not desktop_selected.selected(tmp_path, "a", now=1000.0)


def test_only_quick_turns_count():
    assert desktop_selected.quick(1000.0, now=1000.0 + desktop_selected.QUICK_TURN_S)
    assert not desktop_selected.quick(1000.0, now=1000.0 + desktop_selected.QUICK_TURN_S + 1)
    assert not desktop_selected.quick(None, now=1000.0)
    assert not desktop_selected.quick(2000.0, now=1000.0)


def test_a_failed_selection_write_leaves_no_temp_file(monkeypatch, tmp_path):
    def broken(*_args, **_kwargs):
        raise OSError("disk")

    monkeypatch.setattr(desktop_selected.json, "dump", broken)
    with pytest.raises(OSError):
        desktop_selected.publish(tmp_path, ["a"], now=1000.0)
    assert list(tmp_path.iterdir()) == []


def test_a_selection_file_from_the_future_or_too_long_is_not_trusted(tmp_path):
    (tmp_path / desktop_selected.FILE_NAME).write_text(json.dumps({"selected": ["a"], "at": 2000.0}))
    assert not desktop_selected.selected(tmp_path, "a", now=1000.0)
    ids = ["a"] + [f"x{index}" for index in range(desktop_selected.MAX_IDS)]
    (tmp_path / desktop_selected.FILE_NAME).write_text(json.dumps({"selected": ids, "at": 1000.0}))
    assert not desktop_selected.selected(tmp_path, "a", now=1000.0)


def test_a_huge_integer_time_counts_as_nothing_selected(tmp_path):
    (tmp_path / desktop_selected.FILE_NAME).write_text('{"selected": ["a"], "at": ' + "9" * 400 + "}")
    assert not desktop_selected.selected(tmp_path, "a", now=1000.0)


def test_published_ids_are_trimmed_like_the_reader_trims(tmp_path):
    desktop_selected.publish(tmp_path, [" a "], now=1000.0)
    assert desktop_selected.selected(tmp_path, "a", now=1000.0)


def test_desktop_views_atexit_unregisters_on_reload(monkeypatch):
    import atexit
    import gc
    import logging
    import weakref

    registered = []
    real_register = atexit.register

    def spy_register(fn, *args, **kwargs):
        registered.append((fn, args))
        return real_register(fn, *args, **kwargs)

    monkeypatch.delitem(sys.modules, api.desktop_views._DESKTOP_VIEWS_ATEXIT, raising=False)
    monkeypatch.setattr(atexit, "register", spy_register)

    def load_isolated(pkg_name):
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(ROOT / "dashboard" / "api")]
        stub_core = types.ModuleType(f"{pkg_name}.core")
        stub_core.logger = logging.getLogger("test_dv_gc")
        stub_core.router = types.SimpleNamespace(get=lambda *a, **k: (lambda fn: fn))
        stub_core._MintLimiter = lambda *a, **k: object()
        stub_core.follows_chats = lambda fn: fn
        stub_ls = types.ModuleType(f"{pkg_name}.link_status")
        stub_pair = types.ModuleType(f"{pkg_name}.pairing")
        sys.modules[pkg_name] = pkg
        sys.modules[f"{pkg_name}.core"] = stub_core
        sys.modules[f"{pkg_name}.link_status"] = stub_ls
        sys.modules[f"{pkg_name}.pairing"] = stub_pair
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.desktop_views",
                                                      ROOT / "dashboard" / "api" / "desktop_views.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod

    def drop_pkg(pkg_name):
        for key in [k for k in sys.modules if k == pkg_name or k.startswith(f"{pkg_name}.")]:
            sys.modules.pop(key, None)

    pkg1, pkg2 = "conduit_dv_gc_test_1", "conduit_dv_gc_test_2"
    try:
        mod1 = load_isolated(pkg1)
        mod1_ref = weakref.ref(mod1)
        store1_ref = weakref.ref(mod1._desktop_view_store)
        assert len(registered) == 1, "one module-free atexit dispatcher per process"
        assert registered[0][0].__globals__ == {"Exception": Exception}

        # Dropping mod1 under any name lets the entire module graph be GC'd (atexit does not pin it).
        drop_pkg(pkg1)
        del mod1
        gc.collect()
        assert store1_ref() is None and mod1_ref() is None, "old desktop_views module graph must be GC'd"

        # Loading a second copy reuses the single atexit registration and flushes only live stores.
        mod2 = load_isolated(pkg2)
        assert len(registered) == 1, "reloads must not register additional atexit callbacks"
        flushed = []
        mod2._desktop_view_store.flush = lambda: flushed.append("mod2")
        holder = sys.modules[api.desktop_views._DESKTOP_VIEWS_ATEXIT]
        assert f"{pkg1}.desktop_views" not in holder.refs
        assert holder.refs[f"{pkg2}.desktop_views"] is mod2._desktop_view_store
        holder.dispatcher(holder.lock, holder.refs)
        assert flushed == ["mod2"]
        mod2._unregister_desktop_views_atexit()
        assert f"{pkg2}.desktop_views" not in holder.refs
    finally:
        drop_pkg(pkg1)
        drop_pkg(pkg2)
        holder = sys.modules.get(api.desktop_views._DESKTOP_VIEWS_ATEXIT)
        if holder is not None and hasattr(holder, "dispatcher"):
            atexit.unregister(holder.dispatcher)
