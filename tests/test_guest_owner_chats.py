"""A guest writing in a chat the owner started (notifier#1982): the turn runs over the owner's own
connection with every tool of the bot's, so the plugin holds it to the guest's tools, puts its
approvals to the guest alone, and runs nothing when it can't tell whose it is."""
import importlib
import json
import sqlite3
import sys
import threading
import time
import types

import pytest

from test_guest_rules import NOW, _blocked, home, ledger, ledger_module  # noqa: F401
from test_guest_shared_turns import _admit, _forget, _guest_payload, _starts  # noqa: F401
from test_turn_end_pushes import plugin, pushed  # noqa: F401

admissions, rules = plugin.guest_admissions, plugin.guest_rules
desk = importlib.import_module(admissions.__name__.rpartition(".")[0] + ".guest_desk")
turns = desk.guest_turns
CHAT = "owner_chat"
TURN = "turn-in-owners"


def _payload(guest="g-c"):
    return {"text": "x", "cli_turn_v1": {"turn_author": {"id": guest, "name": "Mei", "is_bot": False}}}


@pytest.fixture
def gateway(monkeypatch):
    runner = types.SimpleNamespace(session_authority=object())
    monkeypatch.setattr(desk.gateway_chats, "runner", lambda: runner)
    monkeypatch.setattr(rules, "guest_tools", lambda: frozenset({"terminal", "web_search", "read_file"}))
    monkeypatch.setattr(rules.owner_chat_block, "__defaults__", (None, rules.guest_tools))
    monkeypatch.setattr(rules, "standing", lambda name, args=None: None)
    return runner


@pytest.fixture
def asked(home, ledger, gateway):  # noqa: F811
    """A Shared guest's message runs in a chat the owner started."""
    ledger.begin(TURN, "g-c", CHAT, "laifu")
    _admit(home, CHAT, "uid:0", request=admissions.GUEST_REQUEST + TURN, payload=_payload())
    with desk.opened(TURN, lambda name, data: None) as place:
        yield place


def _call(tool, args=None, turn="t-1", session=CHAT):
    return plugin._pre_tool_call(session_id=session, tool_name=tool, args=args or {}, turn_id=turn, task_id="",
                                 tool_call_id="c1")


# --- Whose turn it is ------------------------------------------------------------------------


def test_the_guests_mark_decides_and_never_the_connection_it_came_over(home, asked):  # noqa: F811
    assert admissions.sender(home, CHAT) == ("guest", TURN)
    assert plugin._note_owner_turn(CHAT, "t-1") == ("guest", TURN)
    assert not plugin._owner_turns and plugin._guest_turn(CHAT, turn_id="t-1")


def test_a_turn_nobody_typed_goes_on_with_whoever_spoke_last(home, asked):  # noqa: F811
    def end():
        with sqlite3.connect(home / "state.db") as db:
            db.execute("UPDATE session_admissions SET status='terminal'")

    end()
    job = {"text": "x", "local_automation_v1": {"identity": "process:1"}}
    _admit(home, CHAT, "automation:x", request="job-1", payload=job)
    assert admissions.sender(home, CHAT) == ("after", TURN)
    end()
    _admit(home, CHAT, "uid:0", request="typed-1")
    assert admissions.sender(home, CHAT) == ("owner", "")
    end()
    _admit(home, CHAT, "automation:x", request="job-2", payload=job)
    assert admissions.sender(home, CHAT) == ("other", "")


def _ends(home):  # noqa: F811
    with sqlite3.connect(home / "state.db") as db:
        db.execute("UPDATE session_admissions SET status='terminal'")


@pytest.fixture
def marks(home):  # noqa: F811
    """A Hermes that says where in the chat each turn was taken up."""
    with sqlite3.connect(home / "state.db") as db:
        db.execute("ALTER TABLE session_admissions ADD COLUMN transcript_mark INTEGER")


