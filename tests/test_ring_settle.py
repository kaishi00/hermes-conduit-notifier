"""A computer answering a call tells the relay, which stops the phone and the
Watch (notifier#1368). The relay's handle for a ring is a secret: kept apart,
used once, and never in an answer, the rings feed or a log."""

import contextlib
import contextvars
import importlib.util
import json
import logging
import os
import pathlib
import sys
import threading
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants

_spec = importlib.util.spec_from_file_location("conduit_plugin_api_ring_settle", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)
calls_store = api.hermes_calls._calls_store()
CallStore = calls_store.CallStore

RELAY = "https://relay.example.test"
RING_ID = "r" * 22
TOKEN = "T" * 21 + "k" * 22  # 43 characters
CALL = "a1" * 12
OTHER_CALL = "b2" * 12
HANDLE = {"id": RING_ID, "token": TOKEN}
PRESENT = {"hold_s": 90, "device": "computer", "call_id": CALL}


class Rejected(RuntimeError):
    def __init__(self, status, detail=""):
        super().__init__(f"rejected ({status})")
        self.status = status
        self.detail = detail


class FakeRelay:
    """Stands in for client.py: what the settle asks of it, and what it sees."""

    def __init__(self, scope):
        self.scope = scope
        self.takes = True
        self.takes_error = None
        self.results = []
        self.seen = []
        self.scopes = []
        self.gate = None

    def relay_takes(self, state, capability):
        self.scopes.append(self.scope.get())
        self.seen.append(("takes", capability, state.get("relay_url")))
        if self.takes_error:
            raise self.takes_error
        return self.takes

    def request_json(self, url, *, method, payload=None, credential="", timeout=15.0):
        self.scopes.append(self.scope.get())
        if self.gate is not None:
            self.gate.wait(5)
        self.seen.append(("post", url, method, payload, credential, timeout))
        result = self.results.pop(0) if self.results else {"settled": True, "notified": True}
        if isinstance(result, BaseException):
            raise result
        return result

    @property
    def posts(self):
        return [item for item in self.seen if item[0] == "post"]


@pytest.fixture()
def scope():
    return contextvars.ContextVar("conduit_scope", default="default")


@pytest.fixture()
def relay(scope, monkeypatch):
    fake = FakeRelay(scope)
    monkeypatch.setattr(api.self_update, "_plugin_client", lambda: fake)
    return fake


@pytest.fixture()
def waits(monkeypatch):
    slept = []
    monkeypatch.setattr(api.hermes_calls, "_sleep", slept.append)
    return slept


@pytest.fixture()
def home(tmp_path, scope, monkeypatch):
    """Two profiles' homes; ``?profile=`` sets the scope as Hermes does."""
    homes = {"default": tmp_path / "default", "furina": tmp_path / "furina"}
    for path in homes.values():
        path.mkdir()

    @contextlib.contextmanager
    def profile_scope(profile):
        token = scope.set(profile or "default")
        try:
            yield
        finally:
            scope.reset(token)

    monkeypatch.setattr(api.core, "_calls_home", lambda: homes[scope.get()])
    monkeypatch.setattr(api.core, "_pairing_state_path", lambda: homes[scope.get()] / "conduit-push.json")
    monkeypatch.setattr(api.core, "_profile_scope", profile_scope)
    for limiter in (api.hermes_calls._calls_limiter, api.hermes_calls._rings_limiter):
        limiter._mints.clear()
    for name, path in homes.items():
        (path / "conduit-push.json").write_text(json.dumps(
            {"credential": f"cred-{name}", "installation_id": "i", "gateway_id": "g", "relay_url": f"https://{name}.relay.test"}))
    return homes


def _http():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def _ring(home, call_id=CALL, handle=HANDLE, **kwargs):
    CallStore(home).add_ring({"id": call_id, "kind": "done", "title": "Build", "session_ids": ["s-1"]},
                             name="Aerith", title="Hermes wants to talk", body="It finished.", handle=handle,
                             relay_url=f"https://{home.name}.relay.test", **kwargs)


