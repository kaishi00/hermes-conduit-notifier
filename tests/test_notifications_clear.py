"""Content-free notification clears (notifications.clear): validation, store,
routes, E2E thread token, and the pre_llm_call / clarify / approval triggers."""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import importlib.util
import json
import pathlib
import sys
import threading
import time
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path("/tmp")
    sys.modules["hermes_constants"] = _hermes_constants
if "tools.clarify_tool" not in sys.modules:
    _tools = sys.modules.setdefault("tools", types.ModuleType("tools"))
    _tools.__path__ = getattr(_tools, "__path__", [])
    _clarify_tool = types.ModuleType("tools.clarify_tool")

    def _strip_recommended(text):
        stripped = str(text).strip()
        suffix = "(Recommended)"
        if stripped.casefold().endswith(suffix.casefold()):
            return stripped[:-len(suffix)].strip()
        return stripped

    _clarify_tool.strip_recommended = _strip_recommended
    sys.modules["tools.clarify_tool"] = _clarify_tool


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


notifications_clear = _load("conduit_notifications_clear_test", ROOT / "notifications_clear.py")
ClearStore = notifications_clear.ClearStore

_spec = importlib.util.spec_from_file_location("conduit_plugin_api_notifications_clear", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)

# One isolated plugin package for the event builder, client, and hooks.
PACKAGE = "conduit_push_clear_test"
if PACKAGE not in sys.modules:
    _pkg_spec = importlib.util.spec_from_file_location(PACKAGE, ROOT / "__init__.py",
                                                       submodule_search_locations=[str(ROOT)])
    _pkg = importlib.util.module_from_spec(_pkg_spec)
    sys.modules[PACKAGE] = _pkg
    _pkg_spec.loader.exec_module(_pkg)
plugin = sys.modules[PACKAGE]
events = sys.modules[f"{PACKAGE}.events"]
client = sys.modules[f"{PACKAGE}.client"]
e2e = sys.modules[f"{PACKAGE}.e2e"]


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


# --- Validation and store ----------------------------------------------------


def test_validate_bounds_the_clear_and_refuses_one_with_no_identifier():
    clear = notifications_clear.validate({
        "kind": "waiting", "session_ids": ["s-1", "s-1", "s-2"], "chat": "root",
        "slot": "a" * 16, "request_id": "conduit-push-abcd", "room": "room-zoo",
        "room_name": "content never rides", "title": "never", "token": "b" * 16,
    })
    assert clear == {
        "kind": "waiting", "session_ids": ["s-1", "s-2"], "chat": "root",
        "slot": "a" * 16, "request_id": "conduit-push-abcd", "room": "room-zoo",
    }
    assert notifications_clear.validate({"session_ids": ["s-1"]})["kind"] == "completion"
    assert notifications_clear.validate({"session_ids": [], "request_id": "abcd"})["request_id"] == "abcd"
    assert notifications_clear.validate({"room": "room-zoo"}) == {"kind": "completion", "session_ids": [], "room": "room-zoo"}
    token = notifications_clear.validate({"session_ids": ["s-1"], "token": "c" * 16}, allow_token=True)
    assert token["token"] == "c" * 16
    for body in (
        None, [], {}, {"kind": "completion"}, {"kind": "other", "session_ids": ["s"]},
        {"session_ids": "s-1"}, {"session_ids": []}, {"session_ids": [""]},
        {"session_ids": [1]}, {"session_ids": ["s\n"]}, {"session_ids": ["s"] * 17},
        {"session_ids": ["s"], "slot": "A" * 16}, {"session_ids": ["s"], "request_id": "x"},
        {"session_ids": ["s"], "room": "/bad"}, {"session_ids": ["s"], "chat": 7},
    ):
        with pytest.raises(ValueError):
            notifications_clear.validate(body)
    with pytest.raises(ValueError):
        notifications_clear.validate({"session_ids": ["s"], "token": "z" * 16}, allow_token=True)


def test_store_seq_is_monotonic_persisted_and_same_target_coalesces_within_two_seconds(tmp_path):
    clock = Clock()
    store = ClearStore(tmp_path, clock=clock)
    clear = {"kind": "completion", "session_ids": ["s-1"], "chat": "root"}
    assert store.record(clear) == 1
    clock.now += 1.9
    assert store.record(clear) == 1, "identical target within two seconds coalesces"
    assert store.clears(0)["clears"] == [{"seq": 1, "at": 1000.0, **clear}]
    clock.now += 0.2
    assert store.record(clear) == 2, "past two seconds it records again"
    clock.now += 0.1
    other = {"kind": "completion", "session_ids": ["s-2"]}
    assert store.record(other) == 3, "a different target is recorded"
    clock.now += 0.1
    assert store.record(clear) == 2, "an earlier matching target within two seconds still coalesces"
    assert store.record({"kind": "waiting", "session_ids": ["s-1"], "request_id": "abcd"}) == 4
    assert ClearStore(tmp_path, clock=clock).clears(1)["seq"] == 4
    assert [entry["seq"] for entry in store.clears(1)["clears"]] == [2, 3, 4]
    assert store.clears() == {"seq": 4, "clears": []}
    assert (tmp_path / notifications_clear.FILE_NAME).stat().st_mode & 0o777 == 0o600


