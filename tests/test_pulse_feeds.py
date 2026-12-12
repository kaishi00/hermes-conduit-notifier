"""Pulse and Inbox feeds (pulse_feeds): the candidate list reads unread
critical reports, each with a key a pick names it by, and a card about one
is put away once the report is read (Eric, 2026-12-11: Pulse may raise
unread critical reports only, under its usual bar)."""

import json
import time

from test_pulse import ROOT, SID, _load, report, store  # noqa: F401
from test_pulse_followup import live  # noqa: F401 — the fixture
from test_pulse_next import UTC, candidate, candidates

feed_store = _load("conduit_push.feed_store", ROOT / "feed_store.py")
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
    for left_out in ("Backup took", "Disk at", "Snapshot failed", "Doorbell"):
        assert left_out not in found.text
    # The report as it was, the brief and the checks read them unkeyed.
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