def _settled():
    """Waits for the settle threads the request started."""
    for thread in threading.enumerate():
        if thread.name == "conduit-ring-settle":
            thread.join(5)


def _present(http, body=PRESENT, query=""):
    response = http.put(f"{BASE}/calls/presence{query}", json=body)
    _settled()
    return response


def test_a_computer_answering_a_ringing_call_settles_it_with_the_relay_once(home, relay):
    _ring(home["default"])
    http = _http()
    response = _present(http)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "status": "present"}
    assert relay.seen == [
        ("takes", "ring-computer-settle", "https://default.relay.test"),
        ("post", f"https://default.relay.test/v1/rings/{RING_ID}/settled", "POST",
         {"token": TOKEN, "by": "computer", "outcome": "answered"}, "", 5.0),
    ]
    # The renewal, and a second answer for the same ring, settle nothing more.
    assert _present(http, {"hold_s": 90}).status_code == 200
    assert _present(http).status_code == 200
    assert len(relay.posts) == 1


@pytest.mark.parametrize("outcome", ["declined", "missed"])
def test_a_declined_or_missed_ring_is_never_settled(home, relay, outcome):
    _ring(home["default"])
    CallStore(home["default"]).record_outcome(CALL, ["s-1"], outcome)
    assert _present(_http()).status_code == 200
    assert relay.seen == []


def test_the_newest_ring_fallback_never_settles(home, relay):
    # A plain PUT answers the newest ring, but only the ring the desktop names settles.
    _ring(home["default"])
    http = _http()
    for body in ({"hold_s": 90}, {"hold_s": 90, "device": "computer"},
                 {"hold_s": 90, "call_id": CALL}, {"hold_s": 90, "device": "phone", "call_id": CALL},
                 {"hold_s": 90, "device": "computer", "call_id": OTHER_CALL}):
        assert _present(http, body).status_code == 200
    assert relay.seen == []
    assert CallStore(home["default"]).rings()["rings"][0]["state"] == "answered"


def test_a_ring_a_plain_presence_answered_first_still_settles_once(home, relay):
    _ring(home["default"])
    http = _http()
    assert _present(http, {"hold_s": 90}).status_code == 200
    assert CallStore(home["default"]).rings()["rings"][0]["state"] == "answered"
    assert relay.seen == []
    _present(http)
    _present(http)
    assert len(relay.posts) == 1


def test_a_hang_up_does_not_settle_or_spend_the_handle(home, relay):
    _ring(home["default"])
    http = _http()
    assert _present(http, {**PRESENT, "hold_s": 0}).status_code == 200
    assert relay.seen == []
    _present(http)
    assert len(relay.posts) == 1


def test_a_ring_older_than_the_answer_window_never_settles(tmp_path):
    clock = types.SimpleNamespace(now=1_000_000.0)
    store = CallStore(tmp_path, clock=lambda: clock.now)
    store.add_ring({"id": CALL, "kind": "done", "title": "x", "session_ids": ["s-1"]}, handle=HANDLE)
    clock.now += calls_store.RING_ANSWER_WINDOW_S + 1
    assert store.set_presence_settling(90, "computer", CALL)[1] is None
    clock.now += 1
    store.add_ring({"id": OTHER_CALL, "kind": "done", "title": "x", "session_ids": ["s-1"]}, handle=HANDLE)
    assert store.set_presence_settling(90, "computer", OTHER_CALL)[1] == {**HANDLE, "at": clock.now}


def test_the_settle_uses_the_profile_the_request_names(home, relay, scope):
    _ring(home["furina"], call_id=CALL)
    response = _present(_http(), query="?profile=furina")
    assert response.status_code == 200
    assert [item[1] for item in relay.posts] == [f"https://furina.relay.test/v1/rings/{RING_ID}/settled"]
    # The thread ran in the request's context: the profile scope held there.
    assert relay.scopes == ["furina", "furina"]
    assert CallStore(home["default"]).rings()["rings"] == []


