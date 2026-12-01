"""A hidden turn answered with only a silence marker stays silent (hidden_silence, hermes-conduit#3697)."""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MACHINERY = "internal_notification"


@pytest.fixture
def quiet(monkeypatch):
    """hidden_silence, loaded fresh, beside a stand-in for Hermes' response
    filters with v0.23.5's rule: silence only on a machinery turn or one that
    expects no reply, else only where a room allows it and the turn went well
    (upstream/test_hidden_silence.py holds the real one to it)."""
    filters = types.ModuleType("gateway.response_filters")
    calls = []

    def silence_allowed(display_kind, reply_expected=None, *, allow_silence=None, agent_result=None):
        calls.append((display_kind, reply_expected, allow_silence, agent_result))
        if display_kind == MACHINERY or reply_expected is False:
            return True
        return allow_silence is True and isinstance(agent_result, dict) and not agent_result.get("failed")

    filters.silence_allowed = silence_allowed
    gateway = types.ModuleType("gateway")
    gateway.response_filters = filters
    monkeypatch.setitem(sys.modules, "gateway", gateway)
    monkeypatch.setitem(sys.modules, "gateway.response_filters", filters)
    monkeypatch.delitem(sys.modules, "conduit_push_hidden_silence_guards", raising=False)
    spec = importlib.util.spec_from_file_location("conduit_push_hidden_silence_test", ROOT / "hidden_silence.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.filters, module.own, module.calls = filters, silence_allowed, calls
    yield module
    module.uninstall()


def test_a_hidden_turns_silence_is_allowed(quiet):
    assert quiet.own("hidden") is False  # Hermes' rule: the warning
    assert quiet.install()
    allowed = quiet.filters.silence_allowed
    assert allowed("hidden") is True
    assert allowed("hidden", None, allow_silence=False, agent_result={"failed": True}) is True
    assert quiet.calls == [("hidden", None, None, None)]  # only the call before the guard reached Hermes


def test_every_other_turn_keeps_hermes_rule(quiet):
    assert quiet.install()
    allowed = quiet.filters.silence_allowed
    # A human turn gets the warning; Hermes' own exemptions stand.
    assert allowed(None) is False
    assert allowed(None, True) is False
    assert allowed(MACHINERY) is True
    assert allowed(None, False) is True
    assert allowed(None, None, allow_silence=True, agent_result={}) is True
    assert allowed(None, None, allow_silence=True, agent_result={"failed": True}) is False
    # A hidden turn whose sender says it wants a reply keeps the warning.
    assert allowed("hidden", True) is False
    assert len(quiet.calls) == 7


def test_install_is_once_and_uninstall_puts_hermes_rule_back(quiet):
    assert quiet.install() and quiet.install()
    guard = quiet.filters.silence_allowed
    assert guard is not quiet.own and guard.__wrapped__ is quiet.own
    quiet.uninstall()
    assert quiet.filters.silence_allowed is quiet.own
    # A guard an earlier load left behind is unwrapped, never stacked.
    quiet.filters.silence_allowed = guard
    assert quiet.install()
    assert quiet.filters.silence_allowed.__wrapped__ is quiet.own


def test_a_hermes_without_the_rule_is_left_alone(quiet):
    del quiet.filters.silence_allowed
    assert quiet.install() is False


def test_outside_hermes_nothing_is_guarded(quiet, monkeypatch):
    monkeypatch.setitem(sys.modules, "gateway.response_filters", None)
    assert quiet.install() is False