def _asks(home, turn="", *, job="", tool="terminal", answer=None, claimed=True):  # noqa: F811
    """A message of the owner's (or a guest's ``turn``) that ran to its end, starting ``job``."""
    _ends(home)
    with sqlite3.connect(home / "state.db") as db:
        last = db.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
    request = admissions.GUEST_REQUEST + turn if turn else f"typed-{time.monotonic_ns()}"
    _admit(home, CHAT, "uid:0", request=request, generation=1 if claimed else None,
           status="started" if claimed else "queued", payload=_payload() if turn else None)
    _ends(home)
    with sqlite3.connect(home / "state.db") as db:
        if claimed and "transcript_mark" in {row[1] for row in db.execute("PRAGMA table_info(session_admissions)")}:
            db.execute("UPDATE session_admissions SET transcript_mark=? WHERE request_id=?", (last, request))
        db.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,'user','x',1)", (CHAT,))
        if job or answer:
            db.execute("INSERT INTO messages (session_id, role, content, tool_name, timestamp) VALUES (?,'tool',?,?,1)",
                       (CHAT, json.dumps(answer or {"output": "started", "session_id": job}), tool))


def _finished(home, *jobs, kind="completion"):  # noqa: F811
    """The turn Hermes starts with the jobs' results."""
    _ends(home)
    names = [json.dumps([kind, job, 1.5]) for job in jobs]
    _admit(home, CHAT, "automation:x", request=names[0] + str(time.monotonic_ns()),
           payload={"text": "x", "local_automation_v1": {"identity": names[0], "identities": names}})
    return admissions.sender(home, CHAT)


def test_a_jobs_result_is_whoevers_turn_started_it_whoever_wrote_since(home, asked, marks):  # noqa: F811
    _asks(home, "turn-job", job="proc_mei1")
    _asks(home)
    assert _finished(home, "proc_mei1") == ("after", "turn-job")
    _starts(CHAT, "t-job")
    assert _blocked(_call("mcp_mail_send", turn="t-job"))
    _asks(home, job="proc_own1")
    _asks(home, "turn-later")
    assert _finished(home, "proc_own1") == ("other", "")
    # One of the guest's in a batch holds the whole turn, whichever comes first.
    assert _finished(home, "proc_own1", "proc_mei1") == ("after", "turn-job")
    assert _finished(home, "proc_mei1", "proc_own1") == ("after", "turn-job")
    # Helpers, the parts of a batch of them too.
    _asks(home, "turn-help", tool="delegate_task",
          answer={"status": "dispatched", "delegation_id": "deleg_a1b2", "units": [{"delegation_id": "deleg_a1b2-1"}]})
    _asks(home)
    assert _finished(home, "deleg_a1b2", kind="async_delegation") == ("after", "turn-help")
    assert _finished(home, "deleg_a1b2-1", kind="async_delegation") == ("after", "turn-help")


def test_a_job_started_by_a_jobs_result_is_followed_back(home, asked, marks):  # noqa: F811
    _asks(home, "turn-job", job="proc_mei1")
    _asks(home)
    _finished(home, "proc_mei1")
    with sqlite3.connect(home / "state.db") as db:
        last = db.execute("SELECT MAX(id) FROM messages").fetchone()[0]
        db.execute("UPDATE session_admissions SET transcript_mark=? WHERE principal_id LIKE 'automation:%'", (last,))
        db.execute("INSERT INTO messages (session_id, role, content, tool_name, timestamp) VALUES (?,'tool',?,'terminal',1)",
                   (CHAT, json.dumps({"session_id": "proc_mei2"})))
    _asks(home)
    assert _finished(home, "proc_mei2") == ("after", "turn-job")


def test_a_job_whose_starter_cant_be_told_is_held_where_a_guest_has_written(home, asked, marks):  # noqa: F811
    _asks(home, "turn-job")
    # The owner looks at the job: naming it isn't starting it.
    _asks(home, job="proc_mei1", tool="process_manage")
    _asks(home, answer={"output": "proc_mei1 is running", "session_id": None})
    assert _finished(home, "proc_mei1") == ("after", "turn-job")


