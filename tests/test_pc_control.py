"""Control from Hermes: the conduit_user_computer tool, its queue and the
routes Conduit for desktop polls."""

import importlib.util
import json
import os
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
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


store_mod = _load("conduit_push.pc_control_store", ROOT / "pc_control_store.py")
tool = _load("conduit_push.pc_control_tool", ROOT / "pc_control_tool.py")
_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_pc_control", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)

PC = "asuka-computer-1"
SESSION = "20261127_141500_abcdef"


@pytest.fixture(autouse=True)
def no_titles(monkeypatch):
    monkeypatch.setattr(tool.session_titles, "title", lambda key: "Tidy my downloads")


@pytest.fixture()
def store(tmp_path):
    return store_mod.PcControlStore(tmp_path)


class Desktop(threading.Thread):
    """Conduit on the computer: takes each request and answers it."""

    def __init__(self, store, answer, computer=PC):
        super().__init__(daemon=True)
        self.store, self.answer, self.computer = store, answer, computer
        self.seen = []
        self.done = threading.Event()

    def run(self):
        while not self.done.is_set():
            for request in self.store.claim(self.computer):
                self.seen.append(request)
                self.store.answer(request["id"], self.answer(request), computer=self.computer)
            time.sleep(0.01)


def run_tool(store, args, session=SESSION, answer=None, **kw):
    desktop = Desktop(store, answer) if answer else None
    if desktop:
        desktop.start()
    try:
        return tool.handle(args, session_id=session, store=store, sleep=lambda s: time.sleep(0.005), **kw), desktop
    finally:
        if desktop:
            desktop.done.set()
            desktop.join(1)


def test_offline_when_no_computer_asked(store):
    result, _ = run_tool(store, {"action": "capture"})
    assert json.loads(result)["error"] == "offline"
    assert not store.known()


def test_first_action_asks_then_the_chat_keeps_it(store):
    store.note_computer(PC, "Asuka", "windows")
    result, desktop = run_tool(store, {"action": "click", "element": 4},
                               answer=lambda r: {"ok": True, "grant": "allowed", "message": "clicked"})
    assert json.loads(result)["ok"] is True
    assert desktop.seen[0]["needs_ok"] is True and desktop.seen[0]["chat"] == "Tidy my downloads"
    assert desktop.seen[0]["args"] == {"element": 4}
    _, desktop = run_tool(store, {"action": "key", "keys": "enter"}, answer=lambda r: {"ok": True})
    assert desktop.seen[0]["needs_ok"] is False
    # Nothing of the round trip stays behind but the log.
    assert not list((store.root / "requests").iterdir()) and not list((store.root / "results").iterdir())
    log = (store.root / "log.jsonl").read_text().splitlines()
    assert [json.loads(line)["action"] for line in log] == ["click", "key"]
    assert "enter" not in "".join(log)


def test_another_chat_asks_and_takes_over(store):
    store.note_computer(PC, "Asuka", "windows")
    store.record_grant(PC, SESSION, "allowed", "Tidy my downloads")
    _, desktop = run_tool(store, {"action": "capture"}, session="other-session",
                          answer=lambda r: {"ok": True, "grant": "allowed"})
    assert desktop.seen[0]["needs_ok"] is True and desktop.seen[0]["takes_over"] == "Tidy my downloads"
    assert store.grant(PC)["session"] == "other-session"


def test_denied_and_stopped_tell_the_bot_not_to_retry(store):
    store.note_computer(PC, "Asuka", "windows")
    result, _ = run_tool(store, {"action": "capture"}, answer=lambda r: {"ok": False, "grant": "denied"})
    assert json.loads(result)["error"] == "denied"
    assert store.grant(PC)["state"] == "denied"
    result, _ = run_tool(store, {"action": "capture"}, answer=lambda r: {"ok": False, "code": "stopped"})
    assert json.loads(result)["error"] == "stopped"


def test_turning_a_chat_down_leaves_the_chat_that_has_it(store):
    store.record_grant(PC, SESSION, "allowed", "A")
    store.record_grant(PC, "other", "denied", "B")
    assert store.grant(PC)["session"] == SESSION


def test_stop_answers_what_waits_and_forgets_the_grant(store):
    store.note_computer(PC, "Asuka", "windows")
    store.record_grant(PC, SESSION, "allowed", "A")
    request = store.add_request(PC, SESSION, "A", "capture", {})
    assert store.stop(PC) == 1
    assert store.take_result(request["id"])["code"] == "stopped"
    assert store.grant(PC) is None and store.needs_ok(PC, SESSION)


def test_picks_a_computer_by_name_when_two_are_online(store):
    store.note_computer(PC, "Asuka", "windows")
    store.note_computer("mac-computer-1", "Agriass-Air", "mac")
    result, _ = run_tool(store, {"action": "capture"})
    assert json.loads(result)["error"] == "which_computer"
    result, _ = run_tool(store, {"action": "capture", "computer": "nope"})
    assert json.loads(result)["error"] == "unknown_computer"
    desktop = Desktop(store, lambda r: {"ok": True}, computer="mac-computer-1")
    desktop.start()
    try:
        result = tool.handle({"action": "capture", "computer": "agriass-air"}, session_id=SESSION, store=store,
                             sleep=lambda s: time.sleep(0.005))
    finally:
        desktop.done.set()
    assert json.loads(result)["computer"] == "Agriass-Air"


def test_a_computer_quiet_too_long_is_offline(tmp_path):
    now = [1000.0]
    store = store_mod.PcControlStore(tmp_path, clock=lambda: now[0])
    store.note_computer(PC, "Asuka", "windows")
    now[0] += store_mod.ONLINE_S + 1
    assert not store.online() and store.known()


def test_a_claimed_request_whose_tool_went_away_is_swept_with_its_result(tmp_path):
    now = [1000.0]
    store = store_mod.PcControlStore(tmp_path, clock=lambda: now[0])
    store.note_computer(PC, "Asuka", "windows")
    request = store.add_request(PC, SESSION, "A", "capture", {})
    assert store.claim(PC)
    assert store.answer(request["id"], {"ok": True, "image": "aGk="}, computer=PC)
    now[0] += store_mod.STALE_S + 1
    store.has_waiting(PC)
    assert not list((store.root / "requests").iterdir())
    assert not list((store.root / "results").iterdir())


