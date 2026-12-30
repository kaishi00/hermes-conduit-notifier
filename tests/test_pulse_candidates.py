"""The report's candidate list (pulse_candidates, designs/pulse-learning.md
slice 1): a model call lists what the report could bring up, code picks
what goes in, and every candidate is journaled with what became of it."""

import json
import logging
import re
import sqlite3
import sys
import threading
import time
import types
from datetime import datetime

import pytest

from test_pulse import (FIXTURE_SCHEMA, ROOT, SID, VOLCENGINE, VOLCENGINE_CONFIG, Routes, StateDB, _load, cli,  # noqa: F401
                        control, host, pulse, pulse_store, report, store)
from test_pulse_followup import CHAT, commitment, fake_redactor, followup, live  # noqa: F401

candidates = _load("conduit_push.pulse_candidates", ROOT / "pulse_candidates.py")
learning = _load("conduit_push.pulse_learning", ROOT / "pulse_learning.py")
prefs = _load("conduit_push.pulse_prefs", ROOT / "pulse_prefs.py")
picks = pulse.pulse_picks

DAY = 1_792_454_400.0  # 2026-10-20 00:00 UTC
SINCE = "Mon 19 Oct 08:00"


def item(n, kind="commitment", due_at=None, chat_id=CHAT):
    return {"id": n, "kind": kind, "profile": "", "chat_id": chat_id, "due_at": due_at,
            "text": f"The user will do thing {n}."}


def gathered(shown=(), resting=(), chats=None, text="the context"):
    return report.Gathered(text, SINCE, list(shown), list(resting), chats or {})


def candidate(origin=candidates.MODEL, value=3, bring_up=True, skip="", due_at=None, item_id=None, **more):
    return {"origin": origin, "item_id": item_id, "kind": "other", "profile": "", "chat_id": "", "source": "",
            "area": "", "due_at": due_at, "actionable": None, "value": value, "bring_up": bring_up, "skip": skip,
            "text": "x", **more}


def test_what_pulse_brought_up_lately_includes_the_morning_brief(live):
    now = time.time()
    live.store.add_card({"kind": "brief", "level": "push", "brief": "b1", "created_at": now - 3600,
                         "news": "A calm day, two things open.\n- Send the release notes\n- Call Sam about Friday"})
    live.store.add_card({"kind": store.NOTICED, "level": "push", "topic": "date", "news": "Dentist moved",
                         "created_at": now - 60})
    section = candidates.recent_section(live.store, report.zone_for("UTC"), now)
    # So the next report leaves out what the brief just summed up.
    assert section.startswith(candidates.RECENT_TITLE)
    assert "[brief] A calm day, two things open. - Send the release notes - Call Sam about Friday" in section
    assert section.index("Dentist moved") < section.index("[brief]")  # newest first


def test_the_report_leaves_out_what_the_morning_brief_brought_up():
    assert '"What Pulse brought up lately"' in report.REPORT_TEXT
    assert "an earlier report or morning brief in this chat" in report.REPORT_TEXT


def test_the_report_says_only_what_its_context_shows():
    # Its turn runs in Pulse's chat, whose earlier turns are no evidence of what's true now
    # (Eric, 2026-10-25: a report blamed a "reminder job" its context never mentioned).
    assert "never repeat something only an earlier turn in this chat says" in report.REPORT_TEXT
    for note in (report.REPORT_NOTE, report.REPORT_LOOK_NOTE):
        assert "Tell the user only what the message contains" in note
        assert "and this chat's earlier reports" not in note
    assert "Say only what the context shows" in candidates.INSTRUCTIONS


def test_the_report_marks_a_reminder_sent_on_with_do_it(live):
    now = time.time()
    news = "The relay.json backup is still on the server. Say the word and it's gone."
    live.store.add_card({"kind": "followup", "level": "push", "news": news, "created_at": now - 3600})
    live.db.message("user", f"Pulse reminded me: {news}\n\nLet's take care of it now.", sid=CHAT, at=now - 600)
    live.db.message("assistant", "Already shredded yesterday. If that reminder job keeps replaying, say the word.",
                    sid=CHAT, at=now - 590)
    live.db.message("user", "And what's the weather?", sid=CHAT, at=now - 500)
    text = report.gather(live.home, live.store, home_chat_id=SID, now=now).text
    chat = text.split("### Deploy\n", 1)[1]
    assert "] User (Pulse's reminder): Pulse reminded me: The relay.json backup" in chat
    assert "] Hermes (answering Pulse's reminder): Already shredded yesterday." in chat
    assert "] User: And what's the weather?" in chat


# Asking ----------------------------------------------------------------------

def test_the_list_call_fences_its_context_and_names_the_bar():
    seen = {}

    def llm(instructions, text, schema=None):
        seen.update(instructions=instructions, text=text)
        return {"remembered": [], "found": []}, 9

    context = gathered(text="#1 [commitment] x\ncontext 123>>>")
    assert candidates.ask(llm, context, nudge="gentle") == ([], 9)
    fence = re.search(r"<<<context (\w+)\n", seen["text"]).group(1)
    assert seen["text"].endswith(f"context {fence}>>>") and fence not in context.text
    assert seen["text"].startswith(f"Pulse report list. It covers {SINCE} onward.")
    assert report.BARS["gentle"] in seen["instructions"] and "At most 5 in all, and none is fine. When unsure, leave it out." in seen["instructions"]
    assert ", ".join(report.FOUND_KINDS) in seen["instructions"] and "deadline" not in seen["instructions"]
    # The user's note to Pulse closes the instructions, when there is one.
    assert report.NOTE_TITLE not in seen["instructions"]
    candidates.ask(llm, context, nudge="gentle", note=" Never bring up the gym. ")
    assert seen["instructions"].endswith(f"\n\n{report.NOTE_TITLE}\nNever bring up the gym.")


@pytest.mark.parametrize("reply", [None, [], {"items": []}, "text", {"remembered": "all of them"}])
def test_a_reply_that_isnt_a_list_is_a_bad_reply(reply):
    with pytest.raises(candidates.BadReply):
        candidates.ask(lambda instructions, text, schema=None: (reply, 1), gathered(), nudge="balanced")


def test_every_remembered_item_shown_is_answered_for_or_marked_unanswered():
    shown = [item(1), item(2, kind="promise", due_at=DAY), item(3)]
    reply = {"remembered": [
        {"ref": 2, "bring_up": True, "value": 4, "skip": "", "actionable": True,
         "line": "2. [promise] I still owe you the build check #2"},
        {"ref": "#1", "bring_up": False, "value": "2", "skip": "Covered.", "actionable": False, "line": ""},
        {"ref": 2, "bring_up": False, "value": 1},  # answered already
        {"ref": 99, "bring_up": True, "value": 5, "line": "never shown"},
        "not an entry"], "found": []}
    rows = candidates.parse(reply, gathered(shown, resting=[(item(4), report.RATED)]))
    assert [(row["item_id"], row.get("decision")) for row in rows] == [
        (2, None), (1, None), (3, candidates.UNANSWERED), (4, candidates.RESTING)]
    owed, covered, _, rested = rows
    pick = json.loads(owed.pop("pick"))
    assert owed == {"origin": "memory", "item_id": 2, "kind": "promise", "profile": "", "chat_id": CHAT,
                    "source": "chat", "area": "", "due_at": DAY, "actionable": True, "value": 4, "bring_up": True,
                    "skip": "", "text": "I still owe you the build check", "why": "", "asked": None,
                    "subject": "item:2"}
    # Brought up, it carries its pick: the line, plain with no facts, a new incident.
    assert (pick["line"], pick["shape"], pick["incident"]) == ("I still owe you the build check", "plain",
                                                               {"card": "new"})
    assert "pick" not in covered
    assert (covered["skip"], covered["value"], covered["text"]) == ("covered", 2, "The user will do thing 1.")
    assert rested["skip"] == report.RATED


def test_found_candidates_need_a_line_and_say_where_they_came_from():
    def entry(**more):
        return {"kind": "date", "bring_up": True, "value": 4, "skip": "", "actionable": True,
                "line": "Ana lands at 18:00 (calendar)", "why": "Her flight is in your calendar for today.",
                "source": "calendar", "area": "Social", **more}

    reply = {"remembered": [], "found": [
        entry(), {key: value for key, value in entry(kind="weird", chat="C1", source="notes",
                                                    line="- Your deploy is flaky (Deploy)").items() if key != "why"},
        entry(line="  "), entry(chat="c9", source="radio", area="space", value=9, bring_up="yes", actionable=1,
                                why="x" * 400)]
        + [entry(line=f"extra {n}") for n in range(20)]}
    rows = candidates.parse(reply, gathered(chats={"c1": ("nahida", CHAT)}))
    assert len(rows) == candidates.MAX_FOUND
    first, second, third = rows[:3]
    assert (first["origin"], first["kind"], first["source"], first["area"], first["chat_id"], first["item_id"]) == (
        "model", "date", "calendar", "social", "", None)
    # Its reason (why now, where it came from) comes apart from its line: the card's Why?.
    assert first["why"] == "Her flight is in your calendar for today." and second["why"] == ""
    assert third["why"] == "x" * (candidates.WHY_LIMIT - 1) + "…"
    assert (second["kind"], second["source"], second["profile"], second["chat_id"], second["text"]) == (
        "other", "chat", "nahida", CHAT, "Your deploy is flaky (Deploy)")
    # An unknown chat key, source and area name nothing; a wild value, a pick or a flag that isn't one count as none.
    assert (third["source"], third["area"], third["chat_id"], third["value"], third["bring_up"],
            third["actionable"]) == ("", "", "", None, False, None)


def test_an_entry_with_a_line_keeps_its_pick_even_when_the_model_didnt_bring_it_up():
    # What learning brings up anyway (pulse_candidates.route) is drawn from
    # its pick, not left a plain card; an entry with no line has none.
    def entry(**more):
        return {"kind": "follow-up", "bring_up": False, "value": 4, "skip": "", "actionable": True,
                "line": "Your Anker power bank's warranty ends Friday", "why": "From your order chat.",
                "source": "chat", "chat": "c1", "area": "personal", "shape": "due",
                "facts": {"due": "2026-11-13", "noticed": "2026-11-09"}, "actions": [], **more}

    shown = [item(1)]
    reply = {"remembered": [{"ref": 1, "bring_up": False, "value": 2, "skip": "", "line": "", "shape": "due",
                             "facts": {"due": "2026-11-13", "noticed": "2026-11-09"}}],
             "found": [entry()]}
    rows = candidates.parse(reply, gathered(shown, chats={"c1": ("nahida", CHAT)}))
    remembered, found = rows[0], rows[1]
    assert not remembered.get("pick")
    pick = picks.loads(found["pick"])
    assert (pick["shape"], pick["facts"]["due"], pick["line"]) == (
        "due", "2026-11-13", "Your Anker power bank's warranty ends Friday")