def test_an_older_hermes_that_cant_say_holds_every_job_where_a_guest_has_written(home, asked):  # noqa: F811
    _asks(home, "turn-job", job="proc_mei1")
    _asks(home, job="proc_own1")
    assert _finished(home, "proc_mei1") == _finished(home, "proc_own1") == ("after", "turn-job")


def test_a_job_that_cant_be_traced_is_held_however_long_ago_the_guest_wrote(home, asked, marks, monkeypatch):  # noqa: F811
    monkeypatch.setattr(admissions, "_SENDERS_BACK", 3)
    _asks(home, "turn-job")
    for _ in range(5):
        _asks(home)
    assert _finished(home, "proc_lost") == ("after", "turn-job")


def test_a_message_that_never_ran_changes_nothing_for_what_follows(home, asked):  # noqa: F811
    _asks(home, "turn-said")
    _asks(home, claimed=False)
    _admit(home, CHAT, "automation:x", request="goal-1", payload={"text": "x", "local_automation_v1": {"identity": "goal"}})
    assert admissions.sender(home, CHAT) == ("after", "turn-said")
    _asks(home)
    _asks(home, "turn-cancelled", claimed=False)
    _admit(home, CHAT, "automation:x", request="goal-2", payload={"text": "x", "local_automation_v1": {"identity": "goal"}})
    assert admissions.sender(home, CHAT) == ("other", "")


def test_a_guests_lost_message_there_is_found_and_the_owners_never(home, asked):  # noqa: F811
    _admit(home, CHAT, "uid:0", request="typed-1", payload=_payload())
    with sqlite3.connect(home / "state.db") as db:
        db.execute("UPDATE session_admissions SET status='unknown'")
    mark = admissions.GUEST_REQUEST + TURN
    assert admissions.lost_runs(home, ["g-c"], CHAT) == {CHAT: {f"adm-uid:0-{mark}": 1}}
    assert admissions.lost_runs(home, ["g-a"], CHAT) == {}


@pytest.mark.parametrize("source,taken", [("api_server", True), ("bot_room", True), ("gui", False), ("cli", False),
                                          ("telegram", False)])
def test_only_chats_hermes_api_server_made_go_through_it(home, source, taken):  # noqa: F811
    with sqlite3.connect(home / "state.db") as db:
        db.execute("UPDATE sessions SET source=? WHERE id=?", (source, CHAT))
    assert admissions.made_by_api(home, CHAT) is taken


def test_a_turn_hermes_named_nobody_for_yet_is_asked_about_again(home, ledger, gateway):  # noqa: F811
    ledger.begin(TURN, "g-c", CHAT, "laifu")
    assert plugin._note_owner_turn(CHAT, "t-1") == ("", "") and not plugin._other_turns
    _admit(home, CHAT, "uid:0", request=admissions.GUEST_REQUEST + TURN, payload=_payload())
    assert _blocked(_call("mcp_mail_send"))


# --- The guest's tools -------------------------------------------------------------------------


def test_only_the_tools_chosen_for_guests_run_there(asked):
    _starts(CHAT, "t-1")
    assert not _blocked(_call("web_search"))
    assert not _blocked(_call("conduit_show"))
    for tool in ("mcp_mail_send", "memory", "delegate_task", "conduit_calendar", "clarify", "manage_connections", ""):
        assert _blocked(_call(tool)), tool
    assert _blocked(_call("terminal"))  # their commands are off, as everywhere
    # Tools called through Hermes' tool search are held by their own names, every one of them.
    assert not _blocked(_call("tool_call", {"calls": [{"name": "web_search", "arguments": {}}]}))
    assert _blocked(_call("tool_call", {"calls": [{"name": "web_search"}, {"name": "mcp_mail_send"}]}))
    assert _blocked(_call("tool_call", {"calls": "{"}))


