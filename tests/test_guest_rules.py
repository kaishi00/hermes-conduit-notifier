"""The guest-turn sandbox: Conduit's own tools run in a guest turn only from an
allowlist, a Private guest's chats stay out of everyone else's past-chat
search (and a Private guest searches only their own), and a Private guest's
turn writes no memory or skills."""
import json
import logging
import sqlite3
import sys
import types

import pytest

from test_guest_loop import ROOT, ledger_module  # noqa: F401 — loads the guest modules
from test_turn_end_pushes import plugin, pushed  # noqa: F401 — fixtures

SCHEMA = (ROOT / "tests" / "hermes_state_schema.sql").read_text(encoding="utf-8")
guest_rules = getattr(plugin, "guest_rules", None)
room_rules = plugin.room_rules

NOW = 1_800_000_000
# What a search the guest rules can't check answers: nothing that invites the model to try again.
FAILED = {"success": False, "error": "Past-chat search isn't available right now."}


def _session(home, session_id, *, parent=None, end_reason=None, started_at=1.0, ended_at=None, source="api_server",
             title=None, hidden=0, archived=0, model_config=None):
    conn = sqlite3.connect(home / "state.db")
    conn.execute("INSERT INTO sessions (id, source, parent_session_id, end_reason, started_at, ended_at, title, hidden, "
                 "archived, model_config) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (session_id, source, parent, end_reason, started_at, ended_at, title, hidden, archived, model_config))
    conn.commit()
    conn.close()


def _compress(home, old, new, *, started_at=10.0):
    """``old`` ended in a compression that ``new`` continues."""
    _session(home, new, parent=old, started_at=started_at)
    conn = sqlite3.connect(home / "state.db")
    conn.execute("UPDATE sessions SET end_reason='compression', ended_at=? WHERE id=?", (started_at - 1, old))
    conn.commit()
    conn.close()


GUESTS = {"g-a": ("private", ["laifu"]), "g-b": ("private", ["laifu"]), "g-c": ("shared", ["laifu"])}


def _write_guests(root, guests=None, *, revoked=()):
    rows = {gid: {"name": gid, "mode": mode, "bots": list(bots), "cap": None, "created": NOW,
                  "revoked": NOW if gid in revoked else None, "devices": []}
            for gid, (mode, bots) in (GUESTS if guests is None else guests).items()}
    directory = root / "conduit-guests"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "guests.json").write_text(json.dumps({"v": 1, "guests": rows, "invites": {}}), encoding="utf-8")


@pytest.fixture
def home(tmp_path, monkeypatch, pushed):  # noqa: F811
    # The bot's own profile, as its gateway sees it; the guest lane lives at the Hermes root.
    home = tmp_path / "profiles" / "laifu"
    home.mkdir(parents=True)
    conn = sqlite3.connect(home / "state.db")
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO messages (id, session_id, role, content, timestamp) VALUES (7, 'owner_chat', 'user', 'otter-42', 1)")
    conn.commit()
    conn.close()
    for session_id in ("owner_chat", "api_priv_a", "api_priv_b", "api_shared_c"):
        _session(home, session_id)
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: home)
    monkeypatch.setattr(plugin.work_tool, "_pinned_home", home)
    _write_guests(tmp_path)
    room_rules.forget()
    yield home
    room_rules.forget()


@pytest.fixture
def ledger(home):
    ledger = ledger_module.Ledger(home.parent.parent)
    ledger.add_chat(ledger_module.Chat("api_priv_a", "laifu", "g-a", "private", NOW))
    ledger.add_chat(ledger_module.Chat("api_priv_b", "laifu", "g-b", "private", NOW))
    ledger.add_chat(ledger_module.Chat("api_shared_c", "laifu", "g-c", "shared", NOW))
    return ledger


def _tool(session_id, tool_name, args=None, **kwargs):
    return plugin._pre_tool_call(session_id=session_id, tool_name=tool_name, args=args or {}, turn_id="t1",
                                 task_id=kwargs.pop("task_id", ""), tool_call_id="c1", **kwargs)


def _blocked(result):
    return isinstance(result, dict) and result.get("action") == "block" and bool(result.get("message"))


def _entry(session_id, **extra):
    return {"session_id": session_id, "when": "2026-12-18 12:00", "source": "api_server", "model": "m",
            "title": "A chat", "snippet": "otter-42", "match_message_id": 7, "messages": [{"id": 7, "role": "user", "content": "otter-42"}],
            "link": f"@session:default/{session_id}", **extra}


def _found(*session_ids):
    return {"success": True, "mode": "discover", "query": "otter", "results": [_entry(s) for s in session_ids],
            "count": len(session_ids)}


def _search(session_id, result, args=None, **kwargs):
    return plugin._transform_tool_result(tool_name="session_search", args=args or {}, result=json.dumps(result),
                                         session_id=session_id, task_id="", tool_call_id="c1", turn_id="t1",
                                         api_request_id="", duration_ms=3, status="ok", error_type=None,
                                         error_message=None, **kwargs)


def _kept(answer, sent):
    """The session ids a search result keeps (None: left as Hermes gave it)."""
    payload = sent if answer is None else json.loads(answer)
    return [entry["session_id"] for entry in payload.get("results", [])]


def _registered_names(monkeypatch, tmp_path):
    """Every tool the plugin registers with Hermes, by a full register() on a fake Hermes."""
    names = []
    monkeypatch.setattr(plugin.calls, "get_hermes_home", lambda: tmp_path)
    ctx = types.SimpleNamespace(profile_name="default", register_hook=lambda name, fn: None,
                                register_cli_command=lambda **kwargs: None,
                                register_tool=lambda **tool: names.append(tool["name"]),
                                register_skill=lambda name, path: None)
    try:
        plugin.register(ctx)
    finally:
        plugin._unload()
        plugin.calls.start()
    return names


# --- Conduit's own tools -----------------------------------------------------------------


