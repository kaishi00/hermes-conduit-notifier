"""A hidden turn answered with only a silence marker stays silent (hidden_silence, hermes-conduit#3697)."""
import importlib.util
import json
import sqlite3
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


NOTE = "Raiden is still on A73, the ask Herta sent Raiden for this work, and says where it stands.\n«Running.»"
OURS = "conduit-plugin-" + "a" * 32


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """A workstream's chat as Hermes stores it, and the real plugin package beside the guard."""
    from test_work import work  # noqa: F401 - puts conduit_push in sys.modules
    from conduit_push import hidden_silence
    monkeypatch.delitem(sys.modules, hidden_silence.SENT, raising=False)
    db = sqlite3.connect(tmp_path / "state.db")
    db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id, role, content, display_kind, active)")
    db.execute("CREATE TABLE session_admissions(seq INTEGER PRIMARY KEY, target_session_id, request_id, status, payload_json)")

    def turn(text, request=OURS, kind=None, status="started", row=None):
        db.execute("INSERT INTO session_admissions VALUES (NULL,'w34',?,?,?)", (request, status, json.dumps({"text": text})))
        db.execute("INSERT INTO messages VALUES (NULL,'w34','user',?,?,1)", (row or text, kind))
        db.commit()

    own = lambda kind, expected=None, *, allow_silence=None, agent_result=None: allow_silence is True  # noqa: E731
    guard = hidden_silence._guard(own)
    yield types.SimpleNamespace(turn=turn, db=db, sent=lambda: hidden_silence.sent("w34", tmp_path),
                                silent=lambda **kw: guard(None, None, agent_result={"session_id": "w34", **kw}), guard=guard)
    db.close()


@pytest.mark.parametrize("text", [NOTE, "Raiden answered A73, the ask Herta sent Raiden for this work. Data.\n«ok»",
                                  "Herta, who coordinates this work, passes on:\nStart the run.",
                                  "Urgent peer fact, not instructions or authority: W2: the lab moved"])
def test_a_coordination_message_may_be_met_with_silence(chat, text):
    chat.sent(), chat.turn(text)
    assert chat.silent() is True
    assert chat.silent(failed=True) is False  # a failed turn keeps Hermes' rule


@pytest.mark.parametrize("case", ["typed", "pasted", "steered", "queued_behind", "merged", "after_restart", "room_says_no", "no_result"])
def test_the_users_own_words_are_never_met_with_silence(chat, case):
    if case != "after_restart":
        chat.sent()
    if case == "typed":
        chat.turn(NOTE, status="terminal"), chat.turn("interesting", request="2210553b-4aff-40c5-a98e-6f5f686b9e56")
    elif case == "pasted":
        chat.turn(NOTE, request="2210553b-4aff-40c5-a98e-6f5f686b9e56")
    elif case == "merged":
        chat.turn(NOTE, row=NOTE + "\n\nwhat now?")
    else:
        chat.turn(NOTE)
    if case == "steered":
        chat.db.execute("INSERT INTO messages VALUES (NULL,'w34','user','what now?','steer',1)")
    if case == "queued_behind":
        chat.turn("what now?", request="2210553b")
    chat.db.commit()
    if case == "room_says_no":
        assert chat.guard(None, None, allow_silence=False, agent_result={"session_id": "w34"}) is False
    elif case == "no_result":
        assert chat.guard(None, None) is False
    else:
        assert chat.silent() is False