def test_stop_takes_waiting_actions_off_the_queue_and_keeps_answers(store):
    store.note_computer(PC, "Asuka", "windows")
    waiting = store.add_request(PC, SESSION, "A", "click", {"element": 1})
    ran = store.add_request(PC, SESSION, "A", "capture", {})
    store.claim(PC)
    store.add_request(PC, SESSION, "A", "type", {"text": "x"})
    store.answer(ran["id"], {"ok": True}, computer=PC)
    assert store.stop(PC) == 2
    assert store.claim(PC) == []
    assert store.take_result(ran["id"]) == {"ok": True}
    assert store.take_result(waiting["id"]) == {"ok": False, "code": "stopped"}


def test_a_stopped_request_that_couldnt_move_still_never_runs(store, monkeypatch):
    store.note_computer(PC, "Asuka", "windows")
    store.add_request(PC, SESSION, "A", "click", {"element": 1})
    real = store_mod.os.replace

    def held(src, dst, *rest):
        if str(src).endswith(".json") and str(dst).endswith(".claimed"):
            raise PermissionError("in use")
        return real(src, dst, *rest)
    monkeypatch.setattr(store_mod.os, "replace", held)
    assert store.stop(PC) == 1
    monkeypatch.undo()
    assert store.claim(PC) == []


def test_an_answer_after_the_tool_gave_up_is_not_kept(store):
    store.note_computer(PC, "Asuka", "windows")
    request = store.add_request(PC, SESSION, "A", "capture", {})
    store.claim(PC)
    store.drop(request["id"])
    assert store.answer(request["id"], {"ok": True}, computer=PC) is False
    assert not list((store.root / "results").iterdir())


def test_a_poll_that_takes_a_request_as_stop_answers_it_never_runs_it(store, monkeypatch):
    # The poll checked for an answer before Stop wrote one, then took the request.
    store.note_computer(PC, "Asuka", "windows")
    request = store.add_request(PC, SESSION, "A", "click", {"element": 1})
    real = store_mod.os.replace

    def stop_lands_first(src, dst, *rest):
        if str(src).endswith(f"{request['id']}.json") and str(dst).endswith(".claimed"):
            store._write_file(store.root / "results" / f"{request['id']}.json", {"ok": False, "code": "stopped"})
        return real(src, dst, *rest)
    monkeypatch.setattr(store_mod.os, "replace", stop_lands_first)
    assert store.claim(PC) == []
    monkeypatch.undo()
    assert store.take_result(request["id"]) == {"ok": False, "code": "stopped"}


def test_stop_waits_for_a_poll_taking_requests_under_the_queues_lock(store, monkeypatch):
    # notifier#1145 review: Stop's check and write can't fall between a poll's take and its re-check.
    store.note_computer(PC, "Asuka", "windows")
    request = store.add_request(PC, SESSION, "A", "click", {"element": 1})
    real = store_mod.os.replace
    stopper = None
    stopped = threading.Event()

    def stop_during_take(src, dst, *rest):
        nonlocal stopper
        if stopper is None and str(src).endswith(f"{request['id']}.json"):
            stopper = threading.Thread(target=lambda: (store.stop(PC), stopped.set()))
            stopper.start()
            time.sleep(0.2)
            assert not stopped.is_set(), "Stop ran while the poll held the queue"
        return real(src, dst, *rest)
    monkeypatch.setattr(store_mod.os, "replace", stop_during_take)
    taken = store.claim(PC)
    stopper.join(5)
    monkeypatch.undo()
    # Taken before Stop: it runs, and Stop's answer waits for the computer's own.
    assert [item["id"] for item in taken] == [request["id"]]
    assert stopped.is_set()


def test_an_action_queued_as_stop_is_pressed_never_runs_unasked(store, monkeypatch):
    # notifier#1167: add_request's grant read and its write hold the queue's lock, so
    # Stop can't fall between them and leave an unasked action for the next poll.
    store.note_computer(PC, "Asuka", "windows")
    store.record_grant(PC, SESSION, "allowed", "A")
    real = store.needs_ok
    stopper = None
    stopped = threading.Event()

    def stop_after_the_read(computer, session):
        nonlocal stopper
        answer = real(computer, session)
        if stopper is None:
            stopper = threading.Thread(target=lambda: (store.stop(PC), stopped.set()))
            stopper.start()
            time.sleep(0.2)
            assert not stopped.is_set(), "Stop ran between the grant read and the write"
        return answer
    monkeypatch.setattr(store, "needs_ok", stop_after_the_read)
    request = store.add_request(PC, SESSION, "A", "type", {"text": "hi"})
    stopper.join(5)
    monkeypatch.undo()
    assert stopped.is_set()
    # Written before Stop's scan: Stop answered it, so no poll runs it.
    assert request["needs_ok"] is False
    assert store.claim(PC) == []
    assert store.take_result(request["id"]) == {"ok": False, "code": "stopped"}
    # The next action, after Stop, asks again.
    assert store.add_request(PC, SESSION, "A", "type", {"text": "hi"})["needs_ok"] is True


def test_stop_waits_for_an_answer_being_written_so_the_answer_stands(store, monkeypatch):
    # notifier#1146 review: Stop's check and its stopped write can't fall either side of an answer.
    store.note_computer(PC, "Asuka", "windows")
    request = store.add_request(PC, SESSION, "A", "click", {"element": 1})
    store.claim(PC)
    real = store._write_file
    stopper = None
    stopped = threading.Event()

    def stop_during_answer(path, data):
        nonlocal stopper
        if stopper is None and "results" in str(path) and data.get("ok") is True:
            stopper = threading.Thread(target=lambda: (store.stop(PC), stopped.set()))
            stopper.start()
            time.sleep(0.2)
            assert not stopped.is_set(), "Stop ran while the answer was being written"
        real(path, data)
    monkeypatch.setattr(store, "_write_file", stop_during_answer)
    assert store.answer(request["id"], {"ok": True}, computer=PC) is True
    stopper.join(5)
    monkeypatch.undo()
    assert stopped.is_set()
    assert store.take_result(request["id"]) == {"ok": True}


