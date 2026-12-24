"""device_asks: an ask waiting on the user's computer tells the phone where to answer it (notifier issue 1748)."""
import importlib.util
import os
import pathlib
import sys
import threading
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg
if "conduit_push.device_asks" in sys.modules:
    asks = sys.modules["conduit_push.device_asks"]
else:
    _spec = importlib.util.spec_from_file_location("conduit_push.device_asks", ROOT / "device_asks.py")
    asks = importlib.util.module_from_spec(_spec)
    sys.modules["conduit_push.device_asks"] = asks
    _spec.loader.exec_module(asks)


class Route:
    """The parts of Hermes' SessionDeviceRoute the wrapper reads."""

    def __init__(self, answer=None, gate=None):
        self.session_id = "sess-1"
        self.authority = types.SimpleNamespace(profile_id="furina")
        self.descriptor = {"hostname": "Agriass-Air", "device_id": "dev-12345678"}
        self.answer = answer if answer is not None else {"grant": "g", "scope": "session"}
        self.gate = gate
        self.calls = []

    def request(self, method, params, *, timeout, cancelled=lambda: False):
        self.calls.append((method, params, timeout))
        if self.gate is not None:
            assert self.gate.wait(5)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def steps(monkeypatch):
    seen = []
    monkeypatch.setattr(asks.live_steps, "step", lambda *a, **k: seen.append(("step",) + a))
    monkeypatch.setattr(asks.live_activity.reporter, "waiting", lambda *a: seen.append(("waiting",) + a))
    monkeypatch.setattr(asks.live_activity.reporter, "_update", lambda *a, **k: seen.append(("update",) + a + (k,)))
    monkeypatch.setattr(asks, "_loads", lambda name: [getattr(asks, name)])
    monkeypatch.setattr(asks.session_titles, "bot_name", lambda: "Furina")
    monkeypatch.setattr(asks.session_titles, "title", lambda key: "Mac cleanup")
    monkeypatch.setattr(asks.push_place, "place", lambda *a, **k: "")
    return seen


def _wrapped(push):
    return asks._build(Route.request, push)


PARAMS = {"device_id": "dev-12345678", "tool": "terminal", "summary": "Run a command: ls ~/Desktop",
          "tool_call_id": "call-9"}


def test_an_ask_the_computer_answers_at_once_never_pushes(steps, monkeypatch):
    monkeypatch.setattr(asks, "NOTICE_AFTER_S", 0.2)
    pushed = []
    route = Route()
    assert _wrapped(pushed.append)(route, "device.authorize", PARAMS, timeout=600) == route.answer
    threading.Event().wait(0.4)
    assert pushed == [] and steps == []
    assert route.calls == [("device.authorize", PARAMS, 600)]


def test_an_ask_left_waiting_pushes_once_naming_the_computer_and_the_action(steps, monkeypatch):
    monkeypatch.setattr(asks, "NOTICE_AFTER_S", 0.05)
    pushed, gate = [], threading.Event()
    route = Route(gate=gate)
    done = threading.Thread(target=lambda: _wrapped(pushed.append)(route, "device.authorize", PARAMS, timeout=600))
    done.start()
    for _ in range(100):
        if pushed:
            break
        threading.Event().wait(0.02)
    assert ("step", "sess-1", "approval") in steps and ("waiting", "sess-1", "approval") in steps
    gate.set()
    done.join(5)
    assert len(pushed) == 1
    event = pushed[0]
    assert event["type"] == "input.needed"
    # The pushed fields ride the event as push_event builds them.
    flat = repr(event)
    assert "Waiting for your Allow on Agriass-Air: Run a command: ls ~/Desktop" in flat
    assert "furina" in flat and "sess-1" in flat
    # Answered: the step goes back to the tool that asked.
    category = asks.live_activity.tool_category("terminal")
    assert steps[-1] == ("step", "sess-1", "tool", category)
    # The phase goes back without counting the tool a second time.
    assert ("update", "sess-1", {"phase": "tool", "tool": category}) in steps


def test_the_computers_refusal_still_reaches_hermes_and_puts_the_step_back(steps, monkeypatch):
    monkeypatch.setattr(asks, "NOTICE_AFTER_S", 0.01)
    gate = threading.Event()
    pushed = []

    class Refused(Exception):
        pass

    def push(event):
        pushed.append(event)
        gate.set()

    # The refusal comes only after the notice went out.
    route = Route(answer=Refused("no"), gate=gate)
    with pytest.raises(Refused):
        _wrapped(push)(route, "device.authorize", PARAMS, timeout=600)
    assert len(pushed) == 1
    assert steps[-1] == ("step", "sess-1", "tool", asks.live_activity.tool_category("terminal"))


def test_other_device_requests_pass_straight_through(steps, monkeypatch):
    monkeypatch.setattr(asks, "NOTICE_AFTER_S", 0.0)
    pushed = []
    route = Route(answer={"output": "x"})
    assert _wrapped(pushed.append)(route, "device.exec", {"grant": "g"}, timeout=5) == {"output": "x"}
    threading.Event().wait(0.1)
    assert pushed == [] and steps == []