def test_store_keeps_twenty_four_hours_and_the_newest_two_hundred(tmp_path):
    clock = Clock(1_000_000.0)
    store = ClearStore(tmp_path, clock=clock)
    for index in range(205):
        assert store.record({"session_ids": [f"s-{index}"]}) == index + 1
    state = store.clears(0)
    assert state["seq"] == 205
    assert len(state["clears"]) == 200
    assert state["clears"][0]["seq"] == 6 and state["clears"][-1]["seq"] == 205
    clock.now += 24 * 3600 + 1
    assert store.clears(0) == {"seq": 205, "clears": []}
    assert store.record({"session_ids": ["new"]}) == 206
    assert [entry["seq"] for entry in store.clears(0)["clears"]] == [206]


def test_a_malformed_store_file_reads_as_no_clears(tmp_path):
    (tmp_path / notifications_clear.FILE_NAME).write_text("{not json")
    store = ClearStore(tmp_path, clock=Clock())
    assert store.clears(0) == {"seq": 0, "clears": []}
    assert store.record({"session_ids": ["s"]}) == 1


# --- Event shape, content-free guarantees, E2E token --------------------------


def test_clear_event_is_content_free_with_the_capability_and_clear_id():
    event = events.clear_event(
        profile="work", kind="waiting", session_ids=["s-1"], chat="root",
        request_id="conduit-push-ab12", room="room-zoo",
    )
    assert event["event_id"].startswith("clear:")
    assert len(event["event_id"]) == len("clear:") + 32
    assert event["type"] == "notifications.clear"
    assert event["profile"] == "work"
    assert "notifications-clear" in event["plugin_capabilities"]
    assert event["clear"] == {
        "kind": "waiting", "session_ids": ["s-1"], "chat": "root",
        "request_id": "conduit-push-ab12", "room": "room-zoo",
    }
    allowed = {"event_id", "type", "plugin_version", "plugin_capabilities", "profile", "clear"}
    assert set(event) == allowed
    for field in ("title", "body", "decision", "call", "place", "session_title"):
        assert field not in event and field not in event["clear"]
    room_only = events.clear_event(profile="work", room="room-zoo")
    assert room_only is not None and room_only["clear"] == {
        "kind": "completion", "session_ids": [], "room": "room-zoo"}
    assert events.clear_event(profile="work", kind="completion") is None, "no identifier is refused"
    assert events.clear_event(kind="completion", session_ids=["s"], slot="bad") is None


def _keys():
    kid = "0123456789abcdef0123456789abcdef"
    return kid, bytes(range(32))


def test_plaintext_pairing_sends_no_token_and_redaction_never_touches_the_clear():
    event = events.clear_event(profile="work", session_ids=["s-1"], chat="root")
    state = {"relay_url": "https://relay.test", "credential": "c",
             "installation_id": "inst", "gateway_id": "gw"}
    before = json.dumps(event)
    outgoing = client.build_outgoing(event, state)
    assert outgoing == event and "token" not in outgoing["clear"]
    assert "e2e" not in outgoing
    redacted = {**state, "redact_content": True, "redact_key": "k" * 64}
    still = client.build_outgoing(event, redacted)
    assert still == event and "e2e" not in still and "token" not in still["clear"]
    assert json.dumps(event) == before, "building never mutates the queued event"
    # Even called directly, redact_event keeps the content-free clear intact.
    direct = events.redact_event({**event, "title": "secret", "body": "secret",
                                  "session_title": "secret", "place": "secret"})
    assert direct["clear"] == event["clear"] and "title" not in direct and "body" not in direct
    assert "place" not in direct and "session_title" not in direct