def test_an_answer_the_tool_read_at_once_counts_as_taken(store, monkeypatch):
    store.note_computer(PC, "Asuka", "windows")
    request = store.add_request(PC, SESSION, "A", "capture", {})
    store.claim(PC)
    real = store._write_file

    def read_at_once(path, data):
        real(path, data)
        if "results" in str(path):
            assert store.take_result(request["id"]) == {"ok": True}
    monkeypatch.setattr(store, "_write_file", read_at_once)
    assert store.answer(request["id"], {"ok": True}, computer=PC) is True


def test_no_answer_in_time_drops_the_request(store, monkeypatch):
    store.note_computer(PC, "Asuka", "windows")
    monkeypatch.setattr(tool, "ASK_WAIT_S", 0.05)
    result, _ = run_tool(store, {"action": "capture"})
    assert json.loads(result)["error"] == "no_answer"
    assert not list((store.root / "requests").iterdir())


def test_screenshot_comes_back_as_an_image_with_elements(store):
    store.note_computer(PC, "Asuka", "windows")
    store.record_grant(PC, SESSION, "allowed", "A")
    elements = [{"index": 1, "role": "Button", "label": "Close", "bounds": [10, 0, 40, 30]}]
    result, _ = run_tool(store, {"action": "capture"},
                         answer=lambda r: {"ok": True, "image": "aGk=", "mime": "image/png", "elements": elements,
                                           "window_title": "Conduit", "width": 1394, "height": 1568})
    assert result["_multimodal"] is True
    assert result["content"][1]["image_url"]["url"] == "data:image/png;base64,aGk="
    assert "#1 Button 'Close' @ (10, 0, 40, 30)" in result["text_summary"]


def test_delivery_mode_reaches_the_computer_and_its_verdict_reaches_the_bot(store):
    # Desktop issue 1092: the bot picks how keys arrive and reads whether they landed.
    store.note_computer(PC, "Mac", "mac")
    store.record_grant(PC, SESSION, "allowed", "A")
    verdict = {"ok": True, "message": "Sent, effect not verified: typed 2 characters", "effect": "unverifiable",
               "route": "synthetic_events", "delivery": "background",
               "escalation": {"target": "foreground", "reason": "effect_unconfirmed"}, "hint": "Capture to check."}
    result, desktop = run_tool(store, {"action": "type", "text": "hi", "delivery_mode": "background"},
                               answer=lambda r: verdict)
    assert desktop.seen[0]["args"] == {"text": "hi", "delivery_mode": "background"}
    answer = json.loads(result)
    assert answer["effect"] == "unverifiable" and answer["delivery"] == "background"
    assert answer["route"] == "synthetic_events"
    assert answer["escalation"] == {"target": "foreground", "reason": "effect_unconfirmed"}
    assert answer["hint"] == "Capture to check."
    _, desktop = run_tool(store, {"action": "key", "keys": "enter", "delivery_mode": "foreground"},
                          answer=lambda r: {"ok": True})
    assert desktop.seen[0]["args"] == {"keys": "enter", "delivery_mode": "foreground"}
    _, desktop = run_tool(store, {"action": "focus_app", "app": "Excel", "raise_window": True},
                          answer=lambda r: {"ok": True})
    assert desktop.seen[0]["args"] == {"app": "Excel", "raise_window": True}


def test_point_and_a_confirmed_click_reach_a_computer_that_can_do_them(store):
    # Show me where: the bot outlines a control without pressing it, and a risky click asks first.
    store.note_computer(PC, "Mac", "mac", "point,unknown")
    assert store.online()[PC]["can"] == ["point"]
    store.record_grant(PC, SESSION, "allowed", "A")
    result, desktop = run_tool(store, {"action": "point", "element": 4, "label": "Spool settings", "seconds": 10},
                               answer=lambda r: {"ok": True, "message": "Outlined Spool settings for 10 s."})
    assert desktop.seen[0]["action"] == "point"
    assert desktop.seen[0]["args"] == {"element": 4, "label": "Spool settings", "seconds": 10}
    assert json.loads(result)["message"] == "Outlined Spool settings for 10 s."
    result, desktop = run_tool(store, {"action": "click", "element": 9, "confirm": True},
                               answer=lambda r: {"ok": False, "code": "declined", "message": "Not clicked."})
    assert desktop.seen[0]["args"] == {"element": 9, "confirm": True}
    answer = json.loads(result)
    assert answer["error"] == "declined" and "Don't click it" in answer["note"]


def test_a_confirmed_click_waits_as_long_as_an_ask(store, monkeypatch):
    store.note_computer(PC, "Mac", "mac", "point")
    store.record_grant(PC, SESSION, "allowed", "A")
    waits = []
    monkeypatch.setattr(store, "take_result", lambda request_id: None)
    result = tool.handle({"action": "click", "element": 1, "confirm": True}, session_id=SESSION, store=store,
                         sleep=lambda s: waits.append(s))
    assert sum(waits) >= tool.ASK_WAIT_S - 1
    answer = json.loads(result)
    assert answer["error"] == "no_answer" and "don't click it again" in answer["note"]


def test_a_poll_that_cant_point_is_never_handed_a_confirmed_click(store):
    # The tool checked the computer's last poll; an older Conduit polling since under the same id
    # gets update_needed for it, and the rest of its work as usual (notifier#1752 review).
    risky = store.add_request(PC, SESSION, "A", "click", {"element": 1, "confirm": True})
    point = store.add_request(PC, SESSION, "A", "point", {"element": 1})
    plain = store.add_request(PC, SESSION, "A", "capture", {})
    assert [r["id"] for r in store.claim(PC, [])] == [plain["id"]]
    assert store.take_result(risky["id"]) == {"ok": False, "code": "update_needed"}
    assert store.take_result(point["id"]) == {"ok": False, "code": "update_needed"}
    again = store.add_request(PC, SESSION, "A", "click", {"element": 1, "confirm": True})
    assert [r["id"] for r in store.claim(PC, ["point"])] == [again["id"]]


def test_a_poll_without_can_takes_the_feature_back(store):
    store.note_computer(PC, "Mac", "mac", "point")
    store.note_computer(PC, "Mac", "mac")
    assert "can" not in store.online()[PC]
    result, _ = run_tool(store, {"action": "click", "element": 1, "confirm": True})
    assert json.loads(result)["error"] == "update_needed"


