import os
import importlib.util
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "tools" not in sys.modules:
    _tools = types.ModuleType("tools")
    _tools.__path__ = []
    sys.modules["tools"] = _tools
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


live = _load("conduit_push.live_activity", ROOT / "live_activity.py")
plugin = _load("conduit_push.__init__", ROOT / "__init__.py")
client = sys.modules["conduit_push.client"]


class Relay:
    def __init__(self, tracked=True):
        self.tracked = tracked
        self.posts = []
        self.failure = None

    def __call__(self, payload):
        self.posts.append(payload)
        if self.failure is not None:
            raise self.failure
        return {"tracked": self.tracked}


@pytest.fixture
def clock():
    return [100.0]


@pytest.fixture
def relay():
    return Relay()


@pytest.fixture
def reporter(clock, relay):
    return live.LiveActivityReporter(post=relay, clock=lambda: clock[0], start_thread=False)


def test_tool_names_become_coarse_categories():
    assert live.tool_category("terminal") == "terminal"
    assert live.tool_category("browser_click") == "browser"
    assert live.tool_category("mcp_github_create_issue") == "connector"
    assert live.tool_category("web_search") == "web"
    assert live.tool_category("message_agent") == "messages"
    assert live.tool_category("my_secret_project_tool") == "tool"
    assert live.tool_category(None) == "tool"
    assert live.tool_category("conduit_user_computer") == "tool"


@pytest.mark.parametrize("new, old, category", [("todo_list", "todo", "planning"),
                                                ("cronjob_manage", "cronjob", "schedule"),
                                                ("process_manage", "process", "terminal")])
def test_a_tool_hermes_renamed_keeps_its_category(new, old, category):
    """Newer Hermes renamed these three; an older one still sends the old name."""
    assert live.tool_category(new) == live.tool_category(old) == category


def test_the_first_report_waits_a_moment_then_carries_the_turn(reporter, relay, clock):
    reporter.turn_started("s-1")
    reporter.tool_started("s-1", "terminal")
    reporter.context_used("s-1", 41_000, 100_000)
    assert reporter.flush() == pytest.approx(live.FIRST_DELAY_S)
    assert relay.posts == []
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert relay.posts == [{"session_id": "s-1", "state": {"phase": "tool", "tools": 1, "tool": "terminal", "context": 41}}]


def test_a_watched_turn_reports_at_most_every_interval(reporter, relay, clock):
    reporter.turn_started("s-1")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    reporter.tool_started("s-1", "read_file")
    reporter.tool_started("s-1", "web_search")
    assert reporter.flush() == pytest.approx(live.MIN_INTERVAL_S)
    assert len(relay.posts) == 1
    clock[0] += live.MIN_INTERVAL_S
    reporter.flush()
    assert relay.posts[-1]["state"] == {"phase": "tool", "tools": 2, "tool": "web"}


def test_a_turn_nobody_watches_is_asked_about_rarely(reporter, relay, clock):
    relay.tracked = False
    reporter.turn_started("s-1")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    reporter.thinking("s-1")
    reporter.tool_started("s-1", "terminal")
    clock[0] += live.MIN_INTERVAL_S
    reporter.flush()
    assert len(relay.posts) == 1
    clock[0] += live.UNTRACKED_RETRY_S
    reporter.flush()
    assert len(relay.posts) == 2


def test_the_end_goes_out_at_once_and_only_once(reporter, relay, clock):
    reporter.turn_started("s-1")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    reporter.tool_started("s-1", "terminal")
    reporter.turn_ended("s-1", "done")
    reporter.flush()
    assert relay.posts[-1] == {"session_id": "s-1", "state": {"phase": "tool", "tools": 1, "tool": "terminal"}, "end": "done",
                                "ended_ago": 0.0}
    # Hermes also fires on_session_end after post_llm_call.
    reporter.turn_ended("s-1", "done")
    reporter.flush()
    assert len(relay.posts) == 2
    # Updates after the end are dropped; a new turn starts fresh.
    reporter.thinking("s-1")
    reporter.flush()
    assert len(relay.posts) == 2
    reporter.turn_started("s-1")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert relay.posts[-1] == {"session_id": "s-1", "state": {"phase": "thinking", "tools": 0}}