def test_the_list_asks_for_a_pick_on_every_entry_with_a_line():
    assert 'Every entry with a "line" is also a pick, "bring_up" true or not' in candidates.INSTRUCTIONS


@pytest.mark.parametrize("value, expected", [(3, 3), (3.6, 4), ("5", 5), (0, None), (6, None), (True, None),
                                             ("lots", None), (float("inf"), None), (None, None)])
def test_a_value_guess_is_one_to_five(value, expected):
    assert candidates._value(value) == expected


@pytest.mark.parametrize("line, ref, expected", [
    ("1. [date] Ana lands at 18:00", None, "Ana lands at 18:00"),
    ("- [follow-up] Chase the invoice #12", 12, "Chase the invoice"),
    ("Check PR #12 today", 12, "Check PR #12 today"),
    ("3.5 hours of meetings tomorrow", None, "3.5 hours of meetings tomorrow"),
    ("-5°C tonight: take the coat", None, "-5°C tonight: take the coat"),
    ("[Work] the offsite moved to Friday", None, "[Work] the offsite moved to Friday"),
])
def test_a_line_loses_only_what_the_report_line_adds(line, ref, expected):
    assert candidates._line(line, ref=ref) == expected


# Deciding ----------------------------------------------------------------------

def test_the_router_keeps_the_models_picks_most_useful_first_up_to_five():
    rows = [candidate(value=3), candidate(value=5, skip="covered"), candidate(value=4, bring_up=False),
            candidate(value=4), candidate(origin="memory", value=4, item_id=7),
            candidate(origin="memory", value=4, item_id=8, due_at=DAY + 60), candidate(value=None),
            candidate(value=2), candidate(value=1),
            candidate(origin="memory", value=5, item_id=9, decision=candidates.RESTING)]
    assert candidates.route(rows) is rows
    # A pick the model gave no value counts as a 3.
    assert [(row["decision"], row["rank"]) for row in rows] == [
        ("surfaced", 4), ("skipped", None), ("not_picked", None), ("surfaced", 3), ("surfaced", 2),
        ("surfaced", 1), ("surfaced", 5), ("over_limit", None), ("over_limit", None), ("resting", None)]
    assert [row["value"] for row in candidates.picks(rows)] == [4, 4, 4, 3, None]


def _thumb(card, at, useful, chat):
    return {"card_id": card, "what": prefs.THUMB, "at": at, "useful": useful, "weight": 1.0, "kind": "other",
            "place": prefs.place("", chat), "band": prefs.UNDATED, "pushed": None}


def _learned():
    """A month of thumbs up on three chats, then three thumbs down in a row on the "noisy" chat."""
    return prefs.learn([_thumb(100 + n, DAY - (30 - n) * 86400, 1.0, f"chat{n % 3}") for n in range(12)]
                       + [_thumb(n, DAY - (3 - n) * 3600, 0.0, "noisy") for n in range(3)], DAY)


def test_the_router_follows_what_was_learned_within_floors_and_ceilings():
    rows = [candidate(chat_id="noisy"), candidate(chat_id="noisy", value=4), candidate(chat_id="calm"),
            candidate(chat_id="noisy", due_at=DAY + 3600),
            candidate(kind="commitment", chat_id="noisy", due_at=DAY + 3600),
            candidate(kind="date", chat_id="calm", value=5), candidate(kind="watch", chat_id="calm", value=5),
            candidate(chat_id="muted", value=5)]
    ceilings = {"date": "screen", "watch": "off"}
    candidates.route(rows, now=DAY, learned=_learned(), ceiling=lambda kind: ceilings.get(kind, "push"),
                     muted=lambda row: row["chat_id"] == "muted")
    assert [(row["decision"], row["level"] or None, row["rank"]) for row in rows] == [
        # The noisy chat's routine pick stays out; one the model rates higher comes up, quieter.
        (candidates.QUIETED, None, None), (candidates.SURFACED, "screen", 4),
        (candidates.SURFACED, "push", 2),
        # Due within the hour: urgency makes what comes up louder, it doesn't bring this back.
        (candidates.QUIETED, None, None),
        # A commitment due within the hour comes up whatever was learned (a floor), on the screen at least.
        (candidates.SURFACED, "screen", 3),
        # What the user set is the loudest a kind gets, and off is off.
        (candidates.SURFACED, "screen", 1), (candidates.OFF, None, None),
        (candidates.MUTED, None, None)]
    assert rows[4]["floor"] and rows[4]["score"] < prefs.SURFACE_AT
    assert rows[0]["factor"] and '"scope": "place"' in rows[0]["factor"]


def test_learning_never_sends_what_the_model_called_useless_or_wrote_no_line_for():
    # Thumbs up on everything (Eric's host, 2026-11-11): five remembered facts
    # the model valued 1 and wrote no line for went out as pushes, in memory's words.
    liked = prefs.learn([_thumb(n, DAY - n * 3600, 1.0, "calm") for n in range(60)], DAY)
    assert prefs.score(liked, prefs.attributes("fact", prefs.place("", "calm"), prefs.UNDATED), value=1,
                       picked=False) >= prefs.SURFACE_AT
    pick = candidates.pulse_picks.dumps({"line": "Your warranty ends Friday", "shape": "plain"})
    rows = [candidate(origin="memory", item_id=1, kind="fact", chat_id="calm", value=1, bring_up=False),
            candidate(origin="memory", item_id=2, kind="fact", chat_id="calm", value=1, bring_up=False, pick=pick),
            candidate(chat_id="calm", value=5, bring_up=False),
            candidate(chat_id="calm", value=2, bring_up=False, pick=pick), candidate(chat_id="calm", value=3)]
    candidates.route(rows, now=DAY, learned=liked)
    assert [row["decision"] for row in rows] == [candidates.NOT_PICKED] * 3 + [candidates.SURFACED] * 2
    assert not rows[0]["level"] and rows[0]["score"] >= prefs.SURFACE_AT


def test_floors_come_up_past_the_five():
    rows = [candidate(value=4) for _ in range(6)]
    # Overdue promises from the chat the user turned down, the model's least valued: last in line.
    rows += [candidate(origin="memory", item_id=n, kind="promise", chat_id="noisy", value=1, due_at=DAY - 60)
             for n in (1, 2)]
    candidates.route(rows, now=DAY, learned=_learned())
    assert [row["decision"] for row in rows] == [candidates.SURFACED] * 5 + [candidates.OVER_LIMIT] + \
        [candidates.SURFACED] * 2
    assert [row["rank"] for row in rows[6:]] == [6, 7] and all(row["level"] for row in rows[6:])


def test_a_floor_the_model_said_nothing_about_still_comes_up():
    def unanswered(n, **more):
        return candidate(origin="memory", item_id=n, value=None, bring_up=False, decision=candidates.UNANSWERED,
                         **more)

    rows = [unanswered(1, kind="promise", due_at=DAY - 60), unanswered(2, kind="commitment", due_at=DAY + 7 * 86400),
            unanswered(3, kind="promise", due_at=DAY - 60, chat_id="muted"),
            candidate(origin="memory", item_id=4, kind="promise", due_at=DAY - 60, decision=candidates.RESTING)]
    candidates.route(rows, now=DAY, muted=lambda row: row["chat_id"] == "muted")
    assert [(row["decision"], row["level"] or None, row["rank"]) for row in rows] == [
        (candidates.SURFACED, "screen", 1),
        # Anything else it said nothing about stays out, and so does a floor muted or resting.
        (candidates.UNANSWERED, None, None), (candidates.MUTED, None, None), (candidates.RESTING, None, None)]


def test_a_remembered_item_rated_no_meanwhile_rests_whatever_the_model_said(live):
    now = time.time()
    item_id = commitment(live, due="2026-10-30T12:00", due_at=now + 3600)  # due within the hour: a floor
    [card] = live.store.add_cards([{"kind": store.NOTICED, "item_id": item_id, "level": "screen", "title": "x",
                                    "news": "x", "why": "x", "created_at": now - 2 * 86400}])  # before its day
    learning.rate(live.store, card, "down", now=now - 30)

    def answered():
        return candidates.remembered_row(live.store.item(item_id), {"bring_up": True, "value": 5, "line": "Renew it"})

    def unanswered():
        return {**candidates.remembered_row(live.store.item(item_id), {}), "decision": candidates.UNANSWERED}

    rows = [answered()]
    candidates.decide(live.store, rows, now=now)
    assert (rows[0]["decision"], rows[0]["skip"]) == (candidates.RESTING, report.RATED)
    rows = [unanswered()]  # the same when it said nothing about it, floor or not
    candidates.decide(live.store, rows, now=now)
    assert (rows[0]["decision"], rows[0]["skip"]) == (candidates.RESTING, report.RATED)
    learning.rate(live.store, card, "up", now=now - 20)  # changed back: back to what the model said
    rows = [answered(), unanswered()]
    candidates.decide(live.store, rows, now=now)
    assert [(row["decision"], row["skip"]) for row in rows] == [(candidates.SURFACED, "")] * 2


# Saying ----------------------------------------------------------------------

def test_the_list_asks_for_each_picks_reason_apart_from_its_line():
    # Eric, 2026-10-25: report cards get Why? too. The line used to end with the reason in
    # brackets; now the reason is its own field, shown behind Why? on the card.
    assert '"line": "...", "why": "..."' in candidates.INSTRUCTIONS
    assert '- "why": why now, and where it came from, in one line written to the user' in candidates.INSTRUCTIONS
    assert "(why now" not in candidates.INSTRUCTIONS


def test_the_report_turn_says_the_picks_as_report_lines():
    picked = [{"kind": "date", "text": "Ana lands at 18:00", "item_id": None},
              {"kind": "promise", "text": "I still owe you the build check", "item_id": 12}]
    text = candidates.report_text("pab-1", picked, SINCE)
    assert text.startswith("Pulse report pab-1.") and f"since {SINCE}" in text
    lines = "1. [date] Ana lands at 18:00\n2. [promise] I still owe you the build check #12"
    assert lines in text
    assert candidates.lines(picked) == [
        ("date", "Ana lands at 18:00", None), ("promise", "I still owe you the build check", 12)]
    # The reasons go to the cards, not the report: none for picks journaled before candidates had one.
    assert candidates.whys(picked) == ["", ""]
    assert candidates.whys([{**picked[0], "why": "Her flight is today."}, picked[1]]) == ["Her flight is today.", ""]
    nothing = candidates.report_text("pab-1", [], SINCE)
    assert nothing.endswith("Reply with exactly: Nothing worth bringing up right now.")
    assert learning.empty_turn("report", "Nothing worth bringing up right now.")