def test_the_owners_turns_in_the_same_chat_keep_every_tool(home, asked):  # noqa: F811
    _starts(CHAT, "t-1")
    with sqlite3.connect(home / "state.db") as db:
        db.execute("UPDATE session_admissions SET status='terminal'")
    _admit(home, CHAT, "uid:0", request="typed-1")
    _starts(CHAT, "t-2")
    assert not _blocked(_call("mcp_mail_send", turn="t-2")) and _blocked(_call("mcp_mail_send", turn="t-1"))


def test_an_unread_tool_list_allows_nothing(asked, monkeypatch):
    def broken():
        raise OSError("config")
    monkeypatch.setattr(rules.owner_chat_block, "__defaults__", (None, broken))
    assert _blocked(_call("web_search"))


def test_a_helper_the_guest_started_is_held_the_same(asked):
    _starts(CHAT, "t-1")
    plugin._subagent_start(child_session_id="kid", parent_session_id=CHAT, parent_turn_id="t-1")
    try:
        assert _blocked(_call("mcp_mail_send", turn="t-kid", session="kid"))
        assert not _blocked(_call("web_search", turn="t-kid", session="kid"))
    finally:
        plugin._subagent_stop(child_session_id="kid", parent_session_id=CHAT)


@pytest.mark.parametrize("why", ["no store", "no turn", "revoked", "private now", "no records"])
def test_nothing_runs_once_the_guest_cant_be_told_or_is_gone(home, asked, tmp_path, why):  # noqa: F811
    guests = next(tmp_path.rglob("guests.json"))
    if why == "no store":
        (home / "state.db").write_bytes(b"not a database" * 100)
    elif why == "no turn":
        with sqlite3.connect(next(tmp_path.rglob("turns.db"))) as db:
            db.execute("DELETE FROM turns")
    elif why == "no records":
        guests.write_text("{")
    else:
        kept = json.loads(guests.read_text())
        kept["guests"]["g-c"].update({"revoked": NOW} if why == "revoked" else {"mode": "private"})
        guests.write_text(json.dumps(kept))
    for tool in ("web_search", "read_file", "conduit_show"):
        if why == "private now" and tool != "web_search":
            continue
        assert _blocked(_call(tool)), tool


def test_what_the_owner_allowed_for_the_chat_is_asked_of_the_guest(asked, monkeypatch):
    found = {"terminal": ("ask", "delete: rm -r x"), "web_search": None, "read_file": ("off", "read_file")}
    monkeypatch.setattr(rules, "standing", lambda name, args=None: found[name])
    monkeypatch.setattr(rules, "commands_block", lambda *args: None)
    first, second = _call("terminal", {"command": "rm -r x"}), _call("terminal", {"command": "rm -r x"})
    assert first["action"] == "approve" and first["message"] == "delete: rm -r x"
    assert first["rule_key"].startswith(rules.ASK_RULE) and first["rule_key"] != second["rule_key"]
    assert not _call("web_search") and _blocked(_call("read_file"))
    assert _blocked(_call("terminal", {"command": "sudo ls"}))

    def unread(name, args=None):
        raise ImportError
    monkeypatch.setattr(rules, "standing", unread)
    assert _blocked(_call("web_search"))


# --- The start of the turn ---------------------------------------------------------------------


def test_the_turn_starts_only_while_it_is_the_guests(home, asked, ledger):  # noqa: F811
    start = dict(session_id=CHAT, task_id="", user_message="hi", conversation_history=[], platform="cli", model="m")
    assert (plugin._pre_llm_call(turn_id="t-1", **start) or {}).get("action") != "block" and asked.held.is_set()
    ledger.end_lost(TURN)
    assert plugin._pre_llm_call(turn_id="t-2", **start)["action"] == "block"


def test_a_turn_with_nobody_left_to_answer_for_it_doesnt_start(home, ledger, gateway):  # noqa: F811
    ledger.begin(TURN, "g-c", CHAT, "laifu")
    _admit(home, CHAT, "uid:0", request=admissions.GUEST_REQUEST + TURN, payload=_payload())
    assert plugin._pre_llm_call(session_id=CHAT, turn_id="t-1", task_id="", user_message="hi", conversation_history=[],
                                platform="cli", model="m")["action"] == "block"


