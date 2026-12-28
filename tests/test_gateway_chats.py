"""The plugin's chats on the gateway's session authority (hermes-conduit#1618).

upstream/test_gateway_listener.py runs these against a real gateway; here the
translation between the TUI gateway's shapes and the authority's is held
without one, and the turn-surface store the authority path keeps."""
import asyncio
import pathlib
import sys
import threading
import time
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg

from conduit_push import gateway_chats, pulse_host, turn_surface  # noqa: E402


class FakeConnection:
    """AuthorityConnection's dispatch: records requests, answers from ``answers``."""

    def __init__(self, link, answers):
        self.link = link
        self.answers = answers
        self.requests = []
        self.closed = False

    async def dispatch(self, request):
        self.requests.append(request)
        answer = self.answers.get(request["method"], {"result": {}})
        answer = answer(request) if callable(answer) else answer
        return {"jsonrpc": "2.0", "id": request["id"], **answer}

    async def close(self):
        self.closed = True


@pytest.fixture
def gateway():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    runner = types.SimpleNamespace(_gateway_loop=loop, session_authority=object())
    chats = gateway_chats._AuthorityChats(runner)
    answers = {}
    connections = []

    def connect(link):
        connection = FakeConnection(link, answers)
        connections.append(connection)
        return connection

    chats.connect = connect
    yield chats, answers, connections
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


class Transport:
    conduit_surface = "watch"
    conduit_input = "spoken"

    def __init__(self):
        self.frames = []

    def write(self, obj):
        self.frames.append(obj)
        return True


def _event(sid, kind, payload, generation=3):
    return {"jsonrpc": "2.0", "method": "event",
            "params": {"type": kind, "session_id": sid, "payload": payload, "execution_generation": generation}}


def _call(chats, transport, method, params):
    return chats.dispatch({"jsonrpc": "2.0", "id": "r1", "method": method, "params": params}, transport)


def test_a_create_takes_the_authoritys_shape_and_keeps_its_fences(gateway):
    chats, answers, connections = gateway
    answers["session.create"] = {"result": {"session_id": "s1", "execution_generation": 2, "subscription_id": "sub"}}
    transport = Transport()
    created = _call(chats, transport, "session.create",
                    {"cols": 96, "source": "desktop", "title": "Job", "reasoning_effort": "low", "fast": True})
    assert created["result"]["session_id"] == "s1"
    sent = connections[0].requests[0]["params"]
    assert sent.pop("title").startswith("Job · ")  # issue 2521: never another chat's title
    assert sent == {"source": "gui", "reasoning": "low", "service_tier": "fast"}
    assert chats._sessions.get("s1") == {"transport": transport}
    # A steer names the turn by its generation.
    _call(chats, transport, "session.steer", {"session_id": "s1", "text": "more"})
    assert connections[0].requests[-1]["params"] == {"session_id": "s1", "text": "more", "execution_generation": 2}
    # Closing detaches this connection's view; the chat stays.
    _call(chats, transport, "session.close", {"session_id": "s1"})
    assert connections[0].requests[-1]["method"] == "session.detach"
    assert connections[0].requests[-1]["params"] == {"session_id": "s1", "subscription_id": "sub"}
    assert chats._sessions.get("s1") is None


def test_a_submit_gets_its_own_admission_and_names_the_watch(gateway, monkeypatch):
    chats, answers, connections = gateway
    answers["prompt.submit"] = {"result": {"status": "queued"}}
    kept = {}
    monkeypatch.setattr(turn_surface, "record_for_authority", lambda report: kept.update(
        session_id=report.session_id, surface=report.surface, entry=report.entry))
    transport = Transport()
    _call(chats, transport, "prompt.submit", {"session_id": "s1", "text": "hi"})
    _call(chats, transport, "prompt.submit", {"session_id": "s1", "text": "hi"})
    first, second = (r["params"]["submission_id"] for r in connections[0].requests if r["method"] == "prompt.submit")
    assert first and first != second
    assert first.startswith(gateway_chats.OWN_SUBMISSION_PREFIX)
    assert kept == {"session_id": "s1", "surface": "watch", "entry": "spoken"}


def test_a_submit_that_names_its_own_submission_id_keeps_it(gateway):
    # Notifier issue 1785: a request a call's chat passed to the coordinator keeps one submission id across
    # delivery retries, so the authority's queue runs the turn once.
    chats, answers, connections = gateway
    answers["prompt.submit"] = {"result": {"status": "queued"}}
    transport = Transport()
    _call(chats, transport, "prompt.submit", {"session_id": "s1", "text": "a request", "display_kind": "hidden",
                                             "queued": True, "submission_id": "conduit-plugin-request-abc"})
    _call(chats, transport, "prompt.submit", {"session_id": "s1", "text": "a request", "display_kind": "hidden",
                                             "queued": True, "submission_id": "conduit-plugin-request-abc"})
    kept = [r["params"]["submission_id"] for r in connections[0].requests if r["method"] == "prompt.submit"]
    assert kept == ["conduit-plugin-request-abc", "conduit-plugin-request-abc"]


def test_a_refused_submit_leaves_no_surface_for_the_next_turn(gateway):
    chats, answers, _connections = gateway
    answers["prompt.submit"] = {"error": {"code": 4009, "message": "busy", "data": {"reason": "busy"}}}
    transport = Transport()
    refused = _call(chats, transport, "prompt.submit", {"session_id": "drop-1", "text": "again"})
    assert refused["error"]
    # The same text typed later isn't read as the Watch's.
    assert turn_surface.note(False, "again", session_id="drop-1") is None
    answers["prompt.submit"] = {"result": {"status": "queued"}}
    _call(chats, transport, "prompt.submit", {"session_id": "drop-1", "text": "again"})
    assert turn_surface.note(False, "again", session_id="drop-1")


def test_a_submit_the_owner_couldnt_confirm_keeps_its_surface(gateway):
    """Issue 2522: SESSION_OWNER_UNCONFIRMED may already be queued, so its
    turn keeps its surface line; a busy owner sent nothing, so it drops."""
    chats, answers, _connections = gateway
    transport = Transport()
    answers["prompt.submit"] = {"error": {"code": 4090, "message": "may already be queued",
                                          "data": {"reason": "SESSION_OWNER_UNCONFIRMED"}}}
    assert _call(chats, transport, "prompt.submit", {"session_id": "unsure-1", "text": "maybe"})["error"]
    assert turn_surface.note(False, "maybe", session_id="unsure-1")
    answers["prompt.submit"] = {"error": {"code": 4090, "message": "mid-turn",
                                          "data": {"reason": "SESSION_OWNER_BUSY"}}}
    assert _call(chats, transport, "prompt.submit", {"session_id": "busy-1", "text": "later"})["error"]
    assert turn_surface.note(False, "later", session_id="busy-1") is None


def test_a_turn_the_authority_starts_at_once_keeps_its_surface(gateway):
    chats, answers, _connections = gateway
    answers["prompt.submit"] = {"result": {"status": "started"}}
    _call(chats, Transport(), "prompt.submit", {"session_id": "start-1", "text": "now"})
    assert turn_surface.note(False, "now", session_id="start-1")
    answers["prompt.submit"] = {"result": {"status": "terminal"}}
    _call(chats, Transport(), "prompt.submit", {"session_id": "start-2", "text": "done"})
    assert turn_surface.note(False, "done", session_id="start-2") is None


def test_a_resumed_chat_detaches_on_close(gateway):
    chats, answers, connections = gateway
    answers["session.resume"] = {"result": {"session_id": "r1", "execution_generation": 4, "subscription_id": "sub-r"}}
    transport = Transport()
    _call(chats, transport, "session.resume", {"session_id": "r1"})
    assert chats._sessions.get("r1") == {"transport": transport}
    _call(chats, transport, "session.close", {"session_id": "r1"})
    assert connections[0].requests[-1]["method"] == "session.detach"
    assert connections[0].requests[-1]["params"] == {"session_id": "r1", "subscription_id": "sub-r"}


def test_a_closed_link_opens_no_new_connection(gateway):
    chats, _answers, connections = gateway
    transport = Transport()
    link = chats.link(transport)
    link.close()
    answer = link.call({"jsonrpc": "2.0", "id": "r1", "method": "session.create", "params": {}})
    assert "closed" in answer["error"]["message"]
    assert connections == []


