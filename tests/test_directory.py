"""The bot directory (directory_store, directory_tool, dashboard/api/directory.py, and its place in work_ask,
work_reply, work_progress and the Bot Chat's note): who has what, discovered with no model call, never an
authorization."""

import json
import time

import pytest

from test_work import (BOT_CHAT, CHATS, NAHIDA_CHAT, as_bot, batched, bots, call, home, hermes, on,  # noqa: F401
                       store_mod, work)
from test_turn_end_pushes import ROOT, _load

ds = _load("conduit_push.directory_store", ROOT / "directory_store.py")
dt = _load("conduit_push.directory_tool", ROOT / "directory_tool.py")


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def directory(tmp_path):
    return ds.Directory(tmp_path, clock=Clock())


def passport(**extra):
    return {"title": "Eric's passport scan", "summary": "Scan and number, valid to 2031", "relation": "has",
            "category": "identity", "aliases": ["passport", "travel documents", "ID"], **extra}


def recipes(**extra):
    return {"title": "Family recipes", "relation": "maintains", "category": "knowledge",
            "aliases": ["cooking", "dinner ideas"], **extra}


# The store -------------------------------------------------------------------------------------------------

def test_an_entry_has_a_global_id_an_origin_and_a_revision(directory):
    entry = directory.add("finn", recipes())
    again = directory.add("finn", recipes(title="Grandma's recipes"))
    assert entry["id"] != again["id"] and len(entry["id"]) == 36 and entry["id"][14] == "7"
    assert entry["origin"] == again["origin"] == directory.origin(), "minted once for the installation"
    assert entry["rev"] == 1
    changed = directory.update("finn", entry["id"], {"summary": "Kept in Notes"})
    assert changed["rev"] == 2


def test_a_removed_entry_leaves_a_tombstone_with_no_text(directory):
    entry = directory.add("finn", recipes())
    directory.remove("finn", entry["id"])
    gone = directory.get(entry["id"])
    assert gone["deleted"] and gone["rev"] == 2 and gone["title"] == "" and gone["aliases"] == []
    assert directory.search(["recipes"], "finn", {"finn"})[0] == []


def test_normal_categories_default_to_my_bots_and_sensitive_ones_to_private(directory):
    food = directory.add("finn", recipes())
    papers = directory.add("finn", passport())
    assert papers["sensitive"]
    assert directory.can_discover(food, "vanessa") and not directory.can_discover(papers, "vanessa")
    assert directory.can_discover(papers, "finn"), "the owner always does"
    found, withheld = directory.search(["passport"], "vanessa", {"finn", "vanessa"})
    assert found == [] and withheld == 1, "absent, never 'exists but hidden'; only counted"


def test_a_category_policy_is_set_once_for_every_entry_in_it(directory):
    papers = directory.add("finn", passport())
    directory.set_policy("identity", "my_bots")
    assert directory.search(["passport"], "vanessa", {"finn", "vanessa"})[0][0]["id"] == papers["id"]
    directory.set_policy("identity", "selected", ["vanessa"])
    assert directory.can_discover(directory.get(papers["id"]), "vanessa")
    assert not directory.can_discover(directory.get(papers["id"]), "raiden")


def test_a_policy_change_gives_every_entry_in_the_category_a_new_revision(directory):
    papers = directory.add("finn", passport())
    directory.set_policy("identity", "my_bots")
    directory.set_policy("identity", "private")
    assert directory.get(papers["id"])["rev"] == 3, "so a later sync carries the change, a revocation included"


def test_a_bot_can_only_narrow_and_only_the_user_widens(directory):
    food = directory.add("finn", recipes(visibility="private"))
    assert not directory.can_discover(food, "vanessa")
    # A bot asking for my_bots gets the category's policy, never wider.
    food = directory.update("finn", food["id"], {"visibility": "my_bots"})
    assert not directory.can_discover(food, "vanessa"), "a bot can't widen past its own narrowing"
    food = directory.update(None, food["id"], {"visibility": "my_bots"}, by="user")
    assert directory.can_discover(food, "vanessa")
    papers = directory.add("finn", passport(visibility="selected", bots=["vanessa"]))
    assert not directory.can_discover(papers, "vanessa"), "the private policy still bounds a bot's selection"
    papers = directory.update(None, papers["id"], {"visibility": "selected", "bots": ["vanessa"]}, by="user")
    assert directory.can_discover(papers, "vanessa"), "the user's own pick stands"


