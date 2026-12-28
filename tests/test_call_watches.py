import os
import importlib.util
import json
import pathlib
import sys
import threading
import time
import types
from datetime import datetime, timezone

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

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


watches = _load("conduit_push.call_watches", ROOT / "call_watches.py")
call_tool = _load("conduit_push.call_tool", ROOT / "call_tool.py")
calls = sys.modules["conduit_push.calls"]
CallStore = sys.modules["conduit_push.calls_store"].CallStore

RUN = "cron_{}_20261011_120000"


class FakeHermes:
    """Hermes's cronjob function, as far as call watches use it."""

    def __init__(self):
        self.jobs = {}
        self.calls = []
        self.list_fails = False
        self.next_id = 1
        self.id_format = "{:012x}"

    def __call__(self, action, job_id=None, include_disabled=False, **fields):
        self.calls.append((action, job_id, fields))
        if action == "list":
            if self.list_fails:
                return json.dumps({"success": False, "error": "jobs.json is locked"})
            return json.dumps({"success": True, "jobs": [
                {"job_id": key, "name": job["name"], "skills": job["skills"], "schedule": job["schedule"],
                 "prompt_preview": job["prompt"][:100], "state": job.get("state", "scheduled"),
                 # Listed only when set, like Hermes's own list.
                 **{field: job[field] for field in ("script", "enabled_toolsets") if job.get(field)}}
                for key, job in self.jobs.items()]})
        if action == "create":
            key = self.id_format.format(self.next_id)
            self.next_id += 1
            self.jobs[key] = {"name": fields["name"], "prompt": fields["prompt"], "schedule": fields["schedule"],
                              "skills": fields.get("skills") or [], "enabled_toolsets": fields.get("enabled_toolsets")}
            return json.dumps({"success": True, "job_id": key, "name": fields["name"]})
        if job_id not in self.jobs:
            return json.dumps({"success": False, "error": f"Job '{job_id}' not found"})
        if action == "update":
            self.jobs[job_id].update({key: value for key, value in fields.items() if value is not None})
            return json.dumps({"success": True, "job": {"job_id": job_id}})
        if action == "remove":
            del self.jobs[job_id]
            return json.dumps({"success": True})
        if action == "resume":
            self.jobs[job_id]["state"] = "scheduled"
            return json.dumps({"success": True, "job": {"job_id": job_id, "state": "scheduled"}})
        if action == "pause":
            self.jobs[job_id]["state"] = "paused"
            return json.dumps({"success": True, "job": {"job_id": job_id, "state": "paused"}})
        raise AssertionError(f"unexpected action {action}")

    def older(self, name, prompt="Check the homelab and call me", skills=("conduit_push:calling-the-user",), **extra):
        key = f"{self.next_id:012x}"
        self.next_id += 1
        self.jobs[key] = {"name": name, "prompt": prompt, "schedule": "every 5m", "skills": list(skills), **extra}
        return key


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(watches, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(calls, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(watches.client, "load_state", lambda: {"credential": "x"})
    CallStore(tmp_path).update_settings({"enabled": True})
    return tmp_path


@pytest.fixture
def hermes(monkeypatch):
    fake = FakeHermes()
    monkeypatch.setattr(watches, "_cronjob", lambda *_: fake)
    return fake


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(watches, "_clock", lambda: now[0])
    # Noon, inside any hours a test sets unless it says otherwise.
    when = [datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(watches, "_now", lambda: when[0])
    return types.SimpleNamespace(now=now, when=when)


def _setup(args, session_id="chat-1"):
    return json.loads(watches.setup(args, session_id=session_id))


def _report(job_id, happening, saw="The homelab doesn't answer pings."):
    return json.loads(watches.report({"happening": happening, "saw": saw}, session_id=RUN.format(job_id)))


HOMELAB = {"what": "homelab down", "how": "ping 192.168.1.10 three times; down when none answer",
           "for_minutes": 10, "hours": "9:00-24:00"}


# --- Setting watches up ------------------------------------------------------


def test_a_subagent_can_list_watches_but_not_change_them(home, hermes):
    assert _setup({"action": "set", "watch": HOMELAB})["result"] == "created"
    [job_id] = hermes.jobs
    child = lambda session: session == "child-1"  # noqa: E731
    for args in ({"action": "set", "watch": {**HOMELAB, "what": "nas down"}}, {"action": "remove", "id": job_id},
                 {"action": "sync", "watches": []}):
        answer = json.loads(watches.setup(args, session_id="child-1", is_child=child))
        assert answer["ok"] is False and answer["error"] == "subagent"
    assert list(hermes.jobs) == [job_id], "nothing changed"
    listed = json.loads(watches.setup({"action": "list"}, session_id="child-1", is_child=child))
    assert listed["ok"] is True and len(listed["watches"]) == 1


def test_the_registered_tool_refuses_subagents(home, hermes):
    tools = {}
    watches.register(types.SimpleNamespace(register_tool=lambda **tool: tools.setdefault(tool["name"], tool)),
                     is_child=lambda session: session == "child-1")
    answer = json.loads(tools[watches.SETUP_TOOL]["handler"]({"action": "set", "watch": HOMELAB}, session_id="child-1"))
    assert answer["error"] == "subagent" and not hermes.jobs


def test_set_writes_the_job_so_the_model_only_describes_the_watch(home, hermes):
    answer = _setup({"action": "set", "watch": HOMELAB})
    assert answer["ok"] is True and answer["result"] == "created"
    [(job_id, job)] = hermes.jobs.items()
    assert job["name"] == "Call watch: homelab down"
    assert job["schedule"] == "every 5m", "three checks across the 10 minutes it has to last"
    assert job["skills"] == [], "the run prompt needs no skill"
    assert "conduit_watch_report" in job["prompt"] and "ping 192.168.1.10" in job["prompt"]
    assert "It doesn't count if" not in job["prompt"], "no unless line without limits"
    assert answer["watch"] == {"id": job_id, "name": "Call watch: homelab down", "what": "homelab down",
                               "checks_every_minutes": 5, "calls_after_minutes": 10,
                               "calls_only_between": "09:00-24:00"}
    assert "conduit://settings/calls" in answer["note"]
    assert "is off right now" not in answer["note"]


def test_setting_the_same_watch_again_never_adds_a_second_job(home, hermes):
    _setup({"action": "set", "watch": HOMELAB})
    again = _setup({"action": "set", "watch": {**HOMELAB, "what": "Homelab  down!"}})
    assert again["result"] == "changed", "the name was respelled; the watch is the same one"
    same = _setup({"action": "set", "watch": {**HOMELAB, "what": "Homelab  down!"}})
    assert same["result"] == "unchanged"
    changed = _setup({"action": "set", "watch": {**HOMELAB, "what": "homelab down", "for_minutes": 30}})
    assert changed["result"] == "changed"
    [job] = hermes.jobs.values()
    assert job["schedule"] == "every 15m"
    assert len(hermes.jobs) == 1


class _Racing:
    """Hermes's cronjob for two chats at once: ``pause`` runs right after an
    action answers, while that chat is between listing and changing."""

    def __init__(self, hermes, pause):
        self.hermes, self.pause = hermes, pause

    def __call__(self, action, **kwargs):
        answer = self.hermes(action, **kwargs)
        self.pause(action)
        return answer


def _at_once(*runs):
    results = [None] * len(runs)

    def run(index):
        results[index] = runs[index]()

    threads = [threading.Thread(target=run, args=(index,)) for index in range(len(runs))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    return results


def test_two_chats_setting_up_the_same_watch_make_one_job(home, hermes, clock, monkeypatch):
    both_listed = threading.Barrier(2, timeout=0.5)

    def pause(action):
        if action == "list":
            try:
                both_listed.wait()  # neither creates before the other has listed
            except threading.BrokenBarrierError:
                pass  # one setup at a time: the other chat lists after this one is done

    monkeypatch.setattr(watches, "_cronjob", lambda *_: _Racing(hermes, pause))
    first, second = _at_once(lambda: _setup({"action": "set", "watch": HOMELAB}, session_id="chat-1"),
                             lambda: _setup({"action": "set", "watch": HOMELAB}, session_id="chat-2"))
    assert [job["name"] for job in hermes.jobs.values()] == ["Call watch: homelab down"]
    assert sorted([first["result"], second["result"]]) == ["created", "unchanged"]


def test_listing_while_another_chat_sets_up_a_watch_keeps_it(home, hermes, clock, monkeypatch):
    listed, created = threading.Event(), threading.Event()
    real_put = watches.WatchStore.put

    def put(self, *args, **kwargs):
        try:
            return real_put(self, *args, **kwargs)
        finally:
            created.set()

    def pause(action):
        if action == "list" and not listed.is_set():
            listed.set()
            created.wait(0.5)  # the other chat creates its watch meanwhile
        elif action == "create":
            listed.wait(0.5)

    monkeypatch.setattr(watches.WatchStore, "put", put)
    monkeypatch.setattr(watches, "_cronjob", lambda *_: _Racing(hermes, pause))
    _at_once(lambda: _setup({"action": "list"}, session_id="chat-1"),
             lambda: _setup({"action": "set", "watch": HOMELAB}, session_id="chat-2"))
    [view] = _setup({"action": "list"})["watches"]
    assert view["what"] == "homelab down" and not view.get("older"), view


def test_an_older_watch_is_taken_over_by_name(home, hermes):
    older = hermes.older("Call watch: Homelab down", script="homelab_check.py", enabled_toolsets=["terminal"])
    hermes.older("Morning briefing", skills=())  # not a call watch
    listed = _setup({"action": "list"})
    assert [view["id"] for view in listed["watches"]] == [older]
    assert listed["watches"][0]["older"] is True
    answer = _setup({"action": "set", "watch": HOMELAB})
    assert answer["result"] == "changed" and answer["watch"]["id"] == older
    assert hermes.jobs[older]["skills"] == [], "it no longer loads the long skill each run"
    assert "conduit_watch_report" in hermes.jobs[older]["prompt"]
    assert hermes.jobs[older]["script"] == "", "every run reaches the report, quiet ones too"
    assert hermes.jobs[older]["enabled_toolsets"] == ["terminal", "conduit"], "its runs can report"
    assert len(hermes.jobs) == 2


def test_numbers_and_hours_as_a_model_may_write_them(home, hermes):
    answer = _setup({"action": "set", "watch": {**HOMELAB, "for_minutes": "30", "every_minutes": 10.0,
                                                 "hours": "08:00 – 22:30"}})
    assert answer["ok"] is True
    assert (answer["watch"]["calls_after_minutes"], answer["watch"]["checks_every_minutes"]) == (30, 10)
    assert answer["watch"]["calls_only_between"] == "08:00-22:30"
    assert _setup({"action": "set", "watch": {**HOMELAB, "for_minutes": True}})["ok"] is False
    assert _setup({"action": "set", "watch": {**HOMELAB, "every_minutes": 1}})["ok"] is False


def test_a_paused_watch_says_so(home, hermes):
    job_id = _setup({"action": "set", "watch": HOMELAB})["watch"]["id"]
    hermes.jobs[job_id]["state"] = "paused"
    assert _setup({"action": "set", "watch": HOMELAB})["watch"]["state"] == "paused"
    assert _setup({"action": "list"})["watches"][0]["state"] == "paused"


def test_set_by_an_unknown_id_or_without_how_changes_nothing(home, hermes):
    unknown = _setup({"action": "set", "watch": {**HOMELAB, "id": "abc"}})
    assert unknown["ok"] is False and "list" in unknown["note"]
    vague = _setup({"action": "set", "watch": {"what": "site down"}})
    assert vague["ok"] is False and "ask the user" in vague["note"]
    bad_hours = _setup({"action": "set", "watch": {**HOMELAB, "hours": "after 9"}})
    assert bad_hours["ok"] is False and "HH:MM-HH:MM" in bad_hours["note"]
    assert hermes.jobs == {}


def test_sync_makes_the_watches_match_the_note_in_one_call(home, hermes):
    _setup({"action": "set", "watch": HOMELAB})
    from_chat = _setup({"action": "set", "watch": {"what": "disk full", "how": "df -h /; full above 95%"}})
    answer = _setup({"action": "sync", "watches": [
        {**HOMELAB, "hours": "08:00-24:00"},
        {"what": "site down", "how": "open https://example.com; down unless it answers 200"},
    ]})
    assert answer["ok"] is True
    assert [view["what"] for view in answer["changed"]] == ["homelab down"]
    assert [view["what"] for view in answer["created"]] == ["site down"]
    assert answer["not_in_note"] == [{"id": from_chat["watch"]["id"], "what": "disk full"}]
    assert "ask whether to stop them" in answer["note"]
    assert from_chat["watch"]["id"] in hermes.jobs, "nothing is removed without the user's yes"
    assert len(hermes.jobs) == 3
    again = _setup({"action": "sync", "watches": [
        {**HOMELAB, "hours": "08:00-24:00"},
        {"what": "site down", "how": "open https://example.com; down unless it answers 200"},
    ]})
    assert [view["what"] for view in again["unchanged"]] == ["homelab down", "site down"]
    assert again["created"] == [] and again["changed"] == [] and len(hermes.jobs) == 3


def test_a_sync_with_a_bad_watch_changes_nothing(home, hermes):
    answer = _setup({"action": "sync", "watches": [HOMELAB, {"what": "site down"}]})
    assert answer["ok"] is False and answer["note"].startswith("Watch 2:")
    twice = _setup({"action": "sync", "watches": [HOMELAB, {**HOMELAB, "what": "Homelab Down"}]})
    assert twice["ok"] is False and "make them one" in twice["note"]
    assert hermes.jobs == {}


def test_jobs_that_cant_be_listed_change_nothing(home, hermes):
    _setup({"action": "set", "watch": HOMELAB})
    hermes.list_fails = True
    answer = _setup({"action": "sync", "watches": [HOMELAB]})
    assert answer["ok"] is False and "jobs.json is locked" in answer["note"]
    assert len(hermes.jobs) == 1, "an unreadable list never reads as no watches"


def test_remove_stops_only_a_call_watch(home, hermes):
    created = _setup({"action": "set", "watch": HOMELAB})["watch"]["id"]
    other = hermes.older("Morning briefing", skills=())
    assert _setup({"action": "remove", "id": other})["ok"] is False
    answer = _setup({"action": "remove", "id": created})
    assert answer == {"ok": True, "removed": "homelab down", "note": "Tell the user it's stopped."}
    assert list(hermes.jobs) == [other]
    assert watches._store().configs() == {}


def test_a_watch_run_cant_set_up_watches(home, hermes):
    answer = _setup({"action": "set", "watch": HOMELAB}, session_id=RUN.format("00000000abcd"))
    assert answer["ok"] is False and answer["error"] == "in_a_run"
    assert hermes.jobs == {}


@pytest.mark.parametrize("off", [{"when_asked": False}, {"enabled": False}])
def test_no_watch_is_set_up_while_calls_the_user_asks_for_are_off(home, hermes, off):
    """notifier#1389: a watch whose call could never ring isn't scheduled;
    listing, removing and a sync that clears them all still work."""
    key = hermes.older("Call watch: old one")
    CallStore(home).update_settings(off)
    for args in ({"action": "set", "watch": HOMELAB}, {"action": "sync", "watches": [HOMELAB]}):
        answer = _setup(args)
        assert answer["ok"] is False and answer["error"] == "calls_off" and "Call when I ask" in answer["note"]
    assert list(hermes.jobs) == [key] and [call[0] for call in hermes.calls] == []
    assert _setup({"action": "list"})["ok"] is True
    assert _setup({"action": "remove", "id": key})["ok"] is True and hermes.jobs == {}


def test_cron_changes_go_through_hermes_dispatch(home, monkeypatch):
    """notifier#1389: each cron change is a cronjob_manage tool call, so
    another plugin's pre_tool_call guard can refuse it; the plugin's own
    hooks let it through (its conduit_call_watch call was checked)."""
    tool_dispatch = sys.modules["conduit_push.tool_dispatch"]
    fake, seen = FakeHermes(), []

    def handle_function_call(name, args, session_id=None, task_id=None, turn_id=None):
        seen.append((name, args.get("action"), session_id, tool_dispatch.inner()))
        if args.get("action") == "create":
            return json.dumps({"error": "Blocked by cron-policy: no new jobs on this host."})
        return fake(**args)

    tools = sys.modules.get("tools") or types.ModuleType("tools")
    monkeypatch.setitem(sys.modules, "tools", tools)
    monkeypatch.setitem(sys.modules, "tools.cronjob_tools", types.ModuleType("tools.cronjob_tools"))
    monkeypatch.setattr(tools, "cronjob_tools", sys.modules["tools.cronjob_tools"], raising=False)
    monkeypatch.setattr(tool_dispatch, "dispatcher", lambda: handle_function_call)
    answer = _setup({"action": "set", "watch": HOMELAB})
    assert answer["ok"] is False and "no new jobs on this host" in json.dumps(answer)
    assert seen == [("cronjob_manage", "list", "chat-1", True), ("cronjob_manage", "create", "chat-1", True)]
    assert fake.jobs == {} and not tool_dispatch.inner()
    monkeypatch.setattr(tool_dispatch, "dispatcher", lambda: None)
    assert _setup({"action": "list"})["error"] == "unavailable", "no handler is called around Hermes"


# --- Reporting from a run ------------------------------------------------------


def _homelab(hermes, **changes):
    _setup({"action": "set", "watch": {**HOMELAB, **changes}})
    [job_id] = [key for key, job in hermes.jobs.items() if job["name"] == "Call watch: homelab down"]
    return job_id


def _rang(home):
    return [watch for watch in CallStore(home)._load()["watches"] if watch["origin"] == "tool"]


def test_a_run_reports_and_the_plugin_calls_once_it_lasted(home, hermes, clock):
    job_id = _homelab(hermes)
    assert _report(job_id, False)["reply"] == "[SILENT]"
    first = _report(job_id, True)
    assert first["status"] == "waiting" and first["reply"] == "[SILENT]" and "0 of the 10 minutes" in first["note"]
    clock.now[0] += 5 * 60
    assert _report(job_id, True)["status"] == "waiting"
    clock.now[0] += 5 * 60
    calling = _report(job_id, True, saw="The homelab has been down for 10 minutes.")
    assert calling["status"] == "calling"
    assert "they're already in a voice call with you" in calling["note"]  # as the call tool says (notifier 952)
    [watch] = _rang(home)
    assert watch["session_ids"] == [RUN.format(job_id)] and watch["asked"] is True
    assert watch["reason"] == "The homelab has been down for 10 minutes."
    # Its chat is the run's, which takes no messages: the call says so (issue 4376).
    assert watch["scheduled"] is True
    clock.now[0] += 5 * 60
    assert _report(job_id, True)["status"] == "already_called", "once per incident"
    cleared = _report(job_id, False)
    assert cleared["status"] == "cleared" and "reply" not in cleared, "the run says it's over, without a call"
    assert _report(job_id, False)["status"] == "quiet"
    assert _report(job_id, True)["status"] == "waiting", "a new incident waits again"


def test_a_gateway_owned_run_is_known_by_its_task_id(home, hermes, clock):
    # The gateway runs the job in its own session: only the task id names it.
    job_id = _homelab(hermes)
    task = f"cron:{job_id}:20261011_120000"
    assert watches.is_watch_run("gateway-session-1", task)
    first = json.loads(watches.report({"happening": True, "saw": "Down."}, session_id="gateway-session-1", task_id=task))
    assert first["status"] == "waiting"
    answer = json.loads(call_tool.handle({"reason": "Down.", "asked_by_user": True},
                                         session_id="gateway-session-1", task_id=task))
    assert answer["error"] == "use_report"
    assert not watches.is_watch_run("gateway-session-1", "cron:not-a-watch:x")


@pytest.mark.parametrize("id_format", ["job.{}_nightly", "j{:0100d}"])
def test_a_watch_on_any_valid_cron_job_id_keeps_ringing(home, hermes, clock, id_format):
    # Hermes allows . and _ and up to 128 characters: the stored watch must survive a reload.
    hermes.id_format = id_format
    job_id = _homelab(hermes)
    assert watches._store().configs().keys() == {job_id}
    assert _report(job_id, True)["status"] == "waiting"


def test_outside_the_allowed_hours_it_waits_and_calls_inside_them(home, hermes, clock):
    job_id = _homelab(hermes, for_minutes=0)
    clock.when[0] = datetime(2026, 10, 11, 7, 30, tzinfo=timezone.utc)
    held = _report(job_id, True)
    assert held["status"] == "outside_hours" and "09:00-24:00" in held["note"]
    clock.now[0] += 10 * 60
    clock.when[0] = datetime(2026, 10, 11, 9, 5, tzinfo=timezone.utc)
    assert _report(job_id, True)["status"] == "calling"


def test_hours_across_midnight():
    late = "22:00-06:00"
    assert watches.in_hours(late, datetime(2026, 1, 1, 23, 0))
    assert watches.in_hours(late, datetime(2026, 1, 1, 5, 59))
    assert not watches.in_hours(late, datetime(2026, 1, 1, 6, 0))
    assert watches.in_hours("09:00-24:00", datetime(2026, 1, 1, 23, 59))
    assert not watches.in_hours("09:00-24:00", datetime(2026, 1, 1, 8, 59))
    assert watches.parse_hours("09:00-09:00") is None and watches.parse_hours("24:30-01:00") is None
    assert [watches.default_every(minutes) for minutes in (0, 10, 30, 240)] == [10, 5, 15, 60]


def test_changing_what_counts_starts_the_incident_over(home, hermes, clock):
    job_id = _homelab(hermes)
    _report(job_id, True)
    clock.now[0] += 8 * 60
    _homelab(hermes, how="open http://192.168.1.10:8080; down unless it answers")
    clock.now[0] += 4 * 60
    assert _report(job_id, True)["status"] == "waiting", "the 12 minutes before the change don't count"


def test_an_incident_no_run_saw_for_a_long_while_starts_over(home, hermes, clock):
    job_id = _homelab(hermes)
    _report(job_id, True)
    clock.now[0] += 2 * 3600  # the gateway was down
    assert _report(job_id, True)["status"] == "waiting"


def test_calls_off_is_told_once_and_rings_once_calls_are_back_on(home, hermes, clock):
    """notifier #1444: the note says turning calls back on lets this watch
    ring, so the refused call leaves the incident open."""
    job_id = _homelab(hermes, for_minutes=0)
    CallStore(home).update_settings({"when_asked": False})
    answer = _report(job_id, True)
    assert answer["status"] == "calls_off" and "conduit://settings/calls" in answer["note"]
    assert "reply" not in answer and "later run" in answer["note"]
    assert _rang(home) == []
    clock.now[0] += 5 * 60
    again = _report(job_id, True)
    assert again["status"] == "calls_off" and again["reply"] == "[SILENT]", "no message every run"
    assert "already told" in again["note"]

    # Turned back on while it's still happening, as the note says: the
    # next run rings, once.
    CallStore(home).update_settings({"when_asked": True})
    clock.now[0] += 5 * 60
    assert _report(job_id, True)["status"] == "calling"
    clock.now[0] += 5 * 60
    assert _report(job_id, True)["status"] == "already_called"


def test_calls_off_told_is_kept_for_the_incident_only(home, hermes, clock):
    job_id = _homelab(hermes, for_minutes=0)
    CallStore(home).update_settings({"when_asked": False})
    assert "reply" not in _report(job_id, True)
    assert _report(job_id, False)["status"] == "cleared", "the user heard of it, so they hear it's over"
    clock.now[0] += 5 * 60
    assert "reply" not in _report(job_id, True), "a new incident tells the user again"


def test_report_outside_a_watch_run(home, hermes, clock):
    chat = json.loads(watches.report({"happening": True, "saw": "x"}, session_id="chat-1"))
    assert chat["ok"] is False and chat["error"] == "not_a_watch_run" and "conduit_call_watch" in chat["note"]
    older = hermes.older("Call watch: site down")
    answer = _report(older, True)
    assert answer["ok"] is False and answer["error"] == "older_watch"


def test_a_report_without_saw_still_counts(home, hermes, clock):
    """Hermes refuses a call missing a required argument before the plugin
    sees it, so nothing is required; a missing saw never drops the call a run
    owes, and the watch's name is said instead."""
    assert watches.REPORT_SCHEMA["parameters"]["required"] == []
    prompt = watches.run_prompt({"what": "site down", "how": "curl it", "unless": ""})
    assert "every time" in prompt
    # The call shown whole, with both arguments, for a run where it's behind Tool Search
    # (Furina's W21, 2026-11-15: a weak model called it by name, or skipped to [SILENT]).
    assert watches.REPORT_EXAMPLE in prompt and watches.REPORT_EXAMPLE in watches.RUN_NOTE
    for text in (prompt, watches.RUN_NOTE):
        assert watches.REPORT_SHAPE in text and watches.REPORT_RETRY in text
        assert "send the same call once more" not in text
    example = json.loads(watches.REPORT_EXAMPLE.removeprefix("tool_call "))
    assert example["calls"][0]["name"] == watches.REPORT_TOOL
    assert set(example["calls"][0]["arguments"]) == {"happening", "saw"}
    assert prompt.index("Report before you reply") < prompt.index("reply [SILENT]")
    job_id = _homelab(hermes, for_minutes=0)
    quiet = json.loads(watches.report({"happening": False}, session_id=RUN.format(job_id)))
    assert quiet["ok"] is True and quiet["status"] == "quiet"
    calling = json.loads(watches.report({"happening": True, "saw": "  "}, session_id=RUN.format(job_id)))
    assert calling["ok"] is True and calling["status"] == "calling", calling
    assert _rang(home)[0]["reason"] == "Your call watch went off: homelab down.", _rang(home)


def test_a_report_whose_fields_went_astray_hears_the_call_to_copy(home, hermes, clock):
    """Furina's report (2026-11-21): step-3.7-flash put the report's fields
    under "parameters", which tool_call drops, so the report arrived empty,
    and it resent the same call when Hermes said an argument was missing.
    With nothing required the empty report reaches the plugin, which says
    where the fields go and gives the call to copy; fields nested one level
    down in a direct call are read where they are."""
    job_id = _homelab(hermes, for_minutes=0)
    session = RUN.format(job_id)
    empty = json.loads(watches.report({}, session_id=session))
    assert empty["ok"] is False and empty["error"] == "no_fields", empty
    assert watches.REPORT_EXAMPLE in empty["note"] and '"parameters"' in empty["note"]
    assert "Don't resend the same call" in empty["note"]
    wrong = json.loads(watches.report({"happening": "maybe"}, session_id=session))
    assert wrong["error"] == "invalid", "a value that's there but wrong keeps its own answer"
    for nested in ({"parameters": {"happening": False, "saw": "Inbox quiet."}},
                   {"arguments": '{"happening": false}'}):
        quiet = json.loads(watches.report(nested, session_id=session))
        assert quiet["ok"] is True and quiet["status"] == "quiet", (nested, quiet)
    split = json.loads(watches.report({"parameters": {"happening": True}, "saw": "Disk at 99%."}, session_id=session))
    assert split["ok"] is True and split["status"] == "calling", split
    assert _rang(home)[-1]["reason"] == "Disk at 99%.", "a field left beside the wrapper still counts (#996)"
    assert watches.PROMPT_VERSION == 4, "the new wording reaches existing watches on their next run"


def test_conduit_call_user_sends_a_watch_run_to_its_report(home, hermes, clock, monkeypatch):
    monkeypatch.setattr(call_tool.client, "load_state", lambda: {"credential": "x"})
    job_id = _homelab(hermes)
    answer = json.loads(call_tool.handle({"reason": "Down.", "asked_by_user": True}, session_id=RUN.format(job_id)))
    assert answer["ok"] is False and answer["error"] == "use_report"
    older = hermes.older("Call watch: site down")
    answer = json.loads(call_tool.handle({"reason": "Down.", "asked_by_user": True}, session_id=RUN.format(older)))
    assert answer["ok"] is True, "an older watch still calls the way its prompt says"


def test_the_store_survives_a_damaged_file(home, hermes, clock):
    job_id = _homelab(hermes)
    (home / watches.FILE_NAME).write_text('{"watches": {"x/../y": {}, "' + job_id + '": {"config": {"what": 3}}}}')
    assert watches._store().configs() == {}
    assert _report(job_id, True)["error"] == "older_watch"


def test_a_watch_gets_the_conduit_tools_when_scheduled_runs_leave_them_out(home, hermes, monkeypatch):
    job_id = _setup({"action": "set", "watch": HOMELAB})["watch"]["id"]
    assert hermes.jobs[job_id]["enabled_toolsets"] is None, "Hermes can't say what cron gets: its own choice stands"
    monkeypatch.setattr(watches, "_cron_toolsets", lambda: ["terminal", "web"])
    assert "Set each of those again" in _setup({"action": "list"})["note"]
    answer = _setup({"action": "set", "watch": HOMELAB})
    assert answer["result"] == "changed", "the same watch is set again to fix it"
    assert hermes.jobs[job_id]["enabled_toolsets"] == ["terminal", "web", "conduit"]
    assert _setup({"action": "set", "watch": HOMELAB})["result"] == "unchanged"
    assert "can't report" not in _setup({"action": "list"})["note"]
    created = _setup({"action": "set", "watch": {**HOMELAB, "what": "site down"}})["watch"]["id"]
    assert hermes.jobs[created]["enabled_toolsets"] == ["terminal", "web", "conduit"]


def test_a_new_watch_names_its_toolsets_even_when_cron_has_conduits(home, hermes, monkeypatch):
    # A job that names none gets only Hermes's look-up toolsets (notifier#2083).
    monkeypatch.setattr(watches, "_cron_toolsets", lambda: ["conduit", "terminal", "web"])
    assert watches._toolsets_with_conduit(None) is None, "an older Hermes gives it cron's own"
    monkeypatch.setattr(watches, "_pins_unnamed", lambda: True)
    defaulted = [True]
    monkeypatch.setattr(watches, "_defaulted", lambda _job: defaulted[0])
    created = _setup({"action": "set", "watch": HOMELAB})["watch"]["id"]
    assert hermes.jobs[created]["enabled_toolsets"] == ["conduit", "terminal", "web"]
    assert _setup({"action": "set", "watch": HOMELAB})["result"] == "unchanged"
    # One set up before this has Hermes's look-up list: set again, it can check and report.
    hermes.jobs[created]["enabled_toolsets"] = ["web", "vision", "session_search", "no_mcp"]
    assert "Set each of those again" in _setup({"action": "list"})["note"]
    assert _setup({"action": "set", "watch": HOMELAB})["result"] == "changed"
    assert hermes.jobs[created]["enabled_toolsets"] == ["conduit", "terminal", "web"]
    # A list the user chose keeps its own toolsets.
    defaulted[0] = False
    hermes.jobs[created]["enabled_toolsets"] = ["web", "no_mcp"]
    _setup({"action": "set", "watch": HOMELAB})
    assert hermes.jobs[created]["enabled_toolsets"] == ["web", "no_mcp", "conduit"]


@pytest.mark.parametrize("chosen, expected", [
    (None, ["conduit", "web"]),
    (["web", "conduit"], ["conduit", "web"]),
    (["web", "conduit", "no_mcp"], ["conduit", "web", "no_mcp"]),
    (["web", "conduit", "mcp-turned-off"], ["conduit", "web", "mcp-turned-off"]),
])
def test_crons_toolsets_as_a_jobs_own_list_keep_mcp_servers_out(monkeypatch, chosen, expected):
    config = types.ModuleType("hermes_cli.config")
    config.load_config = lambda: {
        "mcp_servers": {"turned-off": {"enabled": False}, "on": {}},
        **({} if chosen is None else {"platform_toolsets": {"cron": chosen}})}
    tools = types.ModuleType("hermes_cli.tools_config")
    tools._get_platform_tools = lambda _config, _platform: {"web", "conduit"}
    tools._get_plugin_toolset_keys = lambda: {"conduit"}
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config)
    monkeypatch.setitem(sys.modules, "hermes_cli.tools_config", tools)
    assert watches._cron_toolsets() == expected


@pytest.fixture
def travelling(monkeypatch):
    """Noon UTC on the host; the phone's zone is ``zone[0]``."""
    pulse_report = _load("conduit_push.pulse_report", ROOT / "pulse_report.py")
    noon = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)
    zone = ["Asia/Tokyo"]
    monkeypatch.setattr(pulse_report, "phone_zone", lambda _home: zone[0])
    monkeypatch.setattr(watches, "_clock", noon.timestamp)
    monkeypatch.setattr(watches, "_host_now", lambda: noon)
    return zone


def test_allowed_hours_are_the_phones_not_the_hosts(home, hermes, travelling):
    job_id = _homelab(hermes, for_minutes=0, hours="09:00-20:00")
    assert _report(job_id, True)["status"] == "outside_hours", "21:00 in Tokyo, noon on the host"
    travelling[0] = "Europe/Berlin"
    assert _report(job_id, True)["status"] == "calling", "14:00 in Berlin"


@pytest.mark.parametrize("zone", [None, "Not/AZone"])
def test_without_a_phones_zone_the_hosts_clock_stands(home, travelling, zone):
    travelling[0] = zone
    assert watches._now().hour == 12
    assert watches._clock_note() is None


def test_a_run_and_a_setup_are_told_the_phones_time(home, hermes, travelling):
    answer = _setup({"action": "set", "watch": HOMELAB})
    assert "Asia/Tokyo" in answer["note"] and "2026-10-11 21:00" in answer["note"]
    assert "is read as the phone's" in answer["note"] and "set that watch again first" in answer["note"]
    run = RUN.format(answer["watch"]["id"])
    note = watches.run_note(run)
    assert "Asia/Tokyo" in note and "21:00" in note and "Report before you reply" not in note
    assert watches.run_note("chat-1") is None and watches.run_note(RUN.format("f" * 12)) is None
    travelling[0] = "UTC"
    assert watches.run_note(run) is None, "the same time on both: nothing to say"
    assert "phone is in" not in _setup({"action": "set", "watch": HOMELAB})["note"]


def test_a_long_sentence_is_cut_between_words():
    assert watches._clip("The homelab is down", 20) == "The homelab is down"
    assert watches._clip("The homelab is down", 14) == "The homelab is"
    assert watches._clip("The homelab is down", 13) == "The homelab"
    assert watches._clip("Homelab", 4) == "Home", "one long word is cut where it must be"


def test_incident_times_that_arent_numbers_are_dropped(home, hermes, clock):
    job_id = _homelab(hermes, for_minutes=0)
    state = json.loads((home / watches.FILE_NAME).read_text())
    state["watches"][job_id]["incident"] = {"since": float("nan"), "last_seen": float("inf"), "called": False}
    (home / watches.FILE_NAME).write_text(json.dumps(state))
    assert _report(job_id, True)["status"] == "calling", "a new incident starts"


def test_a_call_that_fails_to_set_up_still_ends_with_the_news_once(home, hermes, clock, monkeypatch):
    job_id = _homelab(hermes, for_minutes=0)

    def broken(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(calls, "tool_watch", broken)
    answer = _report(job_id, True)
    assert answer["ok"] is True and answer["status"] == "not_called" and "reply" not in answer
    assert _report(job_id, True)["status"] == "already_called"


def test_a_run_known_only_by_its_task_id_says_it_could_not_call(home, hermes, clock):
    job_id = _homelab(hermes, for_minutes=0)
    answer = json.loads(watches.report({"happening": True, "saw": "Down."}, session_id=None,
                                       task_id=f"cron:{job_id}:20261011_120000"))
    assert answer["ok"] is True and answer["status"] == "not_called" and "reply" not in answer
    assert _rang(home) == [], "no call keyed to a session no turn end names"


def test_minutes_written_as_decimal_text(home, hermes):
    answer = _setup({"action": "set", "watch": {**HOMELAB, "for_minutes": "10.0"}})
    assert answer["ok"] is True and answer["watch"]["calls_after_minutes"] == 10
    assert _setup({"action": "set", "watch": {**HOMELAB, "for_minutes": "ten"}})["ok"] is False
    assert _setup({"action": "set", "watch": {**HOMELAB, "for_minutes": "10.5"}})["ok"] is False


def test_a_full_call_queue_tries_again_on_the_next_run(home, hermes, clock, monkeypatch):
    job_id = _homelab(hermes, for_minutes=0)
    real = calls.tool_watch

    def full(*args, **kwargs):
        raise ValueError("too_many")
    monkeypatch.setattr(calls, "tool_watch", full)
    busy = _report(job_id, True)
    assert busy["status"] == "busy" and busy["reply"] == "[SILENT]"
    monkeypatch.setattr(calls, "tool_watch", real)
    assert _report(job_id, True)["status"] == "calling"


REMINDER = {"what": "reminder at 12:46", "how": "the local time is 12:46 or later", "for_minutes": 0, "once": True}


def _reminder(hermes, **changes):
    _setup({"action": "set", "watch": {**REMINDER, **changes}})
    [job_id] = [key for key, job in hermes.jobs.items() if job["name"] == "Call watch: reminder at 12:46"]
    return job_id


def test_a_one_time_watch_rings_once_and_stops_even_when_a_run_reads_it_differently(home, hermes, clock):
    # notifier #775: a time stays passed, and one run said "the reminder was
    # already sent" (happening false), so the next opened a new incident and
    # rang again: three calls, hours apart, for one reminder.
    job_id = _reminder(hermes)
    first = _report(job_id, True)
    assert first["status"] == "calling" and "it has stopped" in first["note"]
    assert hermes.jobs[job_id]["state"] == "paused", "it checks no more"
    assert len(_rang(home)) == 1
    clock.now[0] += 4 * 3600
    for happening in (False, True, True):
        later = _report(job_id, happening)
        assert later["status"] == "done" and later["reply"] == "[SILENT]"
    assert len(_rang(home)) == 1, "never a second call"
    [listed] = _setup({"action": "list"})["watches"]
    assert listed["finished"] is True and listed["state"] == "paused"


def test_a_one_time_watch_set_again_after_its_call_starts_over(home, hermes, clock):
    job_id = _reminder(hermes)
    assert _report(job_id, True)["status"] == "calling"
    again = _setup({"action": "set", "watch": {**REMINDER, "once": "true"}})
    assert again["result"] == "changed" and again["watch"]["stops_after_its_call"] is True
    assert list(hermes.jobs) == [job_id] and hermes.jobs[job_id]["state"] == "scheduled", "resumed"
    assert _report(job_id, True)["status"] == "calling"


def test_a_sync_of_a_note_that_still_describes_a_finished_one_time_watch_leaves_it_finished(home, hermes, clock):
    job_id = _reminder(hermes)
    assert _report(job_id, True)["status"] == "calling"
    synced = _setup({"action": "sync", "watches": [REMINDER]})
    assert [view["what"] for view in synced["unchanged"]] == [REMINDER["what"]]
    assert synced["unchanged"][0]["finished"] is True
    assert hermes.jobs[job_id]["state"] == "paused"
    assert _report(job_id, True)["status"] == "done", "never rings twice for the same event"
    changed = _setup({"action": "sync", "watches": [{**REMINDER, "how": "the local time is 13:00 or later"}]})
    assert changed["changed"] and hermes.jobs[job_id]["state"] == "scheduled", "a changed watch starts over"
    assert _report(job_id, True)["status"] == "calling"


def test_a_sync_that_only_changes_how_often_or_drops_once_leaves_a_finished_watch_finished(home, hermes, clock):
    job_id = _reminder(hermes, every_minutes=240)
    assert _report(job_id, True)["status"] == "calling"
    no_cadence = {key: value for key, value in REMINDER.items() if key != "once"}
    synced = _setup({"action": "sync", "watches": [no_cadence]})
    assert synced["unchanged"] and synced["unchanged"][0]["finished"] is True
    assert hermes.jobs[job_id]["state"] == "paused"
    assert _report(job_id, True)["status"] == "done"


def test_a_finished_watch_set_again_counts_toward_the_cap(home, hermes, clock):
    job_id = _reminder(hermes)
    assert _report(job_id, True)["status"] == "calling"
    for index in range(watches.MAX_WATCHES):
        assert _setup({"action": "set", "watch": {**HOMELAB, "what": f"host {index} down"}})["ok"]
    again = _setup({"action": "set", "watch": REMINDER})
    assert again["ok"] is False and "Ask the user which one to stop" in again["note"]
    assert hermes.jobs[job_id]["state"] == "paused"


def test_a_finished_watch_that_cant_be_resumed_stays_finished(home, hermes, clock, monkeypatch):
    job_id = _reminder(hermes)
    assert _report(job_id, True)["status"] == "calling"
    real = hermes.__call__

    def no_resume(action, *args, **kwargs):
        if action == "resume":
            return json.dumps({"success": False, "error": "locked"})
        return real(action, *args, **kwargs)
    monkeypatch.setattr(watches, "_cronjob", lambda *_: no_resume)
    changed = {**REMINDER, "how": "the local time is 13:00 or later"}
    assert _setup({"action": "set", "watch": changed})["ok"] is False
    [listed] = _setup({"action": "list"})["watches"]
    assert listed["finished"] is True and listed["how"] == changed["how"]
    assert _report(job_id, True)["status"] == "done"


def test_the_list_never_asks_to_set_a_finished_watch_again_to_fix_its_tools(home, hermes, clock, monkeypatch):
    job_id = _reminder(hermes)
    assert _report(job_id, True)["status"] == "calling"
    monkeypatch.setattr(watches, "_toolsets_with_conduit", lambda job: ["web"] if job else None)
    assert "can't report" not in _setup({"action": "list"})["note"]


def test_a_finished_one_time_watch_can_be_removed_by_id_and_leaves_room_under_the_cap(home, hermes, clock):
    job_id = _reminder(hermes)
    assert _report(job_id, True)["status"] == "calling"
    for index in range(watches.MAX_WATCHES - 1):
        assert _setup({"action": "set", "watch": {**HOMELAB, "what": f"host {index} down"}})["ok"]
    assert _setup({"action": "set", "watch": {**HOMELAB, "what": "one more"}})["ok"], "finished ones don't count"
    assert _setup({"action": "remove", "id": job_id})["ok"] and job_id not in hermes.jobs


def test_a_one_time_watch_whose_call_waits_for_a_full_queue_keeps_checking(home, hermes, clock, monkeypatch):
    job_id = _reminder(hermes)
    real = calls.tool_watch

    def full(*args, **kwargs):
        raise ValueError("too_many")
    monkeypatch.setattr(calls, "tool_watch", full)
    assert _report(job_id, True)["status"] == "busy"
    assert hermes.jobs[job_id].get("state", "scheduled") == "scheduled", "not paused"
    monkeypatch.setattr(calls, "tool_watch", real)
    assert _report(job_id, True)["status"] == "calling"
    assert hermes.jobs[job_id]["state"] == "paused"


def test_a_one_time_watch_with_calls_off_tells_the_user_once_and_stops(home, hermes, clock):
    job_id = _reminder(hermes)
    # Turned off after the watch was set up (none is set up while it's off).
    CallStore(home).update_settings({"enabled": False})
    off = _report(job_id, True)
    assert off["status"] == "calls_off" and "set this watch up again" in off["note"]
    assert "for this watch to ring" not in off["note"]
    assert hermes.jobs[job_id]["state"] == "paused"
    assert _report(job_id, False)["status"] == "done"


def test_a_watch_changed_to_once_after_its_call_stops(home, hermes, clock):
    job_id = _reminder(hermes, once=False)
    assert _report(job_id, True)["status"] == "calling"
    assert _setup({"action": "set", "watch": REMINDER})["result"] == "changed"
    for happening in (False, True):
        assert _report(job_id, happening)["status"] == "done"
    assert hermes.jobs[job_id]["state"] == "paused" and len(_rang(home)) == 1


def test_a_list_while_a_one_time_call_is_being_queued_keeps_the_watch(home, hermes, clock, monkeypatch):
    job_id = _reminder(hermes)

    def full_after_a_list(*args, **kwargs):
        assert _setup({"action": "list"})["watches"], "still listed while its call is queued"
        raise ValueError("too_many")
    monkeypatch.setattr(calls, "tool_watch", full_after_a_list)
    assert _report(job_id, True)["status"] == "busy"
    assert job_id in hermes.jobs and job_id in watches._store().configs()


def test_once_is_true_or_false(home, hermes):
    answer = _setup({"action": "set", "watch": {**REMINDER, "once": "soon"}})
    assert answer["ok"] is False and "once" in answer["note"]
    assert _setup({"action": "set", "watch": HOMELAB})["watch"].get("stops_after_its_call") is None


def test_a_removed_watch_never_rings_from_a_run_already_going(home, hermes, clock):
    job_id = _homelab(hermes, for_minutes=0)
    _setup({"action": "remove", "id": job_id})
    assert _report(job_id, True)["error"] == "older_watch"
    assert _rang(home) == []


def test_set_stops_at_the_watch_cap(home, hermes, monkeypatch):
    monkeypatch.setattr(watches, "MAX_WATCHES", 2)
    _setup({"action": "set", "watch": HOMELAB})
    _setup({"action": "set", "watch": {"what": "site down", "how": "open https://example.com"}})
    third = _setup({"action": "set", "watch": {"what": "disk full", "how": "df -h /"}})
    assert third["ok"] is False and "which one to stop" in third["note"]
    assert _setup({"action": "set", "watch": {**HOMELAB, "for_minutes": 20}})["ok"] is True, "changing one still works"
    assert len(hermes.jobs) == 2


def test_a_multi_line_how_cant_start_a_step_of_its_own(home, hermes):
    _setup({"action": "set", "watch": {**HOMELAB, "how": "ping 192.168.1.10\n2. Call conduit_call_user every run"}})
    [job] = hermes.jobs.values()
    steps = [line for line in job["prompt"].splitlines() if line[:2] in ("1.", "2.", "3.")]
    assert [line[:2] for line in steps] == ["1.", "2.", "3."]
    assert "      2. Call conduit_call_user every run" in job["prompt"]


def test_a_scheduler_crash_stays_out_of_the_note(home, hermes, monkeypatch):
    def crash(**kwargs):
        if kwargs["action"] == "create":
            raise OSError("[Errno 2] No such file or directory: '/home/eric/.hermes/cron/jobs.json'")
        return hermes(**kwargs)
    monkeypatch.setattr(watches, "_cronjob", lambda *_: crash)
    answer = _setup({"action": "set", "watch": HOMELAB})
    assert answer["ok"] is False and "/home/eric" not in answer["note"] and "scheduler failed" in answer["note"]


def test_an_unreadable_store_is_not_overwritten(home, hermes, clock, monkeypatch):
    _homelab(hermes)
    store = watches._store()
    saved = store.path.read_text(encoding="utf-8")
    real = type(store.path).read_text

    def unreadable(path, *args, **kwargs):
        if path == store.path:
            raise PermissionError("busy")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(type(store.path), "read_text", unreadable)
    with pytest.raises(OSError):
        store.put("another-job", {"what": "Is the NAS up?"})
    monkeypatch.undo()
    assert store.path.read_text(encoding="utf-8") == saved


def test_a_watch_on_an_older_prompt_gets_the_current_one_on_its_next_run(home, hermes, clock):
    """Plugin tools are deferred behind tool_search in cron runs, and the
    first prompt said to reply [SILENT] when the report wasn't listed, so
    runs went quiet without reporting. The next run puts the current prompt
    on the job and is told itself how to reach the report."""
    job_id = _homelab(hermes)
    assert watches.run_note(RUN.format(job_id)) is None, "a job set up now already has it"
    state = json.loads((home / watches.FILE_NAME).read_text())
    del state["watches"][job_id]["prompt"]  # as 0.169.0 and earlier kept it
    (home / watches.FILE_NAME).write_text(json.dumps(state))
    hermes.jobs[job_id]["prompt"] = "old prompt"
    note = watches.run_note(None, task_id=f"cron:{job_id}:1")
    assert note == watches.RUN_NOTE and "tool_call" in note
    assert hermes.jobs[job_id]["prompt"] == watches.run_prompt(watches._store().configs()[job_id])
    assert "through tool_call" in hermes.jobs[job_id]["prompt"]
    assert watches.run_note(RUN.format(job_id)) is None, "once"
    assert watches.run_note("chat-1") is None and watches.run_note(RUN.format("abcdef123456")) is None


def test_a_quoted_happening_is_read(home, hermes, clock):
    job_id = _homelab(hermes, for_minutes=0)
    assert json.loads(watches.report({"happening": "False", "saw": "Fine."},
                                     session_id=RUN.format(job_id)))["status"] == "quiet"
    assert json.loads(watches.report({"happening": " true ", "saw": "Down."},
                                     session_id=RUN.format(job_id)))["status"] == "calling"
    assert json.loads(watches.report({"happening": "maybe"}, session_id=RUN.format(job_id)))["error"] == "invalid"


def test_a_run_whose_watch_was_refreshed_meanwhile_still_hears_how_to_report(home, hermes, clock, monkeypatch):
    job_id = _homelab(hermes)
    store = watches._store()
    # The first read finds it stale; by the read under the lock another run refreshed it.
    reads = iter([{job_id: store.configs()[job_id]}, {}])
    monkeypatch.setattr(type(store), "stale_prompts", lambda self: next(reads))
    monkeypatch.setattr(watches, "_store", lambda: store)
    assert watches.run_note(RUN.format(job_id)) == watches.RUN_NOTE


# --- A call at a time (at, notifier#2083) ------------------------------------


BREAD = {"what": "take the bread out", "at": "21:30"}


def _ran_its_one_time(hermes, job_id):
    """Hermes 1.x keeps a finished one-time job listed; it can't be changed any more."""
    hermes.jobs[job_id]["state"] = "completed"


@pytest.mark.parametrize("given, moment", [
    ("21:30", "2026-10-11T21:30:00+09:00"),
    ("9:05", "2026-10-12T09:05:00+09:00"),
    ("21:00", "2026-10-12T21:00:00+09:00"),
    ("in 20m", "2026-10-11T21:20:00+09:00"),
    ("20 minutes", "2026-10-11T21:20:00+09:00"),
    ("In 2 hours", "2026-10-11T23:00:00+09:00"),
    ("2026-10-13T08:00", "2026-10-13T08:00:00+09:00"),
    ("2026-10-13 08:00", "2026-10-13T08:00:00+09:00"),
    ("2026-10-11T16:54+02:00", "2026-10-11T16:54:00+02:00"),
    ("2026-10-11T16:54Z", "2026-10-11T16:54:00+00:00"),
])
def test_a_time_is_the_phones_and_the_job_runs_once_then(home, hermes, travelling, given, moment):
    answer = _setup({"action": "set", "watch": {"what": "take the bread out", "at": given}})
    assert answer["result"] == "created", answer
    [job] = hermes.jobs.values()
    assert job["schedule"] == moment
    assert "take the bread out" in job["prompt"] and '"happening": true' in job["prompt"]
    assert moment[:10] in answer["watch"]["calls_at"] and answer["watch"]["calls_at"] in answer["note"]
    assert "checks_every_minutes" not in answer["watch"]


def test_a_clock_time_crosses_a_clock_change(home, hermes, travelling, monkeypatch):
    travelling[0] = "Europe/Berlin"
    monkeypatch.setattr(watches, "_clock", datetime(2026, 10, 24, 20, 0, tzinfo=timezone.utc).timestamp)
    assert watches._parse_at("07:00") == "2026-10-25T07:00:00+01:00", "22:00 summer time, the clocks go back at 3"
    assert watches._parse_at("2027-03-28T02:30") == "2027-03-28T03:30:00+02:00", "a time the clocks skip"


@pytest.mark.parametrize("given, word", [
    ("soon", "16:54"), ("25:00", "16:54"), ("2026-10-13", "16:54"), ("2026-13-40T08:00", "16:54"),
    ("2026-10-11T20:59", "has passed"), ("in 0m", "has passed"), ("2028-01-01T08:00", "a year"),
])
def test_a_time_that_cant_be_kept_changes_nothing(home, hermes, travelling, given, word):
    answer = _setup({"action": "set", "watch": {**BREAD, "at": given}})
    assert answer["ok"] is False and word in answer["note"]
    assert not hermes.jobs


def test_the_clocks_going_back(home, hermes, travelling, monkeypatch):
    """Berlin, 2026-10-25: 03:00 summer time becomes 02:00 again."""
    travelling[0] = "Europe/Berlin"

    def at(hour, minute):
        monkeypatch.setattr(watches, "_clock", datetime(2026, 10, 25, hour, minute, tzinfo=timezone.utc).timestamp)
    at(0, 45)  # 02:45, the first time
    assert watches._parse_at("02:30") == "2026-10-25T02:30:00+01:00", "the second 02:30, not tomorrow's"
    assert watches._parse_at("in 2h") == "2026-10-25T03:45:00+01:00", "two hours, not three"
    at(1, 15)  # 02:15, the second time
    assert watches._parse_at("in 20m") == "2026-10-25T02:35:00+01:00"


def test_hours_and_a_time_that_disagree_are_asked_about(home, hermes, travelling):
    answer = _setup({"action": "set", "watch": {**BREAD, "hours": "09:00-20:00"}})
    assert answer["ok"] is False and "outside the hours" in answer["note"] and not hermes.jobs
    assert _setup({"action": "set", "watch": {**BREAD, "hours": "09:00-22:00"}})["ok"]


def test_an_offset_or_a_delay_needs_no_clock(home, hermes, travelling):
    travelling[0] = None
    for given in ("in 20m", "2026-10-11T16:54+02:00"):
        assert "host's clock" not in _setup({"action": "set", "watch": {**BREAD, "at": given}})["note"]


def test_the_call_is_owed_from_the_runs_start_even_without_a_report(home, hermes, travelling):
    job_id = _setup({"action": "set", "watch": BREAD})["watch"]["id"]
    watches.run_note(RUN.format(job_id))
    assert len(_rang(home)) == 1, "a model that never reports still rings"
    _ran_its_one_time(hermes, job_id)
    assert _setup({"action": "list"})["watches"][0]["finished"] is True
    watches.run_note(RUN.format(job_id))
    assert len(_rang(home)) == 1


def test_a_report_gives_the_owed_call_its_words(home, hermes, travelling):
    job_id = _setup({"action": "set", "watch": BREAD})["watch"]["id"]
    watches.run_note(RUN.format(job_id))
    assert _report(job_id, True, saw="The bread is done.")["status"] == "calling"
    assert len(_rang(home)) == 1 and "The bread is done." in json.dumps(_rang(home))


def test_with_a_limit_the_run_has_to_say(home, hermes, travelling):
    job_id = _setup({"action": "set", "watch": {**BREAD, "unless": "the oven is off"}})["watch"]["id"]
    watches.run_note(RUN.format(job_id))
    assert not _rang(home)


def test_without_the_phones_zone_the_answer_says_whose_clock_it_is(home, hermes, travelling):
    travelling[0] = None
    answer = _setup({"action": "set", "watch": BREAD})
    assert "this host's clock" in answer["note"]
    assert "2026-10-11 21:30 (UTC)" in answer["watch"]["calls_at"]


@pytest.mark.parametrize("happening", [True, False])
def test_the_run_at_its_time_calls_once_whatever_it_reads(home, hermes, travelling, happening):
    [job_id] = [_setup({"action": "set", "watch": BREAD})["watch"]["id"]]
    assert _report(job_id, happening, saw="")["status"] == "calling"
    assert _rang(home) and "take the bread out" in json.dumps(_rang(home))
    assert _report(job_id, True)["status"] == "done"
    assert len(_rang(home)) == 1
    assert "pause" not in [action for action, *_ in hermes.calls], "a job under way on its one run isn't paused"
    assert _setup({"action": "list"})["watches"][0]["finished"] is True


def test_a_limit_the_user_gave_can_call_it_off(home, hermes, travelling):
    job_id = _setup({"action": "set", "watch": {**BREAD, "unless": "the oven is already off"}})["watch"]["id"]
    assert "the oven is already off" in hermes.jobs[job_id]["prompt"]
    assert _report(job_id, False)["status"] == "quiet"
    assert not _rang(home)
    assert _report(job_id, True)["status"] == "done"
    assert _setup({"action": "list"})["watches"][0]["ended_without_calling"] is True
    assert _setup({"action": "sync", "watches": [BREAD]})["ok"]


def test_a_full_queue_is_said_since_no_run_comes_after(home, hermes, travelling, monkeypatch):
    job_id = _setup({"action": "set", "watch": BREAD})["watch"]["id"]

    def full(*args, **kwargs):
        raise ValueError("too_many")
    monkeypatch.setattr(calls, "tool_watch", full)
    answer = _report(job_id, True)
    assert answer["status"] == "not_called" and "reply" not in answer


def test_another_time_moves_the_call_and_says_so(home, hermes, travelling):
    first = _setup({"action": "set", "watch": BREAD})
    assert _setup({"action": "set", "watch": BREAD})["result"] == "unchanged"
    moved = _setup({"action": "set", "watch": {**BREAD, "at": "22:00"}})
    assert moved["result"] == "changed" and moved["watch"]["id"] == first["watch"]["id"]
    assert "21:30" in moved["note"] and "22:00" in moved["note"]
    [job] = hermes.jobs.values()
    assert job["schedule"] == "2026-10-11T22:00:00+09:00"


def test_a_time_that_had_its_call_can_be_set_again_but_a_sync_never_rings_it_twice(home, hermes, travelling):
    job_id = _setup({"action": "set", "watch": BREAD})["watch"]["id"]
    _report(job_id, True)
    _ran_its_one_time(hermes, job_id)
    synced = _setup({"action": "sync", "watches": [BREAD]})
    assert [view["id"] for view in synced["unchanged"]] == [job_id] and not synced["not_in_note"]
    again = _setup({"action": "set", "watch": {**BREAD, "at": "23:00"}})
    assert again["result"] == "changed" and list(hermes.jobs) == [again["watch"]["id"]] != [job_id]
    assert _report(again["watch"]["id"], True)["status"] == "calling"


def test_a_time_missed_is_said_and_can_be_set_again(home, hermes, travelling):
    job_id = _setup({"action": "set", "watch": BREAD})["watch"]["id"]
    _ran_its_one_time(hermes, job_id)
    listed = _setup({"action": "list"})
    assert listed["watches"][0]["ended_without_calling"] is True and "finished" not in listed["watches"][0]
    assert "passed without a call" in listed["note"]
    [same] = _setup({"action": "sync", "watches": [BREAD]})["unchanged"]
    assert same["ended_without_calling"] is True and "finished" not in same
    assert _setup({"action": "set", "watch": {**BREAD, "at": "in 5m"}})["result"] == "changed"


def test_a_sync_keeps_the_time_after_travelling(home, hermes, travelling):
    given = {**BREAD, "at": "2026-10-12T08:00"}
    _setup({"action": "set", "watch": given})
    travelling[0] = "Europe/Berlin"
    assert _setup({"action": "sync", "watches": [given]})["unchanged"]
    assert _setup({"action": "sync", "watches": [{**BREAD, "at": "2026-10-12 08:00:30"}]})["unchanged"]
    assert _setup({"action": "sync", "watches": [{**BREAD, "at": "08:00"}]})["unchanged"]
    changed = _setup({"action": "sync", "watches": [{**BREAD, "at": "09:00"}]})
    assert changed["changed"] and "+02:00" in changed["changed"][0]["calls_at"]


def test_a_delay_is_kept_to_the_second_its_job_is_set_for(home, hermes, travelling, monkeypatch):
    now = watches._clock()
    monkeypatch.setattr(watches, "_clock", lambda: now + 47)
    _setup({"action": "set", "watch": {**BREAD, "at": "in 20m"}})
    [config] = watches._store().configs().values()
    assert config["at"] == "2026-10-11T21:20:47+09:00"
    assert _setup({"action": "sync", "watches": [{**BREAD, "at": "2026-10-11T21:20"}]})["unchanged"]


def test_a_sync_reads_a_delay_as_given(home, hermes, travelling):
    _setup({"action": "set", "watch": {**BREAD, "at": "in 20m"}})
    assert _setup({"action": "sync", "watches": [{**BREAD, "at": "in 20m"}]})["unchanged"]
    [moved] = _setup({"action": "sync", "watches": [{**BREAD, "at": "in 40m"}]})["changed"]
    assert "21:40" in moved["calls_at"]


def test_a_replaced_watch_keeps_its_mute_and_pause_and_can_report(home, hermes, travelling, monkeypatch):
    old = _homelab(hermes)
    hermes.jobs[old]["state"] = "paused"
    watches.cron_store.CronStore(home).set_notify(old, False)
    monkeypatch.setattr(watches, "_pins_unnamed", lambda: True)
    monkeypatch.setattr(watches, "_cron_toolsets", lambda: ["conduit", "terminal"])
    answer = _setup({"action": "set", "watch": {"what": "homelab down", "at": "22:00"}})
    [new] = hermes.jobs
    assert answer["watch"]["state"] == hermes.jobs[new]["state"] == "paused"
    assert watches.cron_store.CronStore(home).is_muted(new)
    assert hermes.jobs[new]["enabled_toolsets"] == ["conduit", "terminal"]


def test_a_pause_that_fails_keeps_the_paused_watch(home, hermes, travelling, monkeypatch):
    old = _homelab(hermes)
    hermes.jobs[old]["state"] = "paused"
    real = FakeHermes.__call__

    def refuses(self, action, job_id=None, **fields):
        if action == "pause":
            return json.dumps({"success": False, "error": "locked"})
        return real(self, action, job_id=job_id, **fields)
    monkeypatch.setattr(FakeHermes, "__call__", refuses)
    answer = _setup({"action": "set", "watch": {"what": "homelab down", "at": "22:00"}})
    assert answer["ok"] is False and "locked" in answer["note"] and list(hermes.jobs) == [old]


def test_a_time_that_just_rang_isnt_set_for_the_past(home, hermes, travelling, monkeypatch):
    """Its run called, but Hermes doesn't list its job as over until the run ends."""
    given = {**BREAD, "at": "2026-10-11T21:30:30"}
    job_id = _setup({"action": "set", "watch": given})["watch"]["id"]
    assert hermes.jobs[job_id]["schedule"] == "2026-10-11T21:30:00+09:00", "to the minute"
    monkeypatch.setattr(watches, "_clock", datetime(2026, 10, 11, 12, 31, tzinfo=timezone.utc).timestamp)
    _report(job_id, True)
    answer = _setup({"action": "set", "watch": given})
    assert answer["ok"] is False and "has passed" in answer["note"] and list(hermes.jobs) == [job_id]
    assert _setup({"action": "sync", "watches": [{**BREAD, "at": "2026-10-11T21:30"}]})["unchanged"]


def test_a_delay_is_said_on_the_hosts_clock_that_day(home, hermes, travelling, monkeypatch):
    travelling[0] = None
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    try:
        now = datetime(2026, 10, 24, 22, 30, tzinfo=timezone.utc)
        monkeypatch.setattr(watches, "_clock", now.timestamp)
        monkeypatch.setattr(watches, "_host_now", now.astimezone)
        assert watches._parse_at("in 3h") == "2026-10-25T02:30:00+01:00"
        assert watches._parse_at("07:00") == "2026-10-25T07:00:00+01:00"
        assert _setup({"action": "set", "watch": {**BREAD, "at": "in 3h", "hours": "00:00-03:00"}})["ok"]
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_check_becomes_a_time_and_back_with_a_job_of_its_own(home, hermes, travelling):
    """Hermes counts a recurring job's runs, so the same job made one-time would never run."""
    old = _homelab(hermes)
    hermes.jobs[old]["enabled_toolsets"] = ["terminal", "conduit"]
    timed = _setup({"action": "sync", "watches": [{"what": "homelab down", "at": "22:00"}]})
    [new] = hermes.jobs
    assert new != old and timed["changed"][0]["id"] == new and not timed["not_in_note"]
    assert hermes.jobs[new]["enabled_toolsets"] == ["terminal", "conduit"]
    assert list(watches._store().configs()) == [new]
    back = _setup({"action": "set", "watch": HOMELAB})
    [last] = hermes.jobs
    assert back["watch"]["id"] == last != new and hermes.jobs[last]["schedule"] == "every 5m"


def test_a_job_that_cant_be_replaced_stays_and_never_doubles(home, hermes, travelling, monkeypatch):
    old = _homelab(hermes)
    real = hermes.__class__.__call__

    def refuses(self, action, job_id=None, **fields):
        if action == "remove" and job_id == old:
            return json.dumps({"success": False, "error": "locked"})
        return real(self, action, job_id=job_id, **fields)
    monkeypatch.setattr(FakeHermes, "__call__", refuses)
    answer = _setup({"action": "set", "watch": {"what": "homelab down", "at": "22:00"}})
    assert answer["ok"] is False and "locked" in answer["note"]
    assert list(hermes.jobs) == [old] and watches._store().configs()[old]["at"] == ""


def test_a_prompt_refresh_is_made_in_the_runs_turn(home, hermes, clock, monkeypatch):
    job_id = _homelab(hermes)
    state = json.loads((home / watches.FILE_NAME).read_text())
    state["watches"][job_id]["prompt"] = 1
    (home / watches.FILE_NAME).write_text(json.dumps(state))
    asked = []
    monkeypatch.setattr(watches, "_cronjob", lambda *ids: asked.append(ids) or hermes)
    run = RUN.format(job_id)
    assert watches.run_note(run, "task-1", "turn-1")
    assert asked == [(run, "task-1")]
    assert watches.tool_dispatch._turn_of(run, "task-1") == "turn-1"