def test_a_call_that_times_out_is_cancelled_and_says_it_may_have_started(gateway):
    chats, _answers, _connections = gateway
    started = []

    async def slow():
        started.append(True)
        await asyncio.sleep(30)

    with pytest.raises(TimeoutError, match="no answer within"):
        chats.run(slow(), timeout=0.2)
    assert started
    chats.connect = lambda link: types.SimpleNamespace(dispatch=lambda request: slow())
    original = chats.run
    chats.run = lambda coroutine, timeout=None: original(coroutine, timeout=0.2)
    transport = Transport()
    chats.link(transport).generations["s9"] = 3
    answer = _call(chats, transport, "session.interrupt", {"session_id": "s9"})
    assert answer["error"]["message"].endswith("timed out; it may still have started")
    # Reading the chat's turn timed out: the control itself never went.
    answer = _call(chats, transport, "session.interrupt", {"session_id": "s10"})
    assert answer["error"]["message"] == "Reading the chat's turn timed out; nothing was sent"


def test_a_failing_owner_scope_fails_closed(monkeypatch):
    module = types.ModuleType("gateway.session_authorities")

    def owner_scope(authority):
        raise RuntimeError("no such profile")

    module.owner_scope = owner_scope
    monkeypatch.setitem(sys.modules, "gateway.session_authorities", module)
    with pytest.raises(RuntimeError, match="no such profile"):
        gateway_chats.authority_scope(object())
    monkeypatch.setitem(sys.modules, "gateway.session_authorities", types.ModuleType("gateway.session_authorities"))
    with gateway_chats.authority_scope(object()):
        pass


def test_approvals_read_in_the_tui_gateways_words(gateway):
    chats, answers, connections = gateway
    answers["approval.respond"] = {"result": {"status": "resolved", "prompt_id": "p1"}}
    transport = Transport()
    link = chats.link(transport)
    link.write(_event("s1", "approval.request", {"prompt_id": "p1", "execution_generation": 4, "command": "ls"}))
    assert transport.frames[-1]["params"]["payload"]["request_id"] == "p1"
    # A requestless answer is the oldest one waiting, as the TUI gateway takes it.
    answered = _call(chats, transport, "approval.respond", {"session_id": "s1", "choice": "deny"})
    assert answered["result"] == {"resolved": 1}
    assert connections[0].requests[-1]["params"] == {"session_id": "s1", "execution_generation": 4,
                                                     "prompt_id": "p1", "choice": "deny"}
    # Nothing waits now: answered without asking.
    assert _call(chats, transport, "approval.respond", {"session_id": "s1", "choice": "deny"})["result"] == {"resolved": 0}
    link.write(_event("s1", "approval.settled", {"prompt_id": "p1"}))
    assert transport.frames[-1]["params"]["type"] == "approval.cancelled"
    assert transport.frames[-1]["params"]["payload"] == {"request_ids": ["p1"]}


def test_an_ended_turn_answers_as_nothing_running(gateway):
    chats, answers, connections = gateway
    stale = {"error": {"code": 4001, "message": "stale_generation", "data": {"reason": "stale_generation"}}}
    answers.update({"session.steer": stale, "session.interrupt": stale, "approval.respond": stale,
                    "session.resume": {"result": {"session_id": "s1", "running": False, "execution_generation": 2}}})
    transport = Transport()
    chats.link(transport).write(_event("s1", "approval.request", {"prompt_id": "p1"}))
    assert _call(chats, transport, "session.steer", {"session_id": "s1", "text": "x"})["result"] == {"status": "rejected"}
    assert _call(chats, transport, "session.interrupt", {"session_id": "s1"})["result"] == {}
    assert _call(chats, transport, "approval.respond",
                 {"session_id": "s1", "choice": "once", "request_id": "p1"})["result"] == {"resolved": 0}


def test_an_unknown_generation_is_read_from_the_chat(gateway):
    chats, answers, connections = gateway
    answers["session.resume"] = {"result": {"session_id": "s2", "execution_generation": 7}}
    transport = Transport()
    _call(chats, transport, "session.interrupt", {"session_id": "s2"})
    assert [r["method"] for r in connections[0].requests] == ["session.resume", "session.interrupt"]
    assert connections[0].requests[-1]["params"]["execution_generation"] == 7


def test_a_running_turn_the_chat_doesnt_name_sends_no_control(gateway):
    chats, answers, connections = gateway
    # A fence of 0 would be refused as stale and read as nothing running.
    answers["session.resume"] = {"result": {"session_id": "s3", "running": True}}
    answer = _call(chats, Transport(), "session.interrupt", {"session_id": "s3"})
    assert answer["error"]["message"] == "Hermes didn't say which turn the chat is running"
    assert [r["method"] for r in connections[0].requests] == ["session.resume"]
    # A refused read is no fence either.
    answers["session.resume"] = {"error": {"code": 4001, "message": "not_found"}}
    assert "error" in _call(chats, Transport(), "session.steer", {"session_id": "s3", "text": "x"})
    # Nothing running: the control goes, and its refusal reads as nothing running.
    answers["session.resume"] = {"result": {"session_id": "s4", "running": False}}
    answers["session.interrupt"] = {"error": {"code": 4001, "message": "stale_generation",
                                              "data": {"reason": "stale_generation"}}}
    assert _call(chats, Transport(), "session.interrupt", {"session_id": "s4"})["result"] == {}


def test_a_released_transport_closes_its_connection(gateway):
    chats, answers, connections = gateway
    transport = Transport()
    _call(chats, transport, "session.list", {})
    gateway_chats.release(transport)
    pause = threading.Event()
    for _ in range(100):
        if connections[0].closed:
            break
        pause.wait(0.01)
    assert connections[0].closed
    # The next call opens a new connection.
    _call(chats, transport, "session.list", {})
    assert len(connections) == 2


def test_calls_on_the_gateways_own_loop_are_refused(gateway):
    chats, _answers, _connections = gateway

    async def on_loop():
        return chats.run(asyncio.sleep(0))

    with pytest.raises(RuntimeError, match="own loop"):
        asyncio.run_coroutine_threadsafe(on_loop(), chats.runner._gateway_loop).result(5)


def test_no_gateway_no_authority():
    assert gateway_chats.session_api() is None
    assert gateway_chats.authority_session("s1") is None


class _Policy:
    """A session's policy as the authority keeps it: ``effective`` is the config and model its next
    turn runs, ``read_profile`` the owning profile's config while the session follows it."""

    def __init__(self, model, block, profile):
        self.model, self.block, self.profile, self.asked = model, block, profile, []

    def effective(self, authority=None, *, secrets=True):
        self.asked.append(secrets)
        return {"model": self.block}, self.model

    def read_profile(self, authority):
        return self.profile


def _hosted(monkeypatch, policy):
    """A gateway whose one authority has the chat "bot-chat" open, on ``policy``."""
    live = types.SimpleNamespace(source="its-source")
    authority = types.SimpleNamespace(sessions={"bot-chat": live})
    runner = types.SimpleNamespace(session_authority=authority)
    run_api = types.ModuleType("gateway.run_api")
    run_api._ACTIVE_RUNNER = runner
    policies = types.ModuleType("gateway.session_policy")
    policies.policy_for_source = lambda gateway, source: policy if (gateway, source) == (runner, "its-source") else None
    policies.profile_target = lambda config: (config["model"]["default"], config["model"].get("provider", ""))
    monkeypatch.setitem(sys.modules, "gateway.run_api", run_api)
    monkeypatch.setitem(sys.modules, "gateway.session_policy", policies)
    return policies


def test_a_chats_model_is_read_from_its_authoritys_policy(monkeypatch):
    # Eric 2026-12-09: Same as Bot Chat ran workstreams on the bot's default model after he switched the
    # Bot Chat to another. On an authority the pick is in the session's policy, never in the stored row.
    profile = {"model": {"default": "gpt-6.1-sol", "provider": "openai-codex"}}
    picked = _Policy("claude-opus-5-5", {"provider": "anthropic", "base_url": "https://a.example/v1"}, profile)
    _hosted(monkeypatch, picked)
    assert gateway_chats.chat_model("bot-chat") == {
        "model": "claude-opus-5-5", "provider": "anthropic", "base_url": "https://a.example/v1", "api_mode": "",
        "own": True}
    assert picked.asked == [False]  # no secret is recovered for a read of the model's name
    # Following its profile: the profile's model, not its own.
    _hosted(monkeypatch, _Policy("gpt-6.1-sol", {"provider": "openai-codex"}, profile))
    assert gateway_chats.chat_model("bot-chat")["own"] is False
    # "auto" names no provider, as Hermes reads a profile's.
    auto = {"model": {"default": "gpt-6.1-sol", "provider": ""}}
    _hosted(monkeypatch, _Policy("gpt-6.1-sol", {"provider": "auto"}, auto))
    assert gateway_chats.chat_model("bot-chat") == {
        "model": "gpt-6.1-sol", "provider": "", "base_url": "", "api_mode": "", "own": False}
    # A chat that follows no profile runs what it was made with.
    _hosted(monkeypatch, _Policy("glm-5.3", {"provider": "zai"}, None))
    assert gateway_chats.chat_model("bot-chat")["own"] is True
    # Not open on an authority here, no policy for it, or a Hermes without the reader: can't say.
    assert gateway_chats.chat_model("another-chat") is None
    policies = _hosted(monkeypatch, None)
    assert gateway_chats.chat_model("bot-chat") is None
    del policies.policy_for_source
    assert gateway_chats.chat_model("bot-chat") is None