def test_a_first_confirmed_click_waits_for_both_asks(store, monkeypatch):
    store.note_computer(PC, "Mac", "mac", "point")
    waits = []
    monkeypatch.setattr(store, "take_result", lambda request_id: None)
    result = tool.handle({"action": "click", "element": 1, "confirm": True}, session_id=SESSION, store=store,
                         sleep=lambda s: waits.append(s))
    # Allowing at the last moment still leaves the Click card its whole wait.
    assert sum(waits) >= tool.PC_ASK_TTL_MINUTES * 60 + tool.ASK_WAIT_S - 1
    # No phone copy of the ask to read: it isn't known which ask went unanswered.
    assert "may not have allowed this chat" in json.loads(result)["note"]
    # And no sweep takes a result the tool still waits for.
    assert tool.PC_ASK_TTL_MINUTES * 60 + tool.ASK_WAIT_S + 30 < store_mod.STALE_S


@pytest.mark.parametrize("phone_answer, error, fragment", [
    (None, "no_answer", "allow it on that computer or their phone"),
    ("confirmed", "no_answer", "isn't known whether"),
    # Turned down on the phone, and the computer's answer never came: a no, not another ask.
    ("declined", "denied", "didn't allow this chat"),
])
def test_a_confirmed_click_that_timed_out_says_which_ask_went_unanswered(store, tmp_path, monkeypatch, phone_answer,
                                                                         error, fragment):
    present = present_mod.PresentStore(tmp_path)
    _phone(present)
    store.note_computer(PC, "Mac", "mac", "point")
    monkeypatch.setattr(tool, "ASK_WAIT_S", 0.05)
    monkeypatch.setattr(tool, "PC_ASK_TTL_MINUTES", 0.001)
    if phone_answer:
        real_take = store.take_result

        def take(request_id):
            # Allowed on the phone, then the Click card goes unanswered.
            for prompt in _phone(present)["prompts"]:
                _phone(present, results=[{"id": prompt["id"], "outcome": phone_answer}])
            return real_take(request_id)
        monkeypatch.setattr(store, "take_result", take)
    result, _ = run_tool(store, {"action": "click", "element": 1, "confirm": True}, present=present,
                         push=lambda e: None)
    answer = json.loads(result)
    assert answer["error"] == error and fragment in answer["note"]


def test_a_first_action_allowed_on_the_phone_that_timed_out_is_a_timeout(store, tmp_path, monkeypatch):
    # The user did answer: the bot isn't told to ask them again.
    present = present_mod.PresentStore(tmp_path)
    _phone(present)
    store.note_computer(PC, "Asuka", "windows")
    monkeypatch.setattr(tool, "ASK_WAIT_S", 0.05)
    real_take = store.take_result

    def take(request_id):
        for prompt in _phone(present)["prompts"]:
            _phone(present, results=[{"id": prompt["id"], "outcome": "confirmed"}])
        return real_take(request_id)
    monkeypatch.setattr(store, "take_result", take)
    result, _ = run_tool(store, {"action": "capture"}, present=present, push=lambda e: None)
    assert json.loads(result)["error"] == "timeout"


def test_update_needed_from_the_computer_tells_the_bot_nothing_ran(store):
    store.note_computer(PC, "Mac", "mac", "point")
    store.record_grant(PC, SESSION, "allowed", "A")
    result, _ = run_tool(store, {"action": "point", "element": 1}, answer=lambda r: {"ok": False, "code": "update_needed"})
    assert json.loads(result)["error"] == "update_needed"


def test_an_older_conduit_gets_no_point_and_no_confirmed_click(store):
    # It would answer point as unsupported, and click without asking: neither reaches it.
    store.note_computer(PC, "Asuka", "windows")
    result, _ = run_tool(store, {"action": "point", "element": 2})
    assert json.loads(result)["error"] == "update_needed"
    result, _ = run_tool(store, {"action": "click", "element": 2, "confirm": True})
    answer = json.loads(result)
    assert answer["error"] == "update_needed" and "click only once they say so" in answer["note"]
    assert not (store.root / "requests").exists() or not list((store.root / "requests").iterdir())


@pytest.mark.parametrize("args, fragment", [
    ({"action": "click"}, "needs element"),
    ({"action": "type", "text": ""}, "needs text"),
    ({"action": "drag", "from_element": 1}, "drag needs"),
    ({"action": "launch_app"}, "needs app"),
    ({"action": "wait", "seconds": "about 5"}, "seconds is a number"),
    ({"action": "wait", "seconds": -1}, "seconds is a number"),
    ({"action": "explode"}, "action must be"),
    ({"action": "type", "text": "hi", "delivery_mode": "sideways"}, "delivery_mode is background or foreground"),
    ({"action": "capture", "delivery_mode": "foreground"}, "delivery_mode is for type and key"),
    ({"action": "click", "element": 1, "raise_window": True}, "raise_window is for focus_app"),
    ({"action": "point"}, "point needs element"),
    ({"action": "point", "element": True}, "point needs element"),
    ({"action": "point", "coordinate": [True, False]}, "point needs element"),
    ({"action": "drag", "from_element": True, "to_element": 2}, "drag needs"),
    ({"action": "drag", "from_coordinate": [True, 0], "to_coordinate": [1, 2]}, "drag needs"),
    ({"action": "set_value", "element": True, "value": "x"}, "set_value needs element"),
    ({"action": "point", "element": 1, "label": "x" * 81}, "label is text of at most 80"),
    ({"action": "click", "element": 1, "label": "Send"}, "label is for point"),
    ({"action": "type", "text": "hi", "confirm": True}, "confirm is for click"),
    ({"action": "click", "element": 1, "confirm": "yes"}, "confirm is true or false"),
])
def test_bad_args_never_reach_the_computer(store, args, fragment):
    store.note_computer(PC, "Asuka", "windows")
    result, _ = run_tool(store, args)
    assert fragment in json.loads(result)["note"]
    assert not (store.root / "requests").exists() or not list((store.root / "requests").iterdir())


def test_a_subagent_cant_drive_it(store):
    store.note_computer(PC, "Asuka", "windows")
    result, _ = run_tool(store, {"action": "capture"}, is_child=lambda s: True)
    assert json.loads(result)["error"] == "subagent"


