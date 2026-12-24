import os
import contextlib
import importlib
import importlib.util
import json
import pathlib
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

_spec = importlib.util.spec_from_file_location("conduit_plugin_api_calls", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    monkeypatch.setattr(api.core, "_pairing_state_path", lambda: tmp_path / "conduit-push.json")
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: contextlib.nullcontext())
    api.hermes_calls._calls_limiter._mints.clear()
    api.waiting._waiting_limiter._mints.clear()
    api.waiting._answer_limiter._mints.clear()
    api.hermes_calls._rings_limiter._mints.clear()
    return tmp_path


@pytest.fixture()
def paired(home):
    (home / "conduit-push.json").write_text(json.dumps({"credential": "c", "installation_id": "i", "gateway_id": "g"}))
    return home


def _http():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def _turn_calls_on(http):
    assert http.put(f"{BASE}/calls", json={"settings": {"enabled": True}}).status_code == 200


def test_status_reports_the_defaults_and_their_bounds(paired):
    response = _http().get(f"{BASE}/calls")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "ok": True,
        "paired": True,
        "can_ring": True,
        "settings": {"enabled": False, "when_asked": True, "decides": False, "alerts": False,
                     "quiet_at_screen": True, "ring_near_expiry": False, "min_gap_s": 120, "per_hour": 6, "per_day": 20, "rules": "",
                     "avoid_places": [], "avoid_unknown_place": False},
        "bounds": {
            "min_gap_s": {"min": 30, "max": 3600},
            "per_hour": {"min": 1, "max": 30},
            "per_day": {"min": 1, "max": 60},
        },
        "rules_max": 500,
        "watches": 0,
    }


def test_status_says_when_the_profile_is_not_paired(home):
    assert _http().get(f"{BASE}/calls").json()["paired"] is False
    assert _http().get(f"{BASE}/calls").json()["can_ring"] is False


def test_a_computer_asking_for_rings_can_ring_with_no_iphone(home):
    # Conduit on a computer with no iPhone: its asks for rings let calls ring it.
    http = _http()
    assert http.get(f"{BASE}/calls/rings").status_code == 200
    status = http.get(f"{BASE}/calls").json()
    assert status["paired"] is False and status["can_ring"] is True
    http.put(f"{BASE}/calls", json={"settings": {"enabled": True}})
    response = http.post(f"{BASE}/calls/watches", json={"session_ids": ["st-1"], "title": "Build"})
    assert response.status_code == 200, response.text


def test_a_computer_with_no_iphone_tells_hermes_of_a_missed_call(home):
    store = api.hermes_calls._calls_store().CallStore(home)
    store.add_ring({"id": "watch_abcdefgh", "kind": "done", "title": "Deploy", "session_ids": ["s1"]}, name="Atlas")
    http = _http()
    assert http.get(f"{BASE}/calls/rings").json()["paired"] is False
    response = http.post(f"{BASE}/calls/outcomes", json={
        "call_id": "watch_abcdefgh", "session_ids": ["s1"], "outcome": "missed", "kind": "done", "title": "Deploy"})
    assert response.status_code == 200, response.text
    assert [entry["outcome"] for entry in store.take_outcomes("s1")] == ["missed"]


def test_settings_change_and_persist(paired):
    http = _http()
    response = http.put(f"{BASE}/calls", json={"settings": {"enabled": True, "per_day": 40}})
    assert response.status_code == 200
    assert response.json()["settings"]["per_day"] == 40
    assert http.get(f"{BASE}/calls").json()["settings"]["enabled"] is True


@pytest.mark.parametrize("body", [
    {"settings": {"per_day": 61}},
    {"settings": {"min_gap_s": "120"}},
    {"settings": {"ring_tone": "loud"}},
    {"enabled": True},
    [],
])
def test_bad_settings_are_refused(paired, body):
    response = _http().put(f"{BASE}/calls", json=body)
    assert response.status_code == 400
    assert response.headers["cache-control"] == "no-store"


def test_a_watch_needs_a_paired_profile(home):
    response = _http().post(f"{BASE}/calls/watches", json={"session_ids": ["rt-1"], "title": "Job"})
    assert response.status_code == 409
    assert "paired" in response.json()["detail"]


def test_a_watch_needs_calls_on(paired):
    response = _http().post(f"{BASE}/calls/watches", json={"session_ids": ["rt-1"], "title": "Job"})
    assert response.status_code == 409
    assert response.json()["detail"] == "Calls are off for this Hermes profile"