def test_waiting_on_the_user_and_failures(reporter, relay, clock):
    reporter.turn_started("s-1")
    reporter.waiting("s-1", "approval")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert relay.posts[-1]["state"]["phase"] == "approval"
    reporter.tool_started("s-1", "clarify")
    clock[0] += live.MIN_INTERVAL_S
    reporter.flush()
    assert relay.posts[-1]["state"]["phase"] == "input"
    reporter.turn_ended("s-1", "failed")
    reporter.flush()
    assert relay.posts[-1]["end"] == "failed"


def test_a_relay_without_the_route_turns_reporting_off_for_a_while(reporter, relay, clock):
    relay.failure = client.RelayRejected(404, "not_found")
    reporter.turn_started("s-1")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    relay.failure = None
    reporter.turn_started("s-2")
    clock[0] += 60
    reporter.flush()
    assert len(relay.posts) == 1
    clock[0] += live.UNSUPPORTED_S
    reporter.thinking("s-2")
    reporter.flush()
    assert relay.posts[-1]["session_id"] == "s-2"


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_caller_pauses_every_turn_instead_of_retrying(reporter, relay, clock, status):
    reporter.turn_started("s-1")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    relay.failure = client.RelayRejected(status, "request_rejected")
    reporter.turn_ended("s-1", "done")
    reporter.flush()
    reporter.turn_started("s-2")
    for _ in range(30):
        clock[0] += live.END_RETRY_S
        reporter.flush()
    assert len(relay.posts) == 2
    relay.failure = None
    clock[0] += live.REFUSED_S
    reporter.thinking("s-2")
    reporter.flush()
    assert relay.posts[-1]["session_id"] == "s-2"
    assert len(relay.posts) == 3


def test_a_refusal_holds_back_the_rest_of_the_batch(reporter, relay, clock):
    for session_id in ("s-1", "s-2", "s-3"):
        reporter.turn_started(session_id)
    relay.failure = client.RelayRejected(403, "request_rejected")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert len(relay.posts) == 1
    relay.failure = None
    clock[0] += live.REFUSED_S
    reporter.flush()
    assert sorted(post["session_id"] for post in relay.posts[1:]) == ["s-1", "s-2", "s-3"]


def test_a_working_credential_clears_the_refusal(monkeypatch):
    state = {"relay_url": "https://relay.example", "credential": "c", "relay_rejected_at": "2026-10-21T00:00:00Z"}
    marked = []
    monkeypatch.setattr(client, "load_state", lambda: state)
    monkeypatch.setattr(client, "_mark_relay_rejected", lambda sent_with, rejected, **_: marked.append((sent_with, rejected)))
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: {"tracked": True})
    assert live._post_to_relay({"session_id": "s", "state": {"phase": "thinking", "tools": 0}}) == {"tracked": True}
    assert marked == [(state, False)]


def test_a_failed_refusal_mark_still_reports_the_relay_answer(monkeypatch):
    state = {"relay_url": "https://relay.example", "credential": "c", "relay_rejected_at": "x"}
    monkeypatch.setattr(client, "load_state", lambda: state)

    def broken(sent_with, rejected, **_):
        raise RuntimeError("state unavailable")

    monkeypatch.setattr(client, "_mark_relay_rejected", broken)
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: {"tracked": True})
    assert live._post_to_relay({"session_id": "s", "state": {"phase": "thinking", "tools": 0}}) == {"tracked": True}

    def refuse(url, **kwargs):
        raise client.RelayRejected(401, "unauthorized")

    monkeypatch.setattr(client, "request_json", refuse)
    with pytest.raises(client.RelayRejected):
        live._post_to_relay({"session_id": "s", "state": {"phase": "thinking", "tools": 0}})


def test_a_reload_starts_unpaused(reporter, relay, clock):
    relay.failure = client.RelayRejected(401, "unauthorized")
    reporter.turn_started("s-1")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    reporter.stop()
    reporter.start()
    relay.failure = None
    reporter.turn_started("s-2")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert relay.posts[-1]["session_id"] == "s-2"


