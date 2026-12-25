"""Hermes sets up Inbox feeds when asked: the conduit_feed_manage tool, and the prompt
that has the user confirm each change."""

import json
import sys
import types

import pytest

from test_feeds import ROOT, _load, feeds, store  # noqa: F401
from test_turn_end_pushes import plugin

tool = _load("conduit_push.feed_manage_tool", ROOT / "feed_manage_tool.py")
NAME = "conduit_feed_manage"


@pytest.fixture(autouse=True)
def person(monkeypatch, tmp_path):
    """The user at Hermes' confirmation prompt: what they were asked, and what they answer."""
    made = types.SimpleNamespace(asked=[], answer="accept", meanwhile=lambda: None)

    def consent(message, description, *, surface, title):
        made.asked.append(message)
        made.meanwhile()
        return made.answer

    prompt, package = types.ModuleType("approval.prompt"), types.ModuleType("approval")
    prompt.request_elicitation_consent = consent
    package.__path__, package.prompt = [], prompt
    monkeypatch.setitem(sys.modules, "approval", package)
    monkeypatch.setitem(sys.modules, "approval.prompt", prompt)
    monkeypatch.setattr(tool, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_default_hermes_root", lambda: tmp_path, raising=False)
    return made


def _run(store, **args):  # noqa: F811
    return json.loads(tool.handle(args, session_id="s", store=store))


# --- What it does on a yes ----------------------------------------------------------------------


def test_a_feed_is_made_with_its_folder_and_push_setting(store, person):  # noqa: F811
    made = _run(store, action="create", name="Backups", group="Home lab", push="notify")
    assert person.asked == ["Make an Inbox feed “Backups” in the folder “Home lab”. Notifications: Notify"]
    [feed] = store.feeds()
    assert (feed["name"], feed["group"], feed["push"]) == ("Backups", "Home lab", "notify")
    assert made["feed"] == {"id": feed["id"], "name": "Backups", "group": "Home lab", "push": "notify", "muted": False}


def test_a_feed_made_without_a_push_setting_gets_conduits_default(store, person):  # noqa: F811
    assert _run(store, action="create", name="Backups")["feed"]["push"] == feeds.DEFAULT_PUSH
    assert person.asked[0].endswith("Notifications: Badge only")


def test_a_feed_is_renamed_moved_and_muted(store, person):  # noqa: F811
    feed = store.create_feed("Backups", group="Old", push="notify")
    _run(store, action="update", feed="backups", name="Server backups", group="Home lab", muted=True)
    after = store.feed(feed["id"])
    assert (after["name"], after["group"], after["muted"], after["push"]) == ("Server backups", "Home lab", True, "notify")
    assert after["token"] == feed["token"]
    _run(store, action="update", feed=feed["id"], group="", muted=False)
    assert person.asked == [
        "Change the Inbox feed “Backups”: rename it “Server backups”, move it to the folder “Home lab”, mute it",
        "Change the Inbox feed “Server backups”: take it out of the folder “Home lab”, unmute it"]


def test_the_prompt_shows_the_name_the_store_keeps(store, person):  # noqa: F811
    made = _run(store, action="create", name="Back\u202eups\n" + "x" * 80)
    assert f"“{made['feed']['name']}”" in person.asked[0] and "\n" not in person.asked[0]


# --- Nothing changes without a yes -----------------------------------------------------------------


@pytest.mark.parametrize("answer", ["decline", "cancel", "", None])
def test_anything_but_a_yes_changes_nothing(store, person, answer):  # noqa: F811
    store.create_feed("Backups")
    before = store.feeds()
    person.answer = answer
    assert _run(store, action="create", name="New")["error"] == "not_confirmed"
    assert _run(store, action="update", feed="Backups", muted=True)["error"] == "not_confirmed"
    assert store.feeds() == before and len(person.asked) == 2


def test_the_same_change_is_asked_for_every_time(store, person):  # noqa: F811
    _run(store, action="create", name="Backups")
    store.delete_feed(store.feeds()[0]["id"])
    person.answer = "decline"
    assert _run(store, action="create", name="Backups")["error"] == "not_confirmed"
    assert len(person.asked) == 2 and store.feeds() == []


def test_a_prompt_that_fails_changes_nothing(store, person):  # noqa: F811
    def fails():
        raise RuntimeError("no surface")

    person.meanwhile = fails
    assert _run(store, action="create", name="Backups")["error"] == "unavailable"
    assert store.feeds() == []


def test_a_hermes_without_the_prompt_refuses(store, monkeypatch):  # noqa: F811
    for name in ("approval", "approval.prompt", "tools.approval_prompt"):
        monkeypatch.setitem(sys.modules, name, None)
    assert _run(store, action="create", name="Backups")["error"] == "unsupported"
    assert store.feeds() == []


def test_a_yes_covers_only_what_the_user_was_shown(store, person):  # noqa: F811
    """The feeds change in Conduit while the prompt waits."""
    store.create_feed("Backups", group="Old")
    person.meanwhile = lambda: store.update_feed(store.feeds()[0]["id"], {"group": "New"})
    assert _run(store, action="update", feed="Backups", group="New", muted=True)["error"] == "changed"
    assert not store.feeds()[0]["muted"]
    person.meanwhile = lambda: store.create_feed("Doors")
    assert _run(store, action="create", name="Doors")["error"] == "exists"
    assert [feed["name"] for feed in store.feeds()] == ["Backups", "Doors"]


def test_a_subagent_is_refused_and_the_user_isnt_asked(store, person):  # noqa: F811
    answer = json.loads(tool.handle({"action": "create", "name": "Backups"}, session_id="child",
                                    is_child=lambda session: session == "child", store=store))
    assert answer["error"] == "subagent" and store.feeds() == [] and person.asked == []


# --- What it turns down without asking ------------------------------------------------------------


@pytest.mark.parametrize("args,error", [
    ({"action": "create"}, "malformed"),
    ({"action": "create", "name": " \u200b "}, "malformed"),
    ({"action": "create", "name": "backups"}, "exists"),
    ({"action": "create", "name": "New", "push": "loud"}, "malformed"),
    ({"action": "create", "name": "New", "group": 7}, "malformed"),
    ({"action": "update", "muted": True}, "invalid"),
    ({"action": "update", "feed": "nope", "muted": True}, "not_found"),
    ({"action": "update", "feed": "Backups"}, "unchanged"),
    ({"action": "update", "feed": "Backups", "muted": False, "name": "Backups"}, "unchanged"),
    ({"action": "update", "feed": "Backups", "muted": "yes"}, "malformed"),
    ({"action": "update", "feed": "Backups", "name": "Doors"}, "exists"),
    ({"action": "update", "feed": "Backups", "push": "notify"}, "invalid"),
    ({"action": "delete", "feed": "Backups"}, "invalid"),
    ({"action": "rotate", "feed": "Backups"}, "invalid"),
])
def test_a_request_that_cant_be_made_is_refused_and_never_asked(store, person, args, error):  # noqa: F811
    store.create_feed("Backups")
    store.create_feed("Doors")
    before = store.feeds()
    assert _run(store, **args)["error"] == error
    assert store.feeds() == before and person.asked == []


# --- What stays in Conduit ---------------------------------------------------------------------------


def test_no_answer_holds_the_address_or_the_token(store, person):  # noqa: F811
    made = _run(store, action="create", name="Backups")
    [feed] = store.feeds()
    changed = _run(store, action="update", feed="Backups", muted=True)
    for shown in (person.asked, made, changed):
        assert feed["token"] not in json.dumps(shown) and "/feeds/" not in json.dumps(shown)


@pytest.mark.parametrize("saved", [None, {"enabled": False}, {"enabled": True}])
def test_making_a_feed_never_touches_the_listener(store, tmp_path, saved):  # noqa: F811
    listener = tool.feed_listener
    if saved is not None:
        listener.write_settings(tmp_path, **saved)
    path = listener.settings_path(tmp_path)
    before = path.read_bytes() if path.exists() else None
    note = _run(store, action="create", name="Backups")["note"]
    assert (path.read_bytes() if path.exists() else None) == before
    assert ("listener is off" in note) is (saved != {"enabled": True})


# --- Who gets the tool ---------------------------------------------------------------------------------


def test_rooms_and_their_work_never_get_the_tool():
    assert NAME in plugin.room_rules.NEVER and NAME in plugin.work_tool.LINKED_WORKER_NEVER
    assert NAME not in plugin.guest_rules.GUEST_CONDUIT_TOOLS


def test_the_tool_registers_and_the_manifest_lists_it():
    registered = []
    tool.register(types.SimpleNamespace(register_tool=lambda **kwargs: registered.append(kwargs)),
                  is_child=lambda session: False)
    [entry] = registered
    assert entry["name"] == NAME and entry["toolset"] == "conduit"
    assert f"  - {NAME}\n" in (ROOT / "plugin.yaml").read_text()