def test_a_bot_marking_something_sensitive_makes_it_private(directory):
    notes = directory.add("finn", recipes(sensitive=True))
    assert not directory.can_discover(notes, "vanessa")


def test_sensitive_narrows_a_bots_own_setting_and_an_update_too(directory):
    picked = directory.add("finn", recipes(sensitive=True, visibility="selected", bots=["vanessa"]))
    assert not directory.can_discover(picked, "vanessa"), "sensitive is Private, as the tool says"
    shared = directory.add("finn", recipes(title="Dinner list"))
    assert directory.can_discover(shared, "vanessa")
    marked = directory.update("finn", shared["id"], {"sensitive": True})
    assert not directory.can_discover(marked, "vanessa")
    opened = directory.update(None, shared["id"], {"visibility": "my_bots"}, by="user")
    assert directory.can_discover(opened, "vanessa"), "the user may open it up again"
    papers = directory.add("finn", passport())
    moved = directory.update("finn", papers["id"], {"category": "documents"})
    assert moved["sensitive"] and not directory.can_discover(moved, "vanessa"), "moving it doesn't open it"
    directory.set_policy("identity", "my_bots")
    widened = directory.add("finn", passport(title="Old passport"))
    kept = directory.update("finn", widened["id"], {"category": "identity", "summary": "Expired"})
    assert directory.can_discover(kept, "vanessa"), "naming the same category keeps the user's widening"
    said_no = directory.add("finn", recipes(title="Shopping", sensitive="false"))
    assert not said_no["sensitive"] and directory.can_discover(said_no, "vanessa"), '"false" is no'


def test_find_matches_aliases_and_ranks_maintains_first(directory):
    directory.add("finn", passport(relation="has"))
    keeper = directory.add("vanessa", passport(relation="maintains", title="Passport renewal file"))
    directory.set_policy("identity", "my_bots")
    found, _ = directory.search(["travel documents"], "raiden", {"finn", "vanessa", "raiden"})
    assert [entry["id"] for entry in found][0] == keeper["id"] and len(found) == 2


def test_an_entry_of_a_bot_gone_from_the_roster_isnt_found(directory):
    directory.add("finn", recipes())
    assert directory.search(["recipes"], "vanessa", {"vanessa"})[0] == []


def test_searching_never_counts_as_freshness(directory):
    entry = directory.add("finn", recipes())
    directory.clock.now += 200 * 86400
    directory.bump([entry["id"]], "found")
    directory.bump([entry["id"]], "asked")
    entry = directory.get(entry["id"])
    assert (entry["found"], entry["asked"]) == (1, 1)
    assert ds.needs_confirmation(entry, directory.clock.now)


def test_an_old_entry_needs_confirmation_but_stays_findable(directory):
    entry = directory.add("finn", passport(check_every="yearly"))
    directory.set_policy("identity", "my_bots")
    directory.clock.now += 3 * 365 * 86400
    assert ds.needs_confirmation(directory.get(entry["id"]), directory.clock.now)
    assert directory.search(["passport"], "vanessa", {"finn", "vanessa"})[0][0]["id"] == entry["id"]


def test_only_the_owner_saying_provided_or_reaffirming_confirms(directory):
    entry = directory.add("finn", recipes())
    directory.clock.now += 200 * 86400
    directory.mark(entry["id"], state="provided")
    assert not ds.needs_confirmation(directory.get(entry["id"]), directory.clock.now)
    directory.clock.now += 200 * 86400
    directory.update("finn", entry["id"], {}, confirm=True)
    assert directory.get(entry["id"])["confirmed_how"] == "reaffirmed"


def test_no_longer_held_and_moved_flag_the_entry(directory):
    entry = directory.add("finn", recipes())
    directory.mark(entry["id"], state="moved", detail="Raiden")
    flagged = directory.get(entry["id"])
    assert flagged["flag"] == "moved" and flagged["flag_detail"] == "Raiden"