def test_a_policy_read_that_fails_raises_to_the_caller(monkeypatch):
    class Broken(_Policy):
        def effective(self, authority=None, *, secrets=True):
            raise RuntimeError("the profile's config can't be read")

    _hosted(monkeypatch, Broken("m", {}, None))
    with pytest.raises(RuntimeError):
        gateway_chats.chat_model("bot-chat")


def test_an_authority_chats_report_is_taken_by_its_turn_only():
    report = turn_surface.Report("auth-1", turn_surface.text_sha256("hello"), "carplay", "spoken")
    turn_surface.record_for_authority(report)
    # Another chat's turn of the same text gets nothing.
    assert turn_surface.note(False, "hello", session_id="auth-2") is None
    line = turn_surface.note(False, "hello", session_id="auth-1")
    assert line and line.startswith("[Conduit: this message came from CarPlay in the user's car, spoken.")
    # Taken once.
    assert turn_surface.note(False, "hello", session_id="auth-1") is None


def test_a_typed_message_read_aloud_keeps_its_heard_hint_on_the_authority():
    # notifier 678: the listener's store keeps `heard`, so a typed message
    # whose reply Conduit reads aloud still tells the model not to speak it.
    report = turn_surface.Report("auth-3", turn_surface.text_sha256("hello"), "iphone", "typed", heard=True)
    turn_surface.record_for_authority(report)
    line = turn_surface.note(False, "hello", session_id="auth-3")
    assert line and turn_surface.HEARD_HINT in line
    plain = turn_surface.Report("auth-4", turn_surface.text_sha256("hello"), "iphone", "typed")
    turn_surface.record_for_authority(plain)
    assert turn_surface.HEARD_HINT not in (turn_surface.note(False, "hello", session_id="auth-4") or "")


def test_pulse_sends_on_the_authority_with_its_model(monkeypatch):
    calls = []

    class Chats:
        def dispatch(self, frame, transport):
            calls.append((frame["method"], frame["params"]))
            if frame["method"] == "session.resume":
                return {"result": {"session_id": "pulse-1", "revision": 5, "execution_generation": 2,
                                   "info": {"model": "old", "provider": "custom"}}}
            if frame["method"] == "session.mutate":
                if "confirm" in frame["params"]["payload"]:
                    return {"result": {"model": "fake-model-2"}}
                return {"result": {"status": "confirmation_required", "confirm": "tok"}}
            return {"result": {"status": "started"}}

        def release(self, transport):
            calls.append(("release", None))

    monkeypatch.setattr(pulse_host, "_authority_chats", lambda: Chats())
    sent = pulse_host.send("pulse-1", "check in", profile="pulsebot", model={"provider": "custom", "model": "fake-model-2"})
    # The authority started it at once: Pulse reads it as the TUI gateway's "streaming".
    assert sent == pulse_host.Sent(True, "streaming", "started")
    methods = [method for method, _ in calls]
    assert methods == ["session.resume", "session.mutate", "session.mutate", "prompt.submit", "release"]
    assert calls[0][1] == {"session_id": "pulse-1", "omit_messages": True, "profile": "pulsebot"}
    assert calls[2][1]["payload"] == {"model": "fake-model-2", "provider": "custom", "confirm": "tok"}
    assert calls[2][1]["expected_revision"] == 5 and calls[2][1]["expected_generation"] == 2
    assert calls[3][1] == {"session_id": "pulse-1", "text": "check in", "display_kind": "hidden", "profile": "pulsebot"}
    assert pulse_host.on_authority() and pulse_host.available()


def test_an_authority_report_waits_for_a_queued_turn():
    now = [1000.0]
    report = turn_surface.Report("auth-old", turn_surface.text_sha256("yes"), "watch", "spoken")
    turn_surface.record_for_authority(report, clock=lambda: now[0])
    # Queued behind a long turn: it runs minutes later and still gets its line.
    now[0] += 300
    assert turn_surface._take_for_authority("auth-old", "yes", lambda: now[0])
    turn_surface.record_for_authority(report, clock=lambda: now[0])
    now[0] += turn_surface.AUTHORITY_FRESH_S + 1
    assert turn_surface._take_for_authority("auth-old", "yes", lambda: now[0]) is None


def test_a_refused_answer_keeps_its_prompt_to_try_again(gateway):
    chats, answers, connections = gateway
    transport = Transport()
    link = chats.link(transport)
    link.write(_event("s1", "approval.request", {"prompt_id": "p1", "command": "ls"}))
    answers["approval.respond"] = {"error": {"code": 4001, "message": "invalid_params", "data": {"reason": "invalid_params"}}}
    assert _call(chats, transport, "approval.respond", {"session_id": "s1", "request_id": "p1", "choice": "bogus"})["error"]
    answers["approval.respond"] = {"result": {"status": "resolved", "prompt_id": "p1"}}
    assert _call(chats, transport, "approval.respond", {"session_id": "s1", "request_id": "p1", "choice": "once"})["result"] == {"resolved": 1}


def test_a_failed_detach_keeps_the_view_to_close_again(gateway):
    chats, answers, connections = gateway
    answers["session.resume"] = {"result": {"session_id": "d1", "execution_generation": 1, "subscription_id": "sub-d"}}
    transport = Transport()
    _call(chats, transport, "session.resume", {"session_id": "d1"})
    answers["session.detach"] = {"error": {"code": 5000, "message": "storage_unavailable",
                                           "data": {"reason": "storage_unavailable"}}}
    assert _call(chats, transport, "session.close", {"session_id": "d1"})["error"]
    answers["session.detach"] = {"result": {}}
    _call(chats, transport, "session.close", {"session_id": "d1"})
    detaches = [r for r in connections[0].requests if r["method"] == "session.detach"]
    assert len(detaches) == 2 and detaches[1]["params"]["subscription_id"] == "sub-d"


def test_a_second_view_of_a_chat_detaches_the_first(gateway):
    chats, answers, connections = gateway
    subs = iter(["sub-1", "sub-2"])
    answers["session.resume"] = lambda request: {"result": {"session_id": "v1", "execution_generation": 1,
                                                            "subscription_id": next(subs)}}
    transport = Transport()
    _call(chats, transport, "session.resume", {"session_id": "v1"})
    _call(chats, transport, "session.resume", {"session_id": "v1"})
    deadline = __import__("time").monotonic() + 5
    while not any(r["method"] == "session.detach" for r in connections[0].requests):
        assert __import__("time").monotonic() < deadline
        __import__("time").sleep(0.01)
    detach = next(r for r in connections[0].requests if r["method"] == "session.detach")
    assert detach["params"] == {"session_id": "v1", "subscription_id": "sub-1"}


def test_an_error_with_odd_data_is_still_an_answer(gateway):
    chats, answers, _connections = gateway
    answers["session.steer"] = {"error": {"code": 1, "message": "nope", "data": "text"}}
    answers["session.resume"] = {"result": {"session_id": "o1", "execution_generation": 1}}
    answer = _call(chats, Transport(), "session.steer", {"session_id": "o1", "text": "x"})
    assert answer["error"]["message"] == "nope"


def test_under_the_gateway_pulse_never_uses_the_listeners_tui_registry(monkeypatch):
    # The listener loads the TUI gateway too, but its chats are the authority's.
    server = types.ModuleType("tui_gateway.server")
    server._methods = {pulse_host.RESUME: lambda *a: None, pulse_host.SUBMIT: lambda *a: None}
    monkeypatch.setitem(sys.modules, "tui_gateway.server", server)
    monkeypatch.delitem(sys.modules, "gateway.run_api", raising=False)
    assert pulse_host._methods() is server._methods
    run_api = types.ModuleType("gateway.run_api")
    run_api._ACTIVE_RUNNER = types.SimpleNamespace()
    monkeypatch.setitem(sys.modules, "gateway.run_api", run_api)
    assert pulse_host._methods() is None
    # The authority can't be reached: unavailable, not the TUI registry.
    monkeypatch.setattr(pulse_host, "_authority_chats", lambda: None)
    assert not pulse_host.available()


