"""Hermes sets up Inbox feeds when asked: the conduit_feed_manage tool, and the prompt
that has the user confirm each change. And it files its own reports, in the feeds the user lets it."""

import json
import sqlite3
import sys
import types

import pytest

from test_feeds import ROOT, _load, feeds, store  # noqa: F401
from test_turn_end_pushes import plugin

feeds_tool = _load("conduit_push.feed_tool", ROOT / "feed_tool.py")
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
    assert made["feed"] == {"id": feed["id"], "name": "Backups", "group": "Home lab", "push": "notify", "muted": False,
                            "hermes_reports": False}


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


# --- Reports Hermes files itself -----------------------------------------------------------------------


@pytest.fixture
def sent(monkeypatch):
    events = []
    monkeypatch.setattr(tool.client, "enqueue", lambda event: events.append(event) or True)
    monkeypatch.setattr(tool, "bot_name", lambda: "Atlas")
    return events


def test_filing_waits_for_the_feeds_own_permission_and_then_asks_nobody(store, sent, person):  # noqa: F811
    feed = store.create_feed("Papers")
    refused = _run(store, action="report", feed="Papers", title="Three new papers")
    assert refused["error"] == "not_allowed" and store.feed(feed["id"])["reports"] == 0 and person.asked == []
    assert _run(store, action="update", feed="Papers", hermes_reports=True)["feed"]["hermes_reports"] is True
    assert person.asked == ["Change the Inbox feed “Papers”: let Hermes file its own reports in it without asking "
                            "again, including from scheduled jobs"]
    person.answer = "decline"  # as in a scheduled job, which has nobody to ask
    filed = _run(store, action="report", feed="Papers", title="Three new papers", body="- One\n- Two",
                 severity="warning", links=[{"title": "One", "url": "https://example.org/1"}])
    [kept] = store.reports()["reports"]
    assert (filed["id"], kept["title"], kept["severity"], kept["links"], kept["read"]) == (
        kept["id"], "Three new papers", "warning", [{"title": "One", "url": "https://example.org/1"}], False)
    assert len(person.asked) == 1


def test_a_feed_can_be_made_with_the_permission_in_one_yes(store, sent, person):  # noqa: F811
    _run(store, action="create", name="Papers", push="notify", hermes_reports=True)
    assert person.asked == ["Make an Inbox feed “Papers”. Notifications: Notify. Also let Hermes file its own reports "
                            "in it without asking again, including from scheduled jobs"]
    assert _run(store, action="report", feed="papers", title="One")["ok"]


def test_the_permission_can_be_taken_back_and_then_waits_for_a_new_yes(store, sent, person):  # noqa: F811
    store.create_feed("Papers", hermes_reports=True)
    _run(store, action="update", feed="Papers", hermes_reports=False)
    assert person.asked[-1].endswith("stop Hermes filing reports in it")
    person.answer = "decline"
    assert _run(store, action="update", feed="Papers", hermes_reports=True)["error"] == "not_confirmed"
    assert _run(store, action="report", feed="Papers", title="One")["error"] == "not_allowed"


def test_a_report_of_hermes_is_marked_as_its_own_and_a_scripts_isnt(store, sent):  # noqa: F811
    feed = store.create_feed("Papers", hermes_reports=True)
    store.post(feed["id"], feeds.parse_report(b"From a script\nHello", "text/plain"))
    store.clock.now += 1
    _run(store, action="report", feed="Papers", title="Hers", body="Hello")
    store.clock.now += 1
    _run(store, action="report", feed="Papers", title="Bare")
    bare, hers, script = store.reports()["reports"]
    assert (script["by"], script["body"]) == (None, "Hello")
    assert (hers["by"], hers["body"]) == ("hermes", "Hello\n\n*Filed by Hermes*")
    assert (bare["by"], bare["body"]) == ("hermes", "*Filed by Hermes*")
    assert store.report(hers["id"])["by"] == "hermes"
    read = json.loads(feeds_tool.handle({"action": "recent"}, store=store))["reports"]
    assert [report.get("by") for report in read] == ["hermes", "hermes", None]


@pytest.mark.parametrize("args,error", [
    ({}, "malformed"), ({"title": "T", "severity": "fatal"}, "malformed"), ({"title": "T", "body": 7}, "malformed"),
    ({"title": "T", "links": [{"url": "javascript:alert(1)"}]}, "malformed"), ({"title": "T", "id": "a b"}, "malformed"),
    ({"title": "T", "body": "x" * feeds.MAX_BODY_CHARS}, "too_large"), ({"title": "T", "feed": "nope"}, "not_found"),
    ({"title": "T", "feed": ""}, "invalid"),
])
def test_a_report_follows_a_scripts_rules(store, sent, args, error):  # noqa: F811
    feed = store.create_feed("Papers", hermes_reports=True)
    assert _run(store, **{"action": "report", "feed": "Papers", **args})["error"] == error
    assert store.feed(feed["id"])["reports"] == 0 and sent == []