def test_an_existence_check_is_not_a_confirmation(directory, tmp_path):
    scan = tmp_path / "passport.pdf"
    scan.write_text("x")
    entry = directory.add("finn", passport(via=str(scan)))
    directory.clock.now += 400 * 86400
    directory.sweep_files("finn", tmp_path)
    checked = directory.get(entry["id"])
    assert checked["check_ok"] is True and checked["checked_at"] == directory.clock.now
    assert ds.needs_confirmation(checked, directory.clock.now), "a present file leaves needs confirmation as it is"
    scan.unlink()
    directory.clock.now += 2 * 86400
    directory.sweep_files("finn", tmp_path)
    assert directory.get(entry["id"])["flag"] == "check_failed"
    scan.write_text("x")
    directory.clock.now += 2 * 86400
    directory.sweep_files("finn", tmp_path)
    assert directory.get(entry["id"])["flag"] == "", "a file back clears only the check's own flag"


def test_the_existence_sweep_runs_at_most_once_a_day(directory, tmp_path):
    scan = tmp_path / "a.pdf"
    scan.write_text("x")
    directory.add("finn", recipes(via=str(scan)))
    assert directory.sweep_files("finn", tmp_path) == 1
    assert directory.sweep_files("finn", tmp_path) == 0


def test_a_bot_keeps_at_most_sixty_entries_and_nothing_is_dropped(directory, monkeypatch):
    monkeypatch.setattr(ds, "MAX_LIVE", 3)
    for index in range(3):
        directory.add("finn", recipes(title=f"Recipes {index}"))
    with pytest.raises(ds.DirectoryFull):
        directory.add("finn", recipes(title="One more"))
    assert len(directory.owned("finn")) == 3


def test_two_bots_maintaining_the_same_thing_are_a_conflict(directory):
    first = directory.add("raiden", {"title": "Deploy keys", "relation": "maintains", "category": "access",
                                     "aliases": ["deploy keys", "ssh keys"]})
    second = directory.add("zhongli", {"title": "Deploy keys for prod", "relation": "maintains",
                                       "category": "access", "aliases": ["deploy keys"]})
    assert [entry["id"] for entry in directory.conflicts(second)] == [first["id"]]
    copy = directory.add("finn", {"title": "Deploy keys", "relation": "has", "category": "access"})
    assert directory.conflicts(copy) == [], "a copy isn't a second maintainer"
    # access is Private by default: a bot is never told of an entry it couldn't find.
    assert directory.conflicts(second, viewer="zhongli") == []
    directory.set_policy("access", "my_bots")
    assert [entry["id"] for entry in directory.conflicts(second, viewer="zhongli")] == [first["id"]]


def test_a_bot_gone_from_the_roster_is_no_conflict(directory):
    # notifier#1226: search() hides a removed profile's entries, so conflicts() mustn't name it either.
    directory.set_policy("access", "my_bots")
    gone = directory.add("gonebot", {"title": "Deploy keys", "relation": "maintains", "category": "access",
                                     "aliases": ["deploy keys", "ssh keys"]})
    mine = directory.add("zhongli", {"title": "Deploy keys for prod", "relation": "maintains",
                                     "category": "access", "aliases": ["deploy keys"]})
    assert directory.conflicts(mine, viewer="zhongli", roster={"zhongli", "raiden"}) == []
    assert [entry["id"] for entry in directory.conflicts(mine, viewer="zhongli", roster={"zhongli", "gonebot"})] == [
        gone["id"]], "a bot still on the roster is still a conflict"
    assert [entry["id"] for entry in directory.conflicts(mine)] == [gone["id"]], "the user's view keeps every entry"


def test_entries_refuse_what_doesnt_fit(directory):
    for endless in ("inf", "1e400"):
        with pytest.raises(ds.DirectoryError):
            directory.add("finn", recipes(check_every=endless))
    with pytest.raises(ds.DirectoryError):
        directory.add("finn", recipes(category="secrets"))
    with pytest.raises(ds.DirectoryError):
        directory.add("finn", recipes(summary="x" * 300))
    with pytest.raises(ds.DirectoryError):
        directory.add("finn", recipes(check_every="hourly"))
    with pytest.raises(ds.DirectoryError):
        directory.update("raiden", directory.add("finn", recipes())["id"], {"title": "Mine now"})