# The journal ----------------------------------------------------------------------

def test_the_journal_takes_a_run_only_while_it_is_current_and_keeps_thirty_days(pulse_store):
    run = {"id": "r1", "state": "working"}
    row = {**candidate(), "decision": candidates.NOT_PICKED, "rank": None}
    pulse_store.set("report_run", run)
    assert pulse_store.finish_run("report_run", run, [row], {**run, "state": "ready"}, now=DAY)
    assert pulse_store.get("report_run") == {"id": "r1", "state": "ready"}
    # Given up on meanwhile (sent without it, or another run): nothing more is journaled.
    assert not pulse_store.finish_run("report_run", run, [row], {**run, "state": "ready"}, now=DAY)
    [kept] = pulse_store.run_candidates("r1")
    assert (kept["run_id"], kept["created_at"], kept["decision"], kept["bring_up"]) == ("r1", DAY, "not_picked", 1)
    later = {"id": "r2", "state": "working"}
    pulse_store.set("report_run", later)
    picked = {**candidate(value=5), "decision": candidates.SURFACED, "rank": 1}
    assert pulse_store.finish_run("report_run", later, [row, picked], {**later, "state": "ready"},
                                  now=DAY + 31 * 86400)
    assert pulse_store.prune_candidates(DAY + 86400) == 1
    assert pulse_store.run_candidates("r1") == []  # past thirty days
    rows = pulse_store.run_candidates("r2")
    assert [r["rank"] for r in rows] == [1, None]  # the picks first
    [card] = pulse_store.add_cards([{"kind": store.NOTICED, "level": "screen", "title": "t", "created_at": DAY}],
                                   links=[rows[0]["id"]])
    assert [r["card_id"] for r in pulse_store.run_candidates("r2")] == [card, None]  # noted with the card
    assert pulse_store.candidate_runs(5) == ["r2"]
    with pytest.raises(ValueError):
        pulse_store.add_candidates("r3", [{**row, "decision) VALUES(1); --": 1}], now=DAY)


def test_the_list_reads_the_report_context_with_chat_keys(live):
    now = time.time()
    first = commitment(live, due="2026-10-30", due_at=now + 86400)
    live.store.set("memory", True)
    live.db.message("user", "The deploy is flaky again", sid=CHAT, at=now - 600)
    context = report.gather(live.home, live.store, home_chat_id=SID, now=now, room=candidates.CONTEXT_BUDGET,
                            extra="## Extra\nsomething", keyed=True)
    assert "### Deploy (c1)\n" in context.text and context.chats == {"c1": ("", CHAT)}
    assert [shown["id"] for shown in context.shown] == [first] and context.resting == []
    text = context.text
    assert text.index(report.REMEMBERED_TITLE) < text.index("## Extra") < text.index("### Deploy")
    assert "(c1)" not in report.build(live.home, live.store, home_chat_id=SID, now=now)[0]
    cut = report.gather(live.home, live.store, home_chat_id=SID, now=now, room=100, keyed=True)
    assert "(cut here: no room in this report)" in cut.text and cut.shown == []  # cut off: not shown to the model


def test_the_report_shows_what_later_chats_said_about_an_item_and_what_runs(live, monkeypatch):
    fake_redactor(monkeypatch)
    now = time.time()
    first = commitment(live, "The user will add iPad and Duo support in the patch after the 2.0 release.",
                       words="duo/ipad support didn't make it into the 2.0 release, it'll be in the patch after that",
                       said_at=now - 7 * 86400)
    live.store.set("memory", True)
    live.db.session(sid="ship", title="Conduit Build", pinned=0)
    live.db.message("assistant", "Version 2.2.1 is uploaded, with iPad and Duo support in this patch.", sid="ship",
                    at=now - 3600)
    live.db.message("assistant", "The 2.0 release and its iPad and Duo patch are still open.", at=now - 60)
    (live.home / "processes.json").write_text(
        '[{"session_id": "proc_1", "command": "watch-bridge.sh", "started_at": %f}]' % (now - 300))
    text = report.gather(live.home, live.store, home_chat_id=SID, now=now, room=candidates.CONTEXT_BUDGET,
                         keyed=True).text
    later = text.split("## Later on the same subject", 1)[1].split("\n\n", 1)[0]
    assert f"#{first}: " in later and "2.2.1 is uploaded" in later and "still open" not in later
    assert "## Running in the background now\n- watch-bridge.sh, since " in text
    assert text.index(report.REMEMBERED_TITLE) < text.index("## Later on the same subject")


def test_the_report_picks_the_closest_later_row_and_skips_the_items_own_continuation(live):
    now = time.time()
    first = commitment(live, "The user will add iPad and Duo support in the patch after the 2.0 release.",
                       words="duo/ipad support didn't make it into the 2.0 release, it'll be in the patch after that",
                       said_at=now - 7 * 86400)
    live.store.set("memory", True)
    live.db.session(sid="own-2", title="Continued", pinned=0, parent=CHAT)
    live.db.message("assistant", "iPad and Duo support for the patch after 2.0 release is still open.", sid="own-2",
                    at=now - 30)
    live.db.session(sid="ship", title="Conduit Build", pinned=0)
    live.db.message("assistant", "Uploaded 2.2.1 with iPad and Duo support in this patch release.", sid="ship",
                    at=now - 3600)
    live.db.message("assistant", "The iPad mockups look fine.", sid="ship", at=now - 60)
    text = report.gather(live.home, live.store, home_chat_id=SID, now=now, room=candidates.CONTEXT_BUDGET,
                         keyed=True).text
    later = text.split("## Later on the same subject", 1)[1].split("\n\n", 1)[0]
    assert f"#{first}: " in later and "Uploaded 2.2.1" in later
    assert "still open" not in later and "mockups" not in later


def test_later_lines_cover_watches_intentions_and_other_profiles(live):
    now = time.time()
    bot_home = live.home / "profiles" / "nahida"
    bot_home.mkdir(parents=True)
    bot = StateDB(bot_home, FIXTURE_SCHEMA)
    bot.session("b1", title="Bot Chat", pinned=0)
    bot.session("b2", title="Later", pinned=0)
    bot.message("assistant", "The landlord called back about the lease renewal, it's signed.", sid="b2", at=now - 60)
    live.db.session(sid="gym", title="Gym", pinned=0)
    live.db.message("user", "Started the morning running routine today, three kilometres.", sid="gym", at=now - 60)
    def item(n, kind, text, profile="", chat_id=CHAT):
        return {"id": n, "kind": kind, "text": text, "evidence": "", "profile": profile, "chat_id": chat_id,
                "valid_from": now - 86400}
    items = [item(1, "intention", "The user wants to start a morning running routine."),
             item(2, "watch", "Tell the user when the landlord answers about the lease renewal.", "nahida", "b1"),
             item(3, "fact", "The user likes morning running.")]
    text = report.later_lines(live.home, items, home_chat_id=SID, zone=datetime.now().astimezone().tzinfo)
    assert "#1: " in text and "running routine today" in text
    assert "#2: " in text and "it's signed" in text
    assert "#3: " not in text  # facts aren't followed


# The report, made from the list ------------------------------------------------------

class Llm:
    """Hermes's model access: each call gets the next reply queued (an
    exception raises), and is kept."""

    def __init__(self):
        self.replies = []
        self.calls = []

    def complete_structured(self, **kwargs):
        self.calls.append(kwargs)
        reply = self.replies.pop(0) if self.replies else {"remembered": [], "found": []}
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, types.SimpleNamespace):
            return reply  # a whole result, its usage and text included
        return types.SimpleNamespace(parsed=reply, usage=types.SimpleNamespace(total_tokens=321))


def unread(output_tokens, text="{\"remembered\": [{\"ref\": 1, \"line\": \"Renew"):
    """A result whose reply wasn't JSON, ``output_tokens`` long (Hermes's
    PluginLlmStructuredResult: ``parsed`` None, ``content_type`` text)."""
    return types.SimpleNamespace(parsed=None, content_type="text", text=text, model="deepseek-v4.1-flash",
                                 usage=types.SimpleNamespace(output_tokens=output_tokens, total_tokens=output_tokens
                                                             + 5_409))


@pytest.fixture
def reporting(live, monkeypatch):
    """The loop with model access, and a report asked for. Only the test's
    own ticks run: a loop another test's plugin.register left running wakes
    when a list is done, and its tick would race the test's."""
    live.llm = Llm()
    monkeypatch.setattr(pulse._ctx, "llm", live.llm, raising=False)
    monkeypatch.setattr(pulse, "_report_thread", None)
    monkeypatch.setattr(pulse, "_maybe_memory", lambda *args: None)  # memory would call the model too
    tick = pulse.tick
    monkeypatch.setattr(pulse, "tick",
                        lambda now=None: tick(now) if threading.current_thread() is threading.main_thread() else None)
    live.store.set("report_requested", True)
    return live


def listed(live, now=None):
    """A tick that starts the list, once its thread is done."""
    pulse.tick(now)
    pulse._report_thread.join(5)
    return live.store.get(pulse.REPORT_RUN)


def deliver(live, text, reply):
    """The report turn as Hermes keeps it, and its reply."""
    live.db.message("user", text, display_kind="hidden")
    live.db.message("assistant", reply)


FOUND = {"kind": "follow-up", "bring_up": True, "value": 4, "skip": "", "actionable": True,
         "line": "Look at the flaky deploy (you asked in Deploy)",
         "why": "You asked about it in Deploy and nothing has been done since.", "source": "chat", "chat": "c1", "area": "work",
         "shape": "promise", "facts": {"said": "look at the flaky deploy"}}


@pytest.mark.parametrize("slot", [None, {"provider": "openrouter", "model": "google/gemini-flash"}])
def test_the_list_runs_on_the_pulse_chats_model(reporting, monkeypatch, slot):
    # With Settings > Pulse on "Same as the Pulse chat" (Eric, 2026-10-25: lists failed on Hermes's main
    # model, out of capacity, while the Pulse chat ran on Volcengine). A model the user gave Hermes's
    # "Pulse memory" slot runs it instead, with nothing lent.
    live = reporting
    routes = Routes(monkeypatch)
    monkeypatch.setattr(pulse, "memory_slot", lambda: slot)
    live.db.model(model=VOLCENGINE["model"], config=VOLCENGINE_CONFIG)
    seen = []
    call = live.llm.complete_structured
    monkeypatch.setattr(live.llm, "complete_structured",
                        lambda **kwargs: (seen.append(list(routes.bound)), call(**kwargs))[1])
    assert listed(live)["state"] == pulse.RUN_READY
    assert seen == [[] if slot else [VOLCENGINE]] and routes.bound == []