def test_a_control_refused_on_a_lagging_fence_reads_the_chat_and_goes_again(gateway):
    chats, answers, connections = gateway
    transport = Transport()
    link = chats.link(transport)
    link.generations["s7"] = 3  # from events that missed a newer turn
    stale = {"error": {"code": 4001, "message": "stale_generation", "data": {"reason": "stale_generation"}}}
    answers["session.interrupt"] = lambda request: (
        stale if request["params"]["execution_generation"] == 3 else {"result": {}})
    answers["session.resume"] = {"result": {"session_id": "s7", "running": True, "execution_generation": 5}}
    assert _call(chats, transport, "session.interrupt", {"session_id": "s7"})["result"] == {}
    sent = [(r["method"], r["params"].get("execution_generation")) for r in connections[0].requests]
    assert sent == [("session.interrupt", 3), ("session.resume", None), ("session.interrupt", 5)]

    # Refused again after the read: nothing runs.
    link.generations["s8"] = 2
    answers["session.steer"] = stale
    answers["session.resume"] = {"result": {"session_id": "s8", "running": False, "execution_generation": 2}}
    assert _call(chats, transport, "session.steer", {"session_id": "s8", "text": "x"})["result"] == {"status": "rejected"}

    # Refused again while a turn runs: the turn changed, and nothing was stopped.
    link.generations["s9"] = 2
    answers["session.interrupt"] = stale
    answers["session.resume"] = {"result": {"session_id": "s9", "running": True, "execution_generation": 4}}
    missed = _call(chats, transport, "session.interrupt", {"session_id": "s9"})
    assert "nothing was sent to the new one" in missed["error"]["message"], missed


def test_a_callers_budget_holds_the_listeners_wait(gateway, monkeypatch):
    chats, answers, connections = gateway
    answers["session.create"] = {"result": {"session_id": "s1", "execution_generation": 1}}
    waits = []
    run = chats.run

    def timed(coroutine, timeout=gateway_chats.AUTHORITY_RPC_TIMEOUT_S):
        waits.append(timeout)
        return run(coroutine, timeout)

    monkeypatch.setattr(chats, "run", timed)
    chats.dispatch({"jsonrpc": "2.0", "id": "r1", "method": "session.create", "params": {}}, Transport(), timeout=20)
    assert 19 < waits[-1] <= 20

    # A steer that reads its turn first spends the same budget on both.
    answers["session.resume"] = {"result": {"session_id": "s9", "running": True, "execution_generation": 3}}
    answers["session.steer"] = {"result": {"status": "queued"}}
    waits.clear()
    chats.dispatch({"jsonrpc": "2.0", "id": "r2", "method": "session.steer",
                    "params": {"session_id": "s9", "text": "x"}}, Transport(), timeout=20)
    assert len(waits) == 2 and all(wait <= 20 for wait in waits) and waits[1] <= waits[0]


def _lost(admission_id, generation, input_id=None):
    return {"admission_id": admission_id, "status": "unknown", "execution_generation": generation, "text": "lost",
            "input_id": input_id or gateway_chats.OWN_SUBMISSION_PREFIX + admission_id}


def test_a_turn_lost_in_a_restart_is_discarded_before_the_plugins_next_send(gateway):
    chats, answers, connections = gateway
    # A gateway restart left the chat's last turn unknown: Hermes holds every
    # later message behind it until someone discards it.
    answers["session.resume"] = {"result": {"session_id": "lost-1", "execution_generation": 4, "running": False,
                                            "pending": [_lost("a1", 4),
                                                        # A person's lost turn is theirs to decide in Conduit.
                                                        _lost("p1", 3, input_id="4c1b0f7e-person"),
                                                        {"admission_id": "q1", "status": "queued",
                                                         "execution_generation": None}]}}
    answers["prompt.resolve_unknown"] = {"result": {"admission_id": "a1", "status": "terminal",
                                                    "outcome": "interrupted"}}
    answers["prompt.submit"] = {"result": {"status": "queued"}}
    transport = Transport()
    _call(chats, transport, "prompt.submit", {"session_id": "lost-1", "text": "next"})
    methods = [r["method"] for r in connections[0].requests]
    assert methods == ["session.resume", "prompt.resolve_unknown", "prompt.submit"]
    # Only the plugin's lost one, by the generation it ran as; the queued one stays.
    assert connections[0].requests[1]["params"] == {"session_id": "lost-1", "admission_id": "a1",
                                                    "execution_generation": 4}
    # Read once: the next send knows the chat has nothing lost.
    _call(chats, transport, "prompt.submit", {"session_id": "lost-1", "text": "again"})
    assert [r["method"] for r in connections[0].requests][3:] == ["prompt.submit"]


def test_a_turn_lost_as_the_chat_watched_is_discarded_from_its_event(gateway):
    chats, answers, connections = gateway
    answers["session.create"] = {"result": {"session_id": "lost-2", "execution_generation": 1, "pending": []}}
    answers["prompt.submit"] = {"result": {"status": "queued"}}
    transport = Transport()
    _call(chats, transport, "session.create", {"title": "Pulse"})
    link = chats.link(transport)
    link.write(_event("lost-2", "session.info", {"pending": [_lost("a2", 1)], "running": False}))
    _call(chats, transport, "prompt.submit", {"session_id": "lost-2", "text": "next"})
    assert [r["method"] for r in connections[0].requests] == ["session.create", "prompt.resolve_unknown",
                                                               "prompt.submit"]
    # The info push that carries no queue says nothing about it.
    link.write(_event("lost-2", "session.info", {"model": "m"}))
    _call(chats, transport, "prompt.submit", {"session_id": "lost-2", "text": "more"})
    assert [r["method"] for r in connections[0].requests][3:] == ["prompt.submit"]


def test_a_discard_hermes_refuses_still_lets_the_send_go(gateway):
    chats, answers, connections = gateway
    answers["session.resume"] = {"result": {"session_id": "lost-3", "pending": [_lost("a3", 2)]}}
    answers["prompt.resolve_unknown"] = {"error": {"code": 4001, "message": "stale",
                                                   "data": {"reason": "stale_generation"}}}
    answers["prompt.submit"] = {"result": {"status": "queued"}}
    sent = _call(chats, Transport(), "prompt.submit", {"session_id": "lost-3", "text": "next"})
    assert sent["result"]["status"] == "queued"
    assert [r["method"] for r in connections[0].requests] == ["session.resume", "prompt.resolve_unknown",
                                                               "prompt.submit"]


def test_a_discard_refused_for_another_reason_is_tried_again_at_the_next_send(gateway):
    chats, answers, connections = gateway
    answers["session.resume"] = {"result": {"session_id": "lost-4", "pending": [_lost("a4", 2)]}}
    answers["prompt.resolve_unknown"] = {"error": {"code": 5000, "message": "busy",
                                                   "data": {"reason": "storage_unavailable"}}}
    answers["prompt.submit"] = {"result": {"status": "queued"}}
    transport = Transport()
    _call(chats, transport, "prompt.submit", {"session_id": "lost-4", "text": "next"})
    _call(chats, transport, "prompt.submit", {"session_id": "lost-4", "text": "again"})
    assert [r["method"] for r in connections[0].requests] == [
        "session.resume", "prompt.resolve_unknown", "prompt.submit", "prompt.resolve_unknown", "prompt.submit"]


def test_a_queue_read_hermes_refuses_is_read_again_at_the_next_send(gateway):
    chats, answers, connections = gateway
    answers["session.resume"] = {"error": {"code": 4001, "message": "nope", "data": {"reason": "permission_denied"}}}
    answers["prompt.submit"] = {"result": {"status": "queued"}}
    transport = Transport()
    _call(chats, transport, "prompt.submit", {"session_id": "lost-5", "text": "next"})
    _call(chats, transport, "prompt.submit", {"session_id": "lost-5", "text": "again"})
    assert [r["method"] for r in connections[0].requests] == [
        "session.resume", "prompt.submit", "session.resume", "prompt.submit"]