# The tool, in the Bot Chat and asks ------------------------------------------------------------------------

def test_the_bot_chats_note_says_when_to_search_the_directory(bots, hermes):
    note = work.note_for(bots["hermes"], BOT_CHAT) if hasattr(work, "note_for") else None
    assert dt.NOTE_LINE.startswith("When you need an existing resource")
    assert "work_directory" in work.TOOLS and work.SCHEMAS["work_directory"]["name"] == "work_directory"
    if note is not None:
        assert dt.NOTE_LINE in note


def test_a_bot_registers_and_another_finds_it_with_no_model_call(bots, hermes, monkeypatch):
    added = call("work_directory", {"action": "add", "title": "Family recipes", "relation": "maintains",
                                    "category": "knowledge", "aliases": ["cooking"]})
    assert added["ok"] and "My bots" in added["note"] and "all of the user's bots" in added["note"]
    as_bot(monkeypatch, bots, "nahida")
    found = call("work_directory", {"action": "find", "query": ["cooking", "dinner"]}, session_id=NAHIDA_CHAT)
    row, = found["entries"]
    assert row["bot"] == "Furina" and row["relation"] == "maintains" and row["state"].startswith("confirmed by Furina")
    assert "no right to it" in found["note"]
    assert not hermes.named("prompt.submit"), "finding starts no turn"


def test_a_sensitive_registration_says_it_is_private(bots, hermes, monkeypatch):
    added = call("work_directory", {"action": "add", "title": "Eric's passport scan", "category": "identity",
                                    "aliases": ["passport"]})
    assert "Private" in added["note"] and "identity documents" in added["note"]
    as_bot(monkeypatch, bots, "nahida")
    assert call("work_directory", {"action": "find", "query": ["passport"]}, session_id=NAHIDA_CHAT)["entries"] == []


def test_a_secret_is_refused(bots, hermes, monkeypatch):
    monkeypatch.setattr(work, "_masked", lambda text: text.replace("hunter2", "***"))
    refused = call("work_directory", {"action": "add", "title": "Router password hunter2", "category": "access"})
    assert refused["error"] == "secret" and not ds.Directory(bots["hermes"]).owned("default")


def test_an_ask_naming_an_entry_carries_it_and_provided_confirms_it(bots, hermes, monkeypatch):
    as_bot(monkeypatch, bots, "nahida")
    entry_id = call("work_directory", {"action": "add", "title": "Family recipes", "relation": "maintains",
                                       "category": "knowledge", "aliases": ["cooking"]},
                    session_id=NAHIDA_CHAT)["id"]
    directory = ds.Directory(bots["hermes"])
    later = time.time() + 400 * 86400
    as_bot(monkeypatch, bots, "hermes")
    asked = call("work_ask", {"bot": "nahida", "text": "Send the lasagna recipe", "entry": entry_id})
    assert asked["ok"]
    assert directory.get(entry_id)["asked"] == 1
    work.flush_wakes()
    (_, params, _), = hermes.named("prompt.submit")
    assert entry_id in params["text"] and "entry_state" in params["text"] and "you decide" in params["text"]
    as_bot(monkeypatch, bots, "nahida")
    replied = call("work_reply", {"ref": "A1", "text": "Here it is.", "entry_state": "provided"},
                   session_id=NAHIDA_CHAT)
    assert replied["ok"] and "confirmed as current" in replied["note"]
    assert directory.get(entry_id)["confirmed_how"] == "provided"
    assert not ds.needs_confirmation(directory.get(entry_id), time.time()) and later


def test_provided_for_an_entry_removed_since_the_ask_confirms_nothing(bots, hermes, monkeypatch):
    as_bot(monkeypatch, bots, "nahida")
    entry_id = call("work_directory", {"action": "add", "title": "Family recipes", "category": "knowledge"},
                    session_id=NAHIDA_CHAT)["id"]
    as_bot(monkeypatch, bots, "hermes")
    call("work_ask", {"bot": "nahida", "text": "Send the lasagna recipe", "entry": entry_id})
    as_bot(monkeypatch, bots, "nahida")
    call("work_directory", {"action": "remove", "id": entry_id}, session_id=NAHIDA_CHAT)
    replied = call("work_reply", {"ref": "A1", "text": "Here.", "entry_state": "provided"}, session_id=NAHIDA_CHAT)
    assert "removed" in replied["note"] and "confirmed" not in replied["note"]