def test_a_relay_that_lacks_the_capability_gets_no_settle(home, relay):
    relay.takes = False
    _ring(home["default"])
    assert _present(_http()).status_code == 200
    assert relay.posts == []


def test_a_relay_whose_capabilities_cannot_be_read_gets_no_settle_and_the_call_goes_on(home, relay):
    relay.takes_error = Rejected(503)
    _ring(home["default"])
    assert _present(_http()).json() == {"ok": True, "status": "present"}
    assert relay.posts == []


def test_an_unpaired_profile_settles_nothing(home, relay):
    _ring(home["default"])
    (home["default"] / "conduit-push.json").unlink()
    CallStore(home["default"]).note_computer()  # a computer alone can still hold presence
    assert _present(_http()).status_code == 200
    assert relay.seen == []


@pytest.mark.parametrize("first,posts,pauses", [
    (Rejected(404), 1, 0),
    (Rejected(409), 1, 0),
    (Rejected(400), 1, 0),
    (Rejected(403), 1, 0),
    (Rejected(500), 2, 1),
    (Rejected(429), 2, 1),
    (OSError("down"), 2, 1),
])
def test_the_settle_retries_once_after_a_second_only_where_it_may_help(home, relay, waits, first, posts, pauses):
    relay.results = [first]
    _ring(home["default"])
    assert _present(_http()).status_code == 200
    assert len(relay.posts) == posts
    assert waits == [1.0] * pauses


def test_a_failing_retry_gives_up_after_two_tries(home, relay, waits):
    relay.results = [Rejected(502), Rejected(502), {"settled": True}]
    _ring(home["default"])
    assert _present(_http()).status_code == 200
    assert len(relay.posts) == 2


def test_the_answer_does_not_wait_for_the_relay(home, relay):
    relay.gate = threading.Event()
    _ring(home["default"])
    try:
        response = _http().put(f"{BASE}/calls/presence", json=PRESENT)
        assert response.status_code == 200
        assert relay.posts == []
    finally:
        relay.gate.set()
        _settled()
    assert len(relay.posts) == 1


@pytest.mark.parametrize("body", [{"hold_s": 90, "device": 5}, {"hold_s": 90, "call_id": 5},
                                  {"hold_s": 90, "device": ["computer"]}, {"hold_s": 90, "call_id": {}}])
def test_a_presence_device_or_call_of_the_wrong_type_is_refused(home, relay, body):
    assert _http().put(f"{BASE}/calls/presence", json=body).status_code == 400


def test_a_device_that_is_not_a_computer_is_ignored(home, relay):
    _ring(home["default"])
    response = _present(_http(), {"hold_s": 90, "device": "toaster", "call_id": CALL})
    assert response.json() == {"ok": True, "status": "present"}
    assert relay.seen == []


def test_the_token_is_in_no_answer_and_no_log(home, relay, caplog):
    caplog.set_level(logging.DEBUG)
    relay.results = [Rejected(500), Rejected(409)]
    _ring(home["default"])
    http = _http()
    seen = [
        _present(http).text,
        http.get(f"{BASE}/calls/rings").text,
        http.get(f"{BASE}/calls").text,
        http.put(f"{BASE}/calls/presence", json=PRESENT).text,
    ]
    assert len(relay.posts) == 2
    # A second ring settles at once: every kind of outcome gets logged.
    second = {"id": "q" * 22, "token": "S" * 43}
    _ring(home["default"], call_id=OTHER_CALL, handle=second)
    seen.append(_present(http, {**PRESENT, "call_id": OTHER_CALL}).text)
    assert len(relay.posts) == 3
    for text in [*seen, caplog.text]:
        for secret in (TOKEN, RING_ID, second["token"], second["id"]):
            assert secret not in text
    assert "relay.test" not in caplog.text
    assert "settled" in caplog.text and "already done" in caplog.text  # the outcome kinds are logged


# --- The store ------------------------------------------------------------


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def _raw(tmp_path):
    return json.loads((tmp_path / calls_store.FILE_NAME).read_text())