def test_a_guest_turn_cannot_call_the_owner_or_read_their_phone(ledger):
    ledger.begin("turn-0901", "g-a", "api_priv_a", "laifu")
    for name in (plugin.call_tool.TOOL_NAME, plugin.phone_tool.CALENDAR_TOOL, plugin.phone_tool.PHONE_TOOL,
                 plugin.location_tool.TOOL_NAME, plugin.settings_tool.TOOL_NAME):
        result = _tool("api_priv_a", name)
        assert _blocked(result), name
        assert result["message"] == f"{name} isn't available to guests." + (
            guest_rules.PHONE_HINT if name in guest_rules.OWNERS_PHONE_TOOLS else "")
    # A Shared guest's turn is held to the same list.
    ledger.begin("turn-0902", "g-c", "api_shared_c", "laifu")
    assert _blocked(_tool("api_shared_c", plugin.call_tool.TOOL_NAME))
    # And the Tool Search bridge, when Hermes hands it over unpeeled, by the tool it names.
    bridged = _tool("api_shared_c", "tool_call", {"name": plugin.location_tool.TOOL_NAME, "arguments": {}})
    assert _blocked(bridged) and plugin.location_tool.TOOL_NAME in bridged["message"]


def test_every_registered_conduit_tool_is_blocked_unless_allowed(monkeypatch, tmp_path, ledger):
    registered = _registered_names(monkeypatch, tmp_path)
    assert set(registered) <= guest_rules.conduit_tool_names()
    for name in (plugin.call_tool.TOOL_NAME, plugin.show_tool.TOOL_NAME, plugin.chat_done_tool.TOOL_NAME,
                 plugin.settings_tool.TOOL_NAME, plugin.phone_tool.PHONE_TOOL):
        assert name in registered, name
    assert guest_rules.GUEST_CONDUIT_TOOLS == {plugin.show_tool.TOOL_NAME, plugin.chat_done_tool.TOOL_NAME,
                                               plugin.guest_reminders_tool.TOOL_NAME, plugin.guest_phone_tool.TOOL_NAME}
    turn = guest_rules.GuestTurn(ledger_module.Ledger(ledger.root).begin("turn-0903", "g-a", "api_priv_a",
                                                                          "laifu")[0], private=True)
    for name in guest_rules.conduit_tool_names():
        block = guest_rules.tool_block(name, turn)
        if name in guest_rules.GUEST_CONDUIT_TOOLS:
            assert block is None, name
        else:
            hint = guest_rules.PHONE_HINT if name in guest_rules.OWNERS_PHONE_TOOLS else ""
            assert block == f"{name} isn't available to guests." + hint, name
    # The owner's turn is never held by it.
    assert all(guest_rules.tool_block(name, None) is None for name in guest_rules.conduit_tool_names())


def test_a_tool_registered_later_is_blocked_by_default():
    ctx = types.SimpleNamespace(register_tool=lambda **tool: None)
    guest_rules.naming(ctx).register_tool(name="conduit_brand_new", toolset="conduit", schema={}, handler=None)
    assert "conduit_brand_new" in guest_rules.conduit_tool_names()
    turn = guest_rules.GuestTurn(ledger_module.Turn("t", "g", "c", "laifu", None, "running", 0, None, None, (),
                                                    None, 0, None, {}), private=False)
    assert guest_rules.tool_block("conduit_brand_new", turn) == "conduit_brand_new isn't available to guests."


def test_the_allowed_conduit_tools_run_in_a_guest_turn(ledger):
    ledger.begin("turn-0904", "g-a", "api_priv_a", "laifu")
    for name in guest_rules.GUEST_CONDUIT_TOOLS:
        assert not _blocked(_tool("api_priv_a", name)), name


def test_hermes_tools_follow_the_bot(ledger):
    ledger.begin("turn-0905", "g-a", "api_priv_a", "laifu")
    assert guest_rules.tool_block("terminal", guest_rules.UNKNOWN) is None
    for name in ("web_search", "vision_analyze", "image_generate"):
        assert not _blocked(_tool("api_priv_a", name)), name


# --- The commands switch -----------------------------------------------------------------


COMMANDS_OFF = ("isn't available in this chat: running commands, code and scheduled jobs on this computer is "
                "off for you. The person who shared this bot can turn it on.")


def test_a_guest_runs_no_commands_code_or_jobs_unless_the_owner_turns_it_on(ledger, home, tmp_path):
    ledger.begin("turn-0911", "g-a", "api_priv_a", "laifu")
    for name in ("terminal", "process_manage", "execute_code", "cronjob_manage", "computer_use"):
        result = _tool("api_priv_a", name, {"command": "ls"})
        said = f"{name} {COMMANDS_OFF}" + (guest_rules.REMINDERS_HINT if name == "cronjob_manage" else "")
        assert _blocked(result) and result["message"] == said, name
    # The names an older Hermes gives the same tools.
    for name in ("process", "cronjob"):
        assert _blocked(_tool("api_priv_a", name, {"action": "list"})), name
        assert _blocked(_tool("api_priv_a", "tool_call", {"name": name, "arguments": {}})), name
    # Through the Tool Search bridge too.
    bridged = _tool("api_priv_a", "tool_call", {"name": "cronjob_manage", "arguments": {"action": "create"}})
    assert _blocked(bridged) and "cronjob_manage" in bridged["message"]
    # The owner's turn alongside is never held.
    assert not _blocked(_tool("owner_chat", "terminal", {"command": "ls"}))

    records = sys.modules["conduit_push.guest_records"].GuestRecords(tmp_path, profile_names=set)
    records.update("g-a", commands=True)
    for name in ("terminal", "execute_code", "cronjob_manage", "process", "cronjob", "browser_exec", "codemode"):
        assert not _blocked(_tool("api_priv_a", name, {"command": "ls"})), name


def test_the_browser_and_codemode_scripts_follow_the_commands_switch(ledger, home, tmp_path):
    ledger.begin("turn-0918", "g-a", "api_priv_a", "laifu")
    for name in ("browser_exec", "codemode"):
        for result in (_tool("api_priv_a", name, {"code": "x"}),
                       _tool("api_priv_a", "tool_call", {"name": name, "arguments": {"code": "x"}})):
            assert _blocked(result) and result["message"] == f"{name} {COMMANDS_OFF}", name
        assert not _blocked(_tool("owner_chat", name, {"code": "x"})), name
    sys.modules["conduit_push.guest_records"].GuestRecords(tmp_path, profile_names=set).update("g-a", commands=True)
    for name in ("browser_exec", "codemode"):
        assert not _blocked(_tool("api_priv_a", name, {"code": "x"})), name
        assert not _blocked(_tool("api_priv_a", "tool_call", {"name": name, "arguments": {"code": "x"}})), name


