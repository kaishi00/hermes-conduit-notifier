"""Pulse and Inbox feeds (pulse_feeds): the candidate list reads unread
critical reports, each with a key a pick names it by, and a card about one
is put away once the report is read (Eric, 2026-12-11: Pulse may raise
unread critical reports only, under its usual bar)."""

import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from test_pulse import ROOT, SID, control, _load, report, store  # noqa: F401
from test_pulse_followup import live  # noqa: F401 — the fixture
from test_pulse_next import UTC, candidate, candidates

feed_store = _load("conduit_push.feed_store", ROOT / "feed_store.py")
learning = _load("conduit_push.pulse_learning", ROOT / "pulse_learning.py")
picks = _load("conduit_push.pulse_picks", ROOT / "pulse_picks.py")
pulse_feeds = _load("conduit_push.pulse_feeds", ROOT / "pulse_feeds.py")


def post(feeds, feed_id, title, severity="critical", body="It stopped at 02:00."):
    raw = json.dumps({"title": title, "body": body, "severity": severity}).encode()
    return feeds.post(feed_id, feed_store.parse_report(raw))["id"]


def test_the_list_keys_each_unread_critical_report_and_leaves_the_rest_out(live):
    feeds = feed_store.FeedStore(live.home)
    backups = feeds.create_feed("Backups")["id"]
    quiet = feeds.create_feed("Doorbell")["id"]
    feeds.update_feed(quiet, {"muted": True})
    failed = post(feeds, backups, "Nightly backup failed")
    post(feeds, backups, "Backup took 4 minutes", severity="info")
    post(feeds, backups, "Disk at 85%", severity="warning")
    read = post(feeds, backups, "Snapshot failed", body="Another one.")
    feeds.mark([read], True)
    post(feeds, quiet, "Doorbell offline")
    found = report.gather(live.home, live.store, home_chat_id=SID, now=time.time(), keyed=True)
    assert found.feeds == {"f1": f"feed:default:{backups}:{failed}"}
    assert "\n- f1 Backups · Nightly backup failed · It stopped at 02:00." in found.text
    # The feed's newest report since, read or not, rides under it unkeyed,
    # so a later report that settles it shows.
    assert "\n  (newest in this feed since, not a pick: critical · Snapshot failed · Another one.)" in found.text
    for left_out in ("Backup took", "Disk at", "Doorbell"):
        assert left_out not in found.text
    # Gathered without keys, the reports are still listed, unkeyed.
    plain = report.gather(live.home, live.store, home_chat_id=SID, now=time.time())
    assert plain.feeds == {} and "\n- Backups · Nightly backup failed" in plain.text


def test_reports_from_before_the_window_stay_out(live):
    feeds = feed_store.FeedStore(live.home)
    backups = feeds.create_feed("Backups")["id"]
    post(feeds, backups, "Nightly backup failed")
    later = time.time() + 2 * report.WINDOW_S
    assert pulse_feeds.section([("default", live.home)], later - report.WINDOW_S) == ""
    assert "Nightly backup failed" in pulse_feeds.section([("default", live.home)], 0.0)


def test_each_profile_names_its_reports_and_the_section_keeps_to_its_budget(tmp_path):
    mine, theirs = tmp_path, tmp_path / "profiles" / "work"
    for home, title in ((mine, "Mine failed"), (theirs, "Theirs failed")):
        feeds = feed_store.FeedStore(home)
        feed = feeds.create_feed("Alerts")["id"]
        for number in range(3):
            post(feeds, feed, f"{title} {number}", body="x" * 200)
    keys = {}
    text = pulse_feeds.section([("default", mine), ("work", theirs)], 0.0, keys=keys, budget=5_000)
    assert "[work] Alerts · Theirs failed" in text and "[default] Alerts · Mine failed" in text
    assert len(keys) == 6 and pulse_feeds.parse_subject(keys["f6"])[0] == "default"  # oldest last
    keys = {}
    text = pulse_feeds.section([("default", mine), ("work", theirs)], 0.0, keys=keys, budget=900)
    assert text.endswith("\n(and more)") and len(text) <= 900 + len("\n(and more)")
    assert sorted(keys) == ["f1", "f2", "f3"] and all(f"\n- {key} " in text for key in keys)


def test_a_pick_about_a_listed_report_carries_its_subject():
    feeds = {"f1": "feed:default:f_0123456789ab:r_0123456789abcdef"}
    entry = {"line": "The nightly backup failed.", "source": "feeds", "report": "F1"}
    row = candidates.with_pick(candidate(kind="other", source="feeds"), entry, feeds=feeds)
    assert row["subject"] == feeds["f1"]
    assert candidates.with_pick(candidate(kind="other"), {**entry, "report": "", "subject": "f1"},
                                feeds=feeds)["subject"] == feeds["f1"]
    # A key the list didn't give is no subject, never a guess.
    assert candidates.with_pick(candidate(kind="other"), {**entry, "report": "f2"}, feeds=feeds)["subject"] == ""
    assert candidates.found_row({**entry, "kind": "other", "bring_up": True}, {})["source"] == "feeds"
    assert "feeds" in candidates.SOURCES and '"report"' in candidates.INSTRUCTIONS