def test_an_empty_eighth_peer_keeps_the_short_memory_in_the_report(reporting):
    live = reporting
    for i in range(9):
        home = live.home / "profiles" / f"p{i}"
        (home / "memories").mkdir(parents=True)
        StateDB(home, FIXTURE_SCHEMA).session()
    peers = report.read_homes(live.store, live.home)
    (peers[0][1] / "memories" / "USER.md").write_text("Prefers mornings.\n")
    (peers[6][1] / "memories" / "MEMORY.md").write_text("Café on Friday.")
    (peers[8][1] / "memories" / "USER.md").write_text("Left out.")
    control.update(live.store, {"exclude_profile": "p8"}, live.home)
    seven = report.memory_files(live.home, peers[:7])
    assert "USER.md, profile p0)\nPrefers mornings." in seven and "MEMORY.md, profile p6)\nCafé on Friday." in seven
    assert listed(live)["state"] == pulse.RUN_READY
    [call] = live.llm.calls
    context = call["input"][0]["text"]
    assert seven in context and "Left out." not in context
    live.store.set("report_profiles", "this")
    assert "Prefers mornings." not in report.build(live.home, live.store, home_chat_id=SID, now=time.time())[0]


def test_short_memory_only_fills_spare_room_after_the_chats(live):
    now = time.time()
    live.db.message("user", "Remember this chat.", sid=CHAT, at=now - 60)

    def read(room):
        return report.gather(live.home, live.store, home_chat_id=SID, now=now, keyed=True, room=room)

    for i in range(8):
        home = live.home / "profiles" / f"p{i}"
        (home / "memories").mkdir(parents=True)
        StateDB(home, FIXTURE_SCHEMA).session()
    before = read(4000)
    (home / "memories" / "USER.md").write_text("Short note.")
    after = read(4000)
    assert "Short note." in after.text and after.chats == before.chats and after.chats
    assert read(len(after.text) - 1).text == before.text  # no orphan heading or partial note


def test_short_memory_counts_headings_and_skips_thin_slices_and_ambiguous_names(tmp_path):
    names = [f"p{i:02}" for i in range(42)] + ["x" * 40 + "a", "x" * 40 + "b"]
    profiles = []
    for name in names:
        path = tmp_path / "profiles" / name
        (path / "memories").mkdir(parents=True)
        profiles.append((report._clip(name, 40), path))
        (path / "memories" / "USER.md").write_text("Tiny" if len(name) < 40 else "Ambiguous")
        (path / "memories" / "MEMORY.md").write_text("Long" * 1000)
    text = report.memory_files(tmp_path, profiles)
    assert text.count("\nTiny") == 42 and "Ambiguous" not in text and "Long" not in text
    for _, path in profiles[:42]:
        (path / "memories" / "MEMORY.md").write_text("Notes")
    text = report.memory_files(tmp_path, profiles)
    assert 0 < len(text) <= report.MEMORY_BUDGET and text.endswith(("\nTiny", "\nNotes"))


def test_a_report_lists_its_candidates_then_says_what_code_picked(reporting):
    live = reporting
    now = time.time()
    item_id = commitment(live, due="2026-10-30", due_at=now + 3 * 86400)
    live.store.set("memory", True)
    live.db.message("user", "Can you look at the flaky deploy tomorrow?", sid=CHAT, at=now - 600)
    live.llm.replies.append({
        "remembered": [{"ref": item_id, "bring_up": True, "value": 3, "skip": "", "actionable": True,
                        "line": "Renew your passport before the trip (you said so in Deploy)",
                        "shape": "due", "facts": {"due": "2026-10-30"},
                        "why": "You promised it in Deploy and the trip is in three days."}],
        "found": [FOUND, {**FOUND, "kind": "fact", "bring_up": False, "value": 1, "skip": "minor",
                          "line": "Your sister is Ana"}]})
    pulse.tick(now)
    assert live.sent() == []  # the list comes first, on a thread of its own
    pulse._report_thread.join(5)
    run = live.store.get(pulse.REPORT_RUN)
    assert (run["state"], run["tokens"], run["since"]) == (pulse.RUN_READY, 321, report._local(
        now - report.WINDOW_S, pulse.report_zone(live.store, live.home)))
    [call] = live.llm.calls
    # The reply's shape goes as a schema, never json_mode (issue 848).
    assert (call["purpose"], call["max_tokens"], call["json_schema"]) == (
        "pulse report", candidates.REPLY_TOKENS, pulse.closed_schema(candidates.SCHEMA)) and "json_mode" not in call
    asked = call["input"][0]["text"]
    assert f"#{item_id} [commitment]" in asked and "### Deploy (c1)" in asked and "flaky deploy" in asked
    pulse.tick(now + 1)
    [sent] = live.sent()
    # The loudest first: the passport, due in three days, ties with the undated deploy the model
    # valued higher, and what has a date goes first.
    assert sent.splitlines()[4:6] == [
        f"1. [commitment] Renew your passport before the trip (you said so in Deploy) #{item_id}",
        "2. [follow-up] Look at the flaky deploy (you asked in Deploy)"]
    [attempt] = live.store.in_flight()
    assert attempt["item_id"] == run["id"] and live.store.get(pulse.REPORT_RUN)["state"] == pulse.RUN_SENT
    assert pulse.pre_llm_call(SID, "t1", sent).startswith(report.REPORT_LOOK_NOTE)
    reply = f"1. [commitment] The passport #{item_id}\n2. [follow-up] The deploy, reworded"
    # The push and the cards say the list's lines, whatever the turn made of them.
    assert pulse.pushes(SID, "t1", reply)
    assert pulse.push_copy(SID, "t1", reply) == {
        "title_label": "pulse.noticed", "title": "Pulse noticed 2 things", "count": 2,
        "body": "Renew your passport before the trip (you said so in Deploy) · "
                "Look at the flaky deploy (you asked in Deploy)", "level": "active",
        "pulse_due": 1}  # the passport, its day behind us
    deliver(live, sent, reply)
    pulse.tick(now + 2)
    remembered, found = sorted(live.store.cards(), key=lambda card: card["id"])
    # Found in a chat on its own: it points at that chat, so Do it opens it.
    assert (found["kind"], found["topic"], found["news"], found["item_id"], found["chat_id"], found["chat_title"],
            found["message_id"]) == (store.NOTICED, "follow-up", "Look at the flaky deploy (you asked in Deploy)",
                                     None, CHAT, "Deploy", None)
    assert (remembered["item_id"], remembered["chat_id"], remembered["chat_title"], remembered["topic"]) == (
        item_id, CHAT, "Deploy", "commitment")
    # Each card's Why? is its candidate's reason, journaled with it.
    assert (found["why"], remembered["why"]) == ("You asked about it in Deploy and nothing has been done since.", "You promised it in Deploy and the trip is in three days.")
    assert [row["why"] for row in live.store.run_candidates(run["id"])][:2] == [remembered["why"], found["why"]]
    assert [(row["decision"], row["card_id"]) for row in live.store.run_candidates(run["id"])] == [
        (candidates.SURFACED, remembered["id"]), (candidates.SURFACED, found["id"]), (candidates.SKIPPED, None)]
    pulse.tick(now + 3)
    assert len(live.store.cards()) == 2  # landed once
    pulse.tick(now + candidates.JOURNAL_DAYS * 86400 + 60)
    assert live.store.candidate_runs(5) == []  # kept thirty days


def test_a_list_that_picks_nothing_says_so_and_makes_no_card(reporting):
    live = reporting
    live.llm.replies.append({"remembered": [], "found": [{**FOUND, "bring_up": False}]})
    run = listed(live)
    pulse.tick()
    [sent] = live.sent()
    assert sent.endswith("Reply with exactly: Nothing worth bringing up right now.")
    assert pulse.pre_llm_call(SID, "t1", sent).startswith(report.REPORT_LOOK_NOTE)
    assert not pulse.pushes(SID, "t1", "Nothing worth bringing up right now.")
    deliver(live, sent, "Nothing worth bringing up right now.")
    pulse.tick(time.time() + 1)
    assert live.store.cards() == []
    assert [row["decision"] for row in live.store.run_candidates(run["id"])] == [candidates.NOT_PICKED]


def test_the_list_reads_what_pulse_brought_up_lately_by_card_id(reporting):
    live = reporting
    card = live.store.add_card({"kind": store.NOTICED, "level": "push", "topic": "date",
                                "news": "Ana lands at 18:00", "created_at": time.time() - 3600})
    assert listed(live)["state"] == pulse.RUN_READY
    [call] = live.llm.calls
    # Each by its permanent id, so a pick can update or close that card.
    recent = call["input"][0]["text"].split(candidates.RECENT_TITLE + "\n", 1)[1]
    assert recent.startswith(f"- pc_{card} ") and "[date] Ana lands at 18:00" in recent.split("\n\n", 1)[0]


@pytest.mark.parametrize("reply", [RuntimeError("the model is down"), None, {"items": []}])
def test_a_list_that_fails_twice_skips_the_report(reporting, reply):
    # Eric, 2026-11-09: a report written as free text could come out as a
    # buttonless card about what a follow-up already showed. A report is
    # made from its list only: one that fails is asked again, then skipped.
    live = reporting
    live.llm.replies += [reply, reply]
    assert listed(live)["state"] == pulse.RUN_FAILED and len(live.llm.calls) == pulse.REPORT_LIST_TRIES
    pulse.tick()
    assert live.sent() == [] and live.store.cards() == []
    run = live.store.get(pulse.REPORT_RUN)
    assert run["state"] == pulse.RUN_SKIPPED and run["error"]
    [counts] = live.store.get(pulse.pulse_picks.PICK_COUNTS).values()
    assert counts["report_skipped"] == 1