def test_the_handle_is_kept_beside_the_ring_and_never_in_it(tmp_path):
    store = CallStore(tmp_path, clock=Clock())
    store.add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]}, handle=HANDLE)
    raw = _raw(tmp_path)
    assert raw["ring_handles"] == {CALL: {**HANDLE, "at": 1_000_000.0}}
    assert all("token" not in ring and "handle" not in ring and "ring" not in ring for ring in raw["rings"])
    assert TOKEN not in json.dumps(store.rings())
    assert TOKEN not in json.dumps(store.set_presence_settling(90)[0])
    assert TOKEN not in json.dumps(store.set_presence(90))


def test_set_presence_keeps_its_signature_and_its_answer(tmp_path):
    store = CallStore(tmp_path, clock=Clock())
    assert store.set_presence(90) == {"status": "present"}
    assert store.set_presence(0) == {"status": "away"}
    assert CallStore(tmp_path / "nowhere").set_presence(0) == {"status": "away"}


@pytest.mark.parametrize("handle", [
    None, "x", [], {}, {"id": RING_ID}, {"token": TOKEN},
    {"id": "r" * 21, "token": TOKEN}, {"id": "r" * 23, "token": TOKEN},
    {"id": RING_ID, "token": "T" * 42}, {"id": RING_ID, "token": "T" * 44},
    {"id": "r" * 21 + "/", "token": TOKEN}, {"id": RING_ID, "token": "T" * 42 + "+"},
    {"id": RING_ID, "token": "T" * 42 + "\n"}, {"id": 1, "token": 2},
])
def test_only_a_handle_of_the_relays_shape_is_kept(tmp_path, handle):
    store = CallStore(tmp_path, clock=Clock())
    store.add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]}, handle=handle)
    assert _raw(tmp_path)["ring_handles"] == {}
    assert store.set_presence_settling(90, "computer", CALL)[1] is None


def test_a_resent_call_keeps_the_first_handle(tmp_path):
    store = CallStore(tmp_path, clock=Clock())
    store.add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]}, handle=HANDLE)
    store.add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]}, handle={"id": "z" * 22, "token": "z" * 43})
    assert store.set_presence_settling(90, "computer", CALL)[1]["id"] == RING_ID


def test_the_handle_survives_a_load_expires_and_is_capped(tmp_path):
    clock = Clock()
    store = CallStore(tmp_path, clock=clock)
    store.add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]}, handle=HANDLE)
    clock.now += calls_store.RING_TTL_S - 1
    assert CallStore(tmp_path, clock=clock)._load()["ring_handles"][CALL]["id"] == RING_ID
    clock.now += 2
    assert CallStore(tmp_path, clock=clock)._load()["ring_handles"] == {}
    for index in range(calls_store.MAX_RINGS + 4):
        clock.now += 1
        store.add_ring({"id": f"call-{index:04d}", "kind": "done", "session_ids": ["s-1"]},
                       handle={"id": f"{index:022d}", "token": "t" * 43})
    kept = store._load()["ring_handles"]
    assert len(kept) == calls_store.MAX_RINGS and "call-0019" in kept and "call-0000" not in kept


def test_a_handle_is_taken_out_in_the_same_lock_so_it_is_used_once(tmp_path):
    store = CallStore(tmp_path, clock=Clock())
    store.add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]}, handle=HANDLE)
    first = store.set_presence_settling(90, "computer", CALL)[1]
    assert first is not None and first["token"] == TOKEN
    assert store.set_presence_settling(90, "computer", CALL)[1] is None
    assert _raw(tmp_path)["ring_handles"] == {}


def test_a_second_named_put_never_gets_the_handle_of_a_declined_or_missed_ring_either(tmp_path):
    for outcome in ("declined", "missed"):
        (tmp_path / outcome).mkdir()
        store = CallStore(tmp_path / outcome, clock=Clock())
        store.add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]}, handle=HANDLE)
        store.record_outcome(CALL, ["s-1"], outcome)
        assert store.set_presence_settling(90, "computer", CALL)[1] is None
        assert store.rings()["rings"][0]["state"] == "answered"  # the first PUT flipped it
        assert store.set_presence_settling(90, "computer", CALL)[1] is None
        assert _raw(tmp_path / outcome)["ring_handles"] == {}