@pytest.mark.parametrize("seed_kind,clear,seed", [
    ("chat", {"session_ids": ["s-1"], "chat": "root-chat"}, "root-chat"),
    ("session", {"session_ids": ["s-1"]}, "s-1"),
    ("slot", {"session_ids": ["s-1"], "chat": "root-chat", "slot": "a" * 16}, "slot:" + "a" * 16),
    ("request", {"session_ids": [], "request_id": "conduit-push-abcd"}, "conduit-push-abcd"),
    ("room", {"session_ids": [], "room": "room-zoo"}, "room-zoo"),
])
def test_e2e_pairing_adds_the_matching_hmac_thread_token_and_never_seals(seed_kind, clear, seed):
    kid, secret = _keys()
    keys = e2e.derive_keys(kid, secret)
    event = events.clear_event(profile="work", kind="waiting", **clear)
    state = {
        "relay_url": "https://relay.test", "credential": "c", "installation_id": "inst",
        "gateway_id": "gw", "e2e": {"kid": kid, "secret": e2e.b64u(secret)},
    }
    outgoing = client.build_outgoing(event, state)
    assert "e2e" not in outgoing and outgoing["type"] == "notifications.clear"
    assert outgoing["clear"]["token"] == e2e.thread_token(keys, seed)
    assert "token" not in event["clear"], "the queued event is not mutated"
    # Redaction on (an explicit choice) still leaves the clear and its token alone.
    outgoing = client.build_outgoing(event, {**state, "redact_content": True, "redact_key": "r" * 64})
    assert outgoing["clear"]["token"] == e2e.thread_token(keys, seed)
    assert outgoing["event_id"] == event["event_id"], "not re-keyed by redaction"
    assert "e2e" not in outgoing


def test_e2e_token_is_per_pairing():
    kid, secret = _keys()
    event = events.clear_event(profile="work", session_ids=["s-1"])
    first = {"relay_url": "https://relay.test", "credential": "c", "installation_id": "i1",
             "gateway_id": "g1", "e2e": {"kid": kid, "secret": e2e.b64u(secret)}}
    second = {"relay_url": "https://relay.test", "credential": "d", "installation_id": "i2",
              "gateway_id": "g2", "e2e": {"kid": kid, "secret": e2e.b64u(b"z" * 32)}}
    one = client.build_outgoing(event, first)["clear"]["token"]
    two = client.build_outgoing(event, second)["clear"]["token"]
    assert one != two and "token" not in event["clear"]


# --- Routes -------------------------------------------------------------------


class FakeClient:
    def __init__(self):
        self.events = []
        self.fail = None

    def enqueue(self, event):
        if self.fail:
            raise self.fail
        self.events.append(event)
        return True


@pytest.fixture()
def route_home(tmp_path, monkeypatch):
    homes = {"default": tmp_path / "default", "furina": tmp_path / "furina"}
    for path in homes.values():
        path.mkdir()
    scope = contextvars.ContextVar("clear_route_scope", default="default")

    @contextlib.contextmanager
    def profile_scope(profile):
        token = scope.set(profile or "default")
        try:
            yield
        finally:
            scope.reset(token)

    fake = FakeClient()
    monkeypatch.setattr(api.core, "_profile_scope", profile_scope)
    monkeypatch.setattr(api.notifications, "_cron_home", lambda: homes[scope.get()])
    monkeypatch.setattr(api.notifications.self_update, "_plugin_client", lambda: fake)
    for limiter in (api.notifications._notifications_clear_limiter, api.notifications._cron_limiter):
        limiter._mints.clear()
    return homes, fake


def _http():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_post_clear_records_and_emits_and_get_clears_polls_per_profile(route_home):
    homes, fake = route_home
    http = _http()
    body = {"session_ids": ["s-1"], "kind": "completion", "request_id": "conduit-push-ab12"}
    response = http.post(f"{BASE}/notifications/clear?profile=furina", json=body)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "seq": 1}
    assert len(fake.events) == 1
    event = fake.events[0]
    assert event["type"] == "notifications.clear" and event["profile"] == "furina"
    assert event["clear"]["session_ids"] == ["s-1"]
    assert event["clear"]["request_id"] == "conduit-push-ab12"

    listed = http.get(f"{BASE}/notifications/clears?profile=furina&after=0")
    assert listed.status_code == 200 and listed.headers["cache-control"] == "no-store"
    body_out = listed.json()
    assert body_out["ok"] is True and body_out["seq"] == 1
    [entry] = body_out["clears"]
    assert entry["seq"] == 1 and entry["kind"] == "completion"
    assert entry["session_ids"] == ["s-1"] and entry["request_id"] == "conduit-push-ab12"
    assert isinstance(entry["at"], (int, float))

    assert http.get(f"{BASE}/notifications/clears?profile=furina").json() == {
        "ok": True, "seq": 1, "clears": []}
    assert http.get(f"{BASE}/notifications/clears?profile=furina&after=1").json()["clears"] == []
    room = http.post(f"{BASE}/notifications/clear?profile=furina", json={"room": "room-zoo"})
    assert room.status_code == 200 and room.json() == {"ok": True, "seq": 2}
    assert fake.events[-1]["clear"] == {
        "kind": "completion", "session_ids": [], "room": "room-zoo"}
    assert http.get(f"{BASE}/notifications/clears?profile=furina&after=1").json()["clears"][-1]["room"] == "room-zoo"
    assert http.get(f"{BASE}/notifications/clears").json()["seq"] == 0, "profile-scoped store"
    assert (homes["furina"] / notifications_clear.FILE_NAME).exists()
    assert not (homes["default"] / notifications_clear.FILE_NAME).exists()