def test_a_guest_can_start_a_helper_agent_and_it_keeps_their_rules(ledger, home, tmp_path):
    """delegate_task stays with a guest: the agent it starts runs nothing they couldn't."""
    ledger.begin("turn-0919", "g-a", "api_priv_a", "laifu")
    assert not _blocked(_tool("api_priv_a", "delegate_task", {"tasks": [{"goal": "g"}]}))
    assert not _blocked(_tool("api_priv_a", "tool_call", {"name": "delegate_task", "arguments": {}}))
    plugin._subagent_start(parent_session_id="api_priv_a", child_session_id="helper_g", child_goal="g")
    plugin._subagent_start(parent_session_id="owner_chat", child_session_id="helper_o", child_goal="g")
    try:
        for name in ("terminal", "execute_code", "browser_exec", "codemode"):
            assert _blocked(_tool("helper_g", name, {"code": "x"}, task_id="helper_g")), name
            assert not _blocked(_tool("helper_o", name, {"code": "x"}, task_id="helper_o")), name
        assert not _blocked(_tool("helper_g", "web_search", {"query": "x"}, task_id="helper_g"))
    finally:
        plugin._subagent_stop(child_session_id="helper_g", parent_session_id="api_priv_a")
        plugin._subagent_stop(child_session_id="helper_o", parent_session_id="owner_chat")


def test_a_guests_background_child_keeps_their_rules_after_the_turn_ends(ledger, home, tmp_path):
    ledger.begin("turn-0914", "g-a", "api_priv_a", "laifu")
    plugin._subagent_start(parent_session_id="api_priv_a", child_session_id="bg_child", child_goal="g")
    plugin._subagent_start(parent_session_id="bg_child", child_session_id="bg_grandchild", child_goal="g")
    try:
        ledger.end("turn-0914", "done", text="ok", last_n=1)
        # The child (and its own child) outlives the turn and still runs no commands.
        for session in ("bg_child", "bg_grandchild"):
            result = _tool(session, "terminal", {"command": "ls"}, task_id=session)
            assert _blocked(result) and result["message"] == f"terminal {COMMANDS_OFF}", session
            assert _blocked(_tool(session, "read_file", {"path": str(home / "config.yaml")}, task_id=session))
        # The owner's next turn in that chat is the owner's.
        assert not _blocked(_tool("api_priv_a", "terminal", {"command": "ls"}))
        # The guest's switch is read as it is now.
        sys.modules["conduit_push.guest_records"].GuestRecords(tmp_path, profile_names=set).update(
            "g-a", commands=True)
        assert not _blocked(_tool("bg_child", "terminal", {"command": "ls"}, task_id="bg_child"))
    finally:
        plugin._subagent_stop(child_session_id="bg_grandchild", parent_session_id="bg_child")
        plugin._subagent_stop(child_session_id="bg_child", parent_session_id="api_priv_a")
    # Once it stops, the id is nobody's.
    assert not plugin._child_guest_turns


def test_a_grandchild_of_a_compacted_background_child_keeps_the_guests_rules(ledger, home):
    ledger.begin("turn-0916", "g-a", "api_priv_a", "laifu")
    plugin._subagent_start(parent_session_id="api_priv_a", child_session_id="bg_c", child_goal="g")
    try:
        ledger.end("turn-0916", "done", text="ok", last_n=1)
        # The child compacts into a new session after the turn, then delegates.
        _session(home, "bg_c", parent="api_priv_a", source="subagent", started_at=20.0)
        _compress(home, "bg_c", "bg_c2", started_at=30.0)
        plugin._subagent_start(parent_session_id="bg_c2", child_session_id="bg_g", child_goal="g")
        for session in ("bg_c2", "bg_g"):
            result = _tool(session, "terminal", {"command": "ls"}, task_id=session)
            assert _blocked(result) and result["message"] == f"terminal {COMMANDS_OFF}", session
        assert _blocked(_tool("bg_g", "read_file", {"path": str(home / "config.yaml")}, task_id="bg_g"))
    finally:
        plugin._subagent_stop(child_session_id="bg_g", parent_session_id="bg_c2")
        plugin._subagent_stop(child_session_id="bg_c2", parent_session_id="api_priv_a")
    assert not plugin._child_guest_turns


def test_a_child_is_running_once_its_guest_turn_is_kept(ledger, home):
    ledger.begin("turn-0917", "g-a", "api_priv_a", "laifu")
    plugin._subagent_start(parent_session_id="api_priv_a", child_session_id="run_1", child_goal="g")
    try:
        ledger.end("turn-0917", "done", text="ok", last_n=1)
        # Before its start finishes, a child whose turn was kept already counts as running.
        plugin._note_guest_child("run_3", "run_1")
        assert "run_3" in plugin._child_sessions and "run_3" in plugin._child_guest_turns
        assert _blocked(_tool("run_3", "terminal", {"command": "ls"}, task_id="run_3"))
    finally:
        plugin._subagent_stop(child_session_id="run_3", parent_session_id="run_1")
        plugin._subagent_stop(child_session_id="run_1", parent_session_id="api_priv_a")
    assert not plugin._child_guest_turns


def test_a_child_whose_turn_cant_be_read_runs_no_commands(ledger, home, monkeypatch):
    ledger.begin("turn-0915", "g-a", "api_priv_a", "laifu")
    monkeypatch.setattr(plugin, "_find_guest_turn", lambda *a, **k: (_ for _ in ()).throw(OSError("busy")))
    plugin._subagent_start(parent_session_id="owner_chat", child_session_id="odd_child", child_goal="g")
    try:
        assert _blocked(_tool("odd_child", "terminal", {"command": "ls"}, task_id="odd_child"))
    finally:
        plugin._subagent_stop(child_session_id="odd_child", parent_session_id="owner_chat")