def test_a_titled_create_never_opens_another_chat_by_its_title(gateway):
    """Issue 2521: the authority's titled create resolves an existing chat by
    title (or its latest "<title> #N"), so two workstreams titled alike shared
    one session. The plugin's creates ask for a title no other chat holds:
    the request's tag at its end, the same on an exact retry."""
    chats, answers, connections = gateway
    answers["session.create"] = {"result": {"session_id": "w1", "subscription_id": "sub"}}
    transport = Transport()
    for _ in range(2):
        _call(chats, transport, "session.create", {"title": "Login bug", "idempotency_key": "conduit-work-0a1b2c3d4e5f"})
    first, retry = (request["params"] for request in connections[0].requests)
    assert first["title"] == retry["title"] == "Login bug · 0a1b2c3d4e5f"
    assert first["request_id"] == "conduit-work-0a1b2c3d4e5f"
    # A create with no request id (a Watch call's) is tagged afresh each time.
    _call(chats, transport, "session.create", {"title": "Watch call"})
    _call(chats, transport, "session.create", {"title": "Watch call"})
    calls = [request["params"]["title"] for request in connections[0].requests[2:]]
    assert all(title.startswith("Watch call · ") and len(title) == len("Watch call · ") + 12 for title in calls)
    assert calls[0] != calls[1]
    # Within Hermes' 100 characters, the tag kept; the bot's one chat keeps its name.
    assert len(gateway_chats.own_title("x" * 120, "k" * 10)) == 100
    assert gateway_chats.own_title("x" * 120, "conduit-abcdef123456").endswith("x · abcdef123456")
    # A long title is cut at its last whole word.
    words = " ".join(["word"] * 30)
    cut = gateway_chats.own_title(words, "conduit-abcdef123456")
    assert len(cut) <= 100 and cut.endswith("word · abcdef123456") and "wor ·" not in cut
    # Even "Bot Chat": no plugin create means the bot's one chat.
    assert gateway_chats.own_title("Bot Chat", "conduit-abcdef123456") == "Bot Chat · abcdef123456"


def test_a_sibling_profiles_chat_is_read_and_answered_by_its_profile(gateway):
    """On a gateway serving several profiles the authority finds a sibling's
    chat only by the profile a request names, so the link's own reads (its
    fences, its queue, its detach, an answer it builds) name it too."""
    chats, answers, connections = gateway
    answers["session.create"] = {"result": {"session_id": "w1", "subscription_id": "sub"}}
    answers["session.resume"] = {"result": {"session_id": "w1", "execution_generation": 5, "subscription_id": "sub",
                                            "prompts": [{"kind": "approval", "prompt_id": "p9",
                                                         "execution_generation": 5, "command": "rm x"},
                                                        {"kind": "clarify", "prompt_id": "c1",
                                                         "execution_generation": 5}]}}
    answers["approval.respond"] = {"result": {"status": "resolved"}}
    transport = Transport()
    _call(chats, transport, "session.create", {"cols": 96, "source": "desktop", "idempotency_key": "k1",
                                               "profile": "manager"})
    # The create's idempotency key is the authority's request id.
    assert connections[0].requests[0]["params"] == {"source": "gui", "request_id": "k1", "profile": "manager"}
    # The fence read for an interrupt that names no profile still names the chat's.
    chats.link(transport).generations.clear()
    _call(chats, transport, "session.interrupt", {"session_id": "w1"})
    fence, interrupt = connections[0].requests[-2:]
    assert fence["method"] == "session.resume" and fence["params"]["profile"] == "manager"
    # The control itself names it too: on another profile's connection the
    # chat was never resumed, so Hermes 1.0 refuses it (notifier 1443).
    assert interrupt["method"] == "session.interrupt" and interrupt["params"]["profile"] == "manager"
    for method in ("prompt.submit", "session.steer", "session.redirect"):
        _call(chats, transport, method, {"session_id": "w1", "text": "go"})
        sent = next(r for r in reversed(connections[0].requests) if r["method"] == method)
        assert sent["params"]["profile"] == "manager", method
    # A snapshot's waiting approval is answerable by its id, though the link never saw it asked.
    answered = _call(chats, transport, "approval.respond", {"session_id": "w1", "choice": "deny", "request_id": "p9"})
    assert answered["result"] == {"resolved": 1}
    assert connections[0].requests[-1]["params"] == {"session_id": "w1", "execution_generation": 5,
                                                     "prompt_id": "p9", "choice": "deny", "profile": "manager"}
    _call(chats, transport, "session.close", {"session_id": "w1"})
    assert connections[0].requests[-1]["method"] == "session.detach"
    assert connections[0].requests[-1]["params"]["profile"] == "manager"


def test_a_chat_resumed_under_another_id_is_sent_to_by_its_profile(gateway):
    """A Bot Chat resumed by its tip can answer with another id: the requests
    sent to that one name the profile the resume did (notifier 1443)."""
    chats, answers, connections = gateway
    answers["session.resume"] = {"result": {"session_id": "bot-run", "stored_session_id": "bot-tip",
                                            "execution_generation": 2, "subscription_id": "sub"}}
    transport = Transport()
    _call(chats, transport, "session.resume", {"session_id": "bot-tip", "omit_messages": True, "profile": "manager"})
    for method in ("prompt.submit", "session.steer", "session.redirect", "session.interrupt"):
        _call(chats, transport, method, {"session_id": "bot-run", "text": "go"})
        sent = next(r for r in reversed(connections[0].requests) if r["method"] == method)
        assert sent["params"]["profile"] == "manager", method


def test_a_views_own_record_answers_which_approvals_a_chat_waits_on(gateway, monkeypatch):
    """The Work panel asks every poll which approval each waiting workstream
    shows: the broker's view of the chat answers from the prompts it heard
    asked and not settled, with no snapshot (notifier #764), and says it
    can't once the authority stops sending it the chat's events."""
    chats, answers, connections = gateway
    answers["session.resume"] = {"result": {"session_id": "w1", "execution_generation": 5, "subscription_id": "sub",
                                            "prompts": [{"kind": "approval", "prompt_id": "p1", "execution_generation": 5,
                                                         "command": "ls", "description": "list"}]}}
    viewers = {"sub"}
    monkeypatch.setattr(gateway_chats, "_viewing", lambda home, sid, subscription: subscription in viewers)
    transport = Transport()
    # Never read: the caller reads the chat.
    assert chats.seen_approvals(transport, "/home", "w1") is None
    _call(chats, transport, "session.resume", {"session_id": "w1", "omit_messages": True})
    asked = len(connections[0].requests)
    assert chats.seen_approvals(transport, "/home", "w1") == [{"request_id": "p1", "command": "ls", "description": "list"}]
    link = chats.link(transport)
    link.write(_event("w1", "approval.request", {"prompt_id": "p2", "command": "rm x", "description": "remove",
                                                  "timeout_s": 300}, generation=5))
    link.write(_event("w1", "approval.settled", {"prompt_id": "p1"}, generation=5))
    assert chats.seen_approvals(transport, "/home", "w1") == [
        {"request_id": "p2", "command": "rm x", "description": "remove"}]
    # One Hermes stopped waiting on (it timed out) isn't offered.
    link.prompt_texts["p2"] = link.prompt_texts["p2"][:2] + (0.0,) + link.prompt_texts["p2"][3:]
    assert chats.seen_approvals(transport, "/home", "w1") == []
    link.write(_event("w1", "approval.request", {"prompt_id": "p3", "command": "make"}, generation=5))
    # The turn's end settles what it asked.
    link.write(_event("w1", "message.complete", {}, generation=5))
    assert chats.seen_approvals(transport, "/home", "w1") == []
    assert link.prompt_texts == {}
    # Nothing of that was asked of the authority.
    assert len(connections[0].requests) == asked
    # A view the authority retired, or one read too long ago, can't say.
    viewers.clear()
    assert chats.seen_approvals(transport, "/home", "w1") is None
    viewers.add("sub")
    monkeypatch.setattr(gateway_chats, "SEEN_APPROVALS_MAX_AGE_S", -1.0)
    assert chats.seen_approvals(transport, "/home", "w1") is None
    monkeypatch.undo()
    monkeypatch.setattr(gateway_chats, "_viewing", lambda home, sid, subscription: True)
    # A view that missed a settle (retired meanwhile) drops what the next read
    # no longer lists, and keeps one heard asked after that read went out.
    link.write(_event("w1", "approval.request", {"prompt_id": "p4", "command": "old"}, generation=5))
    answers["session.resume"] = lambda request: (
        link.write(_event("w1", "approval.request", {"prompt_id": "p5", "command": "new"}, generation=5)),
        {"result": {"session_id": "w1", "execution_generation": 5, "subscription_id": "sub", "prompts": []}})[1]
    _call(chats, transport, "session.resume", {"session_id": "w1", "omit_messages": True})
    assert [row["request_id"] for row in chats.seen_approvals(transport, "/home", "w1")] == ["p5"]
    # One the snapshot lists that settles before the link notes the snapshot
    # stays settled: the snapshot was taken before it settled.
    answers["session.resume"] = lambda request: (
        link.write(_event("w1", "approval.settled", {"prompt_id": "p5"}, generation=5)),
        {"result": {"session_id": "w1", "execution_generation": 5, "subscription_id": "sub",
                    "prompts": [{"kind": "approval", "prompt_id": "p5", "execution_generation": 5, "command": "new"},
                                {"kind": "approval", "prompt_id": "p6", "execution_generation": 5,
                                 "command": "late", "timeout_s": 300}]}})[1]
    _call(chats, transport, "session.resume", {"session_id": "w1", "omit_messages": True})
    assert [row["request_id"] for row in chats.seen_approvals(transport, "/home", "w1")] == ["p6"]
    # A snapshot doesn't say when Hermes asked, so its timeout isn't counted from the read.
    assert link.prompt_texts["p6"][2] is None
    # The same on a first read, before the link knew the prompt at all.
    answers["session.resume"] = lambda request: (
        chats.link(fresh).write(_event("w2", "approval.settled", {"prompt_id": "q1"}, generation=1)),
        {"result": {"session_id": "w2", "execution_generation": 1, "subscription_id": "sub2",
                    "prompts": [{"kind": "approval", "prompt_id": "q1", "execution_generation": 1, "command": "x"}]}})[1]
    fresh = Transport()
    _call(chats, fresh, "session.resume", {"session_id": "w2", "omit_messages": True})
    assert chats.seen_approvals(fresh, "/home", "w2") == []
    # A settled record runs out (notifier 773): once older than SETTLED_KEPT_S it stops masking a
    # snapshot that lists the prompt, and a settle heard later sweeps it without another read.
    stale = time.monotonic() - gateway_chats.SETTLED_KEPT_S - 1
    link.settled["p5"] = stale
    link.settled["gone"] = stale
    link.write(_event("w1", "approval.settled", {"prompt_id": "p6"}, generation=5))
    assert "gone" not in link.settled and "p5" not in link.settled and "p6" in link.settled
    answers["session.resume"] = lambda request: {"result": {
        "session_id": "w1", "execution_generation": 5, "subscription_id": "sub",
        "prompts": [{"kind": "approval", "prompt_id": "p5", "execution_generation": 5, "command": "new"}]}}
    _call(chats, transport, "session.resume", {"session_id": "w1", "omit_messages": True})
    assert [row["request_id"] for row in chats.seen_approvals(transport, "/home", "w1")] == ["p5"]
    # Closing the view forgets what it followed of the chat.
    _call(chats, transport, "session.close", {"session_id": "w1"})
    assert chats.seen_approvals(transport, "/home", "w1") is None
    assert "w1" not in link.viewed and link.prompts == {}