def test_parse_reads_the_report_key_from_the_gathered_list():
    gathered = report.Gathered("the context", "Mon 26 Oct 08:00", [], [], {}, UTC,
                               feeds={"f1": "feed:work:f_0123456789ab:r_0123456789abcdef"})
    rows = candidates.parse({"remembered": [], "found": [
        {"kind": "other", "bring_up": True, "value": 4, "line": "The nightly backup failed.", "why": "From Backups.",
         "source": "feeds", "report": "f1", "subject": "f1", "shape": "plain", "facts": {}, "actions": []}]}, gathered)
    assert rows[0]["subject"] == "feed:work:f_0123456789ab:r_0123456789abcdef" and rows[0]["source"] == "feeds"


def test_a_card_about_a_report_goes_once_the_report_is_read_or_gone(live):
    feeds = feed_store.FeedStore(live.home)
    backups = feeds.create_feed("Backups")["id"]
    failed = post(feeds, backups, "Nightly backup failed")
    other = feeds.create_feed("Router")["id"]
    down = post(feeds, other, "Router down")
    now = time.time()

    def card(subject):
        return live.store.add_card({"kind": "noticed", "level": "screen", "news": "x", "subject": subject,
                                    "created_at": now - 60})

    unread = card(f"feed:default:{backups}:{failed}")
    gone = card(f"feed:default:{other}:{down}")
    elsewhere = card("feed:nobody:f_0123456789ab:r_0123456789abcdef")  # a profile that isn't here
    assert pulse_feeds.reconcile(live.store, live.home, now) == 0
    feeds.delete_feed(other)
    assert pulse_feeds.reconcile(live.store, live.home, now) == 1
    feeds.mark([failed], True)
    assert pulse_feeds.reconcile(live.store, live.home, now) == 1
    marks = live.store.done_marks([unread, gone, elsewhere])
    assert {card_id: mark["done_by"] for card_id, mark in marks.items()} == {unread: store.PULSE, gone: store.PULSE}
    assert pulse_feeds.reconcile(live.store, live.home, now) == 0


def test_a_recovery_after_a_failure_shows_once_under_the_newest_failure(tmp_path):
    feeds = feed_store.FeedStore(tmp_path)
    backups = feeds.create_feed("Backups")["id"]
    post(feeds, backups, "Backup failed")
    post(feeds, backups, "Backup failed again")
    post(feeds, backups, "Backup recovered", severity="info", body="All good.")
    keys = {}
    text = pulse_feeds.section([("default", tmp_path)], 0.0, keys=keys)
    assert text.count("newest in this feed since") == 1 and len(keys) == 2
    assert text.index("Backup failed again") < text.index("info · Backup recovered") < text.index("Backup failed ·")
    # No later report: no line.
    other = feeds.create_feed("Router")["id"]
    post(feeds, other, "Router down")
    assert "Router down" in pulse_feeds.section([("default", tmp_path)], 0.0)
    assert pulse_feeds.section([("default", tmp_path)], 0.0).count("newest in this feed since") == 1


def test_a_store_that_cant_be_read_keeps_its_cards(live, monkeypatch):
    feeds = feed_store.FeedStore(live.home)
    backups = feeds.create_feed("Backups")["id"]
    failed = post(feeds, backups, "Nightly backup failed")
    now = time.time()
    card = live.store.add_card({"kind": "noticed", "level": "screen", "news": "x",
                                "subject": f"feed:default:{backups}:{failed}", "created_at": now - 60})
    feeds.mark([failed], True)
    # Locked or damaged, its reports read as not found: that says nothing.
    monkeypatch.setattr(feed_store.FeedStore, "readable", lambda self: False)
    assert pulse_feeds.reconcile(live.store, live.home, now) == 0
    monkeypatch.undo()
    assert pulse_feeds.reconcile(live.store, live.home, now) == 1
    assert card in live.store.done_marks([card])


def test_a_later_report_of_the_same_feed_updates_its_card_and_moves_it_there():
    picks = _load("conduit_push.pulse_picks", ROOT / "pulse_picks.py")
    first = "feed:default:f_0123456789ab:r_0123456789abcdef"
    later = "feed:default:f_0123456789ab:r_fedcba9876543210"
    assert picks.same_subject(first, later)
    assert not picks.same_subject(first, "feed:default:f_ba9876543210:r_fedcba9876543210")
    assert not picks.same_subject(first, "feed:work:f_0123456789ab:r_fedcba9876543210")
    card = {"id": 4, "subject": first, "look": ""}
    assert picks.updated_card(card, {"line": "Still failing."}, later)["subject"] == later
    assert "subject" not in picks.updated_card({**card, "subject": "item:12"}, {"line": "x"}, later)