@pytest.mark.parametrize("outcome", ["declined", "missed"])
def test_two_named_puts_after_a_decline_or_miss_settle_nothing(home, relay, outcome):
    _ring(home["default"])
    CallStore(home["default"]).record_outcome(CALL, ["s-1"], outcome)
    http = _http()
    assert _present(http).status_code == 200
    assert _present(http).status_code == 200
    assert relay.seen == []


def test_an_answer_with_no_settleable_ring_logs_one_line_without_an_id(home, relay, caplog):
    caplog.set_level(logging.INFO)
    _ring(home["default"])
    CallStore(home["default"]).record_outcome(CALL, ["s-1"], "declined")
    http = _http()
    for body in (PRESENT, {**PRESENT, "call_id": OTHER_CALL}):
        caplog.clear()
        assert _present(http, body).status_code == 200
        lines = [r.getMessage() for r in caplog.records if "ring settle" in r.getMessage()]
        assert lines == ["Conduit ring settle skipped: no settleable ring for this answer"]
        assert CALL not in caplog.text and OTHER_CALL not in caplog.text
    caplog.clear()
    assert _present(http, {"hold_s": 90}).status_code == 200  # no settle asked: nothing said
    assert "ring settle" not in caplog.text


def test_a_ring_the_relay_calls_too_old_is_logged_as_too_old_not_already_done(home, relay, caplog):
    caplog.set_level(logging.INFO)
    relay.results = [Rejected(409, "ring_too_old")]
    _ring(home["default"])
    assert _present(_http()).status_code == 200
    assert "too old" in caplog.text and "already done" not in caplog.text
    caplog.clear()
    relay.results = [Rejected(409, "ring_settled")]
    _ring(home["default"], call_id=OTHER_CALL, handle={"id": "q" * 22, "token": "S" * 43})
    _present(_http(), {**PRESENT, "call_id": OTHER_CALL})
    assert "already done (409)" in caplog.text and "too old" not in caplog.text


def test_the_settle_goes_to_the_relay_stored_with_the_handle_and_never_one_the_relay_names(home, relay):
    _ring(home["default"])
    assert _present(_http()).status_code == 200
    assert [item[1] for item in relay.posts] == [f"https://default.relay.test/v1/rings/{RING_ID}/settled"]
    store = CallStore(home["furina"])
    store.add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]},
                   handle={**HANDLE, "relay_url": "https://evil.test"}, relay_url="https://furina.relay.test")
    assert store.set_presence_settling(90, "computer", CALL)[1]["relay_url"] == "https://furina.relay.test"


@pytest.mark.parametrize("stored,said", [
    (None, "no relay on record"),
    ("http://relay.example.test", "not allowed"),
    ("https://other.relay.test", "moved to another relay"),
])
def test_a_ring_with_no_usable_relay_on_record_settles_nothing(home, relay, caplog, stored, said):
    caplog.set_level(logging.INFO)
    CallStore(home["default"]).add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]}, handle=HANDLE,
                                        relay_url=stored)
    assert _present(_http()).status_code == 200
    assert relay.seen == []
    assert said in caplog.text


