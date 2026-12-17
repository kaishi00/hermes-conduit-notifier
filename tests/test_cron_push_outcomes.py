"""What each scheduled run's push came to (notifier issue 1490): the store,
the delivery worker's ends, the turn hooks' reasons and the dashboard route."""

import importlib.util
import json
import os
import pathlib
import socket
import sys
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
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _private_copy(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


client = _private_copy("conduit_push._client_push_outcomes_under_test", ROOT / "client.py")
outcomes = client.cron_push_outcomes
api = _private_copy("conduit_plugin_api_push_outcomes", ROOT / "dashboard" / "plugin_api.py")
Store = outcomes.OutcomeStore


def _event(n=1):
    return {"event_id": f"response:{n:016x}", "type": "response.ready", "title": "Hermes", "body": "Done."}


def _runs(home, job=None):
    return Store(home).runs(job)


# --- The store ---------------------------------------------------------------


def _record(**devices):
    return {"devices": {name: {"outcome": o, "reason": r, "at": 100.0} for name, (o, r) in devices.items()},
            "updated_at": 100.0}


@pytest.mark.parametrize("devices, expected", [
    ({"a": ("failed", "unreachable"), "b": ("delivered", "")}, ("delivered", "")),
    ({"a": ("pending", ""), "b": ("failed", "unreachable")}, ("pending", "")),
    ({"a": ("uncertain", "timed_out"), "b": ("failed", "unreachable")}, ("uncertain", "timed_out")),
    ({"a": ("muted", "device_preferences"), "b": ("failed", "relay_refused:429")}, ("muted", "device_preferences")),
    ({"a": ("failed", "relay_refused:429"), "b": ("failed", "unreachable")}, ("failed", "relay_refused:429")),
])
def test_devices_combine_so_a_failure_means_no_device_got_it_or_may_have(devices, expected):
    assert outcomes.combined(_record(**devices), now=101.0) == expected


def test_a_device_left_pending_by_a_dead_process_is_uncertain():
    record = _record(a=("pending", ""))
    assert outcomes.combined(record, now=100.0 + outcomes.STALE_S - 1) == ("pending", "")
    assert outcomes.combined(record, now=100.0 + outcomes.STALE_S + 1) == ("uncertain", "host_stopped")


def test_a_run_is_final_only_once_no_device_still_retries(tmp_path):
    push = _event()
    outcomes.watch(tmp_path, push, job="daily", execution="7")
    outcomes.queued(push, "phone")
    outcomes.queued(push, "ipad")
    outcomes.settled(push, "phone", "delivered")
    [row] = _runs(tmp_path)
    assert (row["outcome"], row["final"], row["devices"]) == ("delivered", False, {"delivered": 1, "pending": 1})
    outcomes.settled(push, "ipad", "failed", "unreachable")
    [row] = _runs(tmp_path)
    assert (row["outcome"], row["final"]) == ("delivered", True)


def test_a_stale_device_counts_as_uncertain_too(tmp_path):
    clock = [1000.0]
    store = Store(tmp_path, clock=lambda: clock[0])
    store.start("x:7", job="daily", execution="7", session_id=None, event="e")
    store.set_device("x:7", "phone", "pending", "", event="e")
    clock[0] += outcomes.STALE_S + 1
    [row] = store.runs()
    assert (row["outcome"], row["final"], row["devices"]) == ("uncertain", True, {"uncertain": 1})


def test_a_run_is_filed_by_its_execution_else_its_chat(tmp_path):
    outcomes.note(tmp_path, "muted", "job_muted", job="daily", execution="7", session_id="local-run")
    outcomes.note(tmp_path, "muted", "nothing_to_report", job="daily", session_id="cron_daily_20261217_080000")
    outcomes.note(tmp_path, "muted", "job_muted", job="other", execution="9")
    rows = _runs(tmp_path, "daily")
    assert {(r["execution_id"], r["session_id"], r["reason"]) for r in rows} == {
        ("7", "local-run", "job_muted"), (None, "cron_daily_20261217_080000", "nothing_to_report")}
    assert all(r["final"] and r["outcome"] == "muted" for r in rows)
    assert len(_runs(tmp_path)) == 3
    assert (tmp_path / outcomes.FILE_NAME).stat().st_mode & 0o777 == 0o600


def test_the_newest_push_for_a_run_replaces_the_last_and_the_old_ones_end_is_ignored(tmp_path):
    reply, failure = _event(1), _event(2)
    outcomes.watch(tmp_path, reply, job="daily", execution="7")
    outcomes.watch(tmp_path, failure, job="daily", execution="7")
    outcomes.settled(reply, "phone", "delivered")  # the dropped reply's late end
    outcomes.queued(failure, "phone")
    [row] = _runs(tmp_path)
    assert (row["outcome"], row["final"]) == ("pending", False)
    outcomes.settled(failure, "phone", "failed", "unreachable")
    [row] = _runs(tmp_path)
    assert (row["outcome"], row["reason"], row["devices"]) == ("failed", "unreachable", {"failed": 1})


def test_a_call_in_the_pushs_place_is_uncertain_until_its_fallback_goes(tmp_path):
    push = _event()
    outcomes.watch(tmp_path, push, job="daily", execution="7")
    outcomes.held(push, "uncertain", "call")
    assert _runs(tmp_path)[0]["outcome"] == "uncertain"
    outcomes.queued(push, "phone")
    outcomes.settled(push, "phone", "delivered")
    assert _runs(tmp_path)[0]["outcome"] == "delivered"


def test_a_fallback_queued_before_the_call_is_noted_keeps_its_devices_outcome(tmp_path):
    push = _event()
    outcomes.watch(tmp_path, push, job="daily", execution="7")
    outcomes.queued(push, "phone")
    outcomes.held(push, "uncertain", "call")
    outcomes.settled(push, "phone", "delivered")
    assert _runs(tmp_path)[0]["outcome"] == "delivered"


def test_a_device_with_an_unreadable_time_still_reads(tmp_path):
    push = _event()
    outcomes.watch(tmp_path, push, job="daily", execution="7")
    outcomes.queued(push, "phone")
    path = tmp_path / outcomes.FILE_NAME
    state = json.loads(path.read_text())
    [record] = state["runs"].values()
    [device] = record["devices"].values()
    device["at"] = "soon"
    path.write_text(json.dumps(state))
    assert _runs(tmp_path)[0]["execution_id"] == "7"


def test_a_fallback_refused_before_its_queue_after_a_call_is_its_devices_outcome(tmp_path):
    # The call gave up after its wait; its fallback then found the pairing paused.
    push = _event()
    outcomes.watch(tmp_path, push, job="daily", execution="7")
    outcomes.held(push, "uncertain", "call")
    outcomes.settled(push, "phone", "failed", "paused_after_refusal")
    [row] = _runs(tmp_path)
    assert (row["outcome"], row["reason"], row["devices"]) == ("failed", "paused_after_refusal", {"failed": 1})


def test_the_store_keeps_the_newest_runs_and_drops_old_ones(tmp_path, monkeypatch):
    monkeypatch.setattr(outcomes, "MAX_RUNS", 2)
    clock = [1000.0]
    store = Store(tmp_path, clock=lambda: clock[0])
    for n in ("1", "2", "3"):
        clock[0] += 1
        store.start(f"x:{n}", job="daily", execution=n, session_id=None, event="")
    assert [r["execution_id"] for r in store.runs()] == ["3", "2"]
    clock[0] += outcomes.KEEP_S + 10
    assert store.runs() == []


def test_an_unreadable_file_reads_as_no_runs(tmp_path):
    (tmp_path / outcomes.FILE_NAME).write_text("{not json")
    assert _runs(tmp_path) == []


# --- The delivery worker -----------------------------------------------------


class _Answers:
    """A relay stand-in: each send gets the next answer (a dict) or raises it."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def __call__(self, event, state, timeout=15.0):
        answer = self.answers.pop(0) if self.answers else {"accepted": True, "delivered": True}
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture()
def paired(tmp_path, monkeypatch):
    path = tmp_path / "conduit-push.json"
    monkeypatch.setattr(client, "state_path", lambda: path)
    monkeypatch.setattr(client, "RETRY_DELAYS", (0.01, 0.01, 0.01), raising=False)
    monkeypatch.setattr(client, "_note_push", lambda ok, error=None: None)
    client._refusals.clear()
    client.save_state({"credential": "inst.gw.secret", "installation_id": "inst", "gateway_id": "gw",
                       "gateway_name": "box", "relay_url": "https://relay.invalid"})

    def send(*answers):
        monkeypatch.setattr(client, "_send", _Answers(*answers))
        event = _event()
        outcomes.watch(tmp_path, event, job="daily", execution="7")
        assert client.enqueue(event)
        client._events.join()
        [row] = _runs(tmp_path)
        return row["outcome"], row["reason"]

    return send


def test_a_push_the_relay_handed_on_is_delivered(paired):
    assert paired({"accepted": True, "delivered": True}) == ("delivered", None)


def test_a_duplicate_counts_as_delivered(paired):
    assert paired({"accepted": True, "duplicate": True}) == ("delivered", None)


def test_a_push_the_devices_preferences_declined_is_muted(paired):
    assert paired({"accepted": True, "delivered": False}) == ("muted", "device_preferences")


def test_a_refusal_is_a_failure_with_its_status(paired):
    assert paired(client.RelayRejected(413, "event_too_large")) == ("failed", "relay_refused:413:event_too_large")


def test_no_connection_after_every_retry_is_a_failure(paired):
    refused = client.urllib.error.URLError(ConnectionRefusedError(61, "refused"))
    assert paired(refused, refused, refused, refused) == ("failed", "unreachable")


def test_a_timeout_keeps_the_push_uncertain_through_a_later_sure_failure(paired):
    refused = client.urllib.error.URLError(ConnectionRefusedError(61, "refused"))
    assert paired(socket.timeout("timed out"), refused, refused, refused) == ("uncertain", "timed_out")


def test_a_retry_that_lands_after_a_timeout_is_delivered(paired):
    assert paired(socket.timeout("timed out"), {"accepted": True, "delivered": True}) == ("delivered", None)


def test_a_duplicate_after_a_timeout_is_uncertain(paired):
    # The timed-out try reached the relay, which may have declined it for the device's settings.
    assert paired(socket.timeout("timed out"), {"accepted": True, "duplicate": True}) == ("uncertain", "timed_out")


def test_a_push_dropped_by_an_unload_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "state_path", lambda: tmp_path / "conduit-push.json")
    client.save_state({"credential": "inst.gw.secret", "installation_id": "inst", "gateway_id": "gw",
                       "gateway_name": "box", "relay_url": "https://relay.invalid"})
    monkeypatch.setattr(client, "_start_worker_locked", lambda: None)  # nothing sends it
    event = _event()
    outcomes.watch(tmp_path, event, job="daily", execution="7")
    assert client.enqueue(event)
    client.stop()
    try:
        assert (_runs(tmp_path)[0]["outcome"], _runs(tmp_path)[0]["reason"]) == ("failed", "plugin_stopped")
    finally:
        client.start()


def test_a_push_offered_to_a_stopped_plugin_failed(tmp_path, monkeypatch):
    event = _event()
    outcomes.watch(tmp_path, event, job="daily", execution="7")
    client.stop()
    try:
        assert client.enqueue(event) is False
        assert (_runs(tmp_path)[0]["outcome"], _runs(tmp_path)[0]["reason"]) == ("failed", "plugin_stopped")
    finally:
        client.start()


def test_a_push_with_no_pairing_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "state_path", lambda: tmp_path / "conduit-push.json")
    monkeypatch.setattr(client, "other_devices", lambda main=None: [])
    event = _event()
    outcomes.watch(tmp_path, event, job="daily", execution="7")
    assert client.enqueue(event) is False
    assert _runs(tmp_path)[0]["outcome"] == "failed" and _runs(tmp_path)[0]["reason"] == "unpaired"


def test_an_unwatched_push_writes_nothing(paired, tmp_path, monkeypatch):
    monkeypatch.setattr(client, "_send", _Answers())
    assert client.enqueue(_event(99))
    client._events.join()
    assert not (tmp_path / outcomes.FILE_NAME).exists()


def test_a_push_still_pending_at_exit_is_uncertain(tmp_path):
    event = _event()
    outcomes.watch(tmp_path, event, job="daily", execution="7")
    outcomes.queued(event, "phone")
    outcomes.unfinished_at_exit()
    assert (_runs(tmp_path)[0]["outcome"], _runs(tmp_path)[0]["reason"]) == ("uncertain", "host_stopped")


# --- The dashboard route -----------------------------------------------------


@pytest.fixture
def route(tmp_path, monkeypatch):
    monkeypatch.setattr(api.notifications, "_cron_home", lambda: tmp_path)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_the_route_serves_one_jobs_runs_without_text_or_devices(route, tmp_path):
    outcomes.note(tmp_path, "muted", "job_muted", job="daily", execution="7", session_id="local-run")
    outcomes.note(tmp_path, "muted", "job_muted", job="other", execution="9")
    response = route.get(f"{BASE}/cron/push-outcomes", params={"job_id": "daily"})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["ok"] is True and body["keep_days"] == 30
    [row] = body["runs"]
    assert set(row) == {"job_id", "execution_id", "session_id", "outcome", "reason", "final", "devices", "updated_at"}
    assert (row["job_id"], row["execution_id"], row["outcome"], row["reason"]) == ("daily", "7", "muted", "job_muted")
    assert len(route.get(f"{BASE}/cron/push-outcomes").json()["runs"]) == 2
    assert json.loads((tmp_path / outcomes.FILE_NAME).read_text())["version"] == 1


def test_the_route_refuses_a_bad_job_id(route):
    assert route.get(f"{BASE}/cron/push-outcomes", params={"job_id": "../x"}).status_code == 400