def test_another_report_of_the_feed_takes_the_cards_place_not_its_words(live):
    """Issue 2154: a missing invoice's buttons, facts and Do it stayed on the
    card once it said a grant's deadline."""
    first, later, last = (f"feed:default:f_0123456789ab:r_{digit * 16}" for digit in "abc")
    ask = {"label": "Check the invoice", "does": "ask", "say": "Find the missing invoice"}
    invoice = {"line": "Missing invoice", "shape": "runs", "facts": {"job": "Invoices", "results": ["ok", "fail"]},
               "actions": [ask]}
    grant = {"line": "Grant deadline today", "shape": "runs", "facts": {"job": "Grants", "results": ["fail"]},
             "actions": []}
    now = time.time()

    def carded(look, subject, incident="new", why=""):
        [card_id] = learning.add_noticed_cards(
            live.store, turn=SimpleNamespace(session_id=SID, reply_id=7), lines=[("other", look["line"], None)],
            chat_id=SID, chat_title="Pulse", shown={}, kinds=("other",), item_chat_title=lambda item: "", now=now,
            looks=[picks.dumps({**look, "incident": {"card": incident}})], subjects=[subject], whys=[why])
        return live.store.card(card_id)

    old = carded(invoice, first, why="An invoice is missing.")
    live.store.dismiss_card(old["id"], True, now, now + 3600)  # resting with Not now
    new = carded(grant, later, why="It closes today.")
    look = picks.loads(new["look"])
    assert look["actions"] == [] and look["facts"] == grant["facts"]
    assert new["id"] != old["id"] and new["why"] == "It closes today." and new["title"] == "Grant deadline today"
    assert new["dismissed_at"] is None
    assert live.store.done_marks([old["id"]])[old["id"]]["done_by"] == store.FOLDED
    # Named by the card's id it's the same occurrence: its card, built on.
    same = carded({**grant, "line": "Still today"}, last, incident=f"pc_{new['id']}")
    assert same["id"] == new["id"] and same["subject"] == last
    # A card whose Do it is being followed stays, untouched, beside the new one.
    with sqlite3.connect(live.store.path) as conn:
        conn.execute("INSERT INTO card_acts(card_id, acted_at, check_at) VALUES(?, ?, ?)",
                     (new["id"], now + 1, now + 600))
    beside = carded(invoice, first)
    assert beside["id"] != new["id"] and live.store.card_open(new["id"])
    assert live.store.card(new["id"])["news"] == "Still today" and live.store.acted_at([new["id"]])


def test_a_card_put_away_after_do_it_still_folds_into_the_next_report(live):
    """Put away, its Do it isn't followed any more, so another report of its
    feed takes its place and it doesn't come back beside that one."""
    now = time.time()

    def report_card(digit, line):
        [card_id] = learning.add_noticed_cards(
            live.store, turn=SimpleNamespace(session_id=SID, reply_id=7), lines=[("other", line, None)],
            chat_id=SID, chat_title="Pulse", shown={}, kinds=("other",), item_chat_title=lambda item: "", now=now,
            looks=[picks.dumps({"line": line, "incident": {"card": "new"}})],
            subjects=[f"feed:default:f_0123456789ab:r_{digit * 16}"])
        return card_id

    old = report_card("a", "Missing invoice")
    assert control.acted(live.store, old, now=now + 1, chat={"profile": "books", "id": "invoices"})
    assert live.store.dismiss_card(old, True, now + 2, rest_until=now + 3600)
    new = report_card("b", "Grant deadline")
    assert new != old
    assert live.store.done_marks([old])[old]["done_by"] == store.FOLDED