# --- Routes ---------------------------------------------------------------------


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    monkeypatch.setattr(api.pc_control, "_pc_limiter", api.core._MintLimiter(1000, 60))
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    http = TestClient(app)
    http.store = store_mod.PcControlStore(tmp_path)
    return http


def test_next_marks_the_computer_online_and_hands_over_work(client):
    response = client.get(f"{BASE}/pc/next", params={"computer": PC, "name": "Asuka", "platform": "windows",
                                                      "wait": 0})
    assert response.status_code == 200 and response.json()["requests"] == []
    assert response.headers["cache-control"] == "no-store"
    assert client.store.online()[PC]["name"] == "Asuka"
    assert "can" not in client.store.online()[PC]
    risky = client.store.add_request(PC, SESSION, "A", "click", {"element": 1, "confirm": True})
    # A poll that doesn't say it can point is never handed a confirmed click.
    assert client.get(f"{BASE}/pc/next", params={"computer": PC, "wait": 0}).json()["requests"] == []
    assert client.store.take_result(risky["id"])["code"] == "update_needed"
    client.get(f"{BASE}/pc/next", params={"computer": PC, "name": "Asuka", "platform": "windows", "wait": 0,
                                          "can": "point"})
    assert client.store.online()[PC]["can"] == ["point"]
    request = client.store.add_request(PC, SESSION, "A", "capture", {"mode": "som"})
    taken = client.get(f"{BASE}/pc/next", params={"computer": PC, "wait": 0}).json()["requests"]
    assert [item["id"] for item in taken] == [request["id"]]
    # Taken once: a second poll doesn't run it again.
    assert client.get(f"{BASE}/pc/next", params={"computer": PC, "wait": 0}).json()["requests"] == []
    answered = client.post(f"{BASE}/pc/result", json={"computer": PC, "id": request["id"], "result": {"ok": True}})
    assert answered.json()["taken"] is True
    assert client.store.take_result(request["id"]) == {"ok": True}


def test_next_waits_for_work_that_arrives(client):
    client.store.note_computer(PC, "Asuka", "windows")
    timer = threading.Timer(0.3, lambda: client.store.add_request(PC, SESSION, "A", "capture", {}))
    timer.start()
    started = time.monotonic()
    taken = client.get(f"{BASE}/pc/next", params={"computer": PC, "wait": 5}).json()["requests"]
    assert len(taken) == 1 and time.monotonic() - started < 3


def test_another_computers_answer_is_refused(client):
    request = client.store.add_request(PC, SESSION, "A", "capture", {})
    answered = client.post(f"{BASE}/pc/result",
                           json={"computer": "someone-else-1", "id": request["id"], "result": {"ok": True}})
    assert answered.json()["taken"] is False


def test_stop_and_turning_off(client):
    client.store.note_computer(PC, "Asuka", "windows")
    client.store.record_grant(PC, SESSION, "allowed", "A")
    assert client.post(f"{BASE}/pc/stop", json={"computer": PC}).json()["stopped"] == 0
    assert client.store.grant(PC) is None
    assert client.delete(f"{BASE}/pc/computer", params={"computer": PC}).status_code == 200
    assert client.store.computers() == {}


def test_a_bad_computer_id_is_a_400(client):
    response = client.get(f"{BASE}/pc/next", params={"computer": "../x", "wait": 0})
    assert response.status_code == 400


def test_next_offloads_has_waiting_off_the_event_loop(client, monkeypatch):
    import asyncio

    def on_event_loop():
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    client.store.note_computer(PC, "Asuka", "windows")
    module = api.pc_control._pc_store_class()
    real_waiting = module.PcControlStore.has_waiting
    real_stopped = module.PcControlStore.stopped_at
    waiting_on_loop = []
    stopped_on_loop = []

    def spy_waiting(self, computer):
        waiting_on_loop.append(on_event_loop())
        if len(waiting_on_loop) == 1:
            client.store.add_request(PC, SESSION, "A", "capture", {})
        return real_waiting(self, computer)

    def spy_stopped(self, computer):
        stopped_on_loop.append(on_event_loop())
        return real_stopped(self, computer)

    monkeypatch.setattr(module.PcControlStore, "has_waiting", spy_waiting)
    monkeypatch.setattr(module.PcControlStore, "stopped_at", spy_stopped)
    response = client.get(f"{BASE}/pc/next", params={"computer": PC, "wait": 2})
    assert response.status_code == 200
    assert len(response.json()["requests"]) == 1
    assert waiting_on_loop and waiting_on_loop == [False] * len(waiting_on_loop)
    assert stopped_on_loop and stopped_on_loop == [False] * len(stopped_on_loop)


# --- The ask on the phone (stage 2) -------------------------------------------------

present_mod = _load("conduit_push.present_store", ROOT / "present_store.py")
PHONE = "phone-install-1"


def _phone(present, features=("pc-asks",), results=()):
    return present.exchange({"installation_id": PHONE, "features": list(features), "results": list(results)})


def test_the_ask_goes_to_a_phone_that_shows_them_and_its_allow_lets_the_chat_in(store, tmp_path):
    present = present_mod.PresentStore(tmp_path)
    _phone(present)
    store.note_computer(PC, "Asuka", "windows")
    pushed = []

    def desktop_answer(request):
        # The computer follows the phone's copy: the phone answers first.
        prompt = _phone(present)["prompts"][0]
        assert prompt["pc"] == {"computer": PC, "name": "Asuka", "bot": ""}
        assert prompt["title"] == "Allow Hermes to control Asuka?" and "Tidy my downloads" in prompt["preview"]
        assert "session_id" not in prompt or not prompt["session_id"]
        _phone(present, results=[{"id": prompt["id"], "outcome": "confirmed"}])
        assert present.pc_ask(request["ask"])["status"] == "confirmed"
        # Its own dialog's late answer can't overturn it.
        assert present.settle_pc(request["ask"], False, computer=PC) == "confirmed"
        return {"ok": True, "grant": "allowed"}

    result, desktop = run_tool(store, {"action": "capture"}, answer=desktop_answer, present=present,
                               push=pushed.append)
    assert json.loads(result)["ok"] is True
    assert desktop.seen[0]["ask"] and pushed[0]["type"] == "phone.changes" and pushed[0]["mode"] == "alert"
    assert store.grant(PC)["state"] == "allowed"
    # Nothing waits on the phone afterwards, and the chat's next action doesn't ask.
    assert _phone(present)["prompts"] == []
    _, desktop = run_tool(store, {"action": "capture"}, answer=lambda r: {"ok": True}, present=present,
                          push=pushed.append)
    assert "ask" not in desktop.seen[0] and len(pushed) == 1