@pytest.mark.parametrize("body", [
    [], {}, {"session_ids": []}, {"session_ids": ["s"], "kind": "loud"},
    {"session_ids": ["s"], "slot": "nope"}, {"session_ids": ["s"] * 17},
])
def test_a_malformed_clear_is_a_400(route_home, body):
    response = _http().post(f"{BASE}/notifications/clear", json=body)
    assert response.status_code == 400 and response.headers["cache-control"] == "no-store"


def test_a_malformed_after_is_a_400(route_home):
    assert _http().get(f"{BASE}/notifications/clears?after=soon").status_code == 400


@pytest.mark.parametrize("read_seq", [7, None])
def test_a_store_failure_still_emits_the_clear_and_answers_a_valid_seq(route_home, monkeypatch, read_seq):
    _homes, fake = route_home
    module = api.notifications._notifications_clear()

    class FailingStore:
        def record(self, clear):
            raise OSError("disk full")

        def clears(self, after=None):
            if read_seq is None:
                raise OSError("unreadable")
            return {"seq": read_seq, "clears": []}

    monkeypatch.setattr(module, "ClearStore", lambda home: FailingStore())
    response = _http().post(f"{BASE}/notifications/clear", json={"session_ids": ["s-1"]})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "seq": read_seq or 0}
    assert len(fake.events) == 1 and fake.events[0]["type"] == "notifications.clear"


def test_a_clear_emission_failure_never_breaks_the_route(route_home):
    homes, fake = route_home
    fake.fail = RuntimeError("legacy relay refused invalid_event_type")
    http = _http()
    response = http.post(f"{BASE}/notifications/clear", json={"session_ids": ["s-1"]})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "seq": 1}
    assert ClearStore(homes["default"]).clears(0)["clears"][0]["session_ids"] == ["s-1"]


# --- Hooks --------------------------------------------------------------------


@pytest.fixture()
def hook_env(tmp_path, monkeypatch):
    import hermes_constants

    captured = []
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(plugin, "_current_profile", lambda: "work")
    monkeypatch.setattr(plugin, "_guest_turn", lambda *args, **kwargs: False)
    monkeypatch.setattr(plugin, "_chat_root", lambda session_id: "root-chat")
    monkeypatch.setattr(plugin, "_home_room", lambda session_id: ("room-zoo", "Zoo trip"))
    monkeypatch.setattr(plugin.client, "enqueue", captured.append)
    monkeypatch.setattr(plugin, "_is_child", lambda session_id: False)
    monkeypatch.setattr(plugin.forks, "inside", lambda: False)
    return tmp_path, captured


def _clear_events(captured):
    return [event for event in captured if event.get("type") == "notifications.clear"]


def test_pre_llm_call_records_and_emits_a_completion_clear_for_a_user_turn(hook_env):
    tmp_path, captured = hook_env
    plugin._pre_llm_call(session_id="sess-1", turn_id="t-1", user_message="hello")
    clears = _clear_events(captured)
    assert len(clears) == 1
    event = clears[0]
    assert event["clear"] == {
        "kind": "completion", "session_ids": ["sess-1"], "chat": "root-chat", "room": "room-zoo"}
    assert event["profile"] == "work"
    assert not any(field in event for field in ("title", "body", "session_title", "place"))
    recorded = ClearStore(tmp_path).clears(0)["clears"]
    assert recorded == [{"seq": 1, "at": recorded[0]["at"], **event["clear"]}]


def test_pre_llm_call_skips_child_fork_guest_and_blank_messages(hook_env, monkeypatch):
    _tmp_path, captured = hook_env
    plugin._pre_llm_call(session_id="sess-1", turn_id="t-1")
    plugin._pre_llm_call(session_id="sess-1", turn_id="t-2", user_message="   ")
    assert _clear_events(captured) == []
    monkeypatch.setattr(plugin, "_is_child", lambda session_id: True)
    plugin._pre_llm_call(session_id="sess-1", turn_id="t-3", user_message="hello")
    assert _clear_events(captured) == []
    monkeypatch.setattr(plugin, "_is_child", lambda session_id: False)
    monkeypatch.setattr(plugin, "_guest_turn", lambda *args, **kwargs: True)
    plugin._pre_llm_call(session_id="sess-1", turn_id="t-4", user_message="hello")
    assert _clear_events(captured) == []
    monkeypatch.setattr(plugin, "_guest_turn", lambda *args, **kwargs: False)
    monkeypatch.setattr(plugin.forks, "inside", lambda: True)
    plugin._pre_llm_call(session_id="sess-1", turn_id="t-5", user_message="hello")
    assert _clear_events(captured) == []