def test_two_threads_answering_one_ring_take_its_handle_once(tmp_path):
    store = CallStore(tmp_path, clock=Clock())
    store.add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]}, handle=HANDLE)
    barrier, results = threading.Barrier(2), []

    def answer():
        barrier.wait(5)
        results.append(store.set_presence_settling(90, "computer", CALL)[1])

    threads = [threading.Thread(target=answer) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not any(thread.is_alive() for thread in threads)
    assert len([result for result in results if result is not None]) == 1


# --- Declined outcomes settle the relay ring too (desktop#1237) --------


def _post_outcome(http, body, query=""):
    response = http.post(f"{BASE}/calls/outcomes{query}", json=body)
    _settled()
    return response


def test_a_missed_outcome_settles_nothing_at_the_relay(home, relay):
    # hermes-conduit issue 5499: the iPhone that reports a miss has stopped
    # ringing, and iOS kills Conduit over a stop push that finds no call.
    _ring(home["default"])
    response = _post_outcome(_http(), {"call_id": CALL, "session_ids": ["s-1"], "outcome": "missed"})
    assert response.json() == {"ok": True, "status": "recorded"}
    assert relay.seen == []
    # Computers still ringing for it stop all the same.
    assert CallStore(home["default"]).rings()["rings"][0]["state"] == "missed"


def test_a_declined_outcome_stops_the_ring_at_the_relay(home, relay):
    _ring(home["default"])
    http = _http()
    body = {"call_id": CALL, "session_ids": ["s-1"], "outcome": "declined", "kind": "done", "title": "Build"}
    response = _post_outcome(http, body)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "status": "recorded"}
    assert relay.seen == [
        ("takes", "ring-computer-settle", "https://default.relay.test"),
        ("post", f"https://default.relay.test/v1/rings/{RING_ID}/settled", "POST",
         {"token": TOKEN, "by": "computer", "outcome": "declined"}, "", 5.0),
    ]
    store = CallStore(home["default"])
    assert store.rings()["rings"][0]["state"] == "declined"
    assert _raw(home["default"])["ring_handles"] == {}
    # A retried report records once and settles nothing more.
    assert _post_outcome(http, body).json() == {"ok": True, "status": "recorded"}
    assert len(relay.posts) == 1
    # Presence after the decline never gets the spent handle either.
    assert _present(http).json() == {"ok": True, "status": "present"}
    assert len(relay.posts) == 1


def test_an_answered_ring_is_never_settled_declined_by_an_outcome(home, relay):
    _ring(home["default"])
    http = _http()
    assert _present(http, {"hold_s": 90}).status_code == 200  # plain presence answers the ring
    assert CallStore(home["default"]).rings()["rings"][0]["state"] == "answered"
    response = _post_outcome(http, {"call_id": CALL, "session_ids": ["s-1"], "outcome": "declined"})
    assert response.json() == {"ok": True, "status": "recorded"}
    assert relay.seen == []
    assert CallStore(home["default"]).rings()["rings"][0]["state"] == "answered"


def test_the_outcome_settle_goes_to_the_requests_profile_and_retries_like_presence(home, relay, waits):
    _ring(home["furina"])
    relay.results = [Rejected(500), {"settled": True, "notified": True}]
    response = _post_outcome(_http(), {"call_id": CALL, "session_ids": ["s-1"], "outcome": "declined"},
                             "?profile=furina")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "status": "recorded"}
    assert len(relay.posts) == 2
    assert waits == [1.0]
    assert {item[1] for item in relay.posts} == {f"https://furina.relay.test/v1/rings/{RING_ID}/settled"}
    assert relay.scopes == ["furina", "furina", "furina"]


def test_outcome_settling_only_pops_a_still_ringing_handle_inside_the_window(tmp_path):
    clock = Clock()
    store = CallStore(tmp_path, clock=clock)
    store.add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]}, handle=HANDLE)
    clock.now += calls_store.RING_ANSWER_WINDOW_S
    assert store.record_outcome_settling(CALL, ["s-1"], "declined") == ({"status": "recorded"}, None)
    assert _raw(tmp_path)["ring_handles"] != {}, "past the window the handle stays unredeemed"

    other = tmp_path / "other"
    other.mkdir()
    store = CallStore(other, clock=Clock())
    store.add_ring({"id": CALL, "kind": "done", "session_ids": ["s-1"]}, handle=HANDLE)
    result, handle = store.record_outcome_settling(CALL, ["s-1"], "declined")
    assert result == {"status": "recorded"} and handle == {**HANDLE, "at": 1_000_000.0}
    assert _raw(other)["ring_handles"] == {}
    assert store.record_outcome_settling(CALL, ["s-1"], "declined") == ({"status": "recorded"}, None)