def test_a_refusal_in_flight_across_a_reload_does_not_pause_the_new_reporter(reporter, relay, clock):
    reporter.turn_started("s-1")
    clock[0] += live.FIRST_DELAY_S
    stale = []

    def post(payload):
        # The plugin reloads while this send is on its way, then it's refused.
        reporter.stop()
        reporter.start()
        stale.append(payload)
        raise client.RelayRejected(401, "unauthorized")

    reporter._post = post
    reporter.flush()
    reporter._post = relay
    reporter.turn_started("s-2")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert len(stale) == 1
    assert relay.posts[-1]["session_id"] == "s-2"


def test_a_refused_credential_tells_status_to_pair_again(monkeypatch):
    state = {"relay_url": "https://relay.example", "credential": "c"}
    marked = []
    monkeypatch.setattr(client, "load_state", lambda: state)
    monkeypatch.setattr(client, "_mark_relay_rejected", lambda sent_with, rejected, **_: marked.append((sent_with, rejected)))

    def refuse(url, **kwargs):
        raise client.RelayRejected(401, "unauthorized")

    monkeypatch.setattr(client, "request_json", refuse)
    with pytest.raises(client.RelayRejected):
        live._post_to_relay({"session_id": "s", "state": {"phase": "thinking", "tools": 0}})
    assert marked == [(state, True)]


def test_an_end_the_relay_did_not_take_is_sent_again(reporter, relay, clock):
    reporter.turn_started("s-1")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    relay.failure = client.RelayRejected(503, "unavailable")
    reporter.turn_ended("s-1", "done")
    reporter.flush()
    assert relay.posts[-1]["end"] == "done"
    # on_session_end's second end doesn't count as delivered either.
    reporter.turn_ended("s-1", "done")
    relay.failure = None
    assert reporter.flush() == pytest.approx(live.END_RETRY_S)
    clock[0] += live.END_RETRY_S
    reporter.flush()
    assert [post.get("end") for post in relay.posts] == [None, "done", "done"]
    clock[0] += live.BACKOFF_S
    reporter.flush()
    assert len(relay.posts) == 3, "delivered once, then forgotten"


def test_a_failed_update_is_retried_and_holds_up_only_its_own_turn(reporter, relay, clock):
    reporter.turn_started("s-1")
    reporter.tool_started("s-1", "terminal")
    relay.failure = OSError("connection reset")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert len(relay.posts) == 1
    relay.failure = None
    reporter.turn_started("s-2")
    reporter.waiting("s-2", "approval")
    reporter.turn_ended("s-2", "done")
    reporter.flush()
    assert relay.posts[-1] == {"session_id": "s-2", "state": {"phase": "approval", "tools": 0}, "end": "done",
                               "ended_ago": 0.0}, \
        "the other turn's backoff never holds up this one"
    posts = len(relay.posts)
    clock[0] += live.BACKOFF_S
    reporter.flush()
    assert len(relay.posts) == posts + 1
    assert relay.posts[-1]["session_id"] == "s-1"
    assert relay.posts[-1]["state"]["tool"] == "terminal", "the lost update's state is sent again"


def test_an_end_that_never_gets_through_is_given_up(reporter, relay, clock):
    reporter.turn_started("s-1")
    relay.failure = OSError("down")
    reporter.turn_ended("s-1", "done")
    reporter.flush()
    while clock[0] < 100 + live.END_GIVE_UP_S + live.END_RETRY_S:
        clock[0] += live.END_RETRY_S
        reporter.flush()
    relay.posts.clear()
    clock[0] += live.BACKOFF_S
    assert reporter.flush() is None
    assert relay.posts == []


def test_context_ignores_numbers_that_are_not_numbers(reporter, relay, clock):
    reporter.turn_started("s-1")
    reporter.context_used("s-1", float("nan"), 100_000)
    reporter.context_used("s-1", 10, float("inf"))
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert "context" not in relay.posts[-1]["state"]


def test_redaction_leaves_out_the_tool_category(monkeypatch):
    sent = []
    monkeypatch.setattr(client, "load_state", lambda: {"relay_url": "https://relay.example", "credential": "c", "redact_content": True})
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: sent.append((url, kwargs["payload"])) or {"tracked": True})
    assert live._post_to_relay({"session_id": "s", "state": {"phase": "tool", "tool": "terminal", "tools": 1}}) == {"tracked": True}
    assert sent == [("https://relay.example/v1/live-activity", {"session_id": "s", "state": {"phase": "tool", "tools": 1}})]