def test_post_approval_response_emits_a_waiting_clear_for_non_guests(hook_env, monkeypatch):
    tmp_path, captured = hook_env
    monkeypatch.setattr(plugin.calls, "cancel_alerts", lambda *args, **kwargs: None)
    plugin._post_approval_response(session_id="sess-1", session_key="run-1", choice="once")
    clears = _clear_events(captured)
    assert len(clears) == 1
    assert clears[0]["clear"] == {
        "kind": "waiting", "session_ids": ["run-1", "sess-1"], "chat": "root-chat", "room": "room-zoo"}
    assert clears[0]["profile"] == "work"
    assert ClearStore(tmp_path).clears(0)["clears"][0]["kind"] == "waiting"
    captured.clear()
    monkeypatch.setattr(plugin, "_approval_route", lambda *args: ("guest", ()))
    plugin._post_approval_response(session_id="sess-1", session_key="run-1", choice="once")
    assert _clear_events(captured) == []
    monkeypatch.setattr(plugin, "_approval_route", lambda *args: ("owner", ()))
    monkeypatch.setattr(plugin.forks, "inside", lambda: True)
    plugin._post_approval_response(session_id="sess-1", session_key="run-1", choice="once")
    assert _clear_events(captured) == []


@pytest.fixture()
def loop_env(tmp_path, monkeypatch):
    import hermes_constants

    loop = sys.modules[f"{PACKAGE}.clarify_loop"]
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(loop, "POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(loop, "_shown_profile", lambda: "work")
    monkeypatch.setattr(loop, "chat_root", lambda session_id: "root-chat")
    monkeypatch.setattr(events, "chat_root", lambda session_id: "root-chat")
    monkeypatch.setattr(loop.calls, "note_waiting", lambda *args, **kwargs: True)
    monkeypatch.setattr(loop.calls, "alert", lambda *args, **kwargs: None)
    monkeypatch.setattr(loop.calls, "forget_waiting_card", lambda *args, **kwargs: None)
    monkeypatch.setattr(loop.calls, "taken_answers", lambda request_id: None)
    monkeypatch.setattr(loop.calls, "has_call_answers", lambda request_id: False)
    monkeypatch.setattr(sys.modules[f"{PACKAGE}.work_tool"], "wait_pushed", lambda *args, **kwargs: None)

    class Fake:
        def __init__(self, polls):
            self.poll_results = list(polls)
            self.enqueued = []
            self.cancelled = []
            self.poll_ids = []

        def load_state(self):
            return {"credential": "x"}

        def notifications_paused(self):
            return False

        def poll_decision(self, request_id):
            self.poll_ids.append(request_id)
            return self.poll_results.pop(0) if self.poll_results else {"status": "pending"}

        def enqueue(self, event):
            self.enqueued.append(event)
            return True

        def cancel_decision(self, request_id):
            self.cancelled.append(request_id)
            return True

    fake = Fake([])
    monkeypatch.setattr(loop.client, "load_state", fake.load_state)
    monkeypatch.setattr(loop.client, "notifications_paused", fake.notifications_paused)
    monkeypatch.setattr(loop.client, "poll_decision", fake.poll_decision)
    monkeypatch.setattr(loop.client, "enqueue", fake.enqueue)
    monkeypatch.setattr(loop.client, "cancel_decision", fake.cancel_decision)
    return tmp_path, loop, fake


def _blocking_original(result="native"):
    release = threading.Event()

    def original(args):
        release.wait(5)
        return result

    return original, release


def test_clarify_loop_emits_a_waiting_clear_when_the_relay_answer_settles(loop_env):
    tmp_path, loop, fake = loop_env
    fake.poll_results = [{"status": "answered", "answer": "Red"}]
    original, release = _blocking_original()
    try:
        result = loop.middleware(tool_name="clarify", args={"question": "Color?", "choices": ["Red", "Blue"]},
                                 next_call=original, session_id="sess-1")
    finally:
        release.set()
    assert "Red" in result
    input_event = next(event for event in fake.enqueued if event["type"] == "input.needed")
    clears = [event for event in fake.enqueued if event["type"] == "notifications.clear"]
    assert len(clears) == 1
    clear = clears[0]
    assert clear["clear"]["kind"] == "waiting"
    assert clear["clear"]["request_id"] == input_event["decision"]["request_id"]
    assert clear["clear"]["session_ids"] == ["sess-1"]
    assert clear["clear"]["chat"] == "root-chat"
    assert clear["profile"] == "work"
    recorded = ClearStore(tmp_path).clears(0)["clears"]
    assert recorded[-1]["kind"] == "waiting"
    assert recorded[-1]["request_id"] == input_event["decision"]["request_id"]


def test_clarify_loop_emits_a_waiting_clear_on_a_rejected_answer_and_release(loop_env):
    tmp_path, loop, fake = loop_env
    fake.poll_results = [{"status": "rejected"}]
    original, release = _blocking_original()
    try:
        result = loop.middleware(tool_name="clarify", args={"question": "Color?", "choices": ["Red", "Blue"]},
                                 next_call=original, session_id="sess-1")
    finally:
        release.set()
    assert "timed_out" in result
    input_event = next(event for event in fake.enqueued if event["type"] == "input.needed")
    clears = [event for event in fake.enqueued if event["type"] == "notifications.clear"]
    assert len(clears) == 1
    assert clears[0]["clear"]["request_id"] == input_event["decision"]["request_id"]
    assert ClearStore(tmp_path).clears(0)["clears"][-1]["request_id"] == input_event["decision"]["request_id"]

def test_pre_llm_call_skips_pulse_automation_workstream_and_hidden_wakes(hook_env, monkeypatch):
    tmp_path, captured = hook_env
    seed = ClearStore(tmp_path)
    assert seed.record({"kind": "completion", "session_ids": ["sess-unread"]}) == 1

    monkeypatch.setattr(plugin, "_pulse_note", lambda *args: "Pulse note")
    plugin._pre_llm_call(session_id="sess-unread", turn_id="t-pulse", user_message="Pulse delivery check p1-1.")
    assert _clear_events(captured) == []

    monkeypatch.setattr(plugin, "_pulse_note", lambda *args: None)
    monkeypatch.setattr(plugin, "_automation_turn", lambda platform, session_id: True)
    plugin._pre_llm_call(session_id="sess-unread", turn_id="t-auto", user_message="Run this silently")
    assert _clear_events(captured) == []
    monkeypatch.setattr(plugin, "_automation_turn", lambda platform, session_id: False)

    monkeypatch.setattr(plugin.work_tool, "is_workstream", lambda session_id: True)
    plugin._pre_llm_call(session_id="sess-unread", turn_id="t-work", user_message="Continue the work")
    assert _clear_events(captured) == []
    monkeypatch.setattr(plugin.work_tool, "is_workstream", lambda session_id: False)

    wake = "Work update from your workstreams. W1 finished."
    plugin._pre_llm_call(session_id="sess-unread", turn_id="t-wake", user_message=wake)
    assert _clear_events(captured) == []

    nudge = "[Conduit] It has been 10 minutes since your last reply."
    hidden_history = [{"role": "user", "content": nudge, "display_kind": "hidden"}]
    plugin._pre_llm_call(session_id="sess-unread", turn_id="t-nudge", user_message=nudge,
                         conversation_history=hidden_history)
    assert _clear_events(captured) == []
    assert ClearStore(tmp_path).clears()["seq"] == 1, "the unread notification stays uncleared"
    # An ordinary user row in the history still clears.
    plugin._pre_llm_call(session_id="sess-unread", turn_id="t-user", user_message="hello",
                         conversation_history=[{"role": "user", "content": "hello"}])
    assert len(_clear_events(captured)) == 1


def _stub_approval(monkeypatch):
    monkeypatch.setattr(plugin.calls, "note_waiting", lambda *args, **kwargs: False)
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin.calls, "follow_approval", lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin.calls, "cancel_alerts", lambda *args, **kwargs: None)
    for name in ("needs_you", "steps_wait", "wait_pushed", "answered", "steps_resume"):
        monkeypatch.setattr(plugin.work_tool, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin.work_tool, "wait_title", lambda session_id: "")