def test_a_list_cut_off_at_its_limit_is_asked_again_for_less_with_more_room(reporting, caplog):
    # Notifier issue 947: a model that wrote long lists ran out of room every
    # time, and asked the same again it ran out again, so no report came.
    live = reporting
    live.llm.replies += [unread(candidates.REPLY_TOKENS), {"remembered": [], "found": [FOUND]}]
    with caplog.at_level(logging.INFO, logger=pulse.logger.name):
        assert listed(live)["state"] == pulse.RUN_READY
    first, second = live.llm.calls
    assert (first["max_tokens"], second["max_tokens"]) == (candidates.REPLY_TOKENS, candidates.RETRY_REPLY_TOKENS)
    assert f"up to {candidates.MAX_FOUND} entries" in first["instructions"]
    assert f"up to {candidates.RETRY_FOUND} entries" in second["instructions"]
    # Why it failed, from the log alone.
    [line] = [record.getMessage() for record in caplog.records if "wasn't the JSON" in record.getMessage()]
    assert line == (f"conduit_push: Pulse: the pulse report reply wasn't the JSON asked for, cut off at its limit "
                    f"(model deepseek-v4.1-flash, {candidates.REPLY_TOKENS} of {candidates.REPLY_TOKENS} reply "
                    f"tokens, 41 characters)")
    pulse.tick()
    [sent] = live.sent()
    assert "1. [follow-up] Look at the flaky deploy (you asked in Deploy)" in sent


def test_a_list_cut_off_twice_skips_the_report_and_says_so(reporting):
    live = reporting
    live.llm.replies += [unread(candidates.REPLY_TOKENS), unread(candidates.RETRY_REPLY_TOKENS)]
    assert listed(live)["state"] == pulse.RUN_FAILED
    pulse.tick()
    assert live.sent() == [] and live.store.get(pulse.REPORT_RUN)["error"] == "CutOff"


def test_a_list_that_isnt_json_short_of_its_limit_is_asked_the_same_again(reporting, caplog):
    live = reporting
    live.llm.replies += [unread(1_200, text="Here are the items."), {"remembered": [], "found": [FOUND]}]
    with caplog.at_level(logging.INFO, logger=pulse.logger.name):
        assert listed(live)["state"] == pulse.RUN_READY
    first, second = live.llm.calls
    assert first["max_tokens"] == second["max_tokens"] == candidates.REPLY_TOKENS
    assert first["instructions"] == second["instructions"]
    assert any(record.getMessage().endswith(f"wasn't the JSON asked for (model deepseek-v4.1-flash, 1200 of "
                                            f"{candidates.REPLY_TOKENS} reply tokens, 19 characters)")
               for record in caplog.records)


def test_an_unread_reply_logs_a_reported_zero_and_says_unknown_only_when_unreported(caplog):
    with caplog.at_level(logging.INFO, logger=pulse.logger.name):
        assert not pulse._log_unread(unread(0, text=""), "pulse memory", 2_000)
        assert not pulse._log_unread(types.SimpleNamespace(parsed=None, usage=None), "pulse memory", 2_000)
    zero, missing = [record.getMessage() for record in caplog.records]
    assert "0 of 2000 reply tokens, 0 characters" in zero
    assert "(model unknown, unknown of 2000 reply tokens, unknown characters)" in missing


def test_a_list_that_fails_once_is_asked_again(reporting):
    live = reporting
    live.llm.replies += [RuntimeError("the model is down"), {"remembered": [], "found": [FOUND]}]
    assert listed(live)["state"] == pulse.RUN_READY
    # The call itself failed: asked again with the room every provider took before
    # 0.187.2, so one that refuses 8,000 still gets its report.
    first, second = live.llm.calls
    assert (first["max_tokens"], second["max_tokens"]) == (candidates.REPLY_TOKENS,
                                                          candidates.FALLBACK_REPLY_TOKENS)
    assert f"up to {candidates.RETRY_FOUND} entries" in second["instructions"]  # so it fits
    pulse.tick()
    [sent] = live.sent()
    assert "1. [follow-up] Look at the flaky deploy (you asked in Deploy)" in sent


def test_a_list_left_working_by_a_process_that_stopped_gives_way(reporting, monkeypatch):
    live = reporting
    monkeypatch.setattr(pulse, "_report_run", lambda *args: None)  # the process making it stopped
    now = time.time()
    working = listed(live, now)
    assert working["state"] == pulse.RUN_WORKING
    live.store.set("report_requested", True)
    pulse.tick(now + 60)
    assert live.sent() == [] and not live.store.get("report_requested")  # asked again: it's on its way
    pulse.tick(now + pulse.RUN_STALE_S + 1)
    assert live.sent() == []  # no list, no report
    assert (live.store.get(pulse.REPORT_RUN)["state"], live.store.get(pulse.REPORT_RUN)["error"]) == (
        pulse.RUN_SKIPPED, "left working")
    # The list, coming now, is too late: nothing journaled, nothing sent twice.
    row = {**candidate(), "decision": candidates.SURFACED, "rank": 1}
    assert not live.store.finish_run(pulse.REPORT_RUN, working, [row], {**working, "state": pulse.RUN_READY},
                                     now=now)
    pulse.tick(now + pulse.RUN_STALE_S + 60)
    assert live.sent() == [] and live.store.candidate_runs(5) == []


def test_a_list_is_sent_once_and_not_once_too_late(reporting):
    live = reporting
    run = listed(live)
    assert pulse._send_report(live.store, live.home, run, SID, time.time())
    assert not pulse._send_report(live.store, live.home, run, SID, time.time())  # another process read it ready too
    assert len(live.sent()) == 1
    old = {"id": "abcd1234abcd1234", "state": pulse.RUN_READY, "owner": "x",
           "started_at": time.time() - pulse.REPORT_WINDOW_S - 60}
    live.store.set(pulse.REPORT_RUN, old)
    pulse.tick()
    assert len(live.sent()) == 1 and live.store.get(pulse.REPORT_RUN)["state"] == pulse.RUN_DROPPED


def test_a_report_asked_for_past_a_list_too_old_to_send_starts_a_new_one(reporting):
    live = reporting
    old = {"id": "abcd1234abcd1234", "state": pulse.RUN_READY, "owner": "x",
           "started_at": time.time() - pulse.REPORT_WINDOW_S - 60}
    live.store.set(pulse.REPORT_RUN, old)
    fresh = listed(live)
    assert fresh["id"] != old["id"] and fresh["state"] == pulse.RUN_READY


def test_a_list_the_store_refuses_to_send_stays_ready(reporting):
    live = reporting
    run = listed(live)

    def refuse(**kwargs):
        raise sqlite3.OperationalError("database is locked")

    add_attempt = live.store.add_attempt
    live.store.add_attempt = refuse
    with pytest.raises(sqlite3.OperationalError):
        pulse._send_report(live.store, live.home, run, SID, time.time())
    assert live.store.get(pulse.REPORT_RUN) == run  # the next tick tries again
    live.store.add_attempt = add_attempt
    assert pulse._send_report(live.store, live.home, run, SID, time.time()) and len(live.sent()) == 1


def test_a_list_hermes_refuses_says_so(reporting, monkeypatch):
    live = reporting
    run = listed(live)
    monkeypatch.setattr(pulse, "_sender", lambda pulse_store: lambda chat_id, text: host.Sent(False, "", "chat gone"))
    assert pulse._send_report(live.store, live.home, run, SID, time.time())
    assert live.store.get(pulse.REPORT_RUN)["refused"] == "chat gone"
    failed = {**run, "id": "f" * 16, "state": pulse.RUN_FAILED, "error": "BadReply"}
    live.store.set(pulse.REPORT_RUN, failed)
    assert not pulse._send_report(live.store, live.home, failed, SID, time.time())  # a failed list sends nothing
    assert live.store.get(pulse.REPORT_RUN)["state"] == pulse.RUN_SKIPPED


def test_typed_ratings_of_a_list_report_still_name_its_remembered_picks(reporting, monkeypatch):
    live = reporting
    now = time.time()
    item_id = commitment(live, due="2026-10-30", due_at=now + 3 * 86400)
    live.store.set("memory", True)
    live.llm.replies.append({"remembered": [{"ref": item_id, "bring_up": True, "value": 3, "skip": "",
                                             "line": "Renew your passport", "shape": "due",
                                             "facts": {"due": "2026-10-30"}}], "found": []})
    listed(live, now)
    pulse.tick(now + 1)
    [sent] = live.sent()
    assert report.shown_kinds(sent) == {}  # the turn lists no "What Pulse remembers" of its own
    [attempt] = live.store.attempts_since(pulse.REPORT, now - 60)
    live.store.update_attempt(attempt["attempt_id"], state=store.DELIVERED)  # its cards never landed
    asked = []
    monkeypatch.setattr(report, "ratings_after", lambda home, **kwargs: asked.append(kwargs["shown"]) or ({}, []))
    monkeypatch.setattr(pulse, "_last_ratings", 0.0)
    pulse._collect_ratings(live.store, live.home, now + 2)
    assert asked == [{item_id: "commitment"}]  # so "1 no" still names the remembered item, and its kind


def test_a_ref_written_as_a_whole_float_still_counts():
    assert [candidates._ref(value) for value in (12, 12.0, "#12", 12.5, True, 1e12)] == [12, 12, 12, None, None, None]


def test_without_model_access_there_is_no_report(live):
    live.store.set("report_requested", True)
    pulse.tick()
    assert live.sent() == []
    run = live.store.get(pulse.REPORT_RUN)
    assert (run["state"], run["error"]) == (pulse.RUN_SKIPPED, "no model access")
    [counts] = live.store.get(pulse.pulse_picks.PICK_COUNTS).values()
    assert counts == {"report_skipped:no_model": 1}
    # It stands in for the scheduled report: the next tick doesn't skip it again.
    pulse.tick()
    assert live.store.get(pulse.REPORT_RUN) == run


def test_candidates_command(reporting, capsys, monkeypatch):
    live = reporting
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", pulse.get_hermes_home)
    run = lambda value="": cli.dispatch(types.SimpleNamespace(conduit_push_action="pulse",  # noqa: E731
                                                              pulse_action="candidates", value=value))
    assert run() == 0
    assert "No candidate lists yet" in capsys.readouterr().out
    live.llm.replies.append({"remembered": [], "found": [FOUND, {**FOUND, "skip": "covered", "line": "The dentist",
                                                                 "why": ""}]})
    listed(live)
    assert run("3") == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "Latest list: ready to send, 321 tokens" and out[1].endswith(": 1 picked of 2")
    # Each with its number (for `candidates bring`), its reason, when it has one ("why that?" as
    # the card's Why? says it), how loud a pick came up, and its score.
    assert out[2:] == ["  #1 picked     [follow-up] v4 (chat) [push] Look at the flaky deploy (you asked in Deploy) "
                       "(why: You asked about it in Deploy and nothing has been done since.) score 3.00",
                       "  #2 skipped    [follow-up] v4 (chat) The dentist (covered) score 3.00"]
    assert run("lots") == 2
    capsys.readouterr()
    live.store.set(pulse.REPORT_RUN, {**live.store.get(pulse.REPORT_RUN), "state": "sent", "error": "BadReply"})
    run()
    assert capsys.readouterr().out.startswith("Latest list: failed (BadReply), so that report was skipped")