def test_with_commands_off_files_stay_out_of_the_hermes_root(ledger, home, tmp_path):
    ledger.begin("turn-0912", "g-a", "api_priv_a", "laifu")
    elsewhere = tmp_path.parent / "elsewhere"
    elsewhere.mkdir(exist_ok=True)
    for args in ({"path": str(tmp_path / "conduit-guests" / "guests.json")}, {"path": str(home / "state.db")},
                 {"path": str(tmp_path / ".env")}, {"path": str(tmp_path)}):
        result = _tool("api_priv_a", "read_file", args)
        assert _blocked(result) and result["message"].startswith("read_file can't reach that folder"), args
    assert _blocked(_tool("api_priv_a", "write_file", {"path": str(home / "config.yaml"), "content": "x"}))
    # A search over a folder holding the root searches it too; one with no path starts where it is.
    assert _blocked(_tool("api_priv_a", "search_files", {"pattern": "key", "path": str(tmp_path.parent)}))
    v4a = f"*** Begin Patch\n*** Update File: {home / 'config.yaml'}\n@@\n-a\n+b\n*** End Patch"
    assert _blocked(_tool("api_priv_a", "patch", {"mode": "patch", "patch": v4a}))
    assert _blocked(_tool("api_priv_a", "read_file", {}))  # a path that can't be read is held back
    # Files anywhere else work as usual.
    assert not _blocked(_tool("api_priv_a", "read_file", {"path": str(elsewhere / "notes.pdf")}))
    assert not _blocked(_tool("api_priv_a", "search_files", {"pattern": "x", "path": str(elsewhere)}))
    # The owner's turn reads its own config.
    assert not _blocked(_tool("owner_chat", "read_file", {"path": str(home / "config.yaml")}))


def test_a_relative_path_is_checked_from_where_it_could_start(ledger, home, tmp_path, monkeypatch):
    ledger.begin("turn-0913", "g-a", "api_priv_a", "laifu")
    monkeypatch.chdir(tmp_path.parent)
    name = tmp_path.name
    assert _blocked(_tool("api_priv_a", "read_file", {"path": f"{name}/conduit-guests/guests.json"}))
    assert _blocked(_tool("api_priv_a", "search_files", {"pattern": "key"}))  # "." holds the root


def test_a_turn_that_cant_be_told_apart_runs_no_commands(home, caplog):
    turn = guest_rules.UNKNOWN
    assert guest_rules.commands_block("terminal", turn, {}, home).startswith("terminal is paused")
    assert guest_rules.commands_block("web_search", turn, {}, home) is None
    assert guest_rules.commands_block("terminal", None, {}, home) is None


def test_the_owners_own_conduit_tools_still_run(ledger):
    ledger.begin("turn-0906", "g-a", "api_priv_a", "laifu")  # a guest turn elsewhere
    assert not _blocked(_tool("owner_chat", plugin.call_tool.TOOL_NAME))


def test_with_no_guest_ever_nothing_is_read(home, monkeypatch):
    # No ledger file: no lookup at all, even with a session store that can't be read.
    (home / "state.db").write_bytes(b"not a database" * 100)
    monkeypatch.setattr(plugin, "_room_tool_block", lambda kwargs: None)
    monkeypatch.setattr(room_rules, "filter_search", lambda result, home, profile: None)
    looked = []
    monkeypatch.setattr(ledger_module, "guest_turn_for_session", lambda *a, **k: looked.append(a))
    assert not _blocked(_tool("owner_chat", plugin.call_tool.TOOL_NAME))
    assert not _blocked(_tool("owner_chat", "memory", {"action": "add"}))
    assert _search("owner_chat", _found("owner_chat")) is None
    assert looked == []


# --- Finding the guest's turn (as the owner hooks do) ---------------------------------------


def test_a_tool_call_after_a_compression_is_still_the_guests(ledger, home):
    ledger.begin("turn-0907", "g-a", "api_priv_a", "laifu")
    # Hermes compressed the chat mid-turn into a session the stream hasn't reported yet.
    _compress(home, "api_priv_a", "api_priv_a_2")
    assert _blocked(_tool("api_priv_a_2", plugin.call_tool.TOOL_NAME))
    assert _blocked(_tool("api_priv_a_2", "memory", {"action": "add"}))
    # One the stream did report, by the ledger's own record.
    ledger.add_session("turn-0907", "api_priv_a_3")
    assert _blocked(_tool("api_priv_a_3", plugin.call_tool.TOOL_NAME))
    # Hermes' compression-stable conversation id names the chat too.
    assert _blocked(_tool("api_priv_a_4", plugin.call_tool.TOOL_NAME, conversation_id="api_priv_a"))


def test_the_owners_turn_right_after_a_guests_isnt_held(ledger):
    # Ruling 3: no cached "guest turn" outlives the turn.
    ledger.begin("turn-0908", "g-c", "api_shared_c", "laifu")
    assert _blocked(_tool("api_shared_c", plugin.call_tool.TOOL_NAME))
    ledger.end("turn-0908", "done", text="ok", last_n=1)
    assert not _blocked(_tool("api_shared_c", plugin.call_tool.TOOL_NAME))


# --- Fails closed ----------------------------------------------------------------------------


def _corrupt_ledger(home):
    path = home.parent.parent / "conduit-guests" / ledger_module.FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"this is not a sqlite database" * 100)


def test_a_ledger_read_error_blocks_conduit_tools(home, caplog):
    _corrupt_ledger(home)
    with caplog.at_level(logging.DEBUG):
        result = _tool("owner_chat", plugin.call_tool.TOOL_NAME, {"reason": "secret plan"})
        assert _blocked(result)
        assert _blocked(_tool("owner_chat", "memory", {"action": "add", "content": "secret plan"}))
        assert not _blocked(_tool("owner_chat", plugin.show_tool.TOOL_NAME))  # the allowlist still runs
        assert not _blocked(_tool("owner_chat", "web_search"))  # Hermes' own tools follow the bot
        # but not those that run things on this computer: a guest's turn would need its switch read.
        assert _blocked(_tool("owner_chat", "terminal"))
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "DatabaseError" in logged and "secret plan" not in logged