def test_an_unrelated_answer_changes_nothing(bots, hermes, monkeypatch):
    as_bot(monkeypatch, bots, "nahida")
    entry_id = call("work_directory", {"action": "add", "title": "Family recipes", "relation": "maintains",
                                       "category": "knowledge"}, session_id=NAHIDA_CHAT)["id"]
    before = ds.Directory(bots["hermes"]).get(entry_id)
    as_bot(monkeypatch, bots, "hermes")
    call("work_ask", {"bot": "nahida", "text": "Send the lasagna recipe", "entry": entry_id})
    as_bot(monkeypatch, bots, "nahida")
    call("work_reply", {"ref": "A1", "text": "What's lasagna?"}, session_id=NAHIDA_CHAT)
    after = ds.Directory(bots["hermes"]).get(entry_id)
    assert (after["confirmed_at"], after["flag"]) == (before["confirmed_at"], "")


def test_an_ask_cant_name_an_entry_the_asker_cant_discover_or_another_bots(bots, hermes, monkeypatch):
    as_bot(monkeypatch, bots, "nahida")
    hidden = call("work_directory", {"action": "add", "title": "Passport", "category": "identity"},
                  session_id=NAHIDA_CHAT)["id"]
    shared = call("work_directory", {"action": "add", "title": "Recipes", "category": "knowledge"},
                  session_id=NAHIDA_CHAT)["id"]
    as_bot(monkeypatch, bots, "hermes")
    assert call("work_ask", {"bot": "nahida", "text": "Passport?", "entry": hidden})["error"] == "entry"
    assert call("work_ask", {"bot": "raiden", "text": "Recipes?", "entry": shared})["error"] == "entry"


def test_answering_an_ask_with_no_entry_suggests_registering(bots, hermes, monkeypatch):
    call("work_ask", {"bot": "nahida", "text": "Do you have the router manual?"})
    as_bot(monkeypatch, bots, "nahida")
    replied = call("work_reply", {"ref": "A1", "text": "It's in ~/Documents/manuals."}, session_id=NAHIDA_CHAT)
    assert dt.REPLY_HINT in replied["note"]
    call("work_directory", {"action": "add", "title": "Router manual", "category": "documents",
                            "aliases": ["router manual"]}, session_id=NAHIDA_CHAT)
    as_bot(monkeypatch, bots, "hermes")
    call("work_ask", {"bot": "nahida", "text": "Do you have the router manual again?"})
    as_bot(monkeypatch, bots, "nahida")
    again = call("work_reply", {"ref": "A2", "text": "Same place."}, session_id=NAHIDA_CHAT)
    assert dt.REPLY_HINT not in again["note"], "it has an entry for it now"


def test_a_workstream_finds_but_registers_only_through_holds(bots, hermes, monkeypatch):
    started = call("work_start", {"title": "Scan the passport", "instructions": "Scan it."})
    row = store_mod.Store(bots["hermes"]).get(started["ref"])
    worker = row.session_id
    refused = call("work_directory", {"action": "add", "title": "Scan", "category": "identity"}, session_id=worker)
    assert refused["error"] == "workstream"
    assert call("work_directory", {"action": "find", "query": ["scan"]}, session_id=worker)["ok"]
    reported = call("work_progress", {"holds": [{"title": "Eric's passport scan", "category": "identity",
                                                  "aliases": ["passport"]}]}, session_id=worker)
    assert reported["ok"] and "Registered" in reported["note"]
    entry, = ds.Directory(bots["hermes"]).owned("default")
    assert entry["source"] == started["ref"]


