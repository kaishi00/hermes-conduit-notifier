"""One slow summary no longer takes a chat's helper models away (helper_holds)."""
import functools
import importlib.util
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEADLINE_ERR = TimeoutError("Auxiliary streamed call timed out at the host compression deadline after 0s "
                            "(the caller already stopped waiting)")
HERMES_SAYS = ("⚠ No auxiliary LLM provider configured: Hermes has no helper model for summarising long chats, "
               "so older messages will be cut without a summary. Run `hermes setup` to add one.")
# Hermes' check and the function it warns through, each reached by name in the module that defines them.
CHECK_SOURCE = """
def _emit_feasibility_notice(agent, msg):
    warned.append(msg)


def check_compression_model_feasibility(agent, msg):
    _emit_feasibility_notice(agent, msg)
"""


@pytest.fixture(params=["one module", "moved"])
def holds(monkeypatch, request):
    """helper_holds, loaded fresh, beside stand-ins for Hermes' auxiliary
    client (its hold table and quarantine) and compression module
    (upstream/test_helper_holds.py holds the real ones to it). The check is
    defined in the compression module (up to v1.1.1), or in one that module
    imports it from (the 2026-12-26 canary, notifier#2042)."""
    client = types.ModuleType("agent.auxiliary_client")
    client._aux_unhealthy_until = {}
    client.deadline = None
    client._current_aux_stream_deadline = lambda: client.deadline
    held = []

    def quarantine(task, fb_label, fb_provider, fb_err, *, base_url="", tag="", reason=None, model=None):
        held.append((fb_provider, reason))
        client._aux_unhealthy_until[("home", fb_provider)] = time.time() + 600

    client._quarantine_fallback_candidate = quarantine
    compression = types.ModuleType("agent.conversation_compression")
    warned = []
    home = compression
    if request.param == "moved":
        home = types.ModuleType("agent.compaction.conversation_compression_feasibility")
    home.warned = warned
    exec(CHECK_SOURCE, vars(home))
    compression._emit_feasibility_notice = home._emit_feasibility_notice
    compression.check_compression_model_feasibility = home.check_compression_model_feasibility
    monkeypatch.setitem(sys.modules, home.__name__, home)
    agent = types.ModuleType("agent")
    agent.auxiliary_client, agent.conversation_compression = client, compression
    constants = types.ModuleType("hermes_constants")
    constants.hermes_home_key = lambda: "home"
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.auxiliary_client", client)
    monkeypatch.setitem(sys.modules, "agent.conversation_compression", compression)
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    spec = importlib.util.spec_from_file_location("conduit_push_helper_holds_test", ROOT / "helper_holds.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.client, module.compression, module.held, module.warned = client, compression, held, warned
    module.home, module.check = home, compression.check_compression_model_feasibility
    yield module
    module.uninstall()


def _quarantine(holds, err, reason="request timed out"):
    holds.client._quarantine_fallback_candidate("compression", "stepfun", "stepfun", err, reason=reason)


def test_a_fallback_the_deadline_stopped_isnt_held(holds):
    assert holds.install()
    _quarantine(holds, DEADLINE_ERR)
    assert holds.held == [] and holds.client._aux_unhealthy_until == {}


def test_the_deadline_having_passed_counts_too(holds):
    assert holds.install()
    holds.client.deadline = time.monotonic() - 1
    _quarantine(holds, TimeoutError("Request timed out."))
    assert holds.held == []


def test_anything_else_is_held_as_hermes_holds_it(holds):
    assert holds.install()
    _quarantine(holds, TimeoutError("Request timed out."))
    # A spent deadline with another reason is the provider's own answer (a 402 that came late).
    _quarantine(holds, DEADLINE_ERR, reason="payment error")
    holds.client.deadline = time.monotonic() + 60
    _quarantine(holds, TimeoutError("Request timed out."))
    assert holds.held == [("stepfun", "request timed out"), ("stepfun", "payment error"),
                          ("stepfun", "request timed out")]


def test_the_warning_names_helpers_on_hold(holds):
    assert holds.install()
    until = holds.client._aux_unhealthy_until
    until[("home", "zai")] = time.time() + 290
    until[("home", "custom-endpoint", "https://sk-secret@api.stepfun.ai/step_plan/v1?key=sk-other")] = time.time() + 500
    until[("other-profile", "nous")] = time.time() + 500
    until[("home", "openrouter")] = time.time() - 5
    until[("home", "custom-endpoint", "sk-proj-abc")] = time.time() + 400  # not a host: never shown
    until[("home", "")] = time.time() + 60  # nothing to name: it doesn't set the time either
    holds.check(object(), HERMES_SAYS)
    said = holds.warned[-1]
    assert "(zai, api.stepfun.ai, a custom endpoint)" in said and "the first of them is back in about 5 minutes" in said
    assert "helper models" in said and "are paused" in said
    assert "sk-" not in said and "nous" not in said and "openrouter" not in said and "hermes setup" not in said


def test_hermes_words_stand_when_nothing_is_on_hold_or_for_other_warnings(holds):
    assert holds.install()
    holds.check(object(), HERMES_SAYS)
    holds.client._aux_unhealthy_until[("home", "zai")] = time.time() + 60
    other = "⚠ Configured auxiliary compression provider 'zai' is unavailable, so ..."
    holds.check(object(), other)
    assert holds.warned == [HERMES_SAYS, other]


def test_one_minute_is_singular():
    spec = importlib.util.spec_from_file_location("conduit_push_helper_holds_words", ROOT / "helper_holds.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert "(about 1 more minute)" in module.held_warning(["zai"], 20)
    assert "(a, b, c and 2 more)" in module.held_warning(list("abcde"), 300)
    assert module.held_warning([], 300) == ""
    assert "(a custom endpoint)" in module.held_warning(["a custom endpoint"], 60)


def test_a_hold_table_that_cant_be_read_leaves_hermes_words(holds):
    assert holds.install()

    class Shifting(dict):
        def items(self):
            raise RuntimeError("dictionary changed size during iteration")

    holds.client._aux_unhealthy_until = Shifting()
    holds.check(object(), HERMES_SAYS)
    assert holds.warned == [HERMES_SAYS]


def test_install_is_once_and_uninstall_puts_hermes_own_back(holds):
    own_q = holds.client._quarantine_fallback_candidate
    own_n = holds.home._emit_feasibility_notice
    assert holds.install() and holds.install()
    guard = holds.client._quarantine_fallback_candidate
    assert guard is not own_q and guard.__wrapped__ is own_q
    assert holds.home._emit_feasibility_notice.__wrapped__ is own_n
    holds.uninstall()
    assert holds.client._quarantine_fallback_candidate is own_q
    assert holds.home._emit_feasibility_notice is own_n


def test_a_guard_an_earlier_load_left_is_unwrapped(holds):
    own_q = holds.client._quarantine_fallback_candidate
    assert holds.install()
    holds._installed.clear()  # a reload of the plugin: its guard stays on Hermes
    assert holds.install()
    assert holds.client._quarantine_fallback_candidate.__wrapped__ is own_q


def test_a_reload_doesnt_word_the_warning_twice(holds):
    own_n = holds.home._emit_feasibility_notice
    assert holds.install()
    holds._installed.clear()
    assert holds.install()
    assert holds.home._emit_feasibility_notice.__wrapped__ is own_n
    holds.client._aux_unhealthy_until[("home", "zai")] = time.time() + 290
    holds.check(object(), HERMES_SAYS)
    assert len(holds.warned) == 1 and "(zai)" in holds.warned[0]


def test_a_check_another_plugin_wrapped_is_followed(holds):
    own = holds.check

    @functools.wraps(own)
    def theirs(*args):
        return own(*args)

    holds.compression.check_compression_model_feasibility = theirs
    assert holds.install()
    holds.client._aux_unhealthy_until[("home", "zai")] = time.time() + 290
    theirs(object(), HERMES_SAYS)
    assert "(zai)" in holds.warned[0]


def test_a_hermes_without_the_check_still_loses_no_hold(holds):
    del holds.compression.check_compression_model_feasibility, holds.compression._emit_feasibility_notice
    assert holds.install()
    _quarantine(holds, DEADLINE_ERR)
    assert holds.held == []