class Recorder:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *args: self.calls.append((name, *args))


def test_the_hooks_feed_the_reporter(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(live, "reporter", recorder)
    monkeypatch.setattr(plugin, "enqueue", lambda event: True)
    monkeypatch.setattr(plugin.calls, "outcome_note", lambda session_id: None)
    monkeypatch.setattr(plugin.calls, "turn_ended", lambda *args, **kwargs: True)
    plugin._pre_llm_call(session_id="s-1", turn_id="t-1", conversation_history=[])
    plugin._pre_api_request(session_id="s-1")
    plugin._pre_tool_call(session_id="s-1", tool_name="terminal")
    plugin._post_api_request(session_id="s-1", usage={"prompt_tokens": 500}, context_length=1000)
    plugin._on_session_end(session_id="s-1", interrupted=True)
    assert recorder.calls == [
        ("turn_started", "s-1"),
        ("thinking", "s-1"),
        ("tool_started", "s-1", "terminal"),
        ("context_used", "s-1", 500, 1000),
        ("turn_ended", "s-1", "stopped"),
    ]


@pytest.mark.parametrize("approval_session_id", ["s-1", None])
def test_approval_progress_uses_session_id_without_changing_routing(monkeypatch, approval_session_id):
    recorder = Recorder()
    sent = []
    monkeypatch.setattr(live, "reporter", recorder)
    monkeypatch.setattr(plugin, "enqueue", lambda event: sent.append(event) or True)
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin.calls, "cancel_alerts", lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin, "_titled", lambda prefix, session_id: prefix)
    payload = {"session_key": "gateway-key", "description": "Run command?"}
    if approval_session_id is not None:
        payload["session_id"] = approval_session_id
    plugin._pre_approval_request(**payload)
    plugin._post_approval_response(**payload)
    expected = approval_session_id or "gateway-key"
    assert recorder.calls == [("waiting", expected, "approval"), ("thinking", expected)]
    assert sent[0]["decision"]["session_key"] == "gateway-key"


def test_a_broken_reporter_never_breaks_a_hook(monkeypatch):
    class Broken:
        def __getattr__(self, name):
            def fail(*args):
                raise RuntimeError("boom")
            return fail
    monkeypatch.setattr(live, "reporter", Broken())
    plugin._pre_api_request(session_id="s-1")
    plugin._post_api_request(session_id="s-1", usage={"prompt_tokens": 1}, context_length=2)


def test_registration_survives_a_hermes_without_the_request_hooks():
    hooks = []

    def register_hook(name, fn):
        if name in ("pre_api_request", "post_api_request"):
            raise ValueError("unknown hook")
        hooks.append(name)
    ctx = types.SimpleNamespace(profile_name="default", register_hook=register_hook,
                                register_cli_command=lambda **kwargs: None,
                                register_tool=lambda **kwargs: None, register_skill=lambda name, path: None)
    plugin.register(ctx)
    assert "pre_tool_call" in hooks and "post_llm_call" in hooks


def test_an_earlier_backoff_does_not_hold_up_the_end(reporter, relay, clock):
    reporter.turn_started("s-1")
    relay.failure = client.RelayRejected(429, "rate_limited")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    relay.failure = None
    reporter.turn_ended("s-1", "done")
    reporter.flush()
    assert relay.posts[-1]["end"] == "done"


def test_a_report_the_relay_calls_malformed_is_not_retried(reporter, relay, clock):
    reporter.turn_started("s-1")
    relay.failure = client.RelayRejected(400, "invalid_live_activity_report")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    relay.failure = None
    clock[0] += live.BACKOFF_S
    assert reporter.flush() is None
    assert len(relay.posts) == 1


def test_the_tool_count_stays_within_what_the_relay_takes(reporter, relay, clock):
    reporter.turn_started("s-1")
    for _ in range(10_005):
        reporter.tool_started("s-1", "terminal")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert relay.posts[-1]["state"]["tools"] == 10_000