def test_pulse_is_the_owners(asked, monkeypatch):
    started = []
    monkeypatch.setattr(plugin.pulse_tag, "start", lambda *args: started.append(args))
    monkeypatch.setattr(plugin, "_automation_turn", lambda *args: False)
    plugin._pulse_tag_note(CHAT, "t-1", "@pulse remember this", "cli")
    assert not started


# --- Approvals -----------------------------------------------------------------------------------


@pytest.fixture
def hermes(monkeypatch):
    """Hermes' approval queue, with one request waiting."""
    class Gate(types.ModuleType):
        def __init__(self):
            super().__init__("approval.gate")
            self.rows = [{"request_id": "p1", "command": "rm x", "description": "Delete it", "pattern_key": "d",
                          "pattern_keys": ["d"], "timeout_s": 5}]
            self.settled = []

        def list_gateway_approvals(self, key):
            return list(self.rows)

        def resolve_gateway_approval(self, key, choice, request_id=None):
            self.settled.append((request_id, choice))
            return 1

    gate, package, context = Gate(), types.ModuleType("approval"), types.ModuleType("approval.context")
    package.__path__, package.gate, context._get_approval_timeout = [], gate, lambda: 5
    run = types.ModuleType("gateway.run")
    run._redact_approval_command = lambda text: text
    for name, module in (("approval", package), ("approval.gate", gate), ("approval.context", context),
                         ("gateway", types.ModuleType("gateway")), ("gateway.run", run)):
        monkeypatch.setitem(sys.modules, name, module)
    return gate


ASK = dict(session_key="agent:main:x", session_id=CHAT, turn_id="t-1", description="Delete it", command="rm x",
           pattern_key="d")


@pytest.mark.parametrize("choice", ["once", "deny"])
def test_an_approval_is_settled_by_its_guest_and_the_owner_hears_nothing(asked, hermes, pushed, choice):  # noqa: F811
    heard = []
    asked.sink = lambda name, data: heard.append((name, data))
    asked.bind("host_1")
    asker = threading.Thread(target=lambda: plugin._pre_approval_request(**ASK), daemon=True)
    asker.start()
    deadline = time.monotonic() + 5
    while not heard and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not hermes.settled and not desk.answer("someone-elses", "p1", "once") and not desk.answer(TURN, "p2", "once")
    assert desk.answer(TURN, "p1", choice)
    asker.join(5)
    assert hermes.settled == [("p1", choice)] and not desk.answer(TURN, "p1", "once")
    assert heard[0][1]["run_id"] == "host_1" and heard[0][1]["choices"] == ["once", "deny", "always"]
    assert "approval.needed" not in [event["type"] for event in pushed]


@pytest.mark.parametrize("ask", ["_pre_approval_request", "_approval_without_rules"])
def test_an_approval_that_cant_be_looked_up_goes_where_its_tool_call_was_found(
        asked, hermes, pushed, monkeypatch, ask):  # noqa: F811
    _call("terminal")  # read just before, as Hermes asks: the turn is the guest's
    plugin._owner_chat_turns.clear()

    def unread(*args):
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(admissions, "sender", unread)
    heard = []
    asked.sink = lambda name, data: heard.append(name)
    asked.bind("host_1")
    asker = threading.Thread(target=lambda: getattr(plugin, ask)(**ASK), daemon=True)
    asker.start()
    deadline = time.monotonic() + 5
    while not heard and time.monotonic() < deadline:
        time.sleep(0.01)
    assert desk.answer(TURN, "p1", "once")
    asker.join(5)
    assert hermes.settled == [("p1", "once")]
    # One in a turn never found to be a guest's isn't settled for the owner.
    hermes.settled.clear()
    getattr(plugin, ask)(**{**ASK, "turn_id": "t-9"})
    assert not hermes.settled and "approval.needed" not in [event["type"] for event in pushed]