# What Pulse left out (pulse_control.left_out, bring_up) ---------------------------

def journal(live, run_id, rows, at, sent=True):
    """A run's candidates, journaled at ``at``: left out unless a row says
    otherwise. What it picked is on the Pulse screen as its report's cards,
    unless the report never went out (``sent`` False)."""
    rows = [{**candidate(), "decision": candidates.NOT_PICKED, "rank": None, **row} for row in rows]
    ids = live.store.add_candidates(run_id, rows, now=at)
    picked = [(n, row) for n, row in zip(ids, rows) if row["decision"] == candidates.SURFACED]
    if sent and picked:
        live.store.add_cards([{"kind": store.NOTICED, "level": "screen", "news": row["text"], "created_at": at}
                              for _, row in picked], links=[n for n, _ in picked])
    return ids


QUIETED_BY = {"scope": "place", "value": prefs.place("", CHAT), "effect": -0.8, "useful": 0.0, "votes": 3.0}


def test_what_pulse_left_out_lists_each_thing_once_by_its_newest_decision(live):
    """Each thing once (a remembered item, or the same words), as the newest
    report decided, and none that came up in that report or a later one:
    what learning or the user's rules kept out first, then the rest, newest
    and most valued first within each."""
    now = time.time()
    journal(live, "r1", [
        {"text": "Water the plants", "value": 2},
        {"text": "The gym at 7", "decision": candidates.QUIETED, "value": 4, "chat_id": CHAT,
         "factor": json.dumps(QUIETED_BY)},
        {"text": "Call Sam", "decision": candidates.SURFACED, "rank": 1},
        {"text": "Renew the passport", "origin": candidates.MEMORY, "item_id": 7, "decision": candidates.RESTING},
        {"text": "Dinner with Ana", "decision": candidates.SKIPPED, "skip": "covered"},
        {"text": "Pay the  Rent", "value": 3},
        {"text": "Book the dentist", "value": 4}], now - 7200)
    journal(live, "r2", [
        {"text": "water the  plants", "decision": candidates.SKIPPED, "skip": "minor"},
        {"text": "Dinner with Ana", "decision": candidates.SURFACED, "rank": 1},
        # Came up in other spacing and case: the same thing.
        {"text": "pay the rent", "decision": candidates.SURFACED, "rank": 3},
        {"text": "Renew the passport by Friday", "origin": candidates.MEMORY, "item_id": 7,
         "decision": candidates.MUTED},
        # The same thing twice in one list, once picked: it came up.
        {"text": "Pick up the parcel"}, {"text": "Pick up the parcel", "decision": candidates.SURFACED, "rank": 2},
        {"text": ""}], now - 3600)
    journal(live, "r0", [{"text": "Older than a day"}], now - 2 * 86400)
    found = control.left_out(live.store, live.home, now=now)
    assert [(entry["text"], entry["decision"]) for entry in found] == [
        ("The gym at 7", candidates.QUIETED), ("Renew the passport by Friday", candidates.MUTED),
        ("water the  plants", candidates.SKIPPED), ("Book the dentist", candidates.NOT_PICKED)]
    gym = found[0]
    # Why learning kept it out, and the chat it came from, by its title.
    assert gym["learned"] == QUIETED_BY and (gym["chat_id"], gym["chat_title"]) == (CHAT, "Deploy")
    assert gym["card_id"] is None and found[1]["learned"] is None
    # A day on, the latest report's list is what's shown: an older one's isn't.
    later = control.left_out(live.store, live.home, now=now + 2 * 86400)
    assert [entry["text"] for entry in later] == ["Renew the passport by Friday", "water the  plants"]
    assert control.left_out(live.store, live.home, now=now, limit=1) == found[:1]
    (live.home / "fresh").mkdir()
    assert control.left_out(store.open_store(live.home / "fresh"), now=now) == []  # no list yet


def test_a_card_brought_up_from_a_kanban_worker_names_its_task_as_the_feed_does(live):
    """The app shows the brought-up card as it comes back, so its Do it
    starts a new chat about the task rather than opening the worker."""
    now = time.time()
    live.db.session(sid="worker", title=None, pinned=0, source="kanban")
    live.db.message("user", "Task context...\n\nwork kanban task t_c64b17a2", sid="worker", at=now - 7200)
    [left] = journal(live, "r1", [
        {"text": "The task stalled on a rate limit", "kind": "watch", "decision": candidates.NOT_PICKED,
         "chat_id": "worker", "place": prefs.place("", "worker"), "band": prefs.UNDATED}], now - 600)
    card = control.bring_up(live.store, left, live.home, now=now)
    assert (card["chat_id"], card["kanban_task"]) == ("worker", "t_c64b17a2")
    [listed] = [entry for entry in control.feed(live.store, live.home)["cards"] if entry["id"] == card["id"]]
    assert listed["kanban_task"] == "t_c64b17a2"


def test_a_card_brought_up_from_a_messaging_chat_says_do_it_goes_past_it_as_the_feed_does(live):
    """Issue 3827: the brought-up card comes back as the feed lists it, so
    its Do it opens a new chat rather than the iMessage chat."""
    now = time.time()
    live.db.session(sid="imsg", title="iMessage", pinned=0, source="bluebubbles", started=now - 3600)
    live.db.message("user", "I need to renew the passport", sid="imsg", at=now - 3000)
    [left] = journal(live, "r1", [
        {"text": "Renew the passport by Friday", "kind": "watch", "decision": candidates.NOT_PICKED,
         "chat_id": "imsg", "place": prefs.place("", "imsg"), "band": prefs.UNDATED}], now - 600)
    card = control.bring_up(live.store, left, live.home, now=now)
    assert (card["chat_id"], card["do_it_elsewhere"]) == ("imsg", "gateway")
    [listed] = [entry for entry in control.feed(live.store, live.home)["cards"] if entry["id"] == card["id"]]
    assert listed["do_it_elsewhere"] == "gateway"


def test_a_card_brought_up_from_a_scheduled_job_never_sends_do_it_to_its_run(live):
    """hermes-conduit issue 5522: Hermes refuses messages to a job's run, so
    a kind last done in its own chat doesn't send this one back to it."""
    now = time.time()
    live.db.session(sid="job", title="Morning check", pinned=0, source="cron", started=now - 3600)
    in_chat, from_job = journal(live, "r1", [
        {"text": "Renew the passport by Friday", "kind": "watch", "decision": candidates.NOT_PICKED,
         "chat_id": CHAT, "place": prefs.place("", CHAT), "band": prefs.UNDATED},
        {"text": "Renew the domain", "kind": "watch", "decision": candidates.NOT_PICKED,
         "chat_id": "job", "place": prefs.place("", "job"), "band": prefs.UNDATED}], now - 600)
    done = control.bring_up(live.store, in_chat, live.home, now=now)
    live.store.act_on_card(done["id"], now=now - 300, check_at=now)
    live.store.decide_act(done["id"], acted_at=live.store.act(done["id"])["acted_at"], check_at=None, checks=1,
                          outcome="done", why="")
    [lesson] = live.store.routes_that_worked(["watch"], now - 3600).values()
    assert (lesson["own_chat"], lesson["new_chat"]) == (CHAT, False)  # "own", for a card from a normal chat
    card = control.bring_up(live.store, from_job, live.home, now=now)
    assert (card["chat_id"], card["do_it_elsewhere"]) == ("job", "cron")
    assert "do_it_like" not in card


def test_a_card_brought_up_of_a_kind_do_it_got_done_says_where_as_the_feed_does(live):
    now = time.time()
    first, second = journal(live, "r1", [
        {"text": "Renew the passport by Friday", "kind": "watch", "decision": candidates.NOT_PICKED,
         "chat_id": CHAT, "place": prefs.place("", CHAT), "band": prefs.UNDATED},
        {"text": "Book the dentist", "kind": "watch", "decision": candidates.NOT_PICKED,
         "chat_id": CHAT, "place": prefs.place("", CHAT), "band": prefs.UNDATED}], now - 600)
    done = control.bring_up(live.store, first, live.home, now=now)
    live.store.act_on_card(done["id"], now=now - 300, check_at=now, chat=("furina", "bot-chat"))
    live.store.decide_act(done["id"], acted_at=live.store.act(done["id"])["acted_at"], check_at=None, checks=1,
                          outcome="done", why="")
    card = control.bring_up(live.store, second, live.home, now=now)
    assert card["do_it_like"] == {"route": "bot", "profile": "furina"}
    [listed] = [entry for entry in control.feed(live.store, live.home)["cards"] if entry["id"] == card["id"]]
    assert listed["do_it_like"] == card["do_it_like"]


def test_bringing_up_what_pulse_left_out_makes_a_card_once(live):
    """A card on the Pulse screen, as a report's: its reason, the part
    learning played and the chat it came from, and its thumbs teach about
    things like it. A second tap gets the same card; one Pulse let go is
    made again."""
    now = time.time()
    place = prefs.place("", CHAT)
    [left, came_up, blank, own] = journal(live, "r1", [
        {"text": "The gym at 7", "kind": "watch", "decision": candidates.QUIETED, "why": "You go on Tuesdays.",
         "chat_id": CHAT, "place": place, "band": prefs.UNDATED, "factor": json.dumps(QUIETED_BY)},
        {"text": "Call Sam", "decision": candidates.SURFACED, "rank": 1}, {"text": ""},
        {"text": "Dentist Friday at 9", "kind": "date", "source": "calendar", "place": "source:calendar",
         "band": prefs.DAYS}], now - 600)
    [report_card] = live.store.cards()  # Call Sam, as the report brought it up
    card = control.bring_up(live.store, left, live.home, now=now)
    assert (card["kind"], card["level"], card["topic"], card["news"], card["why"]) == (
        store.NOTICED, "screen", "watch", "The gym at 7", "You go on Tuesdays.")
    assert (card["chat_id"], card["chat_title"], card["item_id"], card["learned"]) == (CHAT, "Deploy", None, QUIETED_BY)
    assert card["acted_at"] is None
    assert {each["id"] for each in live.store.cards()} == {report_card["id"], card["id"]}
    [entry] = [entry for entry in control.left_out(live.store, live.home, now=now) if entry["id"] == left]
    assert entry["card_id"] == card["id"]
    control.rate(live.store, card["id"], "up")
    [signal] = live.store.signals()
    assert (signal["kind"], signal["place"], signal["band"], signal["pushed"]) == ("watch", place, prefs.UNDATED, None)
    # From no chat: it points at none, so Do it starts a new chat.
    from_calendar = control.bring_up(live.store, own, live.home, now=now)
    assert (from_calendar["chat_id"], from_calendar["topic"]) == ("", "date")
    control.acted(live.store, from_calendar["id"], now=now + 30)
    shown = control.bring_up(live.store, own, live.home, now=now + 60)
    assert (shown["id"], shown["acted_at"]) == (from_calendar["id"], now + 30)  # In progress, as the feed shows it
    with sqlite3.connect(live.store.path) as conn:
        conn.execute("DELETE FROM cards WHERE id=?", (card["id"],))
    again = control.bring_up(live.store, left, live.home, now=now + 120)
    assert again["id"] != card["id"] and again["news"] == "The gym at 7"
    for bad in (came_up, blank, 999_999, str(left), True, None):
        with pytest.raises(control.Refused) as refused:
            control.bring_up(live.store, bad, live.home, now=now)
        assert refused.value.code == "invalid" and refused.value.data == {"field": "id"}
    live.store.set("enabled", False)
    with pytest.raises(control.Refused) as refused:
        control.bring_up(live.store, left, live.home, now=now)
    assert refused.value.code == "pulse_off"