def test_a_phone_without_the_feature_gets_no_ask_and_the_computer_still_asks(store, tmp_path):
    present = present_mod.PresentStore(tmp_path)
    _phone(present, features=())
    store.note_computer(PC, "Asuka", "windows")
    pushed = []
    _, desktop = run_tool(store, {"action": "capture"}, answer=lambda r: {"ok": True, "grant": "allowed"},
                          present=present, push=pushed.append)
    assert desktop.seen[0]["needs_ok"] is True and "ask" not in desktop.seen[0] and pushed == []


def test_an_ask_nobody_answered_leaves_the_phone_when_the_tool_gives_up(store, tmp_path, monkeypatch):
    present = present_mod.PresentStore(tmp_path)
    _phone(present)
    store.note_computer(PC, "Asuka", "windows")
    monkeypatch.setattr(tool, "ASK_WAIT_S", 0.05)
    result, _ = run_tool(store, {"action": "capture"}, present=present, push=lambda e: None)
    assert json.loads(result)["error"] == "no_answer"
    assert _phone(present)["prompts"] == []


def test_a_phone_edit_or_decline_is_a_no_and_never_an_outcome_for_chats(tmp_path):
    present = present_mod.PresentStore(tmp_path)
    _phone(present)
    prompt = present.ask_pc("Allow?", "Chat: A", pc={"computer": PC, "request": "request-0001", "name": "Asuka"})
    _phone(present, results=[{"id": prompt["id"], "outcome": "edit", "edit_text": "no"}])
    assert present.pc_ask(prompt["id"])["status"] == "declined"
    assert present.status() == [] and present.unreported_outcomes() == []
    # Another computer can't settle it.
    other = present.ask_pc("Allow?", "Chat: A", pc={"computer": PC, "request": "request-0002", "name": "Asuka"})
    assert present.settle_pc(other["id"], True, computer="someone-else-1") == "gone"
    assert present.settle_pc(other["id"], True, computer=PC) == "confirmed"
    # Answered on the computer, so it isn't marked as a phone's tap (hermes-conduit#3424).
    settled = present.pc_ask(other["id"])
    assert settled["via"] == "computer"
    # A phone's answer stays a tap.
    assert present.pc_ask(prompt["id"])["via"] == "tap"


def test_ask_routes_follow_and_settle_the_phones_copy(client, tmp_path):
    present = present_mod.PresentStore(tmp_path)
    _phone(present)
    prompt = present.ask_pc("Allow?", "Chat: A", pc={"computer": PC, "request": "request-0001", "name": "Asuka"})
    ask = lambda computer=PC: client.get(f"{BASE}/pc/ask", params={"computer": computer, "id": prompt["id"]}).json()
    assert ask()["status"] == "waiting"
    assert ask("someone-else-1")["status"] == "gone"
    settled = client.post(f"{BASE}/pc/ask", json={"computer": PC, "id": prompt["id"], "answer": "denied"}).json()
    assert settled["status"] == "denied" and ask()["status"] == "denied"
    # The first answer stands.
    again = client.post(f"{BASE}/pc/ask", json={"computer": PC, "id": prompt["id"], "answer": "allowed"}).json()
    assert again["status"] == "denied"
    assert client.post(f"{BASE}/pc/ask", json={"computer": PC, "id": prompt["id"], "answer": "maybe"}).status_code == 400


def test_state_says_who_is_controlling_and_stop_from_the_phone_reaches_the_computer(client):
    client.store.note_computer(PC, "Asuka", "windows")
    assert client.get(f"{BASE}/pc/state").json()["controlling"] == []
    client.store.record_grant(PC, SESSION, "allowed", "Tidy my downloads")
    controlling = client.get(f"{BASE}/pc/state").json()["controlling"]
    assert [(item["computer"], item["name"], item["session"], item["chat"]) for item in controlling] == [
        (PC, "Asuka", SESSION, "Tidy my downloads")]
    assert client.get(f"{BASE}/pc/next", params={"computer": PC, "wait": 0}).json()["stopped"] is False
    started = time.monotonic()
    threading.Timer(0.3, lambda: client.post(f"{BASE}/pc/stop", json={"computer": PC})).start()
    polled = client.get(f"{BASE}/pc/next", params={"computer": PC, "wait": 10}).json()
    # The open poll comes back once Stop is pressed elsewhere, so the computer's bar goes.
    assert polled["stopped"] is True and time.monotonic() - started < 3
    assert client.get(f"{BASE}/pc/state").json()["controlling"] == []


def test_a_chat_that_stopped_acting_isnt_controlling(tmp_path):
    now = [1000.0]
    store = store_mod.PcControlStore(tmp_path, clock=lambda: now[0])
    store.note_computer(PC, "Asuka", "windows")
    store.record_grant(PC, SESSION, "allowed", "A")
    assert len(store.controlling()) == 1
    now[0] += store_mod.CONTROLLING_S + 1
    assert store.controlling() == []


def test_stop_while_the_first_action_ran_lets_nobody_back_in(store):
    store.note_computer(PC, "Asuka", "windows")

    def answer(request):
        store.stop(PC)  # pressed on the phone while the action ran
        return {"ok": True, "grant": "allowed"}

    run_tool(store, {"action": "capture"}, answer=answer)
    assert store.grant(PC) is None


def test_a_long_name_still_reaches_the_phone_and_a_finished_ask_never_breaks_loads(store, tmp_path):
    present = present_mod.PresentStore(tmp_path)
    _phone(present)
    store.note_computer(PC, "A" * 64, "windows")
    _, desktop = run_tool(store, {"action": "capture"}, answer=lambda r: {"ok": True, "grant": "allowed"},
                          present=present, push=lambda e: None)
    assert desktop.seen[0].get("ask")
    # A finished computer's ask left unreported (a hand-edited file) loads fine.
    path = tmp_path / present_mod.FILE_NAME
    state = json.loads(path.read_text())
    for prompt in state["prompts"]:
        prompt["reported"] = False
    path.write_text(json.dumps(state))
    assert _phone(present)["prompts"] == []