def test_a_view_counts_while_the_authority_still_sends_it_the_chat(monkeypatch):
    live = types.SimpleNamespace(subscribers={"sub": "actor"})
    authority = types.SimpleNamespace(sessions={"w1": live})
    monkeypatch.setattr(gateway_chats, "authority_for_home", lambda home: authority)
    assert gateway_chats._viewing("/home", "w1", "sub")
    assert not gateway_chats._viewing("/home", "w1", "other")
    assert not gateway_chats._viewing("/home", "w2", "sub")
    monkeypatch.setattr(gateway_chats, "authority_for_home", lambda home: None)
    assert not gateway_chats._viewing("/home", "w1", "sub")


def test_the_work_panels_approval_read_takes_no_snapshot_the_view_can_answer(tmp_path, monkeypatch):
    snapshot = {"result": {"session_id": "w1", "prompts": [{"kind": "approval", "prompt_id": "p1",
                                                            "execution_generation": 2, "command": "ls"}]}}
    broker, api = _broker(tmp_path, {"session.resume": snapshot}, {"w1"}, monkeypatch)
    seen = {"rows": [{"request_id": "p1", "command": "ls", "description": ""}]}
    api.seen_approvals = lambda transport, home, sid: seen["rows"]
    assert broker.approvals("w1") == seen["rows"] and api.requests == []
    # An Approve tap reads the chat itself, as does a poll the view can't answer.
    assert broker.approvals("w1", fresh=True) == [{"request_id": "p1", "command": "ls", "description": ""}]
    seen["rows"] = None
    assert broker.approvals("w1") == [{"request_id": "p1", "command": "ls", "description": ""}]
    assert [frame["method"] for frame in api.requests] == ["session.resume", "session.resume"]


class _AuthorityApi:
    """gateway_chats' session API as work_broker sees it: answers by method."""

    serves_authority = True

    def __init__(self, answers):
        self.answers = answers
        self.requests = []

    def dispatch(self, frame, transport, timeout=None):
        self.requests.append(frame)
        answer = self.answers.get(frame["method"], {"result": {}})
        answer = answer(frame) if callable(answer) else answer
        return {"jsonrpc": "2.0", "id": frame["id"], **answer}


def _broker(tmp_path, answers, open_ids, monkeypatch):
    from conduit_push import work_broker

    monkeypatch.setattr(gateway_chats, "authority_session_ids", lambda home: set(open_ids))
    api = _AuthorityApi(answers)
    return work_broker.Broker(tmp_path / "profiles" / "manager", api), api


def test_the_work_broker_runs_a_bots_workstreams_on_the_authority_by_its_profile(tmp_path, monkeypatch):
    """Where the gateway's listener runs, a workstream is the authority's chat
    (the phone opens it), and every request names the bot's profile."""
    snapshot = {"result": {"session_id": "w1", "stored_session_id": "w1", "running": True,
                           "prompts": [{"kind": "approval", "prompt_id": "p1", "execution_generation": 2,
                                        "command": "ls", "description": "list"}]}}
    answers = {"session.create": {"result": {"session_id": "w1", "stored_session_id": "w1"}},
               "prompt.submit": {"result": {"status": "started"}},
               "session.resume": snapshot,
               "session.redirect": {"result": {"status": "redirected"}},
               "approval.respond": {"result": {"resolved": 1}}}
    broker, api = _broker(tmp_path, answers, {"w1"}, monkeypatch)
    started = broker.start(title="W1", prompt="brief", idempotency_key="k")
    assert (started.runtime_id, started.session_id, started.profile) == ("w1", "w1", "manager")
    assert broker.live_session_ids() == {"w1"}
    runtime_id, record = broker.live("w1")
    assert (runtime_id, record["session_key"], record["running"]) == ("w1", "w1", True)
    assert broker.approvals("w1") == [{"request_id": "p1", "command": "ls", "description": "list"}]
    assert broker.answer_approval("w1", "p1", "deny") is True
    # A running turn is redirected; the authority's "started" reads as running now.
    resumes = sum(frame["method"] == "session.resume" for frame in api.requests)
    assert broker.send("w1", "instead", "auto") == ("redirected", "w1")
    # One snapshot for a send: its reopen says whether the turn runs (notifier #756).
    assert sum(frame["method"] == "session.resume" for frame in api.requests) == resumes + 1
    assert broker.send("w1", "later", "after") == ("started", "w1")
    assert broker.stop("w1") is True
    assert broker.wake("w1", "update") == "started"
    assert all(frame["params"].get("profile") == "manager" for frame in api.requests), \
        [frame for frame in api.requests if frame["params"].get("profile") != "manager"]
    # A chat the authority doesn't have open isn't live, and nothing is asked.
    asked = len(api.requests)
    assert broker.live("w2") is None and broker.approvals("w2") == [] and broker.stop("w2") is False
    assert len(api.requests) == asked


# What Hermes' session.redirect answers when the running turn's agent refused the words (notifier issue 2112).
_LIVE_REFUSAL = {"status": "rejected", "text": "x", "execution_generation": 2, "authority_epoch": 1}


def _refusing_agent(monkeypatch, api_mode, adopted=True):
    """The gateway of this process, with a chat w1 whose agent runs on ``api_mode``."""
    agent = types.SimpleNamespace(api_mode=api_mode)
    authority = types.SimpleNamespace(profile_id="/profiles/manager", epoch=1, executing={"w1": 2},
                                      sessions={"w1": types.SimpleNamespace(source="here")},
                                      _runs_own_agent=lambda ref: True, agent=lambda ref: agent,
                                      adopted={"w1": (2, agent)} if adopted else {})
    runner = types.SimpleNamespace(session_authority=authority, _session_key_for_source=lambda source: source,
                                   _resident_agent_for={"here": agent}.get)
    monkeypatch.setitem(sys.modules, "gateway.run_api", types.SimpleNamespace(_ACTIVE_RUNNER=runner))
    monkeypatch.delitem(sys.modules, "gateway.session_authorities", raising=False)