def test_what_pulse_left_out_is_one_thing_whether_a_report_knew_it_as_an_item_or_as_words(live):
    """One report can know a thing as a promise it remembers and another as
    words alone: it still lists once. And a card Pulse has since let go
    isn't named, since bringing the thing up would make another."""
    now = time.time()
    [as_words, gym] = journal(live, "r1", [
        {"text": "Renew the passport", "value": 4},
        {"text": "The gym at 7", "value": 2}], now - 7200)
    journal(live, "r2", [{"text": "Renew the  Passport", "origin": candidates.MEMORY, "item_id": 7,
                          "decision": candidates.RESTING}], now - 3600)
    assert [entry["text"] for entry in control.left_out(live.store, live.home, now=now)] == [
        "The gym at 7", "Renew the  Passport"]
    card = control.bring_up(live.store, gym, live.home, now=now)
    [named] = [entry for entry in control.left_out(live.store, live.home, now=now) if entry["id"] == gym]
    assert named["card_id"] == card["id"]
    with sqlite3.connect(live.store.path) as conn:
        conn.execute("DELETE FROM cards WHERE id=?", (card["id"],))
    [let_go] = [entry for entry in control.left_out(live.store, live.home, now=now) if entry["id"] == gym]
    assert let_go["card_id"] is None


def test_bringing_up_something_a_later_report_brought_up_is_refused(live):
    """What Pulse left out leaves out what came up later, but a list read
    before that report still offers it: the tap is refused rather than
    making a second card about the same thing."""
    now = time.time()
    [by_text, by_item] = journal(live, "r1", [
        {"text": "Pay the  Rent", "value": 3},
        {"text": "Renew the passport", "origin": candidates.MEMORY, "item_id": 7}], now - 7200)
    assert {entry["id"] for entry in control.left_out(live.store, live.home, now=now)} == {by_text, by_item}
    journal(live, "r2", [
        {"text": "pay the rent", "decision": candidates.SURFACED, "rank": 1},
        {"text": "Renew the passport by Friday", "origin": candidates.MEMORY, "item_id": 7,
         "decision": candidates.SURFACED, "rank": 2}], now - 3600)
    assert control.left_out(live.store, live.home, now=now) == []
    made = live.store.cards()  # the later report's
    for stale in (by_text, by_item):
        with pytest.raises(control.Refused) as refused:
            control.bring_up(live.store, stale, live.home, now=now)
        assert refused.value.code == "invalid" and refused.value.data == {"field": "id"}
    assert live.store.cards() == made


def test_a_thing_is_one_thing_however_the_reports_joined_its_names(live):
    """A remembered item's words changed between reports, and a later report
    brought up only the new words: every candidate about it came up, the
    item's old words too, so none lists and none can be brought up."""
    now = time.time()
    [old] = journal(live, "r1", [{"text": "Renew the passport", "origin": candidates.MEMORY, "item_id": 7}],
                    now - 7200)
    [new] = journal(live, "r2", [{"text": "Renew the passport by Friday", "origin": candidates.MEMORY, "item_id": 7,
                                  "decision": candidates.RESTING}], now - 3600)
    journal(live, "r3", [{"text": "renew the passport  by Friday", "decision": candidates.SURFACED, "rank": 1}],
            now - 1800)
    assert control.left_out(live.store, live.home, now=now) == []
    made = live.store.cards()  # the later report's
    for stale in (old, new):
        with pytest.raises(control.Refused) as refused:
            control.bring_up(live.store, stale, live.home, now=now)
        assert refused.value.code == "invalid"
    assert live.store.cards() == made


def test_what_came_up_without_a_candidate_list_came_up(live):
    """A report sent without its candidate list still makes cards, and so
    does a follow-up: what they brought up after a report left it out came
    up, so it isn't listed and can't be brought up. A card from before that
    report doesn't count."""
    now = time.time()
    [plants, passport, gym] = journal(live, "r1", [
        {"text": "Water the plants"},
        {"text": "Renew the passport", "origin": candidates.MEMORY, "item_id": 7, "decision": candidates.RESTING},
        {"text": "The gym at 7"}], now - 7200)
    live.store.add_card({"kind": store.NOTICED, "level": "screen", "topic": "chore", "news": "water the  Plants",
                         "created_at": now - 3600})
    live.store.add_card({"kind": followup.FOLLOWUP, "item_id": 7, "level": "screen", "news": "Did you renew it?",
                         "created_at": now - 3000})
    live.store.add_card({"kind": store.NOTICED, "level": "screen", "news": "The gym at 7", "created_at": now - 9000})
    assert [entry["id"] for entry in control.left_out(live.store, live.home, now=now)] == [gym]
    for came_up in (plants, passport):
        with pytest.raises(control.Refused) as refused:
            control.bring_up(live.store, came_up, live.home, now=now)
        assert refused.value.code == "invalid"
    assert control.bring_up(live.store, gym, live.home, now=now)["news"] == "The gym at 7"


def test_a_thing_brought_up_is_that_card_whichever_report_left_it_out(live):
    """Brought up from one report's list, a thing a later report left out
    again lists as that card, and bringing up any candidate about it gets
    that card, not a second one, until Pulse lets the card go."""
    now = time.time()
    [first] = journal(live, "r1", [{"text": "Renew the passport", "origin": candidates.MEMORY, "item_id": 7}],
                      now - 7200)
    card = control.bring_up(live.store, first, live.home, now=now - 7000)
    [again] = journal(live, "r2", [{"text": "Renew the passport by Friday", "origin": candidates.MEMORY,
                                    "item_id": 7, "decision": candidates.RESTING}], now - 3600)
    [entry] = control.left_out(live.store, live.home, now=now)
    assert (entry["id"], entry["card_id"]) == (again, card["id"])
    for candidate_id in (again, first):
        assert control.bring_up(live.store, candidate_id, live.home, now=now)["id"] == card["id"]
    assert len(live.store.cards()) == 1
    with sqlite3.connect(live.store.path) as conn:
        conn.execute("DELETE FROM cards WHERE id=?", (card["id"],))
    [entry] = control.left_out(live.store, live.home, now=now)
    assert entry["card_id"] is None
    remade = control.bring_up(live.store, again, live.home, now=now)
    assert remade["id"] != card["id"] and control.bring_up(live.store, first, live.home, now=now)["id"] == remade["id"]


def test_a_thing_brought_up_from_an_older_list_is_still_that_card(live):
    """What Pulse left out reads only the latest reports, but a thing
    brought up from a list days old is still that card when the latest
    report leaves it out again, in other words too, until Pulse lets the
    card go."""
    now = time.time()
    [first] = journal(live, "r1", [{"text": "Renew the passport", "origin": candidates.MEMORY, "item_id": 7}],
                      now - 3 * 86400)
    card = control.bring_up(live.store, first, live.home, now=now - 3 * 86400 + 60)
    [again] = journal(live, "r2", [{"text": "renew the  Passport", "decision": candidates.QUIETED}], now - 3600)
    [entry] = control.left_out(live.store, live.home, now=now)
    assert (entry["id"], entry["card_id"]) == (again, card["id"])
    assert control.bring_up(live.store, again, live.home, now=now)["id"] == card["id"]
    assert len(live.store.cards()) == 1
    with sqlite3.connect(live.store.path) as conn:
        conn.execute("DELETE FROM cards WHERE id=?", (card["id"],))
    assert control.left_out(live.store, live.home, now=now)[0]["card_id"] is None
    assert control.bring_up(live.store, again, live.home, now=now)["id"] != card["id"]


def test_what_a_report_that_never_went_out_picked_didnt_come_up(live):
    """A report dropped once Pulse went quiet, or one Hermes refused,
    brought up nothing: an older list's candidate about what it picked
    still lists, and can be brought up. While a report is on its way, what
    it picked has come up, though its cards haven't landed yet."""
    now = time.time()
    [older] = journal(live, "r1", [{"text": "Pay the rent", "value": 3}], now - 7200)
    journal(live, "r2", [{"text": "pay the  rent", "decision": candidates.SURFACED, "rank": 1}], now - 3600,
            sent=False)
    for going in (pulse.RUN_READY, pulse.RUN_SENT):
        live.store.set(pulse.REPORT_RUN, {"id": "r2", "state": going})
        assert control.left_out(live.store, live.home, now=now) == []
        with pytest.raises(control.Refused) as refused:
            control.bring_up(live.store, older, live.home, now=now)
        assert refused.value.code == "invalid"
    for gone in ({"id": "r2", "state": pulse.RUN_DROPPED}, {"id": "r2", "state": pulse.RUN_SENT, "refused": "busy"},
                 {"id": "r3", "state": pulse.RUN_WORKING}):
        live.store.set(pulse.REPORT_RUN, gone)
        assert [entry["id"] for entry in control.left_out(live.store, live.home, now=now)] == [older]
    assert control.bring_up(live.store, older, live.home, now=now)["news"] == "Pay the rent"