def test_holds_past_four_and_a_failed_report_say_what_was_registered(bots, hermes, monkeypatch):
    started = call("work_start", {"title": "File the papers", "instructions": "File them."})
    worker = store_mod.Store(bots["hermes"]).get(started["ref"]).session_id
    five = [{"title": f"Paper {index}", "category": "documents"} for index in range(5)]
    reported = call("work_progress", {"holds": five}, session_id=worker)
    assert "first 4" in reported["note"] and len(ds.Directory(bots["hermes"]).owned("default")) == 4
    failed = call("work_progress", {"holds": [{"title": "Receipt", "category": "documents"}], "steps": {"bad": 1}},
                  session_id=worker)
    assert not failed["ok"] and "don't send those again" in failed["note"] and "Receipt" in failed["note"]
    # A hold that was refused isn't claimed as registered.
    refused = call("work_progress", {"holds": [{"title": "Thing", "category": "nope"}], "steps": {"bad": 1}},
                   session_id=worker)
    assert not refused["ok"] and "not registered" in refused["note"] and "don't send those again" not in refused["note"]
    assert "Nothing was changed." in refused["note"]


def test_the_owners_board_shows_at_most_two_lines(bots, hermes, monkeypatch):
    directory = ds.Directory(bots["hermes"])
    here = work._here(bots["hermes"])
    old = [directory.add("default", recipes(title=f"Recipes {index}")) for index in range(3)]
    for entry in old:
        directory._run(lambda con, entry=entry: con.execute(
            "UPDATE entries SET confirmed_at = ? WHERE id = ?", (time.time() - 400 * 86400, entry["id"])))
    directory.mark(old[2]["id"], state="no_longer_held")
    lines = dt.board_lines(here)
    assert len(lines) == 2 and "no longer hold" in lines[0] and "still true?" in lines[1]


def _ghost(bots, owner="gonebot"):
    """A maintains entry left by a profile no longer on the host (notifier#1226), and a live bot's twin of it."""
    directory = ds.Directory(bots["hermes"])
    return directory, directory.add(owner, recipes(aliases=["cooking", "dinner ideas", "family recipes"]))


def test_a_removed_bots_entry_is_named_nowhere(bots, hermes, monkeypatch):
    directory, ghost = _ghost(bots)
    added = call("work_directory", {"action": "add", "title": "Family recipes", "relation": "maintains",
                                    "category": "knowledge", "aliases": ["cooking"]})
    assert added["ok"] and "gonebot" not in added["note"] and "already maintains" not in added["note"]
    as_bot(monkeypatch, bots, "nahida")
    found = call("work_directory", {"action": "find", "query": ["cooking", "dinner"]}, session_id=NAHIDA_CHAT)
    assert ghost["id"] not in [row["id"] for row in found["entries"]]
    assert all("conflict" not in row for row in found["entries"])
    assert all("gonebot" not in line and "also says it maintains" not in line
               for line in dt.board_lines(work._here(bots["hermes"])))


def test_a_bot_still_on_the_host_is_still_a_conflict(bots, hermes, monkeypatch):
    _ghost(bots, owner="raiden")
    added = call("work_directory", {"action": "add", "title": "Family recipes", "relation": "maintains",
                                    "category": "knowledge", "aliases": ["cooking"]})
    assert "Raiden already maintains «Family recipes»" in added["note"]
    as_bot(monkeypatch, bots, "nahida")
    found = call("work_directory", {"action": "find", "query": ["cooking", "dinner"]}, session_id=NAHIDA_CHAT)
    assert {row["conflict"] for row in found["entries"]} == {"another bot also says it maintains this"}
    lines = dt.board_lines(work._here(bots["hermes"]))
    assert any("Raiden also says it maintains «Family recipes»" in line for line in lines)


# The routes ------------------------------------------------------------------------------------------------