def test_turn_note_names_online_computers_and_the_tool(tmp_path):
    clock = [1000.0]
    store = store_mod.PcControlStore(tmp_path, clock=lambda: clock[0])
    assert tool.note(store) is None
    store.note_computer(PC, "Asuka", "windows")
    store.note_computer("mac-computer-1", "Agriass-Air", "mac")
    text = tool.note(store)
    assert "Agriass-Air, Asuka" in text and "conduit_user_computer" in text and "computer_use" in text
    # Run on this computer's computer_use(device="user") reaches the same computer, so the line doesn't forbid it.
    assert 'device="user"' in text
    assert 'device="user"' in tool.SCHEMA["description"] and "acts on the Hermes host" in tool.SCHEMA["description"]
    # Offline: no line, though the tool stays listed (known for 30 days).
    clock[0] += store_mod.ONLINE_S + 1
    assert tool.note(store) is None
    assert store.known()


def test_turn_note_never_raises(tmp_path):
    class Broken:
        def online(self):
            raise OSError("unreadable")

    assert tool.note(Broken()) is None


def test_a_computers_ask_that_cant_be_read_raises_rather_than_reading_as_gone(tmp_path, monkeypatch):
    # The computer's dialog keeps following an ask it can't read for a moment
    # (hermes-conduit#3424): it must not close as if the ask were gone.
    present = present_mod.PresentStore(tmp_path)
    _phone(present)
    prompt = present.ask_pc("Allow Hermes to control Asuka?", "Chat: A",
                            pc={"computer": PC, "request": "req-1", "name": "Asuka", "bot": ""})
    real = type(present.path).read_text

    def busy(path, *args, **kwargs):
        if path == present.path:
            raise PermissionError("busy")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(type(present.path), "read_text", busy)
    with pytest.raises(OSError):
        present.pc_ask(prompt["id"])
    monkeypatch.undo()
    assert present.pc_ask(prompt["id"])["status"] == "waiting"


# --- Run on this computer's ask, kept for the phone by the computer (notifier#1748) ---

RUN_ASK = {"computer": PC, "name": "Asuka", "request": "host-1-request-7", "bot": "Furina",
           "session": SESSION, "call": "call_abc123", "summary": "Run `ls ~/Downloads`", "detail": "ls ~/Downloads"}


def test_run_ask_reaches_a_phone_that_answers_them_and_its_allow_once_comes_back(client, tmp_path, monkeypatch):
    monkeypatch.setattr(api.core, "_plugin_package_module", _titled(api.core._plugin_package_module))
    present = present_mod.PresentStore(tmp_path)
    _phone(present, features=("pc-asks", "run-asks"))
    woke = []
    monkeypatch.setattr(api.pc_control, "_wake_phone", lambda *args: woke.append(args))
    made = client.post(f"{BASE}/pc/asks", json=RUN_ASK).json()
    assert made["ok"] is True and made["id"]
    shown = _phone(present, features=("pc-asks", "run-asks"))["prompts"][0]
    assert shown["pc"] == {"computer": PC, "name": "Asuka", "bot": "Furina", "kind": "run"}
    assert shown["title"] == "Allow Furina to work on Asuka?" and shown["session_id"] == SESSION
    assert shown["preview"] == "Chat: Tidy my downloads\n\nRun `ls ~/Downloads`\n\nls \\~/Downloads"
    assert woke == [(made["id"], "Allow Furina to work on Asuka?", "Run `ls ~/Downloads`")]
    # device_asks' plain notice stays quiet beside it.
    assert present.run_ask_for("call_abc123") and not present.run_ask_for("call_other")
    ask = lambda: client.get(f"{BASE}/pc/ask", params={"computer": PC, "id": made["id"]}).json()
    assert ask()["status"] == "waiting"
    _phone(present, features=("pc-asks", "run-asks"),
           results=[{"id": made["id"], "outcome": "confirmed", "scope": "once"}])
    assert ask() == {"ok": True, "status": "allowed", "scope": "once"}
    # The computer's late answer can't overturn it, and hears what stands.
    late = client.post(f"{BASE}/pc/ask", json={"computer": PC, "id": made["id"], "answer": "denied"}).json()
    assert late == {"ok": True, "status": "allowed", "scope": "once"}


def test_run_ask_skips_a_phone_that_only_shows_control_asks(client, tmp_path, monkeypatch):
    present = present_mod.PresentStore(tmp_path)
    _phone(present, features=("pc-asks",))
    monkeypatch.setattr(api.pc_control, "_wake_phone", lambda *args: pytest.fail("no phone answers it"))
    assert client.post(f"{BASE}/pc/asks", json=RUN_ASK).json() == {"ok": True, "id": ""}
    # And a Control from Hermes ask still reaches it.
    present.ask_pc("Allow?", "Chat: A", pc={"computer": PC, "request": "request-0001", "name": "Asuka"})
    assert len(_phone(present, features=("pc-asks",))["prompts"]) == 1


def test_run_ask_with_nothing_to_show_is_the_callers_to_fix(client, tmp_path, monkeypatch):
    present = present_mod.PresentStore(tmp_path)
    _phone(present, features=("pc-asks", "run-asks"))
    monkeypatch.setattr(api.pc_control, "_wake_phone", lambda *args: pytest.fail("nothing was kept"))
    bare = {**RUN_ASK, "session": "", "summary": "", "detail": ""}
    assert client.post(f"{BASE}/pc/asks", json=bare).status_code == 400


def test_run_ask_with_no_summary_alerts_with_its_preview(client, tmp_path, monkeypatch):
    present = present_mod.PresentStore(tmp_path)
    _phone(present, features=("pc-asks", "run-asks"))
    woke = []
    monkeypatch.setattr(api.pc_control, "_wake_phone", lambda *args: woke.append(args))
    made = client.post(f"{BASE}/pc/asks", json={**RUN_ASK, "session": "", "summary": "", "detail": "rm old.log"}).json()
    assert woke == [(made["id"], "Allow Furina to work on Asuka?", "rm old.log")]