def test_a_report_sent_twice_is_filed_and_pushed_once(store, sent):  # noqa: F811
    store.create_feed("Papers", push="notify", hermes_reports=True)
    call = dict(action="report", feed="Papers", title="One", id="digest:1")
    first, again = _run(store, **call), _run(store, **call)
    assert (first["duplicate"], again["duplicate"], again["id"]) == (False, True, first["id"]) and len(sent) == 1


def test_the_same_id_from_a_script_and_from_hermes_is_two_reports(store, sent):  # noqa: F811
    feed = store.create_feed("Papers", hermes_reports=True)
    script = feeds.parse_report(b'{"title": "Script", "id": "digest:1"}')
    call = dict(action="report", feed="Papers", title="Hers", id="digest:1")
    assert not _run(store, **call)["duplicate"] and not store.post(feed["id"], script)["duplicate"]
    assert _run(store, **call)["duplicate"] and store.post(feed["id"], script)["duplicate"]
    assert sorted((report["title"], report["by"]) for report in store.reports()["reports"]) == [
        ("Hers", "hermes"), ("Script", None)]


@pytest.mark.parametrize("dot", feeds.INBOX_DOT_SETTINGS)
def test_the_inbox_dot_setting_and_the_permission_never_touch_each_other(store, sent, dot):  # noqa: F811
    feed = store.create_feed("Papers")
    kept = store.update_feed(feed["id"], {"inbox_dot": dot})
    assert (kept["inbox_dot"], kept["hermes_reports"]) == (dot, False)
    assert _run(store, action="report", feed="Papers", title="One")["error"] == "not_allowed"
    _run(store, action="update", feed="Papers", hermes_reports=True)
    assert _run(store, action="report", feed="Papers", title="One", severity="warning")["ok"]
    after = store.feed(feed["id"])
    assert (after["inbox_dot"], after["hermes_reports"]) == (dot, True)
    assert (after["unread"], after["dot_unread"]) == (1, 1 if dot in ("all", "warning") else 0)


def test_each_older_store_gains_only_the_columns_it_lacks(store, sent):  # noqa: F811
    """A store from the plugin with the Inbox dot (0.346.0), and one from before it."""
    feed = store.create_feed("Papers")
    store.update_feed(feed["id"], {"inbox_dot": "critical"})
    for gone, dot in ((("hermes_reports",), "critical"), (("hermes_reports", "inbox_dot"), "all")):
        with sqlite3.connect(store.path) as db:
            for column in gone:
                db.execute(f"ALTER TABLE feeds DROP COLUMN {column}")
        read = store.feed(feed["id"])
        assert (read["inbox_dot"], read["hermes_reports"]) == (dot, False)
        written = store.update_feed(feed["id"], {"pinned": True})
        assert (written["inbox_dot"], written["hermes_reports"]) == (dot, False)


@pytest.mark.parametrize("how", ["renamed", "moved out of the folder first"])
def test_a_feed_that_no_longer_matches_the_prompts_words_is_left_alone(store, person, how):  # noqa: F811
    feed = store.create_feed("Papers", group="Old")
    meanwhile, asked = (({"name": "Bills"}, {"muted": True}) if how == "renamed" else ({"group": "New"}, {"group": ""}))
    person.meanwhile = lambda: store.update_feed(feed["id"], meanwhile)
    assert _run(store, action="update", feed=feed["id"], **asked)["error"] == "changed"
    after = store.feed(feed["id"])
    assert (after["muted"], after["group"]) == (False, "Old" if how == "renamed" else "New")
    person.meanwhile = lambda: store.update_feed(feed["id"], {"pinned": True})  # nothing the prompt says
    assert _run(store, action="update", feed=feed["id"], **asked)["ok"]


def test_a_name_two_feeds_share_is_never_guessed(store, person, sent):  # noqa: F811
    first = store.create_feed("Papers", group="Work", hermes_reports=True)
    second = store.create_feed("papers", hermes_reports=True)
    for call in (dict(action="update", muted=True), dict(action="report", title="One")):
        assert _run(store, feed="Papers", **call)["error"] == "ambiguous"
    assert person.asked == [] and store.reports()["reports"] == []
    assert _run(store, action="update", feed=second["id"], muted=True)["ok"]
    assert _run(store, action="update", feed=first["id"], muted=True)["ok"]
    assert person.asked == ["Change the Inbox feed “papers” (in no folder): mute it",
                            "Change the Inbox feed “Papers” in the folder “Work”: mute it"]
    assert _run(store, action="report", feed=second["id"], title="One")["ok"]
    assert [report["feed"] for report in store.reports()["reports"]] == [second["id"]]