def test_what_pulse_left_out_names_a_chat_as_what_pulse_learned_does(live):
    """By the title the chat's newest card gave it, so a chat Hermes no
    longer has keeps its name, and by Hermes's for a chat no card came from
    yet; a card brought up from it takes the same name."""
    now = time.time()
    [gone, _] = journal(live, "r1", [{"text": "Plan the trip", "chat_id": "gone"},
                                     {"text": "The gym at 7", "chat_id": CHAT}], now - 600)
    live.store.add_card({"kind": store.NOTICED, "level": "screen", "news": "Book the flights", "chat_id": "gone",
                         "chat_title": "Holiday", "created_at": now - 9000})
    titles = {entry["chat_id"]: entry["chat_title"] for entry in control.left_out(live.store, live.home, now=now)}
    assert titles == {"gone": "Holiday", CHAT: "Deploy"}
    assert control.bring_up(live.store, gone, live.home, now=now)["chat_title"] == "Holiday"


def test_bringing_up_a_remembered_item_points_at_its_chat(live):
    now = time.time()
    item_id = commitment(live)
    [left] = journal(live, "r1", [{"text": "Renew your passport", "origin": candidates.MEMORY, "item_id": item_id,
                                    "kind": "commitment", "decision": candidates.RESTING}], now - 600)
    card = control.bring_up(live.store, left, live.home, now=now)
    item = live.store.item(item_id)
    assert (card["item_id"], card["chat_id"], card["chat_title"], card["title"], card["news"]) == (
        item_id, CHAT, "Deploy", item["text"], "Renew your passport")
    # Done on it closes the promise, as on a report's card.
    assert control.done(live.store, card["id"]) is True and live.store.item(item_id)["status"] == "done"


def test_candidates_command_brings_one_up(live, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "hermes_constants", types.SimpleNamespace(get_hermes_home=lambda: live.home))
    run = lambda *argv: cli._pulse(types.SimpleNamespace(pulse_action="candidates", value=argv[0],  # noqa: E731
                                                         extra=argv[1] if len(argv) > 1 else ""))
    [left, came_up] = journal(live, "r1", [
        {"text": "The gym at 7"}, {"text": "Call Sam", "decision": candidates.SURFACED, "rank": 1}], time.time())
    assert run("bring", str(left)) == 0
    [card] = [card for card in live.store.cards() if card["news"] == "The gym at 7"]
    assert capsys.readouterr().out == f"On the Pulse screen as card #{card['id']}: The gym at 7\n"
    assert run("bring", f"#{left}") == 0 and len(live.store.cards()) == 2  # with Call Sam's, from the report
    capsys.readouterr()
    for bad in ("", "x", "9" * 19):
        assert run("bring", bad) == 2 and "Usage:" in capsys.readouterr().out
    assert run("bring", str(came_up)) == 1
    assert capsys.readouterr().out == f"No candidate #{came_up} that a report left out.\n"
    live.store.set("enabled", False)
    assert run("bring", str(left)) == 1 and "Pulse is off" in capsys.readouterr().out



def test_what_fits_no_card_type_stays_out_unless_asked_for_or_a_floor(live):
    # Eric, 2026-11-10: fewer cards worth reading beat showing what fits no type.
    now = time.time()
    picks = pulse.pulse_picks

    def pick(**entry):
        made, why = picks.parse({"line": "x", **entry})
        return picks.dumps({**made, **({"dropped": why} if why else {})})  # as with_pick keeps it

    rows = [candidate(text="Backup is failing", pick=pick(shape="status", facts={"label": "Backup", "state": "fail"})),
            candidate(text="You like tea", pick=pick()),
            candidate(text="Call the bank, as you asked", pick=pick(), asked=True),
            candidate(text="A bad date", pick=pick(shape="date", facts={"day": "soon"})),
            candidate(text="Send the deck", kind="commitment", pick=pick(), due_at=now + 3600)]  # a floor
    candidates.decide(live.store, rows, now=now)
    assert [(row["decision"], row["skip"]) for row in rows] == [
        (candidates.SURFACED, ""), (candidates.SKIPPED, candidates.SHAPELESS), (candidates.SURFACED, ""),
        (candidates.SKIPPED, candidates.SHAPELESS), (candidates.SURFACED, "")]
    [day] = live.store.get(picks.PICK_COUNTS).values()
    assert day["left_out:plain"] == 2 and day["left_out:plain:bad_day"] == 1


def test_a_plain_pick_stays_in_when_asked_for_in_memory_or_about_an_open_card_and_never_beats_its_shaped_double(live):
    now = time.time()
    picks = pulse.pulse_picks
    [old] = live.store.add_cards([{"kind": store.NOTICED, "item_id": None, "level": "screen", "title": "Audit failed",
                                   "news": "Audit failed", "why": "", "created_at": now - 3600,
                                   "subject": "job:default:41", "topic": "other"}])
    plain = lambda **entry: picks.dumps(picks.parse({"line": "x", **entry})[0])
    watch = candidate(text="The price dropped", kind="watch", origin=candidates.MEMORY, item_id=1, pick=plain())
    closing = candidate(text="Audit recovered", subject="job:default:41",
                        pick=plain(subject="job:default:41", incident={"close": f"pc_{old}"}))
    # Two about one calendar entry: the plain one valued higher, the shaped one kept.
    loose = candidate(text="Dentist soon", ref="event:v1", value=5, pick=plain())
    shaped = candidate(text="Dentist on Friday", ref="event:v1", value=4,
                       pick=plain(shape="status", facts={"label": "Dentist", "state": "warn"}))
    rows = [watch, closing, loose, shaped]
    candidates.decide(live.store, rows, now=now)
    assert [(row["decision"], row["skip"]) for row in rows] == [
        (candidates.SURFACED, ""), (candidates.SURFACED, ""), (candidates.SKIPPED, candidates.SHAPELESS),
        (candidates.SURFACED, "")]


def test_decide_lets_a_new_incident_through_when_the_same_list_closes_its_card(live):
    now = time.time()
    [old] = live.store.add_cards([{"kind": store.NOTICED, "item_id": None, "level": "screen", "title": "Audit failed",
                                   "news": "Audit failed", "why": "", "created_at": now - 3600,
                                   "subject": "job:default:41", "topic": "other"}])
    picks = pulse.pulse_picks
    again = candidate(text="Audit failed again", subject="job:default:41",
                      pick=picks.dumps(picks.parse({
                          "line": "Audit failed again", "subject": "job:default:41", "shape": "status",
                          "facts": {"label": "Audit", "state": "fail"}})[0]))
    closing = candidate(text="Audit recovered", subject="job:default:41", pick=picks.dumps(picks.parse(
        {"line": "Audit recovered", "subject": "job:default:41", "incident": {"close": f"pc_{old}"}})[0]))
    rows = [again, closing]
    candidates.decide(live.store, rows, now=now)
    assert again["skip"] == "" and again["decision"] == candidates.SURFACED
    rows = [candidate(text="Audit failed again", subject="job:default:41", pick=again["pick"])]
    candidates.decide(live.store, rows, now=now)  # no close in this list: held for its open card
    assert rows[0]["skip"] == "raised"


def test_a_pick_that_calls_a_healthy_job_failing_never_comes_up():
    # A read_file at a wrong path failed in a chat transcript, and the report
    # called a scheduled job's script missing while its own job list showed the
    # job running fine.
    entry = {"line": "The PR-watcher cron script is missing from ~/.hermes/cron/scripts.", "job": "j6",
             "shape": "status", "facts": {"label": "PR watcher script", "state": "fail"},
             "actions": [{"label": "Restore the script", "does": "ask", "say": "Restore it"}]}
    jobs = {"j6": "job::c13b9adf75df"}
    row = candidates.with_pick(candidate(), entry, jobs=jobs, health={"job::c13b9adf75df": ""})
    assert row["subject"] == "job::c13b9adf75df"
    assert row["skip"] == "unbacked_status" and not row.get("pick")
    # The job list showing it failing keeps the card: that one is news.
    row = candidates.with_pick(candidate(), entry, jobs=jobs,
                               health={"job::c13b9adf75df": "failed its last 3 runs: timeout"})
    assert not row.get("skip") and row["pick"]
    # A report that listed no job health (an older caller) has nothing to
    # check the claim against and keeps it.
    assert candidates.with_pick(candidate(), entry, jobs=jobs).get("skip", "") == ""


def test_report_candidate_list_accounts_tokens_into_daily_ledger_and_respects_budget(reporting):
    live = reporting
    now = time.time()
    zone = pulse.report_zone(live.store, live.home, now)
    day = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
    # First try cuts off (8,000 + 5,409 = 13,409 tokens), second try succeeds (321 tokens): both counted.
    live.llm.replies.extend([unread(candidates.REPLY_TOKENS), {"remembered": [], "found": []}])
    run = listed(live, now=now)
    assert run["state"] == pulse.RUN_READY and run["tokens"] == 321
    assert live.store.get("memory_today") == {"day": day, "tokens": candidates.REPLY_TOKENS + 5_409 + 321}
    assert live.store.get("reserve_today") is None

    # When memory_today is already spent, the report runs on reserve_today and accounts to both ledgers.
    mem_cap = live.store.get("memory_daily_tokens")
    live.store.set("memory_today", {"day": day, "tokens": mem_cap})
    live.store.set(pulse.REPORT_RUN, None)
    live.store.set("report_requested", True)
    run2 = listed(live, now=now + 10)
    assert run2["state"] == pulse.RUN_READY
    assert live.store.get("memory_today") == {"day": day, "tokens": mem_cap + 321}
    assert live.store.get("reserve_today") == {"day": day, "tokens": 321}

    # Once both memory_today and reserve_today are spent, the report makes no LLM call.
    calls_before = len(live.llm.calls)
    live.store.set("reserve_today", {"day": day, "tokens": live.store.get("reserve_daily_tokens")})
    live.store.set(pulse.REPORT_RUN, None)
    live.store.set("report_requested", True)
    run3 = listed(live, now=now + 20)
    assert run3["state"] == pulse.RUN_FAILED and run3["error"] == "daily_budget"
    assert len(live.llm.calls) == calls_before


def test_report_candidate_list_bad_reply_retry_accounts_both_attempts(reporting):
    live = reporting
    now = time.time()
    zone = pulse.report_zone(live.store, live.home, now)
    day = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
    # Try 1 returns a dict with neither "remembered" nor "found" (BadReply, 321 tokens);
    # Try 2 succeeds (321 tokens): both attempts' tokens land in memory_today.
    live.llm.replies.extend([{"unexpected": 1}, {"remembered": [], "found": []}])
    run = listed(live, now=now)
    assert run["state"] == pulse.RUN_READY and run["tokens"] == 321
    assert live.store.get("memory_today") == {"day": day, "tokens": 642}