def test_a_full_table_never_evicts_the_turn_just_started(reporter, relay, clock):
    relay.failure = OSError("down")
    for index in range(live.MAX_SESSIONS):
        reporter.turn_started(f"old-{index}")
        reporter.turn_ended(f"old-{index}", "done")
    reporter.turn_started("new")
    relay.failure = None
    reporter.thinking("new")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert any(post["session_id"] == "new" for post in relay.posts)


def test_ends_of_unknown_turns_stay_within_the_session_cap(reporter, relay, clock):
    relay.failure = OSError("down")
    for index in range(live.MAX_SESSIONS + 10):
        reporter.turn_ended(f"s-{index}", "done")
    assert len(reporter._turns) == live.MAX_SESSIONS


def test_huge_context_numbers_never_raise(reporter, relay, clock):
    reporter.turn_started("s-1")
    reporter.context_used("s-1", 1e308, 1e-300)
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert relay.posts[-1]["state"]["context"] == 100


def test_a_bare_403_marks_the_host_blocked_not_the_credential(monkeypatch):
    state = {"relay_url": "https://relay.example", "credential": "c"}
    marked = []
    monkeypatch.setattr(client, "load_state", lambda: state)
    monkeypatch.setattr(client, "_mark_relay_rejected",
                        lambda sent_with, rejected, field="relay_rejected_at", **_: marked.append((field, rejected)))

    def refuse(url, **kwargs):
        raise client.RelayRejected(403, "request_rejected", from_relay=False)

    monkeypatch.setattr(client, "request_json", refuse)
    with pytest.raises(client.RelayRejected):
        live._post_to_relay({"session_id": "s", "state": {"phase": "thinking", "tools": 0}})
    assert marked == [("relay_blocked_at", True)]

    state["relay_blocked_at"] = "2026-10-21T00:00:00Z"
    marked.clear()
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: {"tracked": True})
    live._post_to_relay({"session_id": "s", "state": {"phase": "thinking", "tools": 0}})
    assert marked == [("relay_blocked_at", False)]


def test_an_accepted_report_ends_the_notification_pause(monkeypatch):
    state = {"relay_url": "https://relay.example", "credential": "c"}
    monkeypatch.setattr(client, "load_state", lambda: state)
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: {"tracked": True})
    client._refusals["c"] = {"paused_for": 60.0, "until": 1e12, "edge_blocked": True}
    try:
        live._post_to_relay({"session_id": "s", "state": {"phase": "thinking", "tools": 0}})
        assert "c" not in client._refusals
    finally:
        client._refusals.pop("c", None)


def test_a_retried_end_says_how_long_ago_the_turn_ended(reporter, relay, clock):
    reporter.turn_started("s-1")
    reporter.turn_ended("s-1", "done")
    relay.failure = OSError("connection reset")
    reporter.flush()
    relay.failure = None
    clock[0] += live.END_RETRY_S
    reporter.flush()
    assert len(relay.posts) == 2
    assert relay.posts[-1]["end"] == "done"
    assert relay.posts[-1]["ended_ago"] == live.END_RETRY_S


class Lineage:
    """A session store where compactions moved some turns to new ids."""

    def __init__(self, moves):
        self.moves = moves
        self.asked = []

    def __call__(self, session_id, running):
        self.asked.append((session_id, frozenset(running)))
        if session_id in self.moves:
            moved = self.moves[session_id]
            return moved if moved in running or moved is None else False
        return False


def test_a_compacted_turn_reports_and_ends_under_the_id_it_started_with(clock, relay):
    lineage = Lineage({"s-1b": "s-1"})
    reporter = live.LiveActivityReporter(post=relay, clock=lambda: clock[0], start_thread=False, lineage=lineage)
    reporter.turn_started("s-1")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    # Compacted mid-turn: Hermes carries on under s-1b.
    reporter.tool_started("s-1b", "web_search")
    clock[0] += live.MIN_INTERVAL_S
    reporter.flush()
    assert relay.posts[-1]["session_id"] == "s-1"
    assert relay.posts[-1]["state"] == {"phase": "tool", "tools": 1, "tool": "web"}
    reporter.context_used("s-1b", 50, 100)
    reporter.turn_ended("s-1b", "done")
    reporter.flush()
    assert relay.posts[-1]["session_id"] == "s-1"
    assert relay.posts[-1]["end"] == "done"
    assert relay.posts[-1]["state"]["context"] == 50
    assert [asked for asked, _ in lineage.asked] == ["s-1b"], "looked up once, then remembered"
    # Hermes' second end of the turn sends nothing more.
    reporter.turn_ended("s-1b", "done")
    reporter.flush()
    assert sum(1 for post in relay.posts if post.get("end")) == 1