def _scope(seed):
    return hashlib.sha256(("gw-clear:" + seed).encode()).hexdigest()[:16]


def test_approval_clear_seeds_from_session_key_and_matches_alert_thread(hook_env, monkeypatch):
    _tmp, captured = hook_env
    _stub_approval(monkeypatch)
    monkeypatch.setattr(plugin, "enqueue", captured.append)
    chat_root_for = lambda sid: "root-key" if sid == "run-key" else "root-chat"
    monkeypatch.setattr(plugin, "_chat_root", chat_root_for)
    monkeypatch.setattr(events, "chat_root", chat_root_for)
    monkeypatch.setattr(plugin, "_home_room",
                        lambda sid: ("room-key", "Key room") if sid == "run-key" else ("room-chat", "Chat room"))
    plugin._pre_approval_request(session_key="run-key", session_id="chat-id", description="Run the migration",
                                 turn_id="t-approval", surface="ask")
    plugin._post_approval_response(session_key="run-key", session_id="chat-id", choice="once", surface="ask")
    alert = next(event for event in captured if event["type"] == "approval.needed")
    clear = next(event for event in captured if event["type"] == "notifications.clear")
    assert alert["session_id"] == "run-key" and alert["chat"] == "root-key"
    assert alert["room"] == {"id": "room-chat"}
    assert clear["clear"]["session_ids"] == ["run-key", "chat-id"]
    assert clear["clear"]["chat"] == "root-key" and clear["clear"]["room"] == "room-chat"
    alert_seed = alert.get("chat") or alert["session_id"]
    clear_seed = clear["clear"].get("chat") or clear["clear"]["session_ids"][0]
    assert _scope(alert_seed) == _scope(clear_seed), "plaintext scoped thread ids match"

    kid, secret = _keys()
    keys = e2e.derive_keys(kid, secret)
    state = {"relay_url": "https://relay.test", "credential": "c", "installation_id": "inst",
             "gateway_id": "gw-clear", "e2e": {"kid": kid, "secret": e2e.b64u(secret)}}
    sealed_alert = client.build_outgoing(alert, state)
    clear_out = client.build_outgoing(clear, state)
    assert sealed_alert["e2e"]["tok"] == clear_out["clear"]["token"]
    assert sealed_alert["e2e"]["tok"] == e2e.thread_token(keys, alert_seed)