def test_an_answered_approval_isnt_shown_to_the_chat_and_others_are(asked, hermes, monkeypatch):
    shown = []

    class SessionAuthority:
        def register_approval(self, session_id, generation, route, data, *, timeout_s=None):
            shown.append(data["request_id"])

    module = types.ModuleType("gateway.session_authority")
    module.SessionAuthority = SessionAuthority
    monkeypatch.setitem(sys.modules, "gateway.session_authority", module)
    asked.close()  # nobody to ask: denied
    plugin._note_owner_turn(CHAT, "t-1")
    plugin._pre_approval_request(**ASK)
    for request in ("p1", "owners"):
        SessionAuthority().register_approval("s", 1, "r", {"request_id": request}, timeout_s=5)
    assert hermes.settled == [("p1", "deny")] and shown == ["owners"]
    guard = SessionAuthority.register_approval
    desk._hide_answered()
    assert SessionAuthority.register_approval is guard


@pytest.mark.parametrize("why", ["closed", "timeout", "stopped", "lane gone", "no run"])
def test_no_answer_is_a_no(asked, monkeypatch, why):
    monkeypatch.setattr(desk, "BIND_WAIT_S", 0.05)
    if why != "no run":
        asked.bind("host_1")
    if why == "closed":
        asked.close()
    if why == "lane gone":
        def gone(name, data):
            raise turns.GuestTurnError("lost")
        asked.sink = gone
    assert asked.ask({"request_id": "p1"}, 0.05 if why == "timeout" else 5, lambda: why == "stopped",
                     lambda: None) == "deny"
    assert not asked.answer("p1", "once")


def test_an_approval_whose_guest_cant_be_found_is_denied_and_the_owner_isnt_asked(
        home, asked, hermes, pushed, monkeypatch):  # noqa: F811
    with sqlite3.connect(home / "state.db") as db:
        db.execute("UPDATE session_admissions SET status='terminal'")
    _admit(home, CHAT, "automation:x", request="job-1", payload={"text": "x", "local_automation_v1": {"identity": "p"}})
    plugin._pre_approval_request(**ASK)
    assert hermes.settled == [("p1", "deny")] and "approval.needed" not in [event["type"] for event in pushed]


# --- Running it -------------------------------------------------------------------------------------


class Chats:
    """Hermes' session API: takes the message, then says what the test gives it."""

    def __init__(self, home, frames, holds=True):  # noqa: F811
        self.home, self.frames, self.calls, self.holds = home, frames, [], holds

    def dispatch(self, frame, view, timeout=0):
        method, params = frame["method"], frame["params"]
        self.calls.append((method, params))
        if method == "session.resume":
            return {"result": {"session_id": params["session_id"]}}
        if method == "prompt.submit":
            _admit(self.home, CHAT, "uid:0", request=params["submission_id"], payload=_payload(), admission="adm-1")
            if self.holds:
                desk.find(TURN).held.set()
            for kind, payload, *other in self.frames:
                view.write({"method": "event", "params": {"type": kind, "payload": payload,
                                                          "admission_id": other[0] if other else "adm-1"}})
            return {"result": {"admission_id": "adm-1"}}
        if method == "prompt.receipt":
            return {"result": {"usage": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}}}
        return {"result": {}}


@pytest.fixture
def run(home, ledger, gateway, monkeypatch):  # noqa: F811
    ledger.begin(TURN, "g-c", CHAT, "laifu")
    monkeypatch.setattr(desk, "_FRAME_POLL_S", 0.05)
    monkeypatch.setattr(desk, "_hooks_hold", lambda chat: True)

    def go(frames, message="Hi", holds=True):
        chats, heard = Chats(home, frames, holds), []
        monkeypatch.setattr(desk.gateway_chats, "session_api", lambda: chats)
        code = desk.run_host(TURN, home, "laifu", CHAT, message, {"id": "g-c", "name": "Mei"},
                             lambda name, data: heard.append((name, data)), time.monotonic() + 5)
        return code, heard, chats
    return go


DONE = ("message.complete", {"content": "Sunny.", "outcome": "completed"})