def test_a_host_with_no_ledger_file_pays_one_stat(home, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("the guest ledger was read")

    for name in ("guest_turn_for_session", "chat_for_hooks", "guest_turn_for_ids"):
        if hasattr(ledger_module, name):
            monkeypatch.setattr(ledger_module, name, forbidden)
    monkeypatch.setattr(plugin, "_find_guest_turn", forbidden)
    assert not (home.parent.parent / "conduit-guests" / ledger_module.FILE_NAME).exists()
    assert not _blocked(_tool("owner_chat", plugin.call_tool.TOOL_NAME))
    assert not _blocked(_tool("owner_chat", "memory", {"action": "add", "content": "x"}))
    assert not plugin._guest_turn("owner_chat")


def test_a_session_store_read_error_blocks_conduit_tools(ledger, home, monkeypatch):
    ledger.begin("turn-0909", "g-a", "api_priv_a", "laifu")
    monkeypatch.setattr(plugin, "_room_tool_block", lambda kwargs: None)  # room rules read state.db too
    (home / "state.db").write_bytes(b"not a database" * 100)
    assert _blocked(_tool("api_priv_a_9", plugin.call_tool.TOOL_NAME))
    assert _blocked(_tool("api_priv_a_9", "skill_manage", {"action": "create"}))


def test_any_error_deciding_blocks_conduit_tools(ledger, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("odd")

    monkeypatch.setattr(ledger_module, "chat_for_hooks", broken)
    ledger.begin("turn-0910", "g-c", "api_shared_c", "laifu")
    assert _blocked(_tool("api_shared_c", "memory", {"action": "add"}))
    monkeypatch.setattr(ledger_module, "guest_turn_for_session", broken)
    assert _blocked(_tool("owner_chat", plugin.call_tool.TOOL_NAME))


# --- Memory and skills --------------------------------------------------------------------


def test_a_private_turn_writes_no_memory(ledger):
    ledger.begin("turn-0911", "g-a", "api_priv_a", "laifu")
    for name, args in (("memory", {"action": "add"}), ("skill_manage", {"action": "create"}),
                       ("tool_call", {"name": "memory", "arguments": {"action": "add"}})):
        result = _tool("api_priv_a", name, args)
        assert _blocked(result), name
        assert result["message"] == guest_rules.LEARNING_BLOCK
    # The self-improvement review that runs after the turn, in the same chat, writes nothing either.
    ledger.end("turn-0911", "done", text="ok", last_n=1)
    assert _blocked(_tool("api_priv_a", "memory", {"action": "add"}))


def test_a_shared_turn_writes_memory(ledger):
    ledger.begin("turn-0912", "g-c", "api_shared_c", "laifu")
    assert not _blocked(_tool("api_shared_c", "memory", {"action": "add"}))
    assert not _blocked(_tool("api_shared_c", "skill_manage", {"action": "create"}))
    assert not _blocked(_tool("owner_chat", "memory", {"action": "add"}))


# --- Past-chat search ---------------------------------------------------------------------


def test_private_search_sees_only_the_guests_chats(ledger, home):
    ledger.add_chat(ledger_module.Chat("api_shared_a", "laifu", "g-a", "shared", NOW))  # theirs from before
    ledger.begin("turn-0913", "g-a", "api_priv_a", "laifu")
    ledger.add_session("turn-0913", "api_priv_a_2")
    sent = _found("owner_chat", "api_priv_a", "api_priv_a_2", "api_priv_b", "api_shared_c", "api_shared_a")
    answer = _search("api_priv_a", sent)
    assert _kept(answer, sent) == ["api_priv_a", "api_priv_a_2", "api_shared_a"]
    assert json.loads(answer)["count"] == 3
    # Reading another chat by its id is Hermes' own "not found".
    read = {"success": True, "mode": "read", "session_id": "owner_chat", "messages": []}
    assert json.loads(_search("api_priv_a", read)) == {"success": False, "error": "session_id not found: owner_chat"}
    mine = {"success": True, "mode": "read", "session_id": "api_priv_a", "messages": []}
    assert _search("api_priv_a", mine) is None
    # A result in a shape this doesn't know keeps nothing.
    odd = {"success": True, "mode": "something new", "sessions": ["owner_chat"]}
    assert json.loads(_search("api_priv_a", odd)) == FAILED


def test_the_owners_search_never_sees_a_private_guests_chat(ledger, home):
    ledger.begin("turn-0914", "g-a", "api_priv_a", "laifu")
    ledger.add_session("turn-0914", "api_priv_a_2")
    # A continuation the ledger never heard of, found by the session store's compression lineage.
    _compress(home, "api_priv_b", "api_priv_b_2")
    sent = _found("owner_chat", "api_priv_a", "api_priv_a_2", "api_priv_b", "api_priv_b_2", "api_shared_c")
    sent["results"].append(_entry("owner_sub", parent_session_id="api_priv_b"))
    answer = _search("owner_chat", sent)
    assert _kept(answer, sent) == ["owner_chat", "api_shared_c"]
    read = {"success": True, "mode": "read", "session_id": "api_priv_b", "messages": []}
    assert json.loads(_search("owner_chat", read))["success"] is False
    # A Shared guest's search drops them too.
    ledger.begin("turn-0915", "g-c", "api_shared_c", "laifu")
    assert _kept(_search("api_shared_c", sent), sent) == ["owner_chat", "api_shared_c"]
    # With nothing private to hide, the result is left alone.
    assert _search("owner_chat", _found("owner_chat", "api_shared_c")) is None


def test_a_search_that_cant_be_checked_keeps_nothing(home, ledger, monkeypatch, caplog):
    sent = _found("owner_chat", "api_shared_c")

    def broken(*_args, **_kwargs):
        raise ledger_module.LedgerReadError("DatabaseError")

    with monkeypatch.context() as patch, caplog.at_level(logging.DEBUG):
        patch.setattr(ledger_module, "guest_turn_for_session", broken)
        patch.setattr(ledger_module, "live_for_hooks", broken)  # the first read, which says whether to look
        assert json.loads(_search("owner_chat", sent)) == FAILED
    assert "otter" not in " ".join(r.getMessage() for r in caplog.records)
    # The private chats themselves unreadable: the same.
    monkeypatch.setattr(ledger_module, "private_sessions_for_hooks", broken)
    assert json.loads(_search("owner_chat", sent)) == FAILED
    # An empty result has nothing to leak.
    empty = {"success": True, "mode": "discover", "query": "otter", "results": [], "count": 0}
    assert _search("owner_chat", empty) is None


def test_a_corrupt_ledger_fails_the_search(home):
    _corrupt_ledger(home)
    sent = _found("owner_chat")
    assert json.loads(_search("owner_chat", sent)) == FAILED


def test_rooms_are_still_filtered_with_guests(ledger, monkeypatch):
    # The room filter runs first, and the guest filter on what it kept.
    monkeypatch.setattr(room_rules, "filter_search", lambda result, home, profile: json.dumps(
        {**json.loads(result), "results": [e for e in json.loads(result)["results"]
                                           if e["session_id"] != "room_s"]}))
    sent = _found("owner_chat", "room_s", "api_priv_a")
    assert _kept(_search("owner_chat", sent), sent) == ["owner_chat"]



# --- Fix round 1: a guest's search keeps what guest_chats.can_see shows them ------------------


def test_a_shared_guests_search_sees_only_what_their_chat_list_shows(ledger, home):
    """A Shared guest's past-chat search keeps the chats guest_chats.can_see
    lets them see, and nothing their chat list leaves out."""
    _session(home, "owner_cron", source="cron")
    _session(home, "owner_hidden", hidden=1)
    _session(home, "owner_archived", archived=1)
    _session(home, "owner_botchat", title=plugin.session_titles.BOT_CHAT_TITLE)
    _session(home, "owner_room", source="bot_room", title="Group: trip")
    _session(home, "owner_child", parent="owner_chat", source="subagent")
    _session(home, "other_bot_chat")
    ledger.add_chat(ledger_module.Chat("other_bot_chat", "other", "g-c", "shared", NOW))
    ledger.begin("turn-0920", "g-c", "api_shared_c", "laifu")
    sent = _found("owner_chat", "owner_cron", "owner_hidden", "owner_archived", "owner_botchat", "owner_room",
                  "owner_child", "api_priv_a", "api_shared_c", "other_bot_chat", "nowhere")
    assert _kept(_search("api_shared_c", sent), sent) == ["owner_chat", "api_shared_c"]
    # Reading one it may not see is Hermes' own "not found".
    read = {"success": True, "mode": "read", "session_id": "owner_cron", "messages": []}
    assert json.loads(_search("api_shared_c", read)) == {"success": False, "error": "session_id not found: owner_cron"}
    # The owner's own search is as before: only the Private chats are dropped.
    owners = _kept(_search("owner_chat", sent), sent)
    assert "api_priv_a" not in owners
    assert {"owner_chat", "owner_cron", "owner_hidden", "owner_botchat", "owner_child", "other_bot_chat"} <= set(owners)


def test_a_shared_guests_search_leaves_out_workstreams(ledger, home, monkeypatch):
    monkeypatch.setattr(guest_rules.guest_chats, "_workstream_ids", lambda profile_home: frozenset({"owner_chat"}))
    ledger.begin("turn-0921", "g-c", "api_shared_c", "laifu")
    sent = _found("owner_chat", "api_shared_c")
    assert _kept(_search("api_shared_c", sent), sent) == ["api_shared_c"]


def test_a_guests_search_stays_on_their_own_bot(ledger, home):
    ledger.begin("turn-0922", "g-c", "api_shared_c", "laifu")
    sent = _found("owner_chat")
    for profile in ("default", "other", "laifu/../x"):
        answer = plugin._transform_tool_result(tool_name="session_search", args={"profile": profile},
                                               result=json.dumps(sent), session_id="api_shared_c", task_id="",
                                               tool_call_id="c1", turn_id="t1")
        assert json.loads(answer) == FAILED, profile
    # Its own bot, by name, is searched as usual.
    answer = plugin._transform_tool_result(tool_name="session_search", args={"profile": "laifu"},
                                           result=json.dumps(sent), session_id="api_shared_c", task_id="",
                                           tool_call_id="c1", turn_id="t1")
    assert _kept(answer, sent) == ["owner_chat"]


@pytest.mark.parametrize("unavailable", [False, True])
def test_missing_or_unreadable_profile_denies_search_and_owner_chat_access(ledger, home, monkeypatch, unavailable):
    ledger.begin("turn-9981", "g-c", "owner_chat", "laifu")
    ledger.begin("turn-9982", "g-c", "api_shared_c", "laifu")
    decide = lambda: plugin._guest_decide(home, ["owner_chat"], {"session_id": "owner_chat"}, True)
    assert isinstance(decide(), plugin.guest_rules.GuestTurn)
    sent = _found("owner_chat", "api_shared_c")
    assert "api_shared_c" in _kept(_search("api_shared_c", sent), sent)

    def identify(root, bot):
        if unavailable:
            raise OSError("offline")
        return None

    monkeypatch.setattr(plugin.guest_rules.guest_records, "profile_identity", identify)
    assert decide() is plugin.guest_rules.UNKNOWN
    assert json.loads(_search("api_shared_c", sent)) == FAILED


def test_a_revoked_or_unreadable_guest_searches_nothing(ledger, home, tmp_path):
    ledger.begin("turn-0923", "g-c", "api_shared_c", "laifu")
    sent = _found("owner_chat", "api_shared_c")
    _write_guests(tmp_path, revoked=("g-c",))
    assert json.loads(_search("api_shared_c", sent)) == FAILED
    _write_guests(tmp_path, {"g-a": ("private", ["laifu"])})  # no record of them at all
    assert json.loads(_search("api_shared_c", sent)) == FAILED
    (tmp_path / "conduit-guests" / "guests.json").write_text("{not json", encoding="utf-8")
    assert json.loads(_search("api_shared_c", sent)) == FAILED
    # A guest who no longer has the bot sees none of it.
    _write_guests(tmp_path, {"g-c": ("shared", ["other"])})
    assert json.loads(_search("api_shared_c", sent)) == FAILED


def test_a_private_guest_in_an_old_shared_chat_sees_only_their_own(ledger, home):
    """Their mode is Private now: the Shared chat they started before is still
    theirs, but nobody else's chat is, the owner's included."""
    _session(home, "api_shared_a")
    ledger.add_chat(ledger_module.Chat("api_shared_a", "laifu", "g-a", "shared", NOW))
    ledger.begin("turn-0924", "g-a", "api_shared_a", "laifu")
    sent = _found("owner_chat", "api_shared_a", "api_priv_a", "api_priv_b", "api_shared_c")
    assert _kept(_search("api_shared_a", sent), sent) == ["api_shared_a", "api_priv_a"]


def test_a_private_guest_keeps_no_chat_on_a_bot_no_longer_theirs(ledger, home, tmp_path):
    ledger.add_chat(ledger_module.Chat("api_priv_a_old", "other", "g-a", "private", NOW))
    ledger.begin("turn-0925", "g-a", "api_priv_a", "laifu")
    sent = _found("api_priv_a", "api_priv_a_old")
    assert _kept(_search("api_priv_a", sent), sent) == ["api_priv_a"]


# --- Fix round 1: a missing chat row, and the answer of a search that can't be checked ---------


def test_a_guest_turn_with_no_chat_row_is_held_as_unknown(ledger, home, tmp_path):
    # A Private guest's turn in a chat the ledger has no row for: no Shared guest's turn, so held as strictly as any.
    ledger.begin("turn-0926", "g-a", "api_gone", "laifu")
    assert _blocked(_tool("api_gone", "memory", {"action": "add"}))
    assert json.loads(_search("api_gone", _found("owner_chat"))) == FAILED
    # A Shared guest in the owner's chat (which has no row) is that guest's Shared turn.
    ledger.begin("turn-0927", "g-c", "owner_chat", "laifu")
    assert not _blocked(_tool("owner_chat", "memory", {"action": "add"}))
    assert _blocked(_tool("owner_chat", plugin.call_tool.TOOL_NAME))
    # Revoked mid-turn: the owner's chat is no longer theirs to be in.
    _write_guests(tmp_path, revoked=("g-c",))
    assert _blocked(_tool("owner_chat", "memory", {"action": "add"}))


def test_a_search_that_cant_be_checked_doesnt_ask_for_a_retry(home):
    _corrupt_ledger(home)
    answer = json.loads(_search("owner_chat", _found("owner_chat")))
    assert answer == FAILED and "try again" not in answer["error"].lower()
    assert guest_rules.SEARCH_FAILED == "Past-chat search isn't available right now."


# --- Fix round 1: a delegated child is its parent's turn ----------------------------------------


def test_a_shared_guests_delegated_child_cant_call_the_owner(ledger, home):
    # The owner's chat was compressed before the guest wrote in it: the guest's turn is in its tip.
    _session(home, "owner_root")
    _compress(home, "owner_root", "owner_tip")
    ledger.begin("turn-0928", "g-c", "owner_tip", "laifu")
    _session(home, "child_1", parent="owner_tip", started_at=20.0,
             model_config=json.dumps({"_delegate_from": "owner_tip"}))
    # The child reports its own session and task, and the parent's lineage root as its conversation.
    for name in (plugin.call_tool.TOOL_NAME, plugin.phone_tool.PHONE_TOOL):
        assert _blocked(_tool("child_1", name, task_id="child_1", conversation_id="owner_root")), name
    # One Hermes hasn't written a row for yet is known by subagent_start.
    plugin._subagent_start(parent_session_id="owner_tip", child_session_id="child_2", child_goal="g")
    try:
        assert _blocked(_tool("child_2", plugin.call_tool.TOOL_NAME, task_id="child_2",
                              conversation_id="owner_root"))
    finally:
        plugin._subagent_stop(child_session_id="child_2")
    # The owner's own child in another chat is the owner's.
    _session(home, "child_3", parent="owner_chat", started_at=20.0,
             model_config=json.dumps({"_delegate_from": "owner_chat"}))
    assert not _blocked(_tool("child_3", plugin.call_tool.TOOL_NAME, task_id="child_3", conversation_id="owner_chat"))


def test_a_private_guests_delegated_child_writes_no_memory(ledger, home):
    _compress(home, "api_priv_a", "api_priv_a_2")
    ledger.begin("turn-0929", "g-a", "api_priv_a", "laifu")
    _session(home, "child_p", parent="api_priv_a_2", source="subagent", started_at=20.0)
    for name, args in (("memory", {"action": "add"}), ("skill_manage", {"action": "create"})):
        assert _blocked(_tool("child_p", name, args, task_id="child_p")), name
    assert _blocked(_tool("child_p", plugin.call_tool.TOOL_NAME, task_id="child_p"))
    # And once the turn is over, a child still running in that chat writes nothing either.
    ledger.end("turn-0929", "done", text="ok", last_n=1)
    assert _blocked(_tool("child_p", "memory", {"action": "add"}, task_id="child_p"))


def test_a_learning_call_reads_the_lineage_once(ledger, home, monkeypatch):
    walks = []
    walk = plugin._compaction_ancestors
    monkeypatch.setattr(plugin, "_compaction_ancestors", lambda *a, **k: walks.append(a) or walk(*a, **k))
    assert not _blocked(_tool("owner_chat", "memory", {"action": "add"}))
    assert len(walks) == 1


# --- Fix round 1: memory providers never get a Private guest's words -----------------------------


def test_a_private_guests_chat_is_kept_from_the_memory_provider(ledger, home):
    check = plugin._private_guest_memory
    ledger.begin("turn-0930", "g-a", "api_priv_a", "laifu")
    assert check(home, "api_priv_a")
    _compress(home, "api_priv_a", "api_priv_a_2")
    assert check(home, "api_priv_a_2")  # a compression's continuation the ledger hasn't heard of
    ledger.end("turn-0930", "done", text="ok", last_n=1)
    assert check(home, "api_priv_a")  # the chat, not only its turn: the session end and review come after
    ledger.begin("turn-0931", "g-c", "api_shared_c", "laifu")
    assert not check(home, "api_shared_c")
    assert not check(home, "owner_chat")
    # Hermes' review of the chat doesn't run, even one asked for.
    chat = [{"role": "user", "content": "my secret"}, {"role": "assistant", "content": "ok"}]
    memory = plugin.room_memory
    assert memory.private_guest is check
    assert memory.review_snapshot(home, "api_priv_a", chat) is None
    assert memory.review_snapshot(home, "api_priv_a", chat, explicit=True) is None
    assert memory.review_snapshot(home, "owner_chat", chat) == chat


def test_a_memory_check_that_cant_decide_keeps_the_turn_out(home, caplog):
    assert not plugin._private_guest_memory(home, "owner_chat")  # no ledger: nothing kept out
    _corrupt_ledger(home)
    with caplog.at_level(logging.DEBUG):
        assert plugin._private_guest_memory(home, "owner_chat")
    assert "owner_chat" not in " ".join(r.getMessage() for r in caplog.records)


def test_with_no_guest_ever_the_memory_check_reads_nothing(home, monkeypatch):
    looked = []
    monkeypatch.setattr(ledger_module, "guest_turn_for_session", lambda *a, **k: looked.append(a))
    monkeypatch.setattr(ledger_module, "private_sessions_for_hooks", lambda *a, **k: looked.append(a))
    assert not plugin._private_guest_memory(home, "owner_chat")
    assert looked == []


# --- Final fix wave: the owner isn't held by a transient error, and a host with no live guest turn walks nothing ---


@pytest.fixture
def no_pause(monkeypatch):
    monkeypatch.setattr(plugin.room_memory, "READ_RETRY_PAUSE", 0)


def _flaky_once(monkeypatch, module, name, error):
    real = getattr(module, name)
    failed = []

    def flaky(*args, **kwargs):
        if not failed:
            failed.append(1)
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, flaky)
    return failed


def test_a_transient_ledger_error_doesnt_hold_the_owner(ledger, home, monkeypatch, no_pause):
    ledger.begin("turn-0940", "g-a", "api_priv_a", "laifu")  # a guest turn elsewhere: the full lookup runs
    for call in (lambda: _tool("owner_chat", plugin.call_tool.TOOL_NAME),
                 lambda: _tool("owner_chat", "memory", {"action": "add"})):
        failed = _flaky_once(monkeypatch, ledger_module, "_open_readonly",
                             ledger_module.LedgerReadError("OperationalError"))
        assert not _blocked(call())
        assert failed == [1]
    failed = _flaky_once(monkeypatch, ledger_module, "_open_readonly",
                         ledger_module.LedgerReadError("OperationalError"))
    assert not plugin._private_guest_memory(home, "owner_chat")
    assert failed == [1]


def test_a_transient_session_store_error_doesnt_hold_the_owner(ledger, home, monkeypatch, no_pause):
    ledger.begin("turn-0941", "g-a", "api_priv_a", "laifu")
    failed = _flaky_once(monkeypatch, plugin, "_compaction_ancestors", sqlite3.OperationalError("database is locked"))
    assert not _blocked(_tool("owner_chat", plugin.call_tool.TOOL_NAME))
    assert failed == [1]
    failed = _flaky_once(monkeypatch, plugin, "_compaction_ancestors", sqlite3.OperationalError("database is locked"))
    assert not plugin._private_guest_memory(home, "owner_chat")
    assert failed == [1]


def test_with_no_live_guest_turn_the_session_store_isnt_read(ledger, home, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("the session store was walked")

    monkeypatch.setattr(plugin, "_room_tool_block", lambda kwargs: None)  # room rules read state.db too
    monkeypatch.setattr(plugin, "_compaction_ancestors", forbidden)
    monkeypatch.setattr(ledger_module, "guest_turn_for_session", forbidden)
    assert not _blocked(_tool("owner_chat", plugin.call_tool.TOOL_NAME))
    # A memory write only looks further while a Private chat exists; with none, nothing either.
    ledger.forget_chat("api_priv_a")
    ledger.forget_chat("api_priv_b")
    assert not _blocked(_tool("owner_chat", "memory", {"action": "add"}))
    assert not plugin._private_guest_memory(home, "owner_chat")


def test_a_call_that_cant_be_told_apart_isnt_called_a_guests(home, no_pause):
    _corrupt_ledger(home)
    result = _tool("owner_chat", plugin.call_tool.TOOL_NAME)
    assert result["message"] == guest_rules.UNKNOWN_BLOCK.format(tool=plugin.call_tool.TOOL_NAME)
    assert "guest" not in result["message"].lower() and "try again" in result["message"].lower()
    memory = _tool("owner_chat", "memory", {"action": "add"})
    assert _blocked(memory) and memory["message"] == guest_rules.UNKNOWN_LEARNING_BLOCK
    assert "guest" not in memory["message"].lower()


def test_a_guest_turn_reads_the_files_sent_in_its_chat(ledger, home, tmp_path):
    ledger.begin("turn-0913", "g-a", "api_priv_a", "laifu")
    mine, theirs = "20261219-" + "a" * 32, "20261219-" + "b" * 32
    for folder, guest, chat in ((mine, "g-a", "api_priv_a"), (theirs, "g-b", "api_priv_b")):
        path = tmp_path / "conduit" / "guest-files" / folder / "report.pdf"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"%PDF")
        ledger.add_upload(folder, guest, "report.pdf", 4, "0" * 64)
        ledger.set_upload_chat(folder, chat)
    sent = str(tmp_path / "conduit" / "guest-files" / mine / "report.pdf")
    assert not _blocked(_tool("api_priv_a", "read_file", {"path": sent}))
    assert _blocked(_tool("api_priv_a", "write_file", {"path": sent, "content": "x"}))
    assert _blocked(_tool("api_priv_a", "read_file",
                          {"path": str(tmp_path / "conduit" / "guest-files" / theirs / "report.pdf")}))
    assert _blocked(_tool("api_priv_a", "search_files", {"pattern": "x", "path": str(tmp_path / "conduit")}))
    assert _blocked(_tool("api_priv_a", "read_file", {"path": sent + "/../../../.env"}))


def test_the_upload_read_check_never_opens_a_writable_ledger(ledger, home, tmp_path, monkeypatch):
    ledger.begin("turn-0914", "g-a", "api_priv_a", "laifu")
    folder = "20261219-" + "c" * 32
    path = tmp_path / "conduit" / "guest-files" / folder / "notes.txt"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"hi")
    ledger.add_upload(folder, "g-a", "notes.txt", 2, "0" * 64)
    ledger.set_upload_chat(folder, "api_priv_a")

    def no_writer(*args, **kwargs):
        raise AssertionError("the gateway's hooks read the ledger read-only")

    monkeypatch.setattr(guest_rules.guest_ledger, "Ledger", no_writer)
    assert not _blocked(_tool("api_priv_a", "read_file", {"path": str(path)}))


def test_the_child_parents_cap_evicts_one_entry_not_every_running_child(monkeypatch):
    monkeypatch.setattr(plugin, "_CHILD_PARENTS_MAX", 2)
    monkeypatch.setattr(plugin, "_child_parents", {})
    monkeypatch.setattr(plugin, "_child_sessions", set())
    for child in ("child-1", "child-2", "child-3"):
        plugin._subagent_start(parent_session_id="parent", child_session_id=child, child_goal="g")
    with plugin._children_lock:
        assert set(plugin._child_parents) == {"child-2", "child-3"}
        assert all(parent == "parent" for parent in plugin._child_parents.values())


def test_a_locked_ledger_holds_the_owner_under_two_seconds(ledger, home):
    import time
    ledger.begin("turn-0942", "g-a", "api_priv_a", "laifu")
    holder = sqlite3.connect(ledger.path, isolation_level=None)
    holder.execute("PRAGMA journal_mode=DELETE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        result = _tool("owner_chat", plugin.call_tool.TOOL_NAME)
        assert _blocked(result) and "try again" in result["message"].lower()
        assert time.monotonic() - started < 2.0
    finally:
        holder.execute("ROLLBACK")
        holder.close()