def test_ids_that_continue_no_running_turn_are_their_own(clock, relay):
    lineage = Lineage({"s-new": None})
    reporter = live.LiveActivityReporter(post=relay, clock=lambda: clock[0], start_thread=False, lineage=lineage)
    reporter.thinking("cron-1")
    assert lineage.asked == [], "nothing running: nothing to look up"
    reporter.turn_started("s-1")
    reporter.thinking("cron-1")
    reporter.thinking("cron-1")
    assert [asked for asked, _ in lineage.asked] == ["cron-1"], "a settled answer is kept"
    reporter.thinking("s-new")
    reporter.thinking("s-new")
    assert [asked for asked, _ in lineage.asked].count("s-new") == 1, "not stored yet: not on every hook"
    clock[0] += live.UNSETTLED_RETRY_S
    reporter.thinking("s-new")
    assert [asked for asked, _ in lineage.asked].count("s-new") == 2, "asked again a while later"
    reporter.thinking("s-new")
    lineage.moves["s-new"] = "s-1"
    reporter.turn_ended("s-new", "done")
    reporter.flush()
    assert relay.posts[-1]["session_id"] == "s-1", "an end looks again at once"
    reporter.turn_ended("cron-1", "done")
    reporter.flush()
    assert {post["session_id"] for post in relay.posts if post.get("end")} == {"s-1", "cron-1"}


def test_the_chats_next_turn_runs_under_the_id_it_moved_to(clock, relay):
    lineage = Lineage({"s-1b": "s-1"})
    reporter = live.LiveActivityReporter(post=relay, clock=lambda: clock[0], start_thread=False, lineage=lineage)
    reporter.turn_started("s-1")
    reporter.turn_ended("s-1b", "done")
    reporter.flush()
    assert relay.posts[-1]["session_id"] == "s-1"
    clock[0] += 1
    reporter.turn_started("s-1b")
    reporter.turn_ended("s-1b", "failed")
    reporter.flush()
    assert relay.posts[-1]["session_id"] == "s-1b"
    assert relay.posts[-1]["end"] == "failed"


def test_a_moved_turn_that_never_ended_goes_when_the_chats_next_turn_starts(clock, relay):
    lineage = Lineage({"s-1b": "s-1"})
    reporter = live.LiveActivityReporter(post=relay, clock=lambda: clock[0], start_thread=False, lineage=lineage)
    reporter.turn_started("s-1")
    reporter.thinking("s-1b")
    reporter.turn_started("s-1b")
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert {post["session_id"] for post in relay.posts} == {"s-1b"}, "the old turn sends nothing more"
    reporter.turn_ended("s-1b", "failed")
    reporter.flush()
    assert relay.posts[-1]["session_id"] == "s-1b"
    assert relay.posts[-1]["end"] == "failed"


def test_a_failing_lineage_lookup_never_reaches_the_turn(clock, relay):
    def broken(_session_id, _running):
        raise RuntimeError("store locked")

    reporter = live.LiveActivityReporter(post=relay, clock=lambda: clock[0], start_thread=False, lineage=broken)
    reporter.turn_started("s-1")
    reporter.thinking("s-2")
    reporter.turn_ended("s-1", "done")
    reporter.flush()
    assert relay.posts[-1]["session_id"] == "s-1"