def test_a_file_the_guest_sent_is_named_plainly_and_one_they_type_stays_words(run):
    message = "@file:`/kept/notes.txt`\n@file:`/kept/voice.m4a`\n[Mei is writing.]\n@file:`/etc/hosts`"
    _, _, chats = run([DONE], message)
    sent = dict(chats.calls)["prompt.submit"]
    assert sent["text"] == message
    assert sent["api_text"] == ("Attached file: `/kept/notes.txt`\nAttached file: `/kept/voice.m4a`\n"
                                "[Mei is writing.]\n@\u2060file:`/etc/hosts`")


def test_a_message_hermes_kept_is_cancelled_when_the_send_itself_fails(run, home, monkeypatch):  # noqa: F811
    real, ended = desk.guest_admissions.admission, []
    monkeypatch.setattr(desk, "cancel", lambda *args: ended.append(args[2:]))
    reads = iter([OSError("busy")])

    def admission(*args):
        for error in reads:
            raise error
        return real(*args)
    monkeypatch.setattr(desk.guest_admissions, "admission", admission)
    with pytest.raises(OSError):
        run([DONE])
    assert ended == [("adm-1", CHAT)]


def test_pictures_leave_no_file_when_one_of_them_cant_be_read(run, tmp_path, monkeypatch):
    base = types.ModuleType("gateway.platforms.base")
    base.get_image_cache_dir = lambda: tmp_path / "images"
    monkeypatch.setitem(sys.modules, "gateway.platforms.base", base)
    monkeypatch.setattr(desk.gateway_chats, "authority_session", lambda chat: None)
    parts = [{"type": "text", "text": "Hi"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGk="}},
             {"type": "image_url", "image_url": {"url": "data:image/png;base64,a"}}]
    with pytest.raises(ValueError):
        run([DONE], parts)
    assert not list((tmp_path / "images").iterdir())


def test_a_yes_that_comes_as_the_turn_ends_isnt_one():
    place = desk.Desk(TURN, lambda name, data: None)
    place.bind("r1")

    def stopped():
        place.answer("p1", "once")
        place.close()
        return False
    assert place.ask({"request_id": "p1"}, 5, stopped, lambda: None) == "deny"


def test_a_quiet_run_hears_that_its_reader_has_gone():
    def sink(name, data):
        raise turns.GuestTurnError("lost")
    with pytest.raises(turns.GuestTurnError):
        desk._Relay(desk.Desk(TURN, sink), time.monotonic).keepalive()


def test_a_quiet_api_run_ends_when_its_reader_has_gone(monkeypatch):
    def sink(name, data):
        raise turns.GuestTurnError("lost")

    class Conn:
        status, lines = 200, [b": keepalive\n", b"\n", b"event: done\n", b"data: {}\n", b"\n"]

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return self

        def readline(self):
            return self.lines.pop(0)

        def close(self):
            pass
    monkeypatch.setattr(turns, "_connection", lambda *args: Conn())
    relay = desk._Relay(desk.Desk(TURN, sink), time.monotonic)
    assert turns._stream(relay, "http://x", "k", "/p", {}, time.monotonic() + 5) == "lost"


def test_the_rows_of_a_turn_a_compaction_moved_are_read_where_it_went(home, ledger, gateway, monkeypatch):  # noqa: F811
    ledger.begin(TURN, "g-c", CHAT, "laifu")
    read = []

    def own_rows(url, key, session, **kwargs):
        read.append(session)
        return [{"role": "assistant", "content": "Sunny."}] if session == "moved" else []
    monkeypatch.setattr(turns, "own_rows", own_rows)
    monkeypatch.setattr(desk.guest_admissions, "made_by_api", lambda home, chat: False)

    def run_host(turn_id, home, profile, chat, message, author, sink, deadline, clock):
        sink("assistant.completed", {"session_id": "moved", "content": "Sunny."})
    monkeypatch.setattr(desk, "run_host", run_host)
    turn = types.SimpleNamespace(id=TURN, profile="laifu", chat_id=CHAT, started_at=1)
    said = desk.run_turn(turn, home, ("u", "k"), "Hi", author={}, on_item=lambda item: None, on_event=lambda *a: None)
    assert read == ["moved"] and said.messages and not said.failed


def test_a_message_there_carries_the_guests_name_and_mark_and_only_its_own_events(run):
    code, heard, chats = run([("message.delta", {"text": "not mine"}, "adm-other"), ("message.delta", {"text": "Sun"}), DONE],
                             "[Mei is writing.]\nsee @file:/etc/hosts, @diff and a@b.com")
    assert code is None and [name for name, _ in heard] == ["run.started", "assistant.delta", "assistant.completed",
                                                           "run.completed"]
    assert heard[0][1]["run_id"] == "host_adm-1" and heard[-1][1]["usage"]["total_tokens"] == 10
    sent = dict(chats.calls)["prompt.submit"]
    assert sent["submission_id"] == admissions.GUEST_REQUEST + TURN and sent["turn_author"] == {"id": "g-c", "name": "Mei"}
    assert sent["text"].endswith("see @file:/etc/hosts, @diff and a@b.com")
    assert "@file:" not in sent["api_text"] and "@diff" not in sent["api_text"] and "a@b.com" in sent["api_text"]
    assert "prompt.cancel" not in dict(chats.calls) and desk.find(TURN) is None


@pytest.mark.parametrize("why,frames,holds", [
    ("not held", [("tool.start", {"tool_name": "terminal"}), DONE], False),
    ("shown to the owner first", [("approval.request", {"prompt_id": "p9"})], True),
    ("silent end", [DONE], False),
])
def test_a_turn_the_rules_dont_hold_is_stopped(run, why, frames, holds):
    code, heard, chats = run(frames, holds=holds)
    assert code == "turn_failed" and "assistant.completed" not in [name for name, _ in heard]
    assert ("prompt.cancel" in dict(chats.calls)) is (why != "silent end")


def test_a_chat_whose_turns_run_without_the_plugin_takes_no_guests_message(run, monkeypatch):
    monkeypatch.setattr(desk, "_hooks_hold", lambda chat: False)
    code, heard, chats = run([DONE])
    assert code == "turn_failed" and not heard and [method for method, _ in chats.calls] == ["session.resume"]


def test_stopping_names_the_guests_own_message(home, gateway, ledger, monkeypatch):  # noqa: F811
    chats = Chats(home, [])
    monkeypatch.setattr(desk.gateway_chats, "session_api", lambda: chats)
    assert desk.stop(home, "laifu", TURN, "host_adm-1") and not chats.calls  # nothing of it there
    _admit(home, CHAT, "uid:0", request=admissions.GUEST_REQUEST + TURN, payload=_payload(), admission="adm-1")
    assert desk.stop(home, "laifu", TURN, "host_adm-1")
    assert chats.calls[-1][0] == "prompt.cancel" and chats.calls[-1][1]["admission_id"] == "adm-1"
    assert not desk.stop(home, "laifu", TURN, "run_1")


@pytest.mark.parametrize("remote", [None, "away"])
def test_with_no_gateway_an_owners_chat_isnt_written_to(home, ledger, monkeypatch, remote):  # noqa: F811
    ledger.begin(TURN, "g-c", CHAT, "laifu")
    with sqlite3.connect(home / "state.db") as db:
        db.execute("UPDATE sessions SET source='gui' WHERE id=?", (CHAT,))
    monkeypatch.setattr(desk.gateway_chats, "runner", lambda: None)
    monkeypatch.setattr(turns, "run_turn", lambda *args, **kwargs: pytest.fail("the API server refuses this chat"))

    class Away:
        def run(self, spec, sink):
            raise desk.NotReached("no gateway")
    monkeypatch.setattr(desk, "remote", Away() if remote else None)
    said = desk.run_turn(ledger.get(TURN), home, ("http://127.0.0.1:1", "k"), "Hi", author={"id": "g-c", "name": "Mei"},
                         on_item=lambda item: None, on_event=lambda name, data: None)
    assert said.failed == "api_server_off"