def test_run_ask_answered_on_the_computer_and_withdrawn(client, tmp_path, monkeypatch):
    present = present_mod.PresentStore(tmp_path)
    _phone(present, features=("run-asks",))
    monkeypatch.setattr(api.pc_control, "_wake_phone", lambda *args: None)
    first = client.post(f"{BASE}/pc/asks", json=RUN_ASK).json()["id"]
    once = client.post(f"{BASE}/pc/ask", json={"computer": PC, "id": first, "answer": "allowed", "scope": "once"})
    assert once.json() == {"ok": True, "status": "allowed", "scope": "once"}
    second = client.post(f"{BASE}/pc/asks", json={**RUN_ASK, "request": "host-1-request-8"}).json()["id"]
    chat = client.post(f"{BASE}/pc/ask", json={"computer": PC, "id": second, "answer": "allowed"}).json()
    assert chat == {"ok": True, "status": "allowed"}
    third = client.post(f"{BASE}/pc/asks", json={**RUN_ASK, "request": "host-1-request-9"}).json()["id"]
    # Hermes withdrew it: it leaves the phone; another computer can't take it back.
    assert client.delete(f"{BASE}/pc/ask", params={"computer": "someone-else-1", "id": third}).json()["status"] == "gone"
    assert client.delete(f"{BASE}/pc/ask", params={"computer": PC, "id": third}).json()["status"] == "closed"
    assert _phone(present, features=("run-asks",))["prompts"] == []
    assert client.post(f"{BASE}/pc/ask", json={"computer": PC, "id": third, "answer": "allowed",
                                                 "scope": "ever"}).status_code == 400


def test_a_run_ask_whose_id_never_reached_the_computer_is_known_by_its_request(client, tmp_path, monkeypatch):
    # The plugin kept the copy, but its reply was lost: the computer still follows, answers and takes it back
    # by the request it sent (hermes-conduit-desktop#2522).
    present = present_mod.PresentStore(tmp_path)
    _phone(present, features=("run-asks",))
    monkeypatch.setattr(api.pc_control, "_wake_phone", lambda *args: None)
    keep = lambda request, **more: client.post(f"{BASE}/pc/asks", json={**RUN_ASK, "request": request, **more})
    read = lambda request, computer=PC: client.get(
        f"{BASE}/pc/ask", params={"computer": computer, "id": request}).json()["status"]
    waiting = lambda: [prompt["session_id"] for prompt in _phone(present, features=("run-asks",))["prompts"]]
    assert read("lost-request-0001") == "gone"
    for number, session in ((1, "chat-one"), (2, "chat-two"), (3, "chat-three")):
        keep(f"lost-request-000{number}", session=session)
    assert read("lost-request-0001") == "waiting" and read("lost-request-0001", "someone-else-1") == "gone"
    # Another computer's ask can carry the same request: each computer reaches its own.
    other = keep("lost-request-0001", computer="someone-else-1", session="").json()["id"]
    assert client.delete(f"{BASE}/pc/ask", params={"computer": "someone-else-1", "id": other}).json()["status"] == "closed"
    assert read("lost-request-0001") == "waiting"
    answered = client.post(f"{BASE}/pc/ask", json={"computer": PC, "id": "lost-request-0001", "answer": "allowed",
                                                   "scope": "once"})
    assert answered.json() == {"ok": True, "status": "allowed", "scope": "once"}
    assert waiting() == ["chat-two", "chat-three"]
    gone = client.delete(f"{BASE}/pc/ask", params={"computer": "someone-else-1", "id": "lost-request-0002"})
    assert gone.json()["status"] == "gone" and waiting() == ["chat-two", "chat-three"]
    back = client.delete(f"{BASE}/pc/ask", params={"computer": PC, "id": "lost-request-0002"})
    # Only that ask leaves the phone: another chat's stays.
    assert back.json()["status"] == "closed" and waiting() == ["chat-three"]


def test_a_control_ask_is_known_by_its_id_alone(tmp_path):
    present = present_mod.PresentStore(tmp_path)
    _phone(present, features=("pc-asks",))
    present.ask_pc("Allow?", "Chat: A", pc={"computer": PC, "request": "request-0001", "name": "Asuka"})
    assert present.pc_ask("request-0001", PC) is None
    assert present.settle_pc("request-0001", True, computer=PC) == "gone"
    assert present.withdraw_pc("request-0001", PC) == "gone"


def test_run_ask_scope_once_only_on_an_allow_and_only_for_run_asks(tmp_path):
    present = present_mod.PresentStore(tmp_path)
    _phone(present, features=("pc-asks", "run-asks"))
    control = present.ask_pc("Allow?", "Chat: A", pc={"computer": PC, "request": "request-0001", "name": "Asuka"})
    run = present.ask_run("Allow?", "ls", session_id=SESSION, pc={"computer": PC, "request": "request-0002"})
    declined = present.ask_run("Allow?", "ls", session_id=SESSION, pc={"computer": PC, "request": "request-0003"})
    _phone(present, features=("pc-asks", "run-asks"), results=[
        {"id": control["id"], "outcome": "confirmed", "scope": "once"},
        {"id": run["id"], "outcome": "confirmed", "scope": "once"},
        {"id": declined["id"], "outcome": "declined", "scope": "once"}])
    assert "scope" not in present.pc_ask(control["id"])
    assert present.pc_ask(run["id"])["scope"] == "once"
    assert "scope" not in present.pc_ask(declined["id"])
    # It survives a reload from disk.
    assert present_mod.PresentStore(tmp_path).pc_ask(run["id"])["scope"] == "once"


def test_run_preview_shows_what_it_runs_as_typed_and_fits_the_prompt():
    tricky = "rm *.log _tmp_ &amp;\n```\n" + "x" * 5000
    preview = api.pc_control._run_preview("Run a script", tricky, "A chat")
    assert len(preview) <= 2000 and preview.endswith("x…")
    assert "rm \\*\\.log \\_tmp\\_ \\&amp;\n\\`\\`\\`\n" in preview
    assert api.pc_control._run_preview("same", "same", "") == "same"


def _titled(real):
    def find(name):
        module = real(name)
        if name != "session_titles":
            return module
        return types.SimpleNamespace(title=lambda key: "Tidy my downloads" if key == SESSION else "")
    return find