def test_a_watch_is_registered_and_removed(paired):
    http = _http()
    _turn_calls_on(http)
    response = http.post(f"{BASE}/calls/watches", json={"session_ids": ["rt-1", "st-1"], "title": "Check the server"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "watching"
    assert http.get(f"{BASE}/calls").json()["watches"] == 1
    removed = http.delete(f"{BASE}/calls/watches/{body['id']}")
    assert removed.json() == {"ok": True, "removed": True}
    assert http.delete(f"{BASE}/calls/watches/{body['id']}").json() == {"ok": True, "removed": False}
    assert http.get(f"{BASE}/calls").json()["watches"] == 0


def test_a_job_that_already_ended_answers_ended(paired):
    http = _http()
    _turn_calls_on(http)
    # The job's turn ended in the agent process just before Conduit hung up.
    api.hermes_calls._calls_store().CallStore(paired).fire("rt-1", "done")
    response = http.post(f"{BASE}/calls/watches", json={"session_ids": ["rt-1"], "title": "Job", "ended_within_s": 300})
    assert response.json() == {"ok": True, "status": "ended", "outcome": "done"}


def test_a_watch_held_during_the_call_is_renewed_and_released(paired):
    http = _http()
    _turn_calls_on(http)
    watch_id = http.post(f"{BASE}/calls/watches", json={"session_ids": ["rt-1"], "title": "Job", "hold_s": 180}).json()["id"]
    assert http.put(f"{BASE}/calls/watches/{watch_id}", json={"hold_s": 180}).json() == {"ok": True, "status": "watching"}
    # The job ends during the call, then the user hangs up.
    assert api.hermes_calls._calls_store().CallStore(paired).fire("rt-1", "failed")["status"] == "held"
    released = http.put(f"{BASE}/calls/watches/{watch_id}", json={"hold_s": 0})
    assert released.json() == {"ok": True, "status": "ended", "outcome": "failed"}
    assert released.headers["cache-control"] == "no-store"
    assert http.put(f"{BASE}/calls/watches/{watch_id}", json={"hold_s": 0}).json() == {"ok": True, "status": "gone"}


@pytest.mark.parametrize("body", [{"hold_s": 601}, {"hold_s": "60"}, {}, []])
def test_a_bad_hold_is_refused(paired, body):
    http = _http()
    _turn_calls_on(http)
    watch_id = http.post(f"{BASE}/calls/watches", json={"session_ids": ["rt-1"], "title": "Job"}).json()["id"]
    assert http.put(f"{BASE}/calls/watches/{watch_id}", json=body).status_code == 400


def test_holding_a_malformed_watch_id_is_refused(paired):
    assert _http().put(f"{BASE}/calls/watches/not-a-watch", json={"hold_s": 0}).status_code == 400


@pytest.mark.parametrize("body", [{"session_ids": []}, {"session_ids": "rt-1"}, {"session_ids": ["bad\nid"]}, {},
                                  {"session_ids": ["rt-1"], "hold_s": 601}, {"session_ids": ["rt-1"], "ended_within_s": -1}])
def test_a_watch_needs_session_ids(paired, body):
    http = _http()
    _turn_calls_on(http)
    assert http.post(f"{BASE}/calls/watches", json=body).status_code == 400


def test_too_many_watches_is_429(paired):
    http = _http()
    _turn_calls_on(http)
    store = api.hermes_calls._calls_store().CallStore(paired)
    for index in range(20):
        store.add_watch([f"s{index}"], "Job")
    response = http.post(f"{BASE}/calls/watches", json={"session_ids": ["s20"], "title": "Job"})
    assert response.status_code == 429


def test_an_unknown_watch_id_is_refused(paired):
    assert _http().delete(f"{BASE}/calls/watches/not-a-watch").status_code == 400


def test_the_routes_are_rate_limited(paired):
    http = _http()
    for _ in range(api.hermes_calls.CALLS_LIMIT):
        assert http.get(f"{BASE}/calls").status_code == 200
    response = http.get(f"{BASE}/calls")
    assert response.status_code == 429
    assert response.headers["cache-control"] == "no-store"


def test_an_oversized_body_is_refused(paired):
    response = _http().post(f"{BASE}/calls/watches", content=b"{" + b" " * 5000 + b"}",
                            headers={"content-type": "application/json"})
    assert response.status_code == 413


def test_the_users_call_rules_change_and_persist(paired):
    http = _http()
    response = http.put(f"{BASE}/calls", json={"settings": {"rules": "Only if production is down. "}})
    assert response.status_code == 200
    assert response.json()["settings"]["rules"] == "Only if production is down."
    assert http.get(f"{BASE}/calls").json()["settings"]["rules"] == "Only if production is down."
    assert http.put(f"{BASE}/calls", json={"settings": {"rules": "x" * 501}}).status_code == 400


def test_new_settings_for_hermes_decides_and_alerts_change(paired):
    http = _http()
    response = http.put(f"{BASE}/calls", json={"settings": {"enabled": True, "decides": True, "alerts": True}})
    assert response.status_code == 200
    settings = http.get(f"{BASE}/calls").json()["settings"]
    assert (settings["decides"], settings["alerts"]) == (True, True)
    assert http.put(f"{BASE}/calls", json={"settings": {"alerts": "yes"}}).status_code == 400


def test_presence_holds_calls_during_a_live_voice_call(paired):
    http = _http()
    _turn_calls_on(http)
    present = http.put(f"{BASE}/calls/presence", json={"hold_s": 90})
    assert present.json() == {"ok": True, "status": "present"}
    assert present.headers["cache-control"] == "no-store"
    store = api.hermes_calls._calls_store().CallStore(paired)
    store.add_watch(["rt-1"], "Job")
    assert store.fire("rt-1", "done")["status"] == "busy"
    assert http.put(f"{BASE}/calls/presence", json={"hold_s": 0}).json() == {"ok": True, "status": "away"}


@pytest.mark.parametrize("body", [{"hold_s": 601}, {"hold_s": -1}, {}, []])
def test_a_bad_presence_is_refused(paired, body):
    assert _http().put(f"{BASE}/calls/presence", json=body).status_code == 400


def test_presence_needs_a_paired_profile(home):
    response = _http().put(f"{BASE}/calls/presence", json={"hold_s": 90})
    assert response.status_code == 409
    assert not (home / "conduit-calls.json").exists()


# --- Outcomes ----------------------------------------------------------------

def test_an_outcome_needs_a_paired_profile(home):
    body = {"call_id": "a1b2c3d4e5f6a1b2c3d4e5f6", "session_ids": ["rt-1"], "outcome": "missed"}
    response = _http().post(f"{BASE}/calls/outcomes", json=body)
    assert response.status_code == 409
    assert not (home / "conduit-calls.json").exists()


def test_a_declined_call_is_recorded_for_its_chat(paired):
    home = paired
    http = _http()
    body = {"call_id": "a1b2c3d4e5f6a1b2c3d4e5f6", "session_ids": ["rt-1", "st-1"], "outcome": "declined",
            "kind": "done", "title": "Deploy", "reason": "The deploy finished.", "age_s": 4}
    response = http.post(f"{BASE}/calls/outcomes", json=body)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "status": "recorded"}
    assert http.post(f"{BASE}/calls/outcomes", json=body).json() == {"ok": True, "status": "recorded"}
    taken = api.hermes_calls._calls_store().CallStore(home).take_outcomes("st-1")
    assert [(entry["outcome"], entry["reason"]) for entry in taken] == [("declined", "The deploy finished.")]


@pytest.mark.parametrize("body", [
    {"call_id": "a1b2c3d4e5f6a1b2c3d4e5f6", "session_ids": ["rt-1"], "outcome": "answered"},
    {"call_id": "", "session_ids": ["rt-1"], "outcome": "missed"},
    {"call_id": "a1b2c3d4e5f6a1b2c3d4e5f6", "outcome": "missed"},
    {"call_id": "a1b2c3d4e5f6a1b2c3d4e5f6", "session_ids": ["rt-1"], "outcome": "missed", "age_s": 1.5},
    [],
])
def test_a_malformed_outcome_is_refused(paired, body):
    response = _http().post(f"{BASE}/calls/outcomes", json=body)
    assert response.status_code == 400
    assert response.headers["cache-control"] == "no-store"


# --- What Hermes waits on ------------------------------------------------------

def test_a_call_reads_and_answers_what_hermes_waits_on(paired):
    home = paired
    http = _http()
    assert http.put(f"{BASE}/calls", json={"settings": {"enabled": True, "alerts": True}}).status_code == 200
    store = api.hermes_calls._calls_store().CallStore(home)
    store.note_waiting(["rt-1", "st-1"], "question", request_id="conduit-push-a", questions=[
        {"qid": "q0", "question": "Which environment?", "choices": ["staging (Recommended)", "prod"],
         "multi_select": False}])
    response = http.get(f"{BASE}/calls/waiting", params={"session_id": "st-1"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["waiting"]["questions"][0]["choices"] == ["staging (Recommended)", "prod"]
    response = http.post(f"{BASE}/calls/waiting/answer", json={"session_id": "rt-1", "answer": "number two"})
    assert response.json() == {"ok": True, "status": "answered", "question": 1, "answer": "prod"}
    assert store.take_answers("conduit-push-a") == {"q0": "prod"}
    assert http.get(f"{BASE}/calls/waiting", params={"session_id": "st-1"}).json() == {"ok": True, "waiting": None}
    assert http.post(f"{BASE}/calls/waiting/answer", json={"session_id": "rt-1", "answer": "1"}).json()["status"] == "not_waiting"


def test_an_approval_answered_through_the_route_says_whether_hermes_took_it(paired):
    import threading
    import time

    http = _http()
    assert http.put(f"{BASE}/calls", json={"settings": {"enabled": True, "alerts": True}}).status_code == 200
    store = api.hermes_calls._calls_store().CallStore(paired)

    def hermes_takes(resolved):
        def follow():
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                answer = store.take_approval("rt-1", keep=True)
                if answer is not None:
                    store.settle_approval(answer["answer_id"], resolved)
                    return
                time.sleep(0.01)
        threading.Thread(target=follow, daemon=True).start()

    store.note_waiting("rt-1", "approval", description="Clear the build cache", command="rm -rf build")
    hermes_takes(True)
    response = http.post(f"{BASE}/calls/waiting/answer", json={"session_id": "rt-1", "choice": "once"})
    assert response.json() == {"ok": True, "status": "answered", "choice": "once"}

    store.note_waiting("rt-1", "approval", description="Clear the build cache", command="rm -rf build")
    hermes_takes(False)
    response = http.post(f"{BASE}/calls/waiting/answer", json={"session_id": "rt-1", "choice": "deny"})
    assert response.json()["ok"] is True and response.json()["status"] == "too_late"
    assert "nothing was denied" in response.json()["message"]


@pytest.mark.parametrize("body", [{"answer": "1"}, {"session_id": "rt-1"}, []])
def test_a_malformed_call_answer_is_refused(paired, body):
    http = _http()
    assert http.put(f"{BASE}/calls", json={"settings": {"enabled": True, "alerts": True}}).status_code == 200
    api.hermes_calls._calls_store().CallStore(paired).note_waiting("rt-1", "question", request_id="conduit-push-a", questions=[
        {"qid": "q0", "question": "Which?", "choices": ["a", "b"], "multi_select": False}])
    response = http.post(f"{BASE}/calls/waiting/answer", json=body)
    assert response.status_code == 400


def test_the_waiting_list_names_every_chat_hermes_waits_on(paired, monkeypatch):
    http = _http()
    store = api.hermes_calls._calls_store().CallStore(paired)
    # Alert calls off: still listed, for the Needs you list.
    store.note_waiting(["rt-1", "st-1"], "approval", description="Run the migration?",
                       command="rm -rf build", title="Release prep")
    response = http.get(f"{BASE}/waiting")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    listed = response.json()["waiting"]
    assert [(item["title"], item["summary"], item["kind"]) for item in listed] == [
        ("Release prep", "Run the migration?", "approval")]
    assert "command" not in listed[0] and "work" not in listed[0]
    # A question's row carries its card (hermes-conduit#2556).
    card = {"kind": "clarify", "request_id": "conduit-push-w", "question": "Which?", "choices": ["a", "b"]}
    store.note_waiting("w-1", "question", request_id="conduit-push-w", decision=card, questions=[
        {"qid": "q0", "question": "Which?", "choices": ["a", "b"], "multi_select": False}])
    listed = http.get(f"{BASE}/waiting").json()["waiting"]
    assert [(item["kind"], item.get("decision")) for item in listed] == [("question", card), ("approval", None)]
    store.forget_waiting("w-1", "question")
    # Hermes gave up on it: gone from the list.
    monkeypatch.setattr(api.watch_local_live, "_hermes_approval_timeout", lambda: -1000.0)
    assert http.get(f"{BASE}/waiting").json() == {"ok": True, "waiting": [], "card_answers": True, "gateway_id": "g"}


def test_the_waiting_list_names_every_workstream_its_work_strip_counts(paired):
    """A bot's "needs you" count and Needs you read one list (Eric,
    2026-12-04): a workstream's approval names its work, so its row opens
    the Work panel's card, and one cut off or asking for the screen, with no
    wait in its chat, is a row of its own."""
    work_store = api.core._plugin_package_module("work_store")
    work_tool = api.core._plugin_package_module("work_tool")
    registry = work_store.Store(paired)
    asks = registry.add("workstream", title="Ship the build", session_id="w-1", status="needs_you").ref
    cut = registry.add("workstream", title="Tidy the docs", session_id="w-2", status="interrupted").ref
    registry.update(cut, error="Hermes restarted mid-turn")
    registry.add("workstream", title="Still going", session_id="w-3", status="running")
    done = registry.add("workstream", title="Was cut off", session_id="w-4", status="interrupted").ref
    registry.update(done, closed_at=5.0)
    # One at rest that asked, in its last turn, for something on the bot's screen.
    looks = registry.add("workstream", title="Sign in", session_id="w-5", status="done").ref
    registry.update(looks, turn_at=100.0, progress={"screen": "Sign in to the bank", "screen_at": 101.0})
    calls = api.hermes_calls._calls_store().CallStore(paired)
    calls.note_waiting("w-1", "approval", description="Push it?", command="git push", title="W1")
    calls.note_waiting("rt-1", "approval", description="Run it?", command="make", title="Chat")
    listed = _http().get(f"{BASE}/waiting").json()
    assert "waiting-workstreams" in api.capabilities.ROUTE_CAPABILITIES
    rows = {row["id"]: row for row in listed["waiting"]}
    by_work = {row.get("work"): row for row in listed["waiting"]}
    assert by_work[asks]["kind"] == "approval" and by_work[asks]["summary"] == "Push it?"
    assert by_work[cut] == {"id": f"work-{cut}", "kind": "workstream", "reason": "interrupted", "work": cut,
                            "session_ids": ["w-2"], "title": "Tidy the docs", "summary": "Hermes restarted mid-turn",
                            "questions": 0, "at": by_work[cut]["at"]}
    assert (by_work[looks]["kind"], by_work[looks]["reason"], by_work[looks]["summary"]) == (
        "workstream", "screen", "Sign in to the bank")
    assert len(rows) == 4, "the running and the resolved ones aren't waits"
    # The Work strip counts exactly the workstreams listed.
    assert work_tool.app_list(paired)["counts"]["needs_you"] == 3


def test_the_waiting_list_feeds_finished_replies_to_a_cursor_poll(paired):
    """A Direct Connection phone has no relay push: ?after= answers the
    profile's recent non-quiet decisions (quiet_turns) as reply rows it can
    notify from once each, and a plain waits read answers no replies key
    while there are none, as before."""
    http = _http()
    assert http.get(f"{BASE}/waiting").json() == {"ok": True, "waiting": [], "card_answers": True, "gateway_id": "g"}
    quiet = api.notifications._quiet_turns().QuietTurnStore(paired)
    quiet.note("s-quiet", True)
    quiet.note("s-1", False, place="Release prep")
    listed = http.get(f"{BASE}/waiting").json()
    assert [row["session_id"] for row in listed["replies"]] == ["s-1"], "a kept-quiet reply never feeds"
    reply = listed["replies"][0]
    assert reply["kind"] == "reply" and reply["session_ids"] == ["s-1"] and reply["stored_session_id"] == "s-1"
    assert reply["id"] == f"s-1-{int(reply['at'] * 1000)}", "one id per finished turn, so a poll never repeats it"
    assert reply["place"] == "Release prep" and reply["session_title"] == "Release prep"
    # The cursor poll: replies come back only after it, with the host's now.
    polled = http.get(f"{BASE}/waiting", params={"after": 0}).json()
    assert [row["id"] for row in polled["replies"]] == [reply["id"]] and polled["now"] > 0
    caught_up = http.get(f"{BASE}/waiting", params={"after": reply["at"]}).json()
    assert caught_up["replies"] == [] and "now" in caught_up, "a caught-up poll still answers the feed's shape"
    # A chat's next finished turn is a new row after the cursor.
    import time

    time.sleep(0.02)
    quiet.note("s-1", False, place="Release prep")
    again = http.get(f"{BASE}/waiting", params={"after": reply["at"]}).json()["replies"]
    assert len(again) == 1 and again[0]["id"] != reply["id"] and again[0]["at"] >= reply["at"]
    # A turn that ended failed or stopped sent no reply, so it never feeds.
    quiet.note("s-2", False, turn_id="t-2")
    quiet.ended("s-2", "t-2")
    assert [row["session_id"] for row in http.get(f"{BASE}/waiting", params={"after": reply["at"]}).json()["replies"]] \
        == ["s-1"]
    # A chat muted in Conduit feeds nothing, as its push sends nothing.
    api.notifications._chat_mute().ChatMuteStore(paired).set_mute(["s-1"], None)
    assert http.get(f"{BASE}/waiting", params={"after": 0}).json()["replies"] == []


def test_a_replies_catch_up_after_hours_answers_them_all_at_once(paired):
    """A phone back after hours off the network gets every reply it missed
    in one answer: Conduit for Android reads its chat list in the same sweep,
    so a reply held back for a later page would notify twice."""
    import time

    store = api.notifications._quiet_turns()
    clock = [time.time() - 3 * 3600]
    quiet = store.QuietTurnStore(paired, lambda: clock[0])
    for n in range(store.MAX_TURNS):
        quiet.note(f"s-{n}", False)
        clock[0] += 0.01
    before = time.time() - 4 * 3600
    http = _http()
    caught_up = http.get(f"{BASE}/waiting", params={"after": before}).json()["replies"]
    assert [row["session_id"] for row in caught_up] == [f"s-{n}" for n in range(store.MAX_TURNS)]
    # A first poll (after=0) and a plain waits read reach back minutes only.
    assert http.get(f"{BASE}/waiting", params={"after": 0}).json()["replies"] == []
    assert "replies" not in http.get(f"{BASE}/waiting").json()


def test_a_catch_up_answers_an_older_chat_with_its_newest_reply_per_place(paired):
    """Hours later the phone keeps one notification per chat and can preview
    only the newest message, so older replies answer once; reports of two
    jobs in one Bot Chat each answer, and replies of the last few minutes all
    do, as before."""
    import time

    store = api.notifications._quiet_turns()
    clock = [time.time() - 3 * 3600]
    quiet = store.QuietTurnStore(paired, lambda: clock[0])
    for session_id, place in (("chat", ""), ("bot", "News"), ("bot", "Disk"), ("chat", ""), ("bot", "News")):
        quiet.note(session_id, False, place=place)
        clock[0] += 60
    older = [(row["id"], row.get("place")) for row in quiet.since(1)]
    assert len(older) == 5
    before = time.time() - 4 * 3600
    rows = _http().get(f"{BASE}/waiting", params={"after": before}).json()["replies"]
    assert [(row["session_id"], row.get("place")) for row in rows] == [("bot", "Disk"), ("chat", None), ("bot", "News")]
    clock[0] = time.time() - 30
    quiet.note("chat", False)
    clock[0] += 1
    quiet.note("chat", False)
    rows = _http().get(f"{BASE}/waiting", params={"after": before}).json()["replies"]
    assert [row["session_id"] for row in rows] == ["bot", "bot", "chat", "chat"]


def test_a_catch_up_answers_a_compacted_chat_once(paired, monkeypatch):
    import time

    from test_chat_mute import _sessions

    monkeypatch.setattr(api.notifications, "_cron_home", lambda: paired)
    _sessions(paired, [("root", None, "compression", {}, 1, 10), ("tip", "root", None, {}, 10, None)])
    clock = [time.time() - 3 * 3600]
    quiet = api.notifications._quiet_turns().QuietTurnStore(paired, lambda: clock[0])
    for session_id in ("root", "other", "tip"):
        quiet.note(session_id, False)
        clock[0] += 60
    rows = _http().get(f"{BASE}/waiting", params={"after": time.time() - 4 * 3600}).json()["replies"]
    assert [row["session_id"] for row in rows] == ["other", "tip"]


def test_a_card_drawn_from_a_row_answers_its_questions_one_at_a_time(paired):
    """Conduit for desktop draws a relayed question's card from its row and
    answers it here, as a call would: the clarify loop takes the batch once
    every question has its answer (hermes-conduit issue 3626)."""
    http = _http()
    store = api.hermes_calls._calls_store().CallStore(paired)
    batch = [{"qid": "q0", "question": "Which environment?", "choices": ["staging", "prod"], "multi_select": False},
             {"qid": "q1", "question": "Which tests?", "choices": ["unit", "ui", "smoke"], "multi_select": True},
             {"qid": "q2", "question": "Anything else?", "choices": [], "multi_select": False}]
    store.note_waiting(["rt-1", "st-1"], "question", request_id="conduit-push-d", questions=batch,
                       decision={"kind": "clarify", "request_id": "conduit-push-d", "question": "Which environment?"})
    assert http.get(f"{BASE}/waiting").json()["card_answers"] is True
    answer = f"{BASE}/waiting/answer"
    response = http.post(answer, json={"request_id": "conduit-push-d", "question_id": "q1", "answer": ["unit", "smoke"]})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "status": "answered", "remaining": ["q0", "q2"]}
    assert http.post(answer, json={"request_id": "conduit-push-d", "question_id": "q1", "answer": "ui"}).json() == {
        "ok": True, "status": "already_answered", "remaining": ["q0", "q2"]}
    assert store.take_answers("conduit-push-d") is None, "not until every question has its answer"
    http.post(answer, json={"request_id": "conduit-push-d", "question_id": "q0", "answer": "prod"})
    assert http.post(answer, json={"request_id": "conduit-push-d", "question_id": "q2", "answer": None}).json()[
        "remaining"] == []
    assert store.take_answers("conduit-push-d") == {"q0": "prod", "q1": '["unit", "smoke"]', "q2": ""}
    assert http.post(answer, json={"request_id": "conduit-push-d", "question_id": "q0", "answer": "prod"}).json() == {
        "ok": True, "status": "not_waiting"}


def test_a_tapped_choice_is_taken_as_hermes_offered_it(paired):
    """A label whose spacing the card lost still picks the choice, stored as
    Hermes offered it, so a multi-select tap stays a pick, not words."""
    store = api.hermes_calls._calls_store().CallStore(paired)
    store.note_waiting("rt-1", "question", request_id="conduit-push-s", questions=[
        {"qid": "q0", "question": "Which?", "choices": ["unit  tests", "ui", "a" * 120], "multi_select": True},
        {"qid": "q1", "question": "Why?", "choices": [], "multi_select": False}])
    answer = f"{BASE}/waiting/answer"
    _http().post(answer, json={"request_id": "conduit-push-s", "question_id": "q0", "answer": ["unit tests", "a" * 80]})
    _http().post(answer, json={"request_id": "conduit-push-s", "question_id": "q1", "answer": ["x" * 2000, "y" * 2000]})
    taken = store.take_answers("conduit-push-s")
    assert json.loads(taken["q0"]) == ["unit  tests", "a" * 120], "a label cut to 80 picks the whole choice"
    assert len(taken["q1"]) == 2000


def test_a_tapped_label_the_card_drew_otherwise_picks_its_choice_by_place(paired):
    """A choice the store keeps differently from the card (a tab the store
    dropped, a MEDIA tag the card read as its file) is matched through the
    kept card's choice in the same place, so the picks stay picks."""
    store = api.hermes_calls._calls_store().CallStore(paired)
    store.note_waiting("rt-1", "question", request_id="conduit-push-t", questions=[
        {"qid": "q0", "question": "Which?", "choices": ["unit\ttests", "MEDIA:/tmp/plan.pdf", "ui"], "multi_select": True}])
    stored = [entry["choices"] for item in store._load()["waiting"] for entry in item["questions"]][0]
    assert store.keep_waiting_card("conduit-push-t", {
        "kind": "clarify", "request_id": "conduit-push-t", "question": "Which?",
        "questions": [{"qid": "q0", "question": "Which?", "choices": ["unit tests", "📎 plan.pdf", "ui"], "multi_select": True}]})
    _http().post(f"{BASE}/waiting/answer", json={"request_id": "conduit-push-t", "question_id": "q0", "answer": ["unit tests", "📎 plan.pdf"]})
    assert json.loads(store.take_answers("conduit-push-t")["q0"]) == stored[:2]


def test_a_card_that_shows_fewer_choices_maps_by_place_only_while_in_order(paired):
    """The push shows the first 8 of up to 12 choices, so a card cut there
    still maps by place; a card whose labels stand elsewhere than the store's
    (reordered, or a duplicate dropped) maps nothing by place, and the tap
    goes as words rather than as the wrong choice."""
    store = api.hermes_calls._calls_store().CallStore(paired)
    choices = ["MEDIA:/tmp/plan.pdf"] + [f"c{n}" for n in range(1, 10)]
    for request_id, shown in (("conduit-push-u", ["📎 plan.pdf"] + choices[1:8]),
                              ("conduit-push-v", ["c1", "📎 plan.pdf"] + choices[2:8])):
        store.note_waiting(f"rt-{request_id}", "question", request_id=request_id, questions=[
            {"qid": "q0", "question": "Which?", "choices": choices, "multi_select": False}])
        assert store.keep_waiting_card(request_id, {
            "kind": "clarify", "request_id": request_id, "question": "Which?",
            "questions": [{"qid": "q0", "question": "Which?", "choices": shown}]})
        _http().post(f"{BASE}/waiting/answer", json={"request_id": request_id, "question_id": "q0", "answer": "📎 plan.pdf"})
    assert store.take_answers("conduit-push-u")["q0"] == choices[0]
    assert store.take_answers("conduit-push-v")["q0"] == "📎 plan.pdf"
    # A duplicate the card dropped shifts what follows: nothing maps by place.
    store.note_waiting("rt-w", "question", request_id="conduit-push-w", questions=[
        {"qid": "q0", "question": "Which?", "choices": ["Yes", "Yes", "MEDIA:/tmp/report.pdf"], "multi_select": False}])
    assert store.keep_waiting_card("conduit-push-w", {
        "kind": "clarify", "request_id": "conduit-push-w", "question": "Which?",
        "questions": [{"qid": "q0", "question": "Which?", "choices": ["Yes", "📎 report.pdf"]}]})
    _http().post(f"{BASE}/waiting/answer", json={"request_id": "conduit-push-w", "question_id": "q0", "answer": "📎 report.pdf"})
    assert store.take_answers("conduit-push-w")["q0"] == "📎 report.pdf"
    # A one-question card past 8 choices may have dropped one and pulled in the next: none maps by place.
    many = ["MEDIA:/a.pdf", "MEDIA:/b.pdf", "[[audio_as_voice]]", "MEDIA:/c.pdf"] + [f"MEDIA:/d{n}.pdf" for n in range(6)]
    store.note_waiting("rt-x", "question", request_id="conduit-push-x", questions=[
        {"qid": "q0", "question": "Which?", "choices": many, "multi_select": False}])
    assert store.keep_waiting_card("conduit-push-x", {
        "kind": "clarify", "request_id": "conduit-push-x", "question": "Which?",
        "choices": ["📎 a.pdf", "📎 b.pdf", "📎 c.pdf"] + [f"📎 d{n}.pdf" for n in range(5)]})
    _http().post(f"{BASE}/waiting/answer", json={"request_id": "conduit-push-x", "question_id": "q0", "answer": "📎 c.pdf"})
    assert store.take_answers("conduit-push-x")["q0"] == "📎 c.pdf"


def test_the_card_choice_cap_matches_the_push():
    assert api.hermes_calls._calls_store().CARD_MAX_CHOICES == api.core._plugin_package_module("events").MAX_BATCH_CHOICES


def test_a_card_answer_past_hermes_clarify_timeout_reads_as_gone(paired, monkeypatch):
    """Once Hermes gave up on the question (its clarify timeout and the list's
    grace), a card drawn before then refuses the answer nobody would take."""
    store = api.hermes_calls._calls_store().CallStore(paired)
    store.note_waiting("rt-1", "question", request_id="conduit-push-o", questions=[
        {"qid": "q0", "question": "Which?", "choices": ["staging", "prod"], "multi_select": False}])
    monkeypatch.setattr(api.waiting, "_clarify_timeout", lambda: 120.0)
    answer = {"request_id": "conduit-push-o", "question_id": "q0", "answer": "prod"}
    with store._locked() as state:
        state["waiting"][0]["at"] -= 120.0 + api.waiting.WAITING_GRACE_S
    assert _http().post(f"{BASE}/waiting/answer", json=answer).json()["status"] == "not_waiting"
    # Within it, the answer is taken.
    with store._locked() as state:
        state["waiting"][0]["at"] += 60.0
    assert _http().post(f"{BASE}/waiting/answer", json=answer).json()["status"] == "answered"


@pytest.mark.parametrize("body", [
    {"question_id": "q0", "answer": "prod"},
    {"request_id": "conduit-push-d", "answer": "prod"},
    {"request_id": "conduit-push-d", "question_id": "q9", "answer": "prod"},
    {"request_id": "conduit-push-d", "question_id": "q0", "answer": 3},
    [],
])
def test_a_malformed_card_answer_is_refused(paired, body):
    store = api.hermes_calls._calls_store().CallStore(paired)
    store.note_waiting("rt-1", "question", request_id="conduit-push-d", questions=[
        {"qid": "q0", "question": "Which?", "choices": ["staging", "prod"], "multi_select": False}])
    response = _http().post(f"{BASE}/waiting/answer", json=body)
    assert response.status_code == 400
    assert response.headers["cache-control"] == "no-store"


def test_the_waiting_list_names_no_gateway_for_an_unpaired_profile(home):
    # The card's answer can't be sealed without it: Conduit then uses the
    # gateway the host reported for the profile (hermes-conduit#2683).
    assert _http().get(f"{BASE}/waiting").json() == {"ok": True, "waiting": [], "card_answers": True}


def test_the_waiting_list_reads_an_unreadable_registry_as_no_workstreams(paired, monkeypatch):
    monkeypatch.setattr(api.core, "_plugin_package_module", lambda name: (_ for _ in ()).throw(RuntimeError(name)))
    assert api.waiting._workstream_waits(paired) == []


def test_the_waiting_list_names_the_questions_that_wait_past_their_turn(paired, monkeypatch):
    """work_propose's open questions, from any chat, and a clarify kept after
    it ran out, each as its card (Eric, 2026-11-21)."""
    work_store = api.core._plugin_package_module("work_store")
    store = work_store.Store(paired)
    asked = store.proposal_add([], "Roll back the deploy?", chat="chat-1", choices=["Roll back", "Wait"],
                               recommended="Roll back")
    store.proposal_add([], "Stop W1?")
    answered = store.proposal_add([], "Restart it?", chat="chat-2")
    store.proposal_answer(answered, "approved")
    monkeypatch.setattr(api.core._plugin_package_module("work_coord"), "_chat_gone", lambda home, chat: False)
    questions = _http().get(f"{BASE}/waiting").json()["questions"]
    assert [(item["id"], item["chat"], item["actions"]) for item in questions] == [
        (asked, "chat-1", ["answer", "words", "dismiss"]), ("P2", "", ["approve", "decline", "words", "dismiss"])]
    assert questions[0]["choices"] == ["Roll back", "Wait"] and questions[0]["recommended"] == "Roll back"
    # Its row opens the chat that asked; the Bot Chat's opens the Bot Chat when there is one.
    assert questions[0]["session_ids"] == ["chat-1"] and questions[1]["session_ids"] == []
    monkeypatch.setattr(api.core._plugin_package_module("work_tool"), "_bot_chat_of", lambda home: "bot-chat")
    assert _http().get(f"{BASE}/waiting").json()["questions"][1]["session_ids"] == ["bot-chat"]


def test_the_waiting_list_reads_from_a_bucket_of_its_own(paired):
    http = _http()
    for _ in range(api.hermes_calls.CALLS_LIMIT + 5):
        assert http.get(f"{BASE}/waiting").status_code == 200
    # A call's renewals still go through.
    assert http.get(f"{BASE}/calls").status_code == 200


def test_rings_list_the_calls_that_just_went_out(home):
    store = api.hermes_calls._calls_store().CallStore(home)
    store.add_ring({"id": "watch_abcdefgh", "kind": "done", "title": "Deploy", "session_ids": ["s1"]}, name="Atlas")
    response = _http().get(f"{BASE}/calls/rings")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["ok"] is True and [ring["id"] for ring in body["rings"]] == ["watch_abcdefgh"]
    # No iPhone paired: the computer that rang reports a miss itself.
    assert body["paired"] is False
    assert _http().get(f"{BASE}/calls/rings", params={"after": body["now"]}).json()["rings"] == []


def test_rings_are_read_from_a_bucket_of_their_own(paired):
    http = _http()
    for _ in range(api.hermes_calls.CALLS_LIMIT + 5):
        assert http.get(f"{BASE}/calls/rings").status_code == 200
    # The iPhone reports a miss, so the computer doesn't.
    assert http.get(f"{BASE}/calls/rings").json()["paired"] is True
    # A computer's polling leaves presence and watches working.
    assert http.put(f"{BASE}/calls/presence", json={"hold_s": 0}).status_code == 200
    assert http.get(f"{BASE}/calls").status_code == 200


def test_approve_on_an_approvals_notification_waits_for_hermes_to_take_it(paired):
    import hashlib
    import threading
    import time

    http = _http()
    store = api.hermes_calls._calls_store().CallStore(paired)
    sha = hashlib.sha256(b"rm -rf build").hexdigest()

    def hermes_takes(resolved):
        def follow():
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                answer = store.take_approval("rt-1", keep=True)
                if answer is not None:
                    store.settle_approval(answer["answer_id"], resolved)
                    return
                time.sleep(0.01)
        threading.Thread(target=follow, daemon=True).start()

    # Alert calls off: its notification still answers it.
    store.note_waiting("rt-1", "approval", description="Clear the build cache", command="rm -rf build", pushed=True)
    hermes_takes(True)
    response = http.post(f"{BASE}/waiting/approval", json={"session_id": "rt-1", "choice": "once", "command_sha": sha})
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "status": "answered", "choice": "once"}

    store.note_waiting("rt-1", "approval", description="Clear the build cache", command="rm -rf build", pushed=True)
    hermes_takes(False)
    response = http.post(f"{BASE}/waiting/approval", json={"session_id": "rt-1", "choice": "deny"})
    assert response.json()["status"] == "too_late"

    response = http.post(f"{BASE}/waiting/approval", json={"session_id": "rt-1", "choice": "once", "command_sha": sha})
    assert response.json() == {"ok": True, "status": "not_waiting",
                               "message": "Hermes isn't waiting on an approval in that chat any more."}


@pytest.mark.parametrize("body", [{"choice": "once"}, {"session_id": "rt-1", "choice": "always"}, []])
def test_a_malformed_notification_answer_is_refused_by_the_route(paired, body):
    response = _http().post(f"{BASE}/waiting/approval", json=body)
    assert response.status_code == 400


def test_a_test_call_goes_through_the_plugins_own_calls(home, monkeypatch):
    # The route loads the plugin's calls.py as part of its package (no
    # stand-in): unpaired, with no computer asking, it says nothing rang.
    monkeypatch.setenv("HERMES_HOME", str(home))
    response = _http().post(f"{BASE}/calls/test")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "test": {"outcome": "nowhere"}}