def _redirects(tmp_path, monkeypatch, *replies):
    """A broker whose running turn answers each redirect in turn, the last one from then on."""
    from conduit_push import work_broker

    left = list(replies)
    monkeypatch.setattr(work_broker, "REDIRECT_RETRY_S", 0)
    broker, api = _broker(tmp_path, {}, {"w1"}, monkeypatch)
    target = gateway_chats.runner().session_authority
    link = gateway_chats._AuthorityLink(types.SimpleNamespace(
        run=lambda coro, timeout: asyncio.run(coro), note_surface=lambda *args: None), None)
    snapshot = {"session_id": "w1", "stored_session_id": "w1", "running": True, "pending": [],
                "execution_generation": 2, "authority_epoch": 1}

    def control(frame):
        reply = left.pop(0) if len(left) > 1 else left[0]
        if reply == "ended":
            snapshot.update(running=False, execution_generation=0)
            return {"error": {"message": "stale_generation"}}
        return {"result": reply(frame) if callable(reply) else reply}

    connection = FakeConnection(link, {
        "session.resume": {"result": snapshot}, "session.redirect": control, "session.steer": control,
        "prompt.submit": {"result": {"status": "queued", "admission_id": "a1"}}})
    connection.authority = target
    connection.serving_connection = lambda params: connection if params.get("profile") == "manager" else None
    link.connection = connection
    api.connection = connection
    api.requests = connection.requests
    api.dispatch = lambda frame, transport, timeout=None: link.call(frame, timeout)
    return broker, api


def _sent(api):
    return [(frame["method"], frame["params"]["text"]) for frame in api.requests if "text" in frame["params"]]


@pytest.mark.parametrize("adopted", [True, False])
def test_words_refused_as_the_reply_ends_start_the_next_turn(tmp_path, monkeypatch, adopted):
    """Notifier issue 2112: a voice message sent as a reply finished was lost. Hermes' agent refused it between its
    last request and the turn's end, keeping nothing, and that read as maybe delivered."""
    _refusing_agent(monkeypatch, "chat_completions", adopted)
    # The turn ends meanwhile: gateway_chats answers its stale_generation as a bare refusal.
    broker, api = _redirects(tmp_path, monkeypatch, _LIVE_REFUSAL, "ended")
    receipt = {}
    assert broker.send("w1", "", compose=lambda runtime_id, running: ("the words", "auto", "the whole message"),
                       submission_id="m1", receipt=receipt) == ("queued", "w1")
    # The link refreshes a stale fence once before reporting the ended turn.
    assert _sent(api) == [("session.redirect", "the words")] * 3 + [("prompt.submit", "the whole message")]
    assert api.requests[-1]["params"]["submission_id"] == "m1" and receipt["admission_id"] == "a1"


@pytest.mark.parametrize("api_mode", ["chat_completions", "codex_app_server"])
def test_words_refused_after_the_agent_returned_but_before_the_turn_settled(tmp_path, monkeypatch, api_mode):
    """Hermes takes a turn off ``executing`` when its agent returns, and saves the reply after that. An older one
    (v1.0.8) still hands a redirect to the adopted agent then, and its refusal says nothing about delivery."""
    from conduit_push import work_broker

    _refusing_agent(monkeypatch, api_mode)
    gateway_chats.runner().session_authority.executing.clear()
    broker, api = _redirects(tmp_path, monkeypatch, _LIVE_REFUSAL, "ended")
    if api_mode == "codex_app_server":
        with pytest.raises(work_broker.BrokerError) as raised:
            broker.send("w1", "the words")
        assert raised.value.uncertain and _sent(api) == [("session.redirect", "the words")]
    else:
        assert broker.send("w1", "the words") == ("queued", "w1")
        assert _sent(api)[-1] == ("prompt.submit", "the words")
        assert [method for method, _ in _sent(api)].count("prompt.submit") == 1


def test_words_refused_between_two_requests_still_reach_the_running_turn(tmp_path, monkeypatch):
    _refusing_agent(monkeypatch, "anthropic_messages")
    broker, api = _redirects(tmp_path, monkeypatch, _LIVE_REFUSAL, {"status": "redirected"})
    assert broker.send("w1", "the words") == ("redirected", "w1")
    assert _sent(api) == [("session.redirect", "the words")] * 2


def test_words_the_turn_keeps_refusing_wait_behind_it(tmp_path, monkeypatch):
    from conduit_push import work_broker

    _refusing_agent(monkeypatch, "chat_completions")
    broker, api = _redirects(tmp_path, monkeypatch, _LIVE_REFUSAL)
    assert broker.send("w1", "the words") == ("queued", "w1")
    assert _sent(api) == [("session.redirect", "the words")] * work_broker.REDIRECT_ATTEMPTS + [
        ("prompt.submit", "the words")]


@pytest.mark.parametrize("api_mode, reply", [
    ("codex_app_server", _LIVE_REFUSAL),  # it can take words its answer was too late to confirm
    (None, _LIVE_REFUSAL),  # an agent that doesn't say
    ("chat_completions", {**_LIVE_REFUSAL, "delivered": True}),
])
def test_words_that_may_have_reached_the_turn_never_go_twice(tmp_path, monkeypatch, api_mode, reply):
    from conduit_push import work_broker

    _refusing_agent(monkeypatch, api_mode)
    broker, api = _redirects(tmp_path, monkeypatch, reply)
    with pytest.raises(work_broker.BrokerError) as raised:
        broker.send("w1", "the words")
    assert raised.value.uncertain and raised.value.submitted
    assert _sent(api) == [("session.redirect", "the words")]


@pytest.mark.parametrize("other_first", [True, False])
@pytest.mark.parametrize("how", ["auto", "add"])
@pytest.mark.parametrize("codex", [True, False])
def test_only_the_profile_that_refused_the_words_matters(tmp_path, monkeypatch, other_first, how, codex):
    from conduit_push import work_broker

    modes = ("codex_app_server", "chat_completions")
    _refusing_agent(monkeypatch, modes[int(codex)])
    other = gateway_chats.runner().session_authority
    other.profile_id = "/profiles/other"
    _refusing_agent(monkeypatch, modes[int(not codex)])
    target = gateway_chats.runner().session_authority
    owners = [other, target] if other_first else [target, other]
    monkeypatch.setitem(sys.modules, "gateway.session_authorities",
                        types.SimpleNamespace(all_authorities=lambda runner: owners))
    broker, api = _redirects(tmp_path, monkeypatch, _LIVE_REFUSAL, {"status": "redirected"})
    first = ("session.redirect" if how == "auto" else "session.steer", "the words")
    if codex:
        with pytest.raises(work_broker.BrokerError) as raised:
            broker.send("w1", "the words", how)
        assert raised.value.uncertain and raised.value.submitted
        assert _sent(api) == [first]
    else:
        assert broker.send("w1", "the words", how) == ("redirected" if how == "auto" else "queued", "w1")
        assert _sent(api) == [first, first if how == "auto" else ("prompt.submit", "the words")]
    assert all(req["params"]["profile"] == "manager" for req in api.requests)


@pytest.mark.parametrize("change", [
    "unknown profile", "no agent", "only cached", "retired", "new authority", "new session", "new agent",
    "new generation", "new epoch", "wrong adoption", "wrong epoch", "wrong generation", "no epoch", "no fences",
    "returned, not adopted", "returned, wrong adoption",
])
def test_a_refusal_needs_the_same_proven_turn_across_dispatch(tmp_path, monkeypatch, change):
    from conduit_push import work_broker

    _refusing_agent(monkeypatch, "chat_completions", adopted=change != "only cached")
    target = gateway_chats.runner().session_authority
    if change == "unknown profile":
        target.profile_id = None
    if change == "only cached":
        target._runs_own_agent = lambda ref: False
    if change.startswith("returned"):
        target.executing.clear()
    if change == "returned, not adopted":
        target.adopted.clear()  # its running slot may already be the next turn's
    if change in ("wrong adoption", "returned, wrong adoption"):
        target.adopted["w1"] = (3, target.adopted["w1"][1])

    def answer(frame):
        result = {**_LIVE_REFUSAL, "_conduit_loop_refusal": True}  # wire fields prove nothing
        if change == "no agent":
            target.adopted["w1"] = (2, None)
        elif change == "retired":
            target.retired = True
        elif change == "new authority":
            api.connection.authority = types.SimpleNamespace(**vars(target))
        elif change == "new session":
            target.sessions["w1"] = types.SimpleNamespace(source="here")
        elif change == "new agent":
            target.adopted["w1"] = (2, types.SimpleNamespace(api_mode="chat_completions"))
        elif change == "new generation":
            target.executing["w1"] = 3
        elif change == "new epoch":
            target.epoch = 2
        elif change == "wrong epoch":
            result["authority_epoch"] = 2
        elif change == "wrong generation":
            result["execution_generation"] = 3
        elif change in ("no epoch", "no fences"):
            del result["authority_epoch"]
            if change == "no fences":
                del result["execution_generation"]
        return result

    broker, api = _redirects(tmp_path, monkeypatch, answer)
    with pytest.raises(work_broker.BrokerError) as raised:
        broker.send("w1", "the words")
    assert raised.value.uncertain and _sent(api) == [("session.redirect", "the words")]