def test_approval_clear_room_fallback_uses_the_raw_session_id_after_routing_is_lost(hook_env, monkeypatch):
    _tmp, captured = hook_env
    _stub_approval(monkeypatch)
    monkeypatch.setattr(plugin, "enqueue", captured.append)
    monkeypatch.setattr(plugin, "_chat_root", lambda sid: "root-key" if sid == "run-key" else "root-chat")
    monkeypatch.setattr(plugin, "_home_room",
                        lambda sid: ("room-key", "Key room") if sid == "run-key" else ("room-chat", "Chat room"))
    plugin._pre_approval_request(session_key="run-key", session_id="chat-id", description="Run the migration",
                                 turn_id="t-approval", surface="ask")
    # A plugin restart/eviction loses the in-memory routing between alert and answer.
    with plugin._approval_routings_lock:
        plugin._approval_routings.clear()
    plugin._post_approval_response(session_key="run-key", session_id="chat-id", choice="once", surface="ask")
    clear = next(event for event in captured if event["type"] == "notifications.clear")
    assert clear["clear"]["room"] == "room-chat", "the clear keeps the alert's room from the raw session id"
    assert clear["clear"]["session_ids"] == ["run-key", "chat-id"]


def test_smart_surface_approval_response_emits_no_waiting_clear(hook_env, monkeypatch):
    _tmp, captured = hook_env
    _stub_approval(monkeypatch)
    plugin._post_approval_response(session_id="sess-1", session_key="run-1", choice="smart_approve",
                                   surface="smart")
    assert _clear_events(captured) == []


def test_clarify_waiting_clear_matches_question_alert_thread_when_ids_differ(loop_env):
    _tmp, loop, fake = loop_env
    fake.poll_results = [{"status": "answered", "answer": "Red"}]
    original, release = _blocking_original()
    try:
        loop.middleware(tool_name="clarify", args={"question": "Color?", "choices": ["Red", "Blue"]},
                        next_call=original, session_id="chat-1", session_key="run-key")
    finally:
        release.set()
    alert = next(event for event in fake.enqueued if event["type"] == "input.needed")
    clear = next(event for event in fake.enqueued if event["type"] == "notifications.clear")
    assert alert["session_id"] == "chat-1"
    assert clear["clear"]["session_ids"] == ["chat-1"]
    assert alert.get("chat") == clear["clear"].get("chat") == "root-chat"
    alert_seed = alert.get("chat") or alert["session_id"]
    clear_seed = clear["clear"].get("chat") or clear["clear"]["session_ids"][0]
    assert _scope(alert_seed) == _scope(clear_seed), "plaintext scoped thread ids match"

    kid, secret = _keys()
    keys = e2e.derive_keys(kid, secret)
    state = {"relay_url": "https://relay.test", "credential": "c", "installation_id": "inst",
             "gateway_id": "gw-clear", "e2e": {"kid": kid, "secret": e2e.b64u(secret)}}
    sealed_alert = client.build_outgoing(alert, state)
    clear_out = client.build_outgoing(clear, state)
    assert sealed_alert["e2e"]["tok"] == clear_out["clear"]["token"]
    assert sealed_alert["e2e"]["tok"] == e2e.thread_token(keys, alert_seed)
    assert clear_out["clear"]["token"] == e2e.thread_token(keys, alert_seed)


