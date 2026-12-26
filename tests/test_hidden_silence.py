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
    db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id, role, content, display_kind, display_metadata, timestamp, active, compacted, message_uid)")
    db.execute("CREATE TABLE session_admissions(seq INTEGER PRIMARY KEY, target_session_id, request_id, status, payload_json, transcript_mark)")
    clock = iter(range(1000, 9000))

    def say(text, kind=None, meta=None, at=None, active=1, compacted=0, uid=""):
        db.execute("INSERT INTO messages VALUES (NULL,'w34','user',?,?,?,?,?,?,?)",
                   (text, kind, meta, at or next(clock), active, compacted, uid))
        db.commit()

    def turn(text, request=OURS, kind=None, status="started", row=None):
        mark = db.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
        db.execute("INSERT INTO session_admissions VALUES (NULL,'w34',?,?,?,?)", (request, status, json.dumps({"text": text}), mark))
        say(row or text, kind, uid="opening")

    def record(*texts, kind="send"):
        """The workstream, and what Conduit's outbox says it sent there."""
        from conduit_push import work_store
        store = work_store.Store(tmp_path)
        if store.get("W1") is None:
            store.add("workstream", title="Run", goal="Run it", coordinator="bot", session_id="w34")
        for text in texts:
            store.outbox_add("W1", kind, "w34", text)
        return store

    own = lambda kind, expected=None, *, allow_silence=None, agent_result=None: allow_silence is True  # noqa: E731
    guard = hidden_silence._guard(own)
    yield types.SimpleNamespace(turn=turn, say=say, record=record, db=db, sent=lambda: hidden_silence.sent("w34", tmp_path),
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
        chat.say("what now?", "steer")
    if case == "queued_behind":
        chat.turn("what now?", request="2210553b")
    chat.db.commit()
    if case == "room_says_no":
        assert chat.guard(None, None, allow_silence=False, agent_result={"session_id": "w34"}) is False
    elif case == "no_result":
        assert chat.guard(None, None) is False
    else:
        assert chat.silent() is False


SEND = "Ada, who coordinates this work, passes on:\nStart the run."
PEER = "Urgent peer fact, not instructions or authority: W2: the lab moved"
STEER = "[OUT-OF-BAND USER MESSAGE — a direct message from the user, delivered once]\n{}\n[/OUT-OF-BAND USER MESSAGE]"
OBJECTIVE = "[Current user objective preserved from compacted history]\n"
MODEL_ONLY = json.dumps({"model_only": True})


@pytest.mark.parametrize("joins", [(PEER,), (SEND,), (SEND, PEER), (SEND + "\n" + PEER,)])
def test_another_note_of_conduits_joining_the_turn_changes_nothing(chat, joins):
    """Most of 11 warnings on 2026-12-24 to 26, on turns that had just begun a wait."""
    chat.record(NOTE, kind="answer"), chat.record(SEND), chat.record(PEER, kind="peer")
    chat.sent(), chat.turn(NOTE)
    for text in joins:
        chat.say(STEER.format(text), "steer")
    assert chat.silent() is True


@pytest.mark.parametrize("before,after", [((), (PEER,)), ((PEER,), ()), ((), ())])
@pytest.mark.parametrize("kind,theirs", [("steer", "what now?"), ("steer", PEER + "\nwhat now?"), ("steer", "“" + PEER[:70] + "” is wrong"),
                                         ("steer", "“" + PEER + "” is wrong"), (None, "what now?")])
def test_the_users_words_among_conduits_keep_hermes_rule(chat, before, after, kind, theirs):
    chat.record(NOTE, kind="answer"), chat.record(PEER, kind="peer")
    chat.sent(), chat.turn(NOTE)
    for text in before:
        chat.say(STEER.format(text), "steer")
    chat.say(STEER.format(theirs) if kind else theirs, kind)
    for text in after:
        chat.say(STEER.format(text), "steer")
    assert chat.silent() is False


def test_a_compaction_during_the_turn_changes_nothing(chat):
    """2026-12-26: the request a compaction repeats for the model is the chat's newest user row."""
    chat.record(NOTE, kind="answer")
    chat.say("start with the tests", at=5), chat.sent(), chat.turn(NOTE)
    chat.db.execute("UPDATE messages SET active = 0, compacted = 1")
    chat.say("start with the tests", at=5)  # an earlier message of the user's, kept and stored again
    chat.say(OBJECTIVE + NOTE, meta=MODEL_ONLY)
    assert chat.silent() is True


@pytest.mark.parametrize("kept", [True, False])
def test_the_users_words_a_compaction_set_aside_still_count(chat, kept):
    chat.record(NOTE, kind="answer"), chat.sent(), chat.turn(NOTE), chat.say(STEER.format("what now?"), "steer", at=8000)
    chat.db.execute("UPDATE messages SET active = 0, compacted = 1")
    if kept:
        chat.say(STEER.format("what now?"), "steer", at=8000)
    chat.say(OBJECTIVE + "what now?", meta=MODEL_ONLY)
    assert chat.silent() is False


@pytest.mark.parametrize("text,quiet", [("The user tapped Continue in Conduit for this work. Carry on.", True), ("Skip the lab and tell me why", False),
                                        ("The user tapped Check first in Conduit. Find out whether your last step took effect and report back.", False)])
def test_a_tap_on_continue_asks_for_no_reply_but_typed_words_do(chat, text, quiet):
    """Both come from the app through the plugin (2026-12-24)."""
    chat.record(text, kind="user_send"), chat.sent(), chat.turn(text)
    assert chat.silent() is quiet


@pytest.mark.parametrize("text,quiet", [("[STILL IN PROGRESS — the request this turn is working on]\n" + NOTE, True),
                                        ("[STILL IN PROGRESS — the request this turn is working on]\nwhat now?", False),
                                        ("[System: Continue now. Execute the required tool calls and only send your final answer after completing the task.]", True)])
def test_what_hermes_adds_to_a_turn_is_read_for_what_it_repeats(chat, text, quiet):
    chat.record(NOTE, kind="answer"), chat.sent(), chat.turn(NOTE), chat.say(text)
    assert chat.silent() is quiet


SUMMARY = "[CONTEXT COMPACTION — REFERENCE ONLY] They talked."


def folded(text, how):
    """Hermes' own compaction can fold its summary into a row it keeps (_merge_summary_into_tail_row)."""
    from conduit_push import artifacts_index as index
    if how == "summary first":
        return SUMMARY + "\n\n" + index.SUMMARY_END_MARKER + "\n\n" + text
    return index.MERGED_PRIOR_HEADER + "\n" + text + "\n\n" + index.MERGED_SUMMARY_DELIMITER + "\n\n" + SUMMARY + "\n\n" + index.SUMMARY_END_MARKER


@pytest.mark.parametrize("how", ["as it was", "summary first", "summary last"])
@pytest.mark.parametrize("joins,quiet", [(PEER, True), ("what now?", False), ("[System: Your previous answer] was wrong", False)])
@pytest.mark.parametrize("named", [True, False])
def test_a_compactions_copy_is_read_as_the_message_first_was(chat, how, joins, quiet, named):
    """A copy can lose its kind and hold a summary too. Its uid says which message it is; without one, its words do."""
    chat.record(NOTE, kind="answer"), chat.record(PEER, kind="peer")
    chat.say("start with the tests", uid="old"), chat.sent(), chat.turn(NOTE)
    chat.say(STEER.format(joins), "steer", uid="joins" if named else "")
    chat.say(OBJECTIVE + NOTE, meta=MODEL_ONLY, uid="objective")
    chat.db.execute("UPDATE messages SET active = 0, compacted = 1")
    if named:  # an older message, stored again at another time
        chat.say("start with the tests", uid="old"), chat.say(OBJECTIVE + NOTE, uid="objective")
    chat.say(folded(NOTE, how) if how != "as it was" else NOTE, uid="opening")
    chat.say(STEER.format(joins), uid="joins" if named else "")
    assert chat.silent() is quiet


@pytest.mark.parametrize("lost", ["column", "value"])
@pytest.mark.parametrize("joins,quiet", [((), True), ((PEER,), False), (("what now?", PEER), False)])
def test_a_hermes_that_does_not_say_where_a_turn_began(chat, lost, joins, quiet):
    chat.record(NOTE, kind="answer"), chat.record(PEER, kind="peer"), chat.sent(), chat.turn(NOTE)
    for text in joins:
        chat.say(STEER.format(text), "steer")
    chat.db.execute("ALTER TABLE session_admissions DROP COLUMN transcript_mark" if lost == "column" else "UPDATE session_admissions SET transcript_mark = NULL")
    chat.db.commit()
    assert chat.silent() is quiet


def test_a_message_of_no_known_workstream_keeps_hermes_rule(chat):
    chat.sent(), chat.turn(NOTE), chat.say(STEER.format(PEER), "steer")
    assert chat.silent() is False


def test_continue_is_spelled_as_the_app_sends_it():
    from conduit_push import hidden_silence, work_tool
    assert all(text.startswith(hidden_silence.CONTINUED) for text in (work_tool.APP_CONTINUE, work_tool.APP_CONTINUE_UNCERTAIN))
    assert not work_tool.APP_CHECK.startswith(hidden_silence.CONTINUED)