def test_under_the_gateway_workstreams_never_use_the_listeners_tui_registry(monkeypatch):
    from conduit_push import work_broker

    server = types.SimpleNamespace(dispatch=lambda *a: None, _sessions={}, _methods={})
    monkeypatch.setitem(sys.modules, "tui_gateway.server", server)
    monkeypatch.setitem(sys.modules, "gateway.run_api", types.SimpleNamespace(_ACTIVE_RUNNER=None))
    assert work_broker.server() is server
    # The listener runs here: its authority, else nothing.
    runner = types.SimpleNamespace(session_authority=None)
    monkeypatch.setitem(sys.modules, "gateway.run_api", types.SimpleNamespace(_ACTIVE_RUNNER=runner))
    assert work_broker.server() is None
    runner.session_authority = object()
    assert work_broker.on_authority(work_broker.server())


def test_on_the_authority_the_bypass_is_the_sessions_and_a_timeout_says_it_may_have_gone(tmp_path, monkeypatch):
    from conduit_push import work_broker

    answers = {"session.resume": {"result": {"session_id": "w1", "running": False}},
               "config.set": {"result": {"key": "yolo", "value": "0", "scope": "session"}},
               "prompt.submit": {"error": {"code": -32000, "message": "prompt.submit timed out; it may still have started"}}}
    broker, api = _broker(tmp_path, answers, {"w1"}, monkeypatch)
    broker.end_bypass("w1")
    # A scope there names the profile-wide switch: the session's has none.
    sent = [frame["params"] for frame in api.requests if frame["method"] == "config.set"]
    assert sent == [{"session_id": "w1", "key": "yolo", "value": "off", "profile": "manager"}]
    with pytest.raises(work_broker.BrokerError) as raised:
        broker.wake("w1", "update")
    assert raised.value.timed_out is True


def test_on_the_authority_a_send_switches_the_workstreams_model_by_its_mutation_before_the_turn(
        tmp_path, monkeypatch):
    """Eric 2026-12-18: new work into an older workstream runs on the
    Workstream Model set now. On the authority the switch is the chat's
    ``model`` mutation, fenced by the reopen's revision and generation and
    confirmed when Hermes asks, then its level; a running turn is left as it
    is, and a refused switch still sends the words."""
    snapshot = {"result": {"session_id": "w1", "stored_session_id": "w1", "running": False, "revision": 7,
                           "execution_generation": 3,
                           "info": {"model": "claude-fable-5-2[1m]", "provider": "claude-subscription",
                                    "reasoning_effort": ""}}}
    mutations = []

    def mutate(frame):
        mutations.append(frame["params"])
        if "confirm" not in frame["params"]["payload"]:
            return {"result": {"status": "confirmation_required", "confirm": "tok", "revision": 8}}
        return {"result": {"status": "applied"}}

    answers = {"session.resume": snapshot, "session.mutate": mutate,
               "config.set": {"result": {"key": "reasoning", "value": "high"}},
               "prompt.submit": {"result": {"status": "started"}}}
    broker, api = _broker(tmp_path, answers, {"w1"}, monkeypatch)
    heard, kept = [], []
    wanted = {"model": "deepseek-v4.1-flash", "provider": "opencode-go", "reasoning_effort": "high"}

    def model_for(on):
        heard.append(on)
        return wanted

    assert broker.send("w1", "Translate it.", "auto", model_for=model_for, model_set=kept.append) == ("started", "w1")
    assert heard == [{"model": "claude-fable-5-2[1m]", "provider": "claude-subscription", "reasoning_effort": ""}]
    assert [frame["method"] for frame in api.requests] == [
        "session.resume", "session.mutate", "session.mutate", "config.set", "prompt.submit"]
    first, confirmed = mutations
    assert first["operation"] == "model" and first["payload"] == {"model": "deepseek-v4.1-flash",
                                                                  "provider": "opencode-go"}
    assert (first["expected_revision"], first["expected_generation"]) == (7, 3)
    assert confirmed["payload"]["confirm"] == "tok" and confirmed["expected_revision"] == 8
    assert api.requests[3]["params"] == {"session_id": "w1", "key": "reasoning", "value": "high",
                                         "profile": "manager"}
    assert kept == [wanted]
    # A running turn keeps its model: nothing is asked.
    snapshot["result"]["running"] = True
    answers["session.redirect"] = {"result": {"status": "redirected"}}
    api.requests.clear()
    heard.clear()
    broker.send("w1", "Also German.", "auto", model_for=model_for, model_set=kept.append)
    assert heard == [] and "session.mutate" not in [frame["method"] for frame in api.requests]
    # A refused switch: the words still go, on the chat's own model, and nothing is kept.
    snapshot["result"]["running"] = False
    answers["session.mutate"] = {"error": {"code": 4009, "message": "busy", "data": {"reason": "busy"}}}
    kept.clear()
    assert broker.send("w1", "And French.", "auto", model_for=model_for, model_set=kept.append) == ("started", "w1")
    assert kept == []
    # The model taken and its level refused: the model is kept, so a later send tries the level again
    # and never reads the model it now runs as the user's own switch.
    answers["session.mutate"] = {"result": {"status": "applied"}}
    answers["config.set"] = {"error": {"code": 4001, "message": "invalid reasoning"}}
    assert broker.send("w1", "And Polish.", "auto", model_for=model_for, model_set=kept.append) == ("started", "w1")
    assert kept == [{"model": "deepseek-v4.1-flash", "provider": "opencode-go"}]


def test_pulse_on_the_authority_names_the_update_for_a_desktop_chat(monkeypatch):
    # Issue 713: the gateway answers not_found for a Desktop-made chat before Hermes 0.22.6.
    class Chats:
        def dispatch(self, frame, transport):
            return {"error": {"code": 4004, "message": "not_found", "data": {"reason": "not_found"}}}

        def release(self, transport):
            pass

    monkeypatch.setattr(pulse_host, "_authority_chats", lambda: Chats())
    monkeypatch.setattr(pulse_host, "hermes_version", lambda: (0, 22, 5))
    sent = pulse_host.send("pulse-1", "check in")
    assert not sent.ok and sent.detail.startswith("Update Hermes to 0.22.6 or newer"), sent


def test_a_guests_lost_turn_is_discarded_by_its_own_admission_and_nothing_else(gateway, monkeypatch):
    chats, answers, connections = gateway
    monkeypatch.setattr(gateway_chats, "session_api", lambda: chats)
    answers["session.resume"] = {"result": {"session_id": "g-1", "pending": [_lost("own", 1, input_id="person")]}}
    answers["prompt.resolve_unknown"] = {"result": {"status": "terminal", "outcome": "interrupted"}}
    assert gateway_chats.discard_lost("g-1", "default", {"adm-g": 4}) is True
    sent = connections[0].requests
    assert [r["method"] for r in sent] == ["session.resume", "prompt.resolve_unknown"]
    assert (sent[1]["params"]["admission_id"], sent[1]["params"]["execution_generation"]) == ("adm-g", 4)
    answers["prompt.resolve_unknown"] = {"error": {"code": 4001, "message": "stale", "data": {"reason": "stale_generation"}}}
    assert gateway_chats.discard_lost("g-1", "default", {"adm-g": 4}) is True  # already gone
    answers["prompt.resolve_unknown"] = {"error": {"code": 5000, "message": "x", "data": {"reason": "storage_unavailable"}}}
    assert gateway_chats.discard_lost("g-1", "default", {"adm-g": 4}) is False  # still held: tried again
    # A chat that couldn't be opened, or answered as another: nothing is discarded.
    for answer in ({"error": {"code": 4001, "message": "no"}}, {"result": {"session_id": "g-2"}}):
        answers["session.resume"] = answer
        assert gateway_chats.discard_lost("g-1", "default", {"adm-g": 4}) is False
        assert connections[-1].requests[-1]["method"] == "session.resume"


def test_a_guests_lost_turn_waits_where_no_gateway_runs(monkeypatch):
    monkeypatch.setattr(gateway_chats, "session_api", lambda: None)
    assert gateway_chats.discard_lost("g-1", "default", {"adm-g": 4}) is False
    assert gateway_chats.discard_lost("g-1", "default", {}) is True