@pytest.mark.parametrize("profile,namespace,choice", [
    ("default", "main", "once"), ("work", "work", "deny"), ("main", "main~", "once"),
])
def test_local_approval_opens_its_stored_chat_and_still_answers_and_clears_by_key(
        hook_env, monkeypatch, profile, namespace, choice):
    home, captured = hook_env
    sid, key = _local_turn(monkeypatch, home, profile, namespace)
    plugin._pre_approval_request(session_key=key, session_id=sid, description="Check the fixture",
                                 command="fixture", surface="gateway")
    plugin._post_approval_response(session_key=key, session_id=sid, choice=choice, surface="gateway")
    alert, = [event for event in captured if event["type"] == "approval.needed"]
    clear, = [event for event in captured if event["type"] == "notifications.clear"]
    kid, secret = _keys()
    keys = e2e.derive_keys(kid, secret)
    state = {"installation_id": "inst", "gateway_id": "gw-clear", "e2e": {"kid": kid, "secret": e2e.b64u(secret)}}
    for redact in (False, True):
        outgoing = client.build_outgoing(alert, dict(state, redact_content=redact, redact_key="fixture"))
        inner = e2e.open_event(outgoing, keys, installation_id="inst", gateway_id="gw-clear")
        assert inner["stored_session_id"] == sid and inner["profile"] == profile
        assert inner["decision"]["session_key"] == inner["session_id"] == key
        assert "stored_session_id" not in outgoing
        assert outgoing["e2e"]["tok"] == client.build_outgoing(clear, state)["clear"]["token"]
    assert clear["clear"]["session_ids"] == [key, sid]
    assert "stored_session_id" not in client.build_outgoing(alert, {})
    assert alert["decision"]["choices"] == ["once", "deny"]
    assert alert["decision"]["command_sha"] == hashlib.sha256(b"fixture").hexdigest()


def _local_turn(monkeypatch, home, profile="work", namespace="work", fault=""):
    _stub_approval(monkeypatch)
    monkeypatch.setattr(plugin, "_current_profile", lambda: profile)
    monkeypatch.setattr(plugin, "_chat_root", events.chat_root)
    monkeypatch.setattr(plugin, "_home_room", lambda *_: None)
    monkeypatch.setattr(plugin, "enqueue", plugin.client.enqueue)
    monkeypatch.setattr(plugin, "_approval_source_muted", lambda *_: False)
    sid = "local-" + "a" * 64
    if fault == "foreign-namespace":
        namespace = "other"
    key = f"agent:{namespace}:local:dm:{sid}"
    origin = dict(chat_id=sid, user_id="owner", platform="local", chat_type="dm", profile=profile)
    binding = types.SimpleNamespace(session_id=sid, route=key, principal_id="owner", profile_id=str(home),
                                    legacy_session_id=None, entry=dict(session_key=key, session_id=sid, origin=origin))
    row = types.SimpleNamespace(session_id=sid, session_key=key, chat_id=sid, user_id="owner", chat_type="dm",
                                profile_name=profile, hidden=True)
    if fault == "ambiguous":
        binding.entry["session_id"] = "other"
    if fault == "principal":
        row.user_id = "other"
    if fault == "profile":
        binding.profile_id = str(home / "other")
    if fault == "origin":
        origin["profile"] = "other"
    if fault == "route":
        row.session_key = "other"
    if fault == "receipt":
        binding.route = "other"
    if fault == "legacy":
        binding.legacy_session_id = sid

    @contextlib.contextmanager
    def reader(path, **kwargs):
        if path != home or fault == "unavailable":
            raise OSError("unavailable")
        yield types.SimpleNamespace(
            scope=types.SimpleNamespace(profile_dir=home, name=profile),
            sessions=types.SimpleNamespace(get=lambda name: row if name == sid else None),
            bindings=types.SimpleNamespace(receipt=lambda name: binding if name == sid else None,
                                           validate_lineage=lambda _: "other" if fault == "stale" else sid))

    monkeypatch.setitem(sys.modules, "persistence_assembly", types.SimpleNamespace(open_persistence_reader=reader))
    return sid, key


@pytest.mark.parametrize("fault", ["missing", "different", "prefix", "foreign", "principal", "profile",
                                   "origin", "route", "receipt", "legacy", "stale", "unavailable",
                                   "ambiguous", "foreign-namespace"])
def test_local_approval_does_not_guess_a_chat(hook_env, monkeypatch, fault):
    home, captured = hook_env
    sid, key = _local_turn(monkeypatch, home, fault=fault)
    sid = {"missing": None, "different": "other"}.get(fault, sid)
    key = {"prefix": "other:" + key, "foreign": key.replace(":work:", ":other:")}.get(fault, key)
    plugin._pre_approval_request(session_key=key, session_id=sid, description="Check the fixture", surface="gateway")
    alert, = [event for event in captured if event["type"] == "approval.needed"]
    assert alert["decision"]["session_key"] == key
    assert "stored_session_id" not in alert