def test_the_compaction_lineage_is_read_from_the_session_store(monkeypatch, tmp_path):
    import sqlite3

    db = sqlite3.connect(tmp_path / "state.db")
    db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, end_reason TEXT)")
    db.executemany("INSERT INTO sessions VALUES (?, ?, ?)", [
        ("root", None, "compression"),
        ("second", "root", "compression"),
        ("third", "second", None),
        ("branch", "root", None),
        ("child", "open", None),
        ("open", None, None),
        ("forked", "branched-parent", None),
        ("branched-parent", None, "branched"),
        ("loop-a", "loop-b", "compression"),
        ("loop-b", "loop-a", "compression"),
    ])
    db.commit()
    db.close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    assert live.compacted_from("third", {"root"}) == "root", "through two compactions"
    assert live.compacted_from("third", {"second"}) == "second"
    assert live.compacted_from("third", {"elsewhere"}) is False
    assert live.compacted_from("child", {"open"}) is False, "a delegated child is its own conversation"
    assert live.compacted_from("forked", {"branched-parent"}) is False
    assert live.compacted_from("unknown", {"root"}) is None, "not stored yet"
    assert live.compacted_from("loop-a", {"root"}) is False, "a loop in the store ends the walk"
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path / "missing")
    assert live.compacted_from("third", {"root"}) is None


def test_an_outage_is_logged_when_it_starts_and_when_it_ends(reporter, relay, clock, caplog):
    reporter.turn_started("s-1")
    reporter.tool_started("s-1", "terminal")
    relay.failure = OSError("connection reset")
    with caplog.at_level("DEBUG", logger="hermes.plugins.conduit_push"):
        clock[0] += live.FIRST_DELAY_S
        reporter.flush()
        for _ in range(3):
            clock[0] += live.BACKOFF_S
            reporter.flush()
        assert len(relay.posts) == 4
        relay.failure = None
        clock[0] += live.BACKOFF_S
        reporter.flush()
    above_debug = [(r.levelname, r.getMessage()) for r in caplog.records if r.levelname != "DEBUG"]
    assert above_debug[0][0] == "WARNING" and "aren't reaching the relay: connection reset" in above_debug[0][1]
    assert above_debug[1][0] == "INFO" and f"after 4 failed over {int(4 * live.BACKOFF_S)}s" in above_debug[1][1]
    assert len(above_debug) == 2, "the failures between are DEBUG"
    caplog.clear()
    with caplog.at_level("INFO", logger="hermes.plugins.conduit_push"):
        reporter.turn_started("s-2")
        clock[0] += live.FIRST_DELAY_S
        reporter.flush()
    assert "again" not in caplog.text, "a send after a good one logs nothing"


def test_a_turn_sent_from_the_computer_asks_the_relay_to_start_the_card(reporter, relay, clock):
    relay.tracked = False
    reporter.turn_started("s-1")
    reporter.start_on_phone("s-1", {"title": "  Trip\nplans ", "profile": "furina", "profile_name": "Furina", "extra": "x"})
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert relay.posts[-1] == {
        "session_id": "s-1", "state": {"phase": "thinking", "tools": 0},
        "start": {"details": {"title": "Trip plans", "profile": "furina", "profile_name": "Furina"}, "started_ago": 2.0},
    }
    # No push-to-start token yet: asked again, still with the start.
    reporter.tool_started("s-1", "terminal")
    relay.tracked = True
    clock[0] += live.UNTRACKED_RETRY_S
    reporter.flush()
    assert relay.posts[-1]["start"]["started_ago"] == 2.0 + live.UNTRACKED_RETRY_S
    # The card is up: later reports are plain updates.
    reporter.thinking("s-1")
    clock[0] += live.MIN_INTERVAL_S
    reporter.flush()
    assert "start" not in relay.posts[-1]
    # The end never carries a start.
    reporter.turn_ended("s-1", "done")
    reporter.flush()
    assert "start" not in relay.posts[-1]


def test_a_start_needs_a_running_turn_and_is_asked_once_per_turn(reporter, relay, clock):
    reporter.start_on_phone("s-1", {"title": "Nope"})
    reporter.turn_started("s-1")
    reporter.start_on_phone("s-1", {"title": "First"})
    reporter.start_on_phone("s-1", {"title": "Second"})
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    assert relay.posts[-1]["start"]["details"] == {"title": "First"}
    long = "x" * 300
    reporter.turn_started("s-2")
    reporter.start_on_phone("s-2", {"title": long, "profile_name": ""})
    clock[0] += live.FIRST_DELAY_S
    reporter.flush()
    details = relay.posts[-1]["start"]["details"]
    assert len(details["title"]) == live.START_TITLE_MAX and details["title"].endswith("…")
    assert "profile_name" not in details