def test_a_push_that_fails_leaves_the_ask_waiting_on_the_computer(steps, monkeypatch):
    monkeypatch.setattr(asks, "NOTICE_AFTER_S", 0.01)
    gate = threading.Event()

    def broken(event):
        gate.set()
        raise RuntimeError("relay down")

    route = Route(gate=gate)
    assert _wrapped(broken)(route, "device.authorize", PARAMS, timeout=600) == route.answer


def test_the_line_without_a_summary_or_a_name():
    assert asks.notice_body("", "") == "Waiting for your Allow on your computer."
    assert asks.notice_body("Read /etc/hosts", "") == "Waiting for your Allow on your computer: Read /etc/hosts"


def test_install_wraps_the_route_once_and_hands_it_back(monkeypatch):
    bridge = types.ModuleType("gateway.user_device_bridge")

    class SessionDeviceRoute:
        def request(self, method, params, *, timeout, cancelled=lambda: False):
            return {"own": method}

    own = SessionDeviceRoute.request
    bridge.SessionDeviceRoute = SessionDeviceRoute
    gateway = types.ModuleType("gateway")
    gateway.user_device_bridge = bridge
    monkeypatch.setitem(sys.modules, "gateway", gateway)
    monkeypatch.setitem(sys.modules, "gateway.user_device_bridge", bridge)
    monkeypatch.setattr(asks, "_wrapped_owner", None)
    monkeypatch.setattr(asks, "_wrapped", None)
    assert asks.install(push=lambda event: None) is True
    assert asks.install(push=lambda event: None) is True
    wrapped = vars(SessionDeviceRoute)["request"]
    assert wrapped is not own and wrapped.__wrapped__ is own
    assert SessionDeviceRoute().request("device.exec", {}, timeout=1) == {"own": "device.exec"}
    asks.uninstall()
    assert vars(SessionDeviceRoute)["request"] is own


def test_install_without_a_device_route_is_a_quiet_no(monkeypatch):
    monkeypatch.setitem(sys.modules, "gateway.user_device_bridge", None)
    monkeypatch.setattr(asks, "_wrapped_owner", None)
    assert asks.install() is False


def test_every_loads_copy_hears_the_wait_and_nothing_else_does():
    copy = types.ModuleType("hermes_plugins.conduit_push__home_abc.live_steps")
    copy.step = lambda *args: None
    # The dashboard API's module of the same name has no step: never called (DeepSeek on #1760).
    api = types.ModuleType("hermes_dashboard_plugin_conduit_push.api.live_steps")
    bare = types.ModuleType("hermes_plugins.conduit_push__home_def.live_steps")
    added = (copy, api, bare)
    try:
        for module in added:
            sys.modules[module.__name__] = module
        loads = asks._loads("live_steps")
        assert loads[0] is asks.live_steps and copy in loads and api not in loads and bare not in loads
        assert len(loads) == len({id(m) for m in loads})
    finally:
        for module in added:
            sys.modules.pop(module.__name__, None)


def test_a_broken_step_copy_never_reaches_hermes_answer(steps, monkeypatch):
    monkeypatch.setattr(asks, "NOTICE_AFTER_S", 0.01)
    gate = threading.Event()
    broken = types.SimpleNamespace(step=None, reporter=types.SimpleNamespace())
    monkeypatch.setattr(asks, "_loads", lambda name: [broken])
    route = Route(gate=gate)
    assert _wrapped(lambda event: gate.set())(route, "device.authorize", PARAMS, timeout=600) == route.answer


def test_an_ask_the_phone_can_answer_sets_the_step_without_the_plain_notice(steps, monkeypatch):
    # Conduit for desktop kept a copy for the phone (POST /pc/asks): its own push is the one the user gets.
    monkeypatch.setattr(asks, "NOTICE_AFTER_S", 0.01)
    monkeypatch.setattr(asks, "_phone_answers", lambda call, session: call == "call-9" and session == "sess-1")
    gate = threading.Event()
    pushed = []
    route = Route(gate=gate)
    done = threading.Thread(target=lambda: _wrapped(pushed.append)(route, "device.authorize", PARAMS, timeout=600))
    done.start()
    for _ in range(100):
        if ("step", "sess-1", "approval") in steps:
            break
        threading.Event().wait(0.02)
    gate.set()
    done.join(5)
    assert ("step", "sess-1", "approval") in steps and pushed == []
    assert steps[-1] == ("step", "sess-1", "tool", asks.live_activity.tool_category("terminal"))


def test_phone_answers_reads_the_profiles_present_store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    present = asks.PresentStore(tmp_path)
    present.exchange({"installation_id": "phone-install-1", "features": ["run-asks"], "results": []})
    present.ask_run("Allow?", "ls", session_id="sess-1", pc={"computer": "pc-1", "request": "r-1", "call": "call-9"})
    assert asks._phone_answers("call-9", "sess-1") and not asks._phone_answers("call-8") and not asks._phone_answers("")
    assert not asks._phone_answers("call-9", "sess-2"), "another chat's copy"
    # Answered or taken back: a new ask reusing the id gets its notice.
    present.withdraw_pc(present.ask_run("Allow?", "ls", session_id="sess-3",
                                        pc={"computer": "pc-1", "request": "r-2", "call": "call-7"})["id"])
    assert not asks._phone_answers("call-7", "sess-3")