def test_the_holds_list_and_policy_routes(bots, hermes, monkeypatch, tmp_path):
    api = pytest.importorskip("fastapi") and _plugin_api()
    monkeypatch.setattr(api.core, "_calls_home", lambda: bots["nahida"])
    monkeypatch.setattr(api.core, "_plugin_package_module", lambda name: _load(f"conduit_push.{name}",
                                                                                 ROOT / f"{name}.py"))
    directory = ds.Directory(bots["hermes"])
    papers = directory.add("nahida", passport())
    holds = api.directory.read_holds()
    row, = holds["entries"]
    assert row["visibility"]["level"] == "private" and row["category_name"] == "identity documents"
    assert {bot["profile"] for bot in holds["bots"]} >= {"nahida", "default", "raiden"}
    widened = api.directory.set_hold_visibility({"id": papers["id"], "visibility": "my_bots"})
    assert widened["entry"]["visibility"]["level"] == "my_bots"
    policy = api.directory.read_policy()
    identity = next(item for item in policy["categories"] if item["category"] == "identity")
    assert identity["sensitive"] and identity["level"] == "private"
    saved = api.directory.save_policy({"category": "identity", "level": "my_bots"})
    assert saved["category"]["level"] == "my_bots"
    assert api.directory.remove_hold({"id": papers["id"]}) == {"removed": papers["id"]}
    assert api.directory.read_holds()["entries"] == []
    with pytest.raises(api.core.TokenError):
        api.directory.remove_hold({"id": papers["id"]})


def _plugin_api():
    import importlib.util

    spec = importlib.util.spec_from_file_location("conduit_plugin_api_directory", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._api


def test_directory_connect_closes_on_ddl_error_and_caches_schema_and_ro_reads(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(ds, "_schema_ready", {})
    directory = ds.Directory(tmp_path)

    # If executescript fails inside _connect(), the opened sqlite connection must be closed.
    closed = []

    class FailingConn:
        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        def executescript(self, sql):
            raise sqlite3.OperationalError("simulated ddl failure")

        def close(self):
            closed.append(True)
            return self._real.close()

    real_connect = sqlite3.connect
    monkeypatch.setattr(ds.sqlite3, "connect", lambda *a, **k: FailingConn(real_connect(*a, **k)))
    with pytest.raises(sqlite3.OperationalError, match="simulated ddl failure"):
        directory._connect()
    assert closed == [True], "connection must be closed when DDL fails"

    # Restore real connect, verify schema is initialized once and subsequent reads use ?mode=ro.
    connect_calls = []

    def spy_connect(*args, **kwargs):
        connect_calls.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(ds.sqlite3, "connect", spy_connect)
    entry = directory.add("default", recipes())
    assert directory.get(entry["id"])["title"] == entry["title"]
    assert directory.metrics() == {}

    ro_calls = [(a, k) for a, k in connect_calls if k.get("uri") and "?mode=ro" in str(a[0])]
    assert len(ro_calls) >= 2, "reads after schema init should open read-only (?mode=ro)"

    # Subsequent writes for the same (realpath, st_dev, st_ino) + schema_version should not re-run executescript(_SCHEMA).
    real_schema = ds._SCHEMA
    monkeypatch.setattr(ds, "_SCHEMA", "INVALID SQL THAT MUST NOT RUN;")
    directory.count("finds")
    assert directory.metrics()["finds"] == 1

    # Dropping a table in place bumps PRAGMA schema_version, invalidating the cache on _read() and _connect().
    monkeypatch.setattr(ds, "_SCHEMA", real_schema)
    with real_connect(directory.path) as con:
        con.execute("DROP TABLE metrics")
    assert directory.metrics() == {}, "in-place schema drop must invalidate cache and recreate missing table"


def test_directory_fts5_transient_lock_does_not_disable_fts_or_poison_cache(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(ds, "_schema_ready", {})
    directory = ds.Directory(tmp_path)
    real_connect = sqlite3.connect
    fail_fts = [True]

    class LockOnFtsConn:
        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        def execute(self, sql, *args):
            if fail_fts[0] and "entries_fts" in sql:
                raise sqlite3.OperationalError("database is locked")
            return self._real.execute(sql, *args)

        def close(self):
            return self._real.close()

    monkeypatch.setattr(ds.sqlite3, "connect", lambda *a, **k: LockOnFtsConn(real_connect(*a, **k)))
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        directory._connect()
    assert directory._fts is None, "transient lock must not permanently disable FTS5"
    assert ds._schema_ready == {}, "failed init must not poison _schema_ready"

    fail_fts[0] = False
    con = directory._connect()
    con.close()
    assert directory._fts is True
    assert len(ds._schema_ready) == 1 and next(iter(ds._schema_ready.values()))[1] is True