def _paired_state(**extra):
    e2e = sys.modules["conduit_push.e2e"]
    return {"relay_url": "https://relay.example", "credential": "c", "installation_id": "inst-1", "gateway_id": "gw-1",
            "e2e": {"kid": "0123456789abcdef0123456789abcdef", "secret": e2e.b64u(bytes(range(32)))}, **extra}


def test_the_start_goes_sealed_for_the_phone(monkeypatch):
    e2e = sys.modules["conduit_push.e2e"]
    sent = []
    state = _paired_state()
    monkeypatch.setattr(client, "load_state", lambda: state)
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: sent.append(kwargs["payload"]) or {"tracked": True})
    details = {"title": "Trip plans", "profile": "furina", "profile_name": "Furina"}
    live._post_to_relay({"session_id": "s-1", "state": {"phase": "thinking", "tools": 0},
                         "start": {"details": details, "started_ago": 1.5}})
    start = sent[0]["start"]
    assert set(start) == {"sealed", "started_ago"} and start["started_ago"] == 1.5
    assert "Trip plans" not in str(sent[0]) and "Furina" not in str(sent[0])
    sealed = start["sealed"]
    keys = e2e.keys_from_state(state)
    aad = e2e.push_aad(kid=sealed["kid"], installation_id="inst-1", gateway_id="gw-1", msg=sealed["msg"],
                       kind=e2e.LIVE_ACTIVITY_KIND, iat=sealed["iat"], tok=sealed["tok"], z=sealed["z"], request_id="")
    opened = e2e._aead(keys.push).decrypt(e2e.unb64u(sealed["n"]), e2e.unb64u(sealed["ct"]), aad)
    assert e2e.unpack(opened, sealed["z"]) == {**details, "session_id": "s-1"}
    assert sealed["req"] == "" and len(sealed["ct"]) < 2048


@pytest.mark.parametrize("state", [_paired_state(redact_content=True),
                                   {"relay_url": "https://relay.example", "credential": "c"}])
def test_the_start_goes_without_details_when_redacted_or_unkeyed(monkeypatch, state):
    sent = []
    monkeypatch.setattr(client, "load_state", lambda: state)
    monkeypatch.setattr(client, "request_json", lambda url, **kwargs: sent.append(kwargs["payload"]) or {"tracked": True})
    live._post_to_relay({"session_id": "s-1", "state": {"phase": "thinking", "tools": 0},
                         "start": {"details": {"title": "Secret"}, "started_ago": 0.0}})
    assert sent[0]["start"] == {"started_ago": 0.0}


class StartRecorder(Recorder):
    def has_running_turn(self, session_id):
        return True


@pytest.mark.parametrize("surface,started", [("windows", True), ("mac", True), ("linux", True), ("iphone", False), (None, False)])
def test_only_a_turn_sent_from_a_computer_starts_the_phone_card(monkeypatch, surface, started):
    recorder = StartRecorder()
    monkeypatch.setattr(live, "reporter", recorder)
    monkeypatch.setattr(plugin.turn_surface, "note", lambda *args, **kwargs: "[Conduit: line]")
    monkeypatch.setattr(plugin.turn_surface, "turn_surface", lambda session_id: surface)
    monkeypatch.setattr(plugin.phone_tool, "turn_note", lambda: None)
    monkeypatch.setattr(plugin, "_session_title", lambda session_id: "Trip plans")
    monkeypatch.setattr(plugin, "_bot_name", lambda: "Furina")
    monkeypatch.setattr(plugin, "_current_profile", lambda: "furina")
    assert plugin._turn_surface_note("desktop", "hi", "s-1") == "[Conduit: line]"
    starts = [call for call in recorder.calls if call[0] == "start_on_phone"]
    assert starts == ([("start_on_phone", "s-1", {"title": "Trip plans", "profile": "furina", "profile_name": "Furina"})]
                      if started else [])