@pytest.mark.parametrize("order", ["before_insert", "after_insert", "after_fold"])
def test_booking_do_it_while_another_report_replaces_the_card(live, monkeypatch, order):
    """Two connections, with the tap and the fold each getting the last write."""
    now = time.time()
    other = store.open_store(live.home)
    chat = {"profile": "books", "id": "invoices"}

    def report_card(digit, line):
        [card_id] = learning.add_noticed_cards(
            live.store, turn=SimpleNamespace(session_id=SID, reply_id=7), lines=[("other", line, None)],
            chat_id=SID, chat_title="Pulse", shown={}, kinds=("other",), item_chat_title=lambda item: "", now=now,
            looks=[picks.dumps({"line": line, "incident": {"card": "new"}})],
            subjects=[f"feed:default:f_0123456789ab:r_{digit * 16}"])
        return card_id

    old = report_card("a", "Missing invoice")
    add, book = live.store.add_cards, other.act_on_card
    if order == "after_fold":
        # The tap has read the card but hasn't booked its check yet.
        def replace_then_book(*args, **kwargs):
            assert report_card("b", "Grant deadline") != old
            return book(*args, **kwargs)

        monkeypatch.setattr(other, "act_on_card", replace_then_book)
        assert not control.acted(other, old, now=now + 1, chat=chat)
        assert live.store.done_marks([old])[old]["done_by"] == store.FOLDED
        assert live.store.act(old) is None
        return

    def book_during_replacement(*args, **kwargs):
        if order == "after_insert":
            ids = add(*args, **kwargs)
        assert control.acted(other, old, now=now + 1, chat=chat)
        return ids if order == "after_insert" else add(*args, **kwargs)

    monkeypatch.setattr(live.store, "add_cards", book_during_replacement)
    new = report_card("b", "Grant deadline")
    reopened = store.open_store(live.home)
    assert new != old and reopened.card_open(old) and reopened.card_open(new)
    assert reopened.act(new) is None
    [check] = reopened.due_acts(now + 86400)
    assert (check["card_id"], check["chat_profile"], check["chat_id"]) == (old, "books", "invoices")


def test_a_later_report_picked_as_new_updates_the_feeds_open_card(live):
    picks = _load("conduit_push.pulse_picks", ROOT / "pulse_picks.py")
    first = "feed:default:f_0123456789ab:r_0123456789abcdef"
    later = "feed:default:f_0123456789ab:r_fedcba9876543210"
    now = time.time()
    card = live.store.add_card({"kind": "noticed", "level": "screen", "news": "Backup failed.", "subject": first,
                                "created_at": now - 60})
    # Worded anew, no card named: the same outage, so its card, not a second.
    assert picks.resolve(live.store, {"line": "The backup failed again."}, later, now) == (
        picks.UPDATE, card, picks.OPEN_SUBJECT)
    # Another feed, or another profile's: a card of its own.
    assert picks.resolve(live.store, {"line": "x"}, "feed:default:f_ba9876543210:r_fedcba9876543210", now)[0] == picks.NEW
    assert picks.resolve(live.store, {"line": "x"}, "feed:work:f_0123456789ab:r_fedcba9876543210", now)[0] == picks.NEW
    # A card the batch closes holds nothing.
    assert picks.resolve(live.store, {"line": "x"}, later, now, closing=[card])[0] == picks.NEW


def test_two_reports_of_one_feed_in_a_run_are_one_candidate():
    one = {**candidate(kind="other", source="feeds"), "subject": "feed:default:f_0123456789ab:r_0123456789abcdef",
           "text": "Backup failed", "value": 2}
    two = {**candidate(kind="other", source="feeds"), "subject": "feed:default:f_0123456789ab:r_fedcba9876543210",
           "text": "Backups are down again", "value": 3}
    other = {**candidate(kind="other", source="feeds"), "subject": "feed:default:f_ba9876543210:r_fedcba9876543210",
             "text": "Router down", "value": 1}
    candidates.once_each([one, two, other])
    assert [row.get("skip") or "" for row in (one, two, other)] == ["raised", "", ""]


def test_a_store_that_cant_be_read_is_said_so_and_the_others_still_list(tmp_path, monkeypatch):
    mine, theirs = tmp_path, tmp_path / "profiles" / "work"
    for home in (mine, theirs):
        feeds = feed_store.FeedStore(home)
        post(feeds, feeds.create_feed("Alerts")["id"], f"{home.name} failed")
    real = feed_store.FeedStore.readable
    monkeypatch.setattr(feed_store.FeedStore, "readable", lambda self: self.path.parent != theirs and real(self))
    text = pulse_feeds.section([("default", mine), ("work", theirs)], 0.0)
    assert f"{mine.name} failed" in text and "work failed" not in text
    assert "Couldn't read work's feeds (Unreadable)." in text


def test_two_profiles_under_one_clipped_name_keep_their_cards(live, monkeypatch):
    feeds = feed_store.FeedStore(live.home)
    backups = feeds.create_feed("Backups")["id"]
    failed = post(feeds, backups, "Nightly backup failed")
    feeds.mark([failed], True)
    now = time.time()
    card = live.store.add_card({"kind": "noticed", "level": "screen", "news": "x",
                                "subject": f"feed:default:{backups}:{failed}", "created_at": now - 60})
    monkeypatch.setattr(report, "profile_homes", lambda home: [("default", live.home / "elsewhere")])
    assert pulse_feeds.reconcile(live.store, live.home, now) == 0
    monkeypatch.undo()
    assert pulse_feeds.reconcile(live.store, live.home, now) == 1
    assert card in live.store.done_marks([card])
