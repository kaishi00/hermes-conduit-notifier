"""An open chat's self-improvement updates follow the setting as it is now."""
import importlib
import importlib.util
import sys
import threading
import types
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load(name="conduit_review_notices"):
    spec = importlib.util.spec_from_file_location(name, ROOT / "review_notices.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Agent:
    def __init__(self, mode):
        # What Hermes put on the agent when the chat opened.
        self.memory_notifications = mode


@pytest.fixture
def hermes(monkeypatch, tmp_path):
    """Hermes' background review, the dashboard's session registry and its
    config reader, as far as the plugin touches them."""
    seen = []
    background_review = types.ModuleType("agent.background_review")

    read, finished = [], []

    def _run_review_in_thread(agent, messages_snapshot, prompt, task_cfg=None, review_run=None, **kwargs):
        seen.append(agent.memory_notifications)
        read.append(messages_snapshot)

    background_review._run_review_in_thread = _run_review_in_thread
    background_review.finish_background_review_run = lambda agent, review_run: finished.append(review_run)
    agent_package = types.ModuleType("agent")
    agent_package.background_review = background_review
    monkeypatch.setitem(sys.modules, "agent", agent_package)
    monkeypatch.setitem(sys.modules, "agent.background_review", background_review)

    launch = tmp_path / "launch"
    launch.mkdir()
    server = types.ModuleType("tui_gateway.server")
    server._sessions, server._sessions_lock, server._hermes_home = {}, threading.RLock(), launch
    monkeypatch.setitem(sys.modules, "tui_gateway.server", server)

    config_effective = types.ModuleType("hermes_cli.config_effective")

    def load_user_config_effective(path):
        path = Path(path)
        return (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}

    config_effective.load_user_config_effective = load_user_config_effective
    monkeypatch.setitem(sys.modules, "hermes_cli.config_effective", config_effective)
    monkeypatch.delitem(sys.modules, "conduit_push_review_notice_wrappers", raising=False)

    module = _load()
    assert module.install()
    yield types.SimpleNamespace(module=module, review=background_review, server=server, launch=launch, seen=seen,
                                read=read, finished=finished)
    module.uninstall()


def _write(home, text):
    Path(home, "config.yaml").write_text(text)


def _run(hermes, agent):
    # Hermes resolves the function off the module when the review thread starts.
    hermes.review._run_review_in_thread(agent, [], "prompt", task_cfg={}, review_run=None)


def test_open_chat_reads_the_setting_as_it_is_now(hermes):
    agent = Agent("on")
    hermes.server._sessions["sid"] = {"agent": agent, "profile_home": None}
    _write(hermes.launch, "display:\n  memory_notifications: off\n")
    _run(hermes, agent)
    assert hermes.seen == ["off"]
    _write(hermes.launch, "display:\n  memory_notifications: verbose\n")
    _run(hermes, agent)
    assert hermes.seen == ["off", "verbose"]


def test_reads_the_chats_own_profile(hermes, tmp_path):
    profile = tmp_path / "work"
    profile.mkdir()
    _write(hermes.launch, "display:\n  memory_notifications: on\n")
    _write(profile, "display:\n  memory_notifications: 'off'\n")
    agent = Agent("on")
    hermes.server._sessions["sid"] = {"agent": agent, "profile_home": str(profile)}
    _run(hermes, agent)
    assert hermes.seen == ["off"]


@pytest.mark.parametrize("text, expected", [
    ("display:\n  memory_notifications: false\n", "off"),
    ("display:\n  memory_notifications: true\n", "on"),
    ("display:\n  memory_notifications: default\n", "default"),
    ("display: {}\n", "on"),
    ("display:\n", "on"),
    ("", "on"),
])
def test_reads_it_the_way_hermes_does(hermes, text, expected):
    agent = Agent("off")
    hermes.server._sessions["sid"] = {"agent": agent, "profile_home": None}
    _write(hermes.launch, text)
    _run(hermes, agent)
    assert hermes.seen == [expected]


def test_bot_chat_reads_it_too(hermes):
    # Bot Chat is a dashboard session that follows its profile's config.
    agent = Agent("on")
    hermes.server._sessions["bot"] = {"agent": agent, "profile_home": None, "follow_profile_config": True}
    _write(hermes.launch, "display:\n  memory_notifications: off\n")
    _run(hermes, agent)
    assert hermes.seen == ["off"]


def test_other_agents_keep_their_own(hermes):
    # A messaging platform's agent, which Hermes sets every turn.
    _write(hermes.launch, "display:\n  memory_notifications: off\n")
    agent = Agent("verbose")
    _run(hermes, agent)
    assert hermes.seen == ["verbose"]


def test_an_unreadable_config_keeps_the_review_going(hermes, monkeypatch, caplog):
    def broken(path):
        raise OSError("unreadable")

    monkeypatch.setattr(sys.modules["hermes_cli.config_effective"], "load_user_config_effective", broken)
    agent = Agent("on")
    hermes.server._sessions["sid"] = {"agent": agent, "profile_home": None}
    with caplog.at_level("DEBUG"):
        _run(hermes, agent)
        _run(hermes, agent)
    assert hermes.seen == ["on", "on"]
    # Warned once, not on every review.
    assert [r.levelname for r in caplog.records if "self-improvement" in r.getMessage()] == ["WARNING", "DEBUG"]


def test_no_dashboard_in_this_process(hermes, monkeypatch):
    monkeypatch.delitem(sys.modules, "tui_gateway.server")
    agent = Agent("on")
    _run(hermes, agent)
    assert hermes.seen == ["on"]


def test_installs_once_and_puts_hermes_own_back(hermes):
    wrapper = hermes.review._run_review_in_thread
    assert hermes.module.install()
    assert hermes.review._run_review_in_thread is wrapper
    # A second load of the plugin wraps Hermes' own, not the first load's wrapper.
    second = _load("conduit_review_notices_second")
    hermes.module.uninstall()
    own = hermes.review._run_review_in_thread
    assert not getattr(own, "__conduit_review_notices__", False)
    hermes.review._run_review_in_thread = wrapper
    assert second.install()
    assert second._wrapped[0] is own
    second.uninstall()
    assert hermes.review._run_review_in_thread is own


def test_a_later_load_hands_back_to_the_earlier_one(hermes):
    # notifier#1175: a gateway serving several profiles loads the plugin once for each.
    earlier = hermes.review._run_review_in_thread
    second = _load("conduit_review_notices_second")
    assert second.install()
    assert hermes.review._run_review_in_thread is not earlier
    second.uninstall()
    assert hermes.review._run_review_in_thread is earlier, "the earlier load keeps reading the live setting"
    _write(hermes.launch, "display:\n  memory_notifications: off\n")
    agent = Agent("on")
    hermes.server._sessions["chat"] = {"agent": agent}
    _run(hermes, agent)
    assert hermes.seen == ["off"]


def test_an_earlier_load_that_goes_first_leaves_the_later_one_on_duty(hermes):
    second = _load("conduit_review_notices_second")
    second.install()
    later = hermes.review._run_review_in_thread
    hermes.module.uninstall()
    assert hermes.review._run_review_in_thread is later
    second.uninstall()
    assert not getattr(hermes.review._run_review_in_thread, "__conduit_review_notices__", False)


def test_a_wrapper_around_a_review_hermes_replaced_isnt_handed_back(hermes):
    # notifier#1175: Hermes replaced its review in place while the earlier load's wrapper stayed listed.
    replaced = lambda agent, *args, **kwargs: None
    hermes.review._run_review_in_thread = replaced
    second = _load("conduit_review_notices_second")
    assert second.install()
    assert hermes.review._run_review_in_thread.__wrapped__ is replaced
    second.uninstall()
    assert hermes.review._run_review_in_thread is replaced, "not the earlier wrapper, which calls the old review"


def test_a_holder_without_its_lock_keeps_the_wrappers_on_duty(hermes):
    holder = sys.modules["conduit_push_review_notice_wrappers"]
    on_duty = list(holder.wrappers)
    del holder.lock
    lock, wrappers = hermes.module._on_duty()
    assert wrappers == on_duty and lock is not None


def test_a_hermes_without_reviews(monkeypatch):
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.background_review", types.ModuleType("agent.background_review"))
    module = _load("conduit_review_notices_none")
    assert not module.install()
    module.uninstall()


class _Sent:
    ok, status, detail = True, "streaming", ""


def _pulse_ask(home):
    """An ask Pulse sent into its chat from the profile at ``home``."""
    if "conduit_push" not in sys.modules:
        package = types.ModuleType("conduit_push")
        package.__path__ = [str(ROOT)]
        sys.modules["conduit_push"] = package
    store = importlib.import_module("conduit_push.pulse_store")
    delivery = importlib.import_module("conduit_push.pulse_delivery")
    attempt = delivery.submit(store.PulseStore(Path(home) / store.DB_NAME), lambda chat_id, body: _Sent(),
                              kind="report", chat_id="sess_pulse",
                              text=lambda tag: f"Pulse report {tag}.\nWhat Pulse remembers: Eric likes short answers.\n")
    return attempt["text"]


def test_a_review_set_off_by_pulse_does_not_run_and_others_skip_pulses_turns(hermes, tmp_path):
    """hermes-conduit#3515: Pulse's briefs aren't copied into USER.md, again each day."""
    home = tmp_path / "profile"
    home.mkdir()
    agent = Agent("on")
    agent.session_id = "sess_pulse"
    hermes.server._sessions["sid"] = {"agent": agent, "profile_home": str(home)}
    ask = _pulse_ask(home)
    pulse = [{"role": "user", "content": ask}, {"role": "assistant", "content": "Three cards."}]
    mine = [{"role": "user", "content": "remind me about the dentist"}, {"role": "assistant", "content": "Done."}]

    hermes.review._run_review_in_thread(agent, mine + pulse, "prompt", task_cfg={}, review_run="run-1")
    assert hermes.read == [] and hermes.finished == ["run-1"]

    hermes.review._run_review_in_thread(agent, pulse + mine, "prompt", task_cfg={}, review_run="run-2")
    assert hermes.read == [mine] and hermes.finished == ["run-1"]

    # /refine runs whatever set it off, without Pulse's turns.
    hermes.review._run_review_in_thread(agent, mine + pulse, "prompt", task_cfg={}, review_run="run-3", explicit=True)
    assert hermes.read == [mine, mine]