def test_a_test_call_answers_what_the_plugin_said(home, monkeypatch):
    seen = {}

    class Calls:
        @staticmethod
        def test_call(*, profile):
            seen["profile"] = profile
            return {"outcome": "rang", "device": {"name": "Ul'dah"}, "watch": False}

    client = types.SimpleNamespace(__package__="fake_conduit_pkg")
    monkeypatch.setattr(api.self_update, "_plugin_client", lambda: client)
    monkeypatch.setitem(sys.modules, "fake_conduit_pkg.calls", Calls)
    response = _http().post(f"{BASE}/calls/test?profile=furina")
    assert response.json() == {"ok": True, "test": {"outcome": "rang", "device": {"name": "Ul'dah"}, "watch": False}}
    assert seen == {"profile": "furina"}


def test_waiting_clarify_timeout_prefers_approval_gateway_with_tools_fallback(monkeypatch):
    approval_pkg = types.ModuleType("approval")
    approval_pkg.__path__ = []
    approval_gw = types.ModuleType("approval.clarify_gateway")
    approval_gw.get_clarify_timeout = lambda: 180
    approval_pkg.clarify_gateway = approval_gw

    tools_pkg = types.ModuleType("tools")
    tools_pkg.__path__ = []
    tools_gw = types.ModuleType("tools.clarify_gateway")
    tools_gw.get_clarify_timeout = lambda: 420
    tools_pkg.clarify_gateway = tools_gw

    monkeypatch.setitem(sys.modules, "approval", approval_pkg)
    monkeypatch.setitem(sys.modules, "approval.clarify_gateway", approval_gw)
    monkeypatch.setitem(sys.modules, "tools", tools_pkg)
    monkeypatch.setitem(sys.modules, "tools.clarify_gateway", tools_gw)
    assert api.waiting._clarify_timeout() == 180.0

    monkeypatch.delitem(sys.modules, "approval.clarify_gateway")
    monkeypatch.delitem(sys.modules, "approval")
    assert api.waiting._clarify_timeout() == 420.0


def test_the_rings_feed_follows_the_calls_still_ringing(home, monkeypatch):
    # A ring whose delivering process ended is followed from the feed.
    followed = []
    calls = importlib.import_module(f"{api.self_update._plugin_client().__package__}.calls")
    monkeypatch.setattr(calls, "follow_rings",
                        lambda store: followed.append(store.path))
    store = api.hermes_calls._calls_store().CallStore(home)
    store.add_ring({"id": "watch_abcdefgh", "kind": "done", "session_ids": ["s1"]})
    assert _http().get(f"{BASE}/calls/rings").status_code == 200
    assert followed == [store.path]