def test_a_long_name_cut_at_a_space_is_still_the_same_name(store, person):  # noqa: F811
    name = "x" * (feeds.MAX_NAME_CHARS - 1)
    store.create_feed(name)
    assert _run(store, action="create", name=name + " and more")["error"] == "exists"
    assert person.asked == []


@pytest.mark.parametrize("ids", [True, False])
def test_the_minutes_limit_holds_on_a_feed_that_keeps_few_reports(store, sent, ids):  # noqa: F811
    feed = store.create_feed("Papers", hermes_reports=True)
    store.update_feed(feed["id"], {"keep_reports": 10})
    answers = [_run(store, action="report", feed="Papers", title=str(n), **({"id": f"n:{n}"} if ids else {}))
               for n in range(feeds.REPORTS_A_MINUTE + 1)]
    assert all(answer["ok"] for answer in answers[:-1]) and answers[-1]["error"] == "rate_limited"
    assert store.feed(feed["id"])["reports"] == 10
    assert store.post(feed["id"], feeds.parse_report(b'{"title": "Script"}'))["id"]  # a script's own limit is apart


def test_a_feed_takes_a_minutes_reports_from_hermes_as_from_a_script(store, sent):  # noqa: F811
    store.create_feed("Papers", hermes_reports=True)
    answers = [_run(store, action="report", feed="Papers", title=str(n)) for n in range(feeds.REPORTS_A_MINUTE + 1)]
    assert all(answer["ok"] for answer in answers[:-1]) and answers[-1]["error"] == "rate_limited"
    store.clock.now += 61
    assert _run(store, action="report", feed="Papers", title="later")["ok"]


@pytest.mark.parametrize("push,muted,severity,level", [
    ("badge", False, "info", None), ("badge", False, "critical", "active"), ("notify", False, "info", "active"),
    ("time-sensitive", False, "info", "time-sensitive"), ("off", False, "critical", None),
    ("notify", True, "critical", None)])
def test_its_push_goes_by_the_feeds_setting(store, sent, push, muted, severity, level):  # noqa: F811
    feed = store.create_feed("Papers", push=push, hermes_reports=True)
    store.update_feed(feed["id"], {"muted": muted})
    filed = json.loads(tool.handle({"action": "report", "feed": "Papers", "title": "One", "severity": severity},
                                   store=store, profile=lambda: "work"))
    if level is None:
        assert sent == []
        return
    [event] = sent
    assert (event["type"], event["level"], event["profile"], event["title"], event["body"]) == (
        "feed.report", level, "work", "Papers", "One")
    assert event["feed"] == {"id": feed["id"], "report": filed["id"], "name": "Papers", "severity": severity}


def test_a_subagent_cant_file(store, sent):  # noqa: F811
    store.create_feed("Papers", hermes_reports=True)
    answer = json.loads(tool.handle({"action": "report", "feed": "Papers", "title": "One"}, session_id="child",
                                    is_child=lambda session: True, store=store))
    assert answer["error"] == "subagent" and store.feeds()[0]["reports"] == 0


def test_a_store_from_before_starts_without_the_permission_and_an_older_plugin_still_uses_it(store, sent):  # noqa: F811
    feed = store.create_feed("Papers")
    store.post(feed["id"], feeds.parse_report(b"Old one", "text/plain"))
    with sqlite3.connect(store.path) as db:
        db.execute("ALTER TABLE feeds DROP COLUMN hermes_reports")
        db.execute("ALTER TABLE reports DROP COLUMN by_hermes")
    before = store.path.read_bytes()
    assert store.feed(feed["id"])["hermes_reports"] is False and store.reports()["reports"][0]["by"] is None
    assert store.path.read_bytes() == before  # reading adds nothing
    assert _run(store, action="report", feed="Papers", title="One")["error"] == "not_allowed"
    store.update_feed(feed["id"], {"hermes_reports": True})
    assert _run(store, action="report", feed="Papers", title="One")["ok"]
    with sqlite3.connect(store.path) as db:  # as the plugin before this wrote them
        db.execute("INSERT INTO feeds (id, name, group_name, token, push, created, updated) VALUES "
                   "('f_0123456789ab', 'Old', '', 't', 'badge', 1, 1)")
        db.execute("INSERT INTO reports (id, feed, at, title, body, severity, links) VALUES "
                   "('r_0123456789abcdef', 'f_0123456789ab', ?, 'T', '', 'info', '[]')", (store.clock.now,))
    assert store.feed("f_0123456789ab")["hermes_reports"] is False
    assert store.report("r_0123456789abcdef")["by"] is None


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
