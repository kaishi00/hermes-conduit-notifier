"""Pulse picks (Eric, 2026-11-09: every card looked alike, and a free-text
report could come out as a buttonless card about something a follow-up
already showed). A pick is checked JSON: its line, a shape with facts, at
most two actions, the subject it's about and what it does to a card."""

import importlib
import json

import pytest

from test_pulse import control, pulse

picks = pulse.pulse_picks
store = pulse.store


def fresh(tmp_path):
    return store.PulseStore(tmp_path / "pulse.db")


def card(pulse_store, subject="item:7", kind="noticed", created_at=1000.0, look=None):
    [made] = pulse_store.add_cards([{"kind": kind, "item_id": None, "level": "screen", "title": "x",
                                     "news": "x", "why": "x", "created_at": created_at, "subject": subject, "topic": "jobs",
                                     "look": picks.dumps(look)}])
    return made


def test_a_pick_keeps_its_checked_parts():
    pick, why = picks.parse({"line": "Kwan's birthday is Friday", "detail": "You said you'd call.",
                             "subject": "#41", "shape": "date",
                             "facts": {"day": "2026-11-13", "what": "birthday", "whose": "Kwan"},
                             "actions": [{"label": "Draft a note", "does": "draft", "text": "Happy birthday!"},
                                         {"label": "Later", "does": "later"},
                                         {"label": "Done", "does": "done"}]})
    assert why == ""
    assert pick["shape"] == "date" and pick["facts"]["whose"] == "Kwan"
    assert [action["does"] for action in pick["actions"]] == ["draft", "later"]  # at most two
    assert pick["incident"] == {"card": "new"} and pick["subject"] == "#41"
    assert picks.news(pick) == "Kwan's birthday is Friday. You said you'd call."


def test_facts_that_dont_hold_up_draw_plain_and_say_why():
    pick, why = picks.parse({"line": "Audit failed", "shape": "runs", "facts": {"results": ["ok", "maybe"]}})
    assert pick["shape"] == "plain" and pick["facts"] == {} and why == "bad_runs"
    pick, why = picks.parse({"line": "x", "shape": "sparkle", "facts": {}})
    assert pick["shape"] == "plain" and why == "unknown_shape"
    pick, why = picks.parse({"line": "x", "shape": "due", "facts": {"due": "next week"}})
    assert pick["shape"] == "plain" and why == "bad_due"
    assert picks.parse({"line": "  ", "detail": "y"}) == (None, "no_line")
    assert picks.parse("a line") == (None, "not_an_object")


def test_actions_without_what_they_need_are_left_out():
    actions = picks._actions([{"label": "Ask", "does": "ask"},
                              {"label": "Open", "does": "open", "url": "javascript:alert(1)"},
                              {"label": "Retry", "does": "ask", "say": "Run the audit again"}])
    assert actions == [{"label": "Retry", "does": "ask", "say": "Run the audit again"}]


def test_a_calendar_entry_gets_no_button_to_put_it_on_the_calendar():
    # Eric's brief, 2026-11-10: "Block calendar time" on a Duty Day read from his calendar.
    entry = {"line": "Duty Day on Tuesday 17 November", "subject": "v1", "shape": "date",
             "facts": {"day": "2026-11-17", "what": "Duty Day", "whose": ""},
             "actions": [{"label": "Block calendar time", "does": "ask", "say": "Block the day for work"},
                         {"label": "Done", "does": "done"}]}
    pick, _ = picks.parse(entry)
    assert pick["actions"] == [{"label": "Done", "does": "done"}]
    # Something remembered (not read from the calendar) may still offer it.
    kept, _ = picks.parse({**entry, "subject": "#41"})
    assert kept["actions"][0]["label"] == "Block calendar time"
    assert "never offer to add it" in picks.PICK_RULES
    assert "never a reason or advice the context doesn't give" in picks.PICK_RULES


def test_a_failing_status_is_refused_when_the_report_saw_the_job_running_fine():
    # A read_file at a wrong path failed in a chat transcript, and a notice
    # called a healthy scheduled job's script missing while the job list showed
    # it running fine.
    pick = {"shape": "status", "facts": {"label": "PR watcher script", "state": "fail"}}
    assert picks.unbacked_failing("job::c13b9adf75df", pick, {"job::c13b9adf75df": ""}) == "unbacked_status"
    # The list showing the job failing backs the claim.
    assert picks.unbacked_failing("job::x", pick, {"job::x": "failed its last 3 runs"}) == ""
    # A job the report never listed, something that isn't a job, and a status
    # that isn't failing: nothing to hold against the record.
    assert picks.unbacked_failing("job::y", pick, {"job::x": ""}) == ""
    assert picks.unbacked_failing("#41", pick, {"#41": ""}) == ""
    assert picks.unbacked_failing("job::x", {**pick, "facts": {"label": "x", "state": "ok"}}, {"job::x": ""}) == ""
    # A pick with no shape of its own (a plain one) never carries a status.
    assert picks.unbacked_failing("job::x", {"line": "x"}, {"job::x": ""}) == ""
    # Runs that end in a failure are a failing claim too; a recovery isn't.
    runs = {"shape": "runs", "facts": {"job": "PR watcher", "results": ["ok", "fail"]}}
    assert picks.unbacked_failing("job::x", runs, {"job::x": ""}) == "unbacked_status"
    assert picks.unbacked_failing("job::x", runs, {"job::x": "failed its last run"}) == ""
    recovered = {"shape": "runs", "facts": {"job": "PR watcher", "results": ["fail", "ok"]}}
    assert picks.unbacked_failing("job::x", recovered, {"job::x": ""}) == ""


def test_the_picks_are_told_not_to_read_a_failed_tool_call_as_a_failing_thing():
    assert "never because a tool call failed inside a chat" in picks.PICK_RULES
    assert "the failed tool calls it lists" in picks.PICK_RULES, "the report's own failed calls still count"
    assert "never by its key" in picks.PICK_RULES


def test_a_calendar_entry_loses_the_button_however_it_is_named_or_kept():
    block = {"label": "Block calendar time", "does": "ask", "say": "Block the day for work"}
    check = {"label": "Check work schedule", "does": "ask", "say": "Look over my schedule that week"}
    move = {"label": "Reschedule it", "does": "ask", "say": "Move it on my calendar to Friday"}
    done = {"label": "Done", "does": "done"}
    # Named by the found entry's "event" key, not its subject.
    pick, _ = picks.parse({"line": "Duty Day on Tuesday", "event": "v2", "actions": [block, done]})
    assert pick["actions"] == [done]
    assert picks.off_calendar([check, move, done, {"label": "Put it on my schedule", "does": "later"}]) == [move, done]
    # A card stored before this change, and an update whose buttons all went.
    old = {"id": 7, "subject": "event:abc:2026-11-17",
           "look": picks.dumps({"line": "Duty Day", "shape": "plain", "facts": {}, "actions": [block, done]})}
    assert picks.look(old)["actions"] == [done]
    update, _ = picks.parse({"line": "Duty Day moved", "subject": "v1", "actions": [block]})
    assert update["actions"] == []
    assert picks.loads(picks.updated_card(old, update)["look"])["actions"] == [done]
    # A card about something else keeps what it had.
    assert picks.look({**old, "subject": "item:41"})["actions"] == [block, done]
    # Moving it and a link to it stay; a Done after two dropped buttons still fits.
    move_it = {"label": "Move it", "does": "ask", "say": "Move Duty Day on my calendar to Friday"}
    open_it = {"label": "Open in Calendar", "does": "open", "url": "https://calendar.example/e/1"}
    assert picks.off_calendar([move_it, open_it]) == [move_it, open_it]
    three, _ = picks.parse({"line": "Duty Day", "subject": "v1", "actions": [block, check, done]})
    assert three["actions"] == [done]
    # Matched to the calendar by its title: the row's subject is the entry, not the model's key.
    row = pulse.candidates.with_pick({"ref": "event:abc:2026-11-17", "bring_up": True, "text": "Duty Day Tuesday"},
                                     {"line": "Duty Day Tuesday", "actions": [block, done]})
    assert picks.loads(row["pick"])["actions"] == [done]
    # ...filtered before the two-button cap, as by its key, so its Done stays.
    row = pulse.candidates.with_pick({"ref": "event:abc:2026-11-17", "bring_up": True, "text": "Duty Day Tuesday"},
                                     {"line": "Duty Day Tuesday", "actions": [block, check, done]})
    assert picks.loads(row["pick"])["actions"] == [done]
    # It has its own alerts: no reminder for it either.
    remind = {"label": "Remind me 1h before", "does": "ask", "say": "Remind me an hour before Duty Day"}
    assert picks.off_calendar([remind, done]) == [done]
    # A keep-word doesn't save a reminder; one for someone else is a real step.
    later = {"label": "Remind me to reschedule it", "does": "ask", "say": "Remind me tomorrow to reschedule"}
    set_one = {"label": "Set a reminder", "does": "ask", "say": "An hour before"}
    nudge = {"label": "Remind Mara to confirm", "does": "draft", "text": "Hi Mara, still on for lunch?"}
    noun = {"label": "Send Mara a reminder", "does": "draft", "text": "Hi Mara, lunch Friday?"}
    assert picks.off_calendar([later, set_one, nudge, noun, done]) == [nudge, noun, done]
    other = pulse.candidates.with_pick({"ref": "", "bring_up": True, "text": "Plan the week"},
                                       {"line": "Plan the week", "actions": [block, done]})
    assert picks.loads(other["pick"])["actions"] == [block, done]


def test_drawn_bodies_only_for_apps_that_draw_them():
    entry = {"line": "Rain at 4", "shape": "drawn",
             "facts": {"body": {"type": "weather", "title": "Rain", "location": "Paris"}}}
    pick, why = picks.parse(entry)
    assert pick["shape"] == "plain" and why == "body_type"
    assert "drawn" not in picks.rules(())
    assert "drawn" in picks.rules(("weather",))


def test_card_ids_are_permanent_not_list_positions():
    assert picks.card_id("pc_1834") == 1834 and picks.card_id_text(1834) == "pc_1834"
    assert picks.card_id("p3") is None and picks.card_id(3) is None
    assert picks.incident({"close": "pc_9"}) == (picks.CLOSE, 9)
    assert picks.incident({"card": "pc_9"}) == (picks.UPDATE, 9)
    assert picks.incident({"card": "new"}) == (picks.NEW, None)


def test_an_update_to_an_open_card_updates_it_and_runs_build_up(tmp_path):
    pulse_store = fresh(tmp_path)
    first = {"line": "Audit failed", "shape": "runs", "facts": {"job": "audit", "results": ["ok", "fail"]}}
    made = card(pulse_store, subject="job:default:41", look=first)
    pick, _ = picks.parse({"line": "Audit failed again", "subject": "job:default:41",
                           "incident": {"card": f"pc_{made}"}, "shape": "runs",
                           "facts": {"job": "audit", "results": ["ok", "fail", "fail"]}})
    assert picks.resolve(pulse_store, pick, "job:default:41", 2000.0) == (picks.UPDATE, made, "")
    columns = picks.updated_card(pulse_store.card(made), pick)
    assert json.loads(columns["look"])["facts"]["results"] == ["ok", "fail", "fail"]
    assert columns["news"] == "Audit failed again"


def test_a_new_incident_about_an_open_subject_is_held(tmp_path):
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="job:default:41", created_at=1000.0)
    pick, _ = picks.parse({"line": "Audit failed", "subject": "job:default:41"})
    assert picks.resolve(pulse_store, pick, "job:default:41", 2000.0) == (picks.DROP, made, picks.HOLD)
    # A day later that card no longer holds a new one back: it's updated
    # instead, never a second open card about the same thing.
    assert picks.resolve(pulse_store, pick, "job:default:41", 1000.0 + picks.HOLD_S + 1) == (
        picks.UPDATE, made, picks.OPEN_SUBJECT)
    # Once it's done, a new one is a new card.
    pulse_store.mark_done(made, None, closed_by="user", now=1500.0)
    assert picks.resolve(pulse_store, pick, "job:default:41", 1000.0 + picks.HOLD_S + 1) == (picks.NEW, None, "")


def test_a_dates_next_lead_time_isnt_held_by_the_last_ones_card(tmp_path):
    # The day before and on the day each come up once (pulse_dates stages):
    # the card from the day before, still open, doesn't keep the day's away.
    pulse_store = fresh(tmp_path)
    card(pulse_store, subject="person:p_sam", created_at=1000.0)
    pick, _ = picks.parse({"line": "Sam's birthday is today", "subject": "person:p_sam"})
    assert picks.resolve(pulse_store, pick, "person:p_sam", 2000.0) == (picks.NEW, None, "")


def test_after_a_close_the_same_thing_failing_again_is_a_new_card(tmp_path):
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="job:default:41", created_at=1000.0)
    closing, _ = picks.parse({"line": "Audit recovered", "incident": {"close": f"pc_{made}"}})
    assert picks.resolve(pulse_store, closing, "job:default:41", 2000.0) == (picks.CLOSE, made, "")
    pulse_store.add_cards([], closes=[made], now=2000.0)
    assert not pulse_store.card_open(made)
    again, _ = picks.parse({"line": "Audit failed again", "incident": {"card": f"pc_{made}"}})
    assert picks.resolve(pulse_store, again, "job:default:41", 3000.0) == (picks.NEW, None, "update_closed")
    # Closed by the incident, not the user: its words don't keep a later card out.
    assert pulse_store.closed_cards_on(["jobs"], 0.0) == []


def test_a_close_of_an_unknown_card_does_nothing(tmp_path):
    pulse_store = fresh(tmp_path)
    pick, _ = picks.parse({"line": "Over", "incident": {"close": "pc_999"}})
    assert picks.resolve(pulse_store, pick, "", 1.0) == (picks.DROP, None, "close_unknown")


def test_counts_are_kept_per_day(tmp_path):
    pulse_store = fresh(tmp_path)
    picks.count(pulse_store, 0.0, ["shape:date", "update"])
    picks.count(pulse_store, 60.0, ["shape:date"])
    assert pulse_store.get(picks.PICK_COUNTS) == {"1970-01-01": {"shape:date": 2, "update": 1}}


def test_the_feed_gives_a_look_only_when_asked(tmp_path):
    assert picks.look({"look": ""}) == {"shape": "plain", "facts": {}, "actions": []}
    stored = picks.dumps({"line": "x", "shape": "status", "facts": {"label": "Relay", "state": "ok"}, "actions": []})
    assert picks.look({"look": stored})["facts"] == {"label": "Relay", "state": "ok"}


def test_the_brief_is_laid_out_from_its_parts():
    reply = ("A light day, with one thing due.\n\nToday:\n- **Dentist** at 3\n\nStill open:\n"
             "- Send Mara the deck\n- Renew the passport")
    look = pulse.brief.look(reply, held=2)
    assert look["shape"] == picks.BRIEF and look["line"] == "A light day, with one thing due."
    assert look["facts"]["today"] == ["Dentist at 3"]
    assert look["facts"]["open"] == ["Send Mara the deck", "Renew the passport"]
    assert look["facts"]["counts"] == {"today": 1, "open": 2, "held": 2}
    assert picks.look({"look": picks.dumps(look)})["shape"] == picks.BRIEF
    # Lines under no heading are still open.
    assert pulse.brief.look("Quiet.\n- One thing", held=0)["facts"]["open"] == ["One thing"]


def test_the_brief_drops_the_contexts_item_markers():
    # Eric's brief, 2026-11-10: the reply copied an item's line from the context.
    reply = ("Two duty days ahead.\nStill open:\n- [interest] Verify commit b8a4ba59 correctly closes GitHub issues "
             "#2059 and #2062. #481\n- #12 [promise] Send the deck (due Friday)\n- Track order #4 by phone\n- #481\n"
             "- #77: Dan said the venue moved\n- Lunch with Dan: #31 [follow-up] Ask about the lease\n"
             "- #1 priority: call the bank")
    assert pulse.brief.look(reply, held=0)["facts"]["open"] == [
        "Verify commit b8a4ba59 correctly closes GitHub issues #2059 and #2062.",
        "Send the deck (due Friday)", "Track order #4 by phone", "Dan said the venue moved",
        "Lunch with Dan: Ask about the lease", "#1 priority: call the bank"]
    copied = "**#9 [next]** Renew the passport\n- Pay rent"
    assert pulse.brief.summary_line(copied) == "Renew the passport"
    assert pulse.brief.look(copied, held=0)["line"] == "Renew the passport"
    assert "never copying an item's" in pulse.brief.NOTE and "like #12" in pulse.brief.NOTE


def test_a_brief_line_names_the_remembered_item_it_listed():
    # A line's closing "#12" names the item only when the brief listed it.
    reply = ("A light day.\nToday:\n- Call the dentist before noon #12\nStill open:\n- Send Dan the deck. #31\n"
             "- Review PR #2059\n- Book the hotel (#40)\n- Send Dan the deck again #31\n- Renew the passport")
    look = pulse.brief.look(reply, held=0, items=[12, 31, 40])
    facts = look["facts"]
    assert facts["today"] == ["Call the dentist before noon"] and facts["today_items"] == [12]
    assert facts["open"] == ["Send Dan the deck.", "Review PR #2059", "Book the hotel", "Send Dan the deck again",
                             "Renew the passport"]
    assert facts["open_items"] == [31, None, 40, None, None]  # one line per item
    # An older brief, with nothing listed, names none and keeps its words.
    old = pulse.brief.look(reply, held=0)["facts"]
    assert old["today_items"] == [None] and old["today"] == ["Call the dentist before noon #12"]
    # The card's words lose the markers too, for apps that show the reply as it is.
    assert pulse.brief.plain(reply, [12, 31, 40]).splitlines()[2:5] == [
        "- Call the dentist before noon", "Still open:", "- Send Dan the deck."]
    # The summary sentence about one item loses its "#12" too, for the push and the card.
    single = "Call the dentist before noon #12.\nToday:\n- Call the dentist before noon #12"
    assert pulse.brief.summary_line(single, [12]) == "Call the dentist before noon."
    assert pulse.brief.look(single, held=0, items=[12])["line"] == "Call the dentist before noon."
    assert pulse.brief.plain(single, [12]).splitlines() == [
        "Call the dentist before noon.", "Today:", "- Call the dentist before noon"]
    assert pulse.brief.summary_line("Two calls today, one about PR #2059", [12]) == "Two calls today, one about PR #2059"


def test_a_brief_push_reads_the_items_its_brief_listed(tmp_path, monkeypatch):
    pulse_store = fresh(tmp_path)
    pulse_store.set(pulse.brief.ITEMS, {"item_id": "ab-brief", "ids": [12, 31]})
    monkeypatch.setattr(pulse, "open_store", lambda: pulse_store)
    assert pulse._pushed_brief_items({"item_id": "ab-brief"}) == [12, 31]
    assert pulse._pushed_brief_items({"item_id": "older-brief"}) == []  # another brief's list
    assert pulse._pushed_brief_items(None) == []


def test_the_feed_adds_looks_only_for_apps_that_ask(tmp_path):
    pulse_store = fresh(tmp_path)
    look = {"line": "Relay is up", "shape": "status", "facts": {"label": "Relay", "state": "ok"}, "actions": []}
    made = card(pulse_store, subject="job:default:9", created_at=1000.0, look=look)
    [old] = [entry for entry in control.feed(pulse_store)["cards"] if entry["id"] == made]
    assert not {"look", "card_ref", "subject", "updated_at"} & set(old)
    [new] = [entry for entry in control.feed(pulse_store, looks=True)["cards"] if entry["id"] == made]
    assert new["card_ref"] == f"pc_{made}" and new["subject"] == "job:default:9" and "updated_at" in new
    assert new["look"]["shape"] == "status" and new["look"]["facts"] == {"label": "Relay", "state": "ok"}
    assert {key: value for key, value in new.items() if key not in ("look", "card_ref", "subject", "updated_at")} == old


def test_a_close_earlier_in_the_same_report_holds_nothing_back(tmp_path):
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="job:default:41", created_at=1000.0)
    again, _ = picks.parse({"line": "Audit failed again", "subject": "job:default:41"})
    assert picks.resolve(pulse_store, again, "job:default:41", 2000.0)[0] == picks.DROP
    assert picks.resolve(pulse_store, again, "job:default:41", 2000.0, closing=[made]) == (picks.NEW, None, "")


def test_an_update_to_an_open_card_about_something_else_says_so(tmp_path):
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="job:default:41", created_at=1000.0)
    pick, _ = picks.parse({"line": "x", "incident": {"card": f"pc_{made}"}})
    assert picks.resolve(pulse_store, pick, "item:3", 2000.0) == (picks.NEW, None, "update_subject")


def test_the_next_report_reads_a_closed_incident_as_over_not_done(tmp_path):
    pulse_store = fresh(tmp_path)
    now = 10 * 86400.0
    closed = card(pulse_store, subject="job:default:41", created_at=now - 3600)
    done = card(pulse_store, subject="item:7", created_at=now - 3600)
    pulse_store.add_cards([], closes=[closed], now=now - 60)
    pulse_store.mark_done(done, None, closed_by="user", now=now - 60)
    text = pulse.candidates.recent_section(pulse_store, None, now)
    assert f"pc_{closed} " in text and "(closed: that occurrence ended)" in text
    line = next(line for line in text.splitlines() if f"pc_{done} " in line)
    assert line.endswith("(done)")


def test_a_card_a_pick_updated_lately_is_still_in_the_recent_list(tmp_path):
    pulse_store = fresh(tmp_path)
    now = 30 * 86400.0
    old = card(pulse_store, subject="job:default:41", created_at=now - pulse.candidates.RECENT_S - 3600)
    assert f"pc_{old} " not in pulse.candidates.recent_section(pulse_store, None, now)
    pulse_store.add_cards([], updates=[(old, {"news": "Audit failed again", "fallback": {}, "link": None})], now=now - 60)
    assert f"pc_{old} " in pulse.candidates.recent_section(pulse_store, None, now)


def report_cards(pulse_store, entries, now):
    from types import SimpleNamespace
    return pulse.learning.add_noticed_cards(
        pulse_store, turn=SimpleNamespace(session_id="s", reply_id=1), lines=[("other", entry["line"], None)
                                                                             for entry in entries],
        chat_id="s", chat_title="Pulse", shown={}, kinds=pulse.report.KINDS, item_chat_title=lambda item: "",
        now=now, looks=[picks.dumps(picks.parse(entry)[0]) for entry in entries],
        subjects=[entry.get("subject", "") for entry in entries])


def test_a_close_later_in_the_same_report_still_lets_the_new_incident_through(tmp_path):
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="job:default:41", created_at=1000.0)
    again = {"line": "Audit failed again", "subject": "job:default:41"}
    closing = {"line": "Audit recovered", "subject": "job:default:41", "incident": {"close": f"pc_{made}"}}
    assert picks.closed_in(pulse_store, [(picks.parse(again)[0], again["subject"]),
                                         (picks.parse(closing)[0], closing["subject"])], 2000.0) == [made]
    [new] = report_cards(pulse_store, [again, closing], 2000.0)
    assert new != made and pulse_store.card(new)["news"] == "Audit failed again"
    assert not pulse_store.card_open(made) and pulse_store.card_open(new)


def test_an_update_to_a_card_the_same_report_closes_is_a_new_card(tmp_path):
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="job:default:41", created_at=1000.0)
    pick, _ = picks.parse({"line": "x", "incident": {"card": f"pc_{made}"}})
    assert picks.resolve(pulse_store, pick, "job:default:41", 2000.0, closing=[made]) == (picks.NEW, None,
                                                                                         "update_closed")


def test_an_update_gives_a_card_without_a_subject_its_subject(tmp_path):
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="", created_at=1000.0)
    report_cards(pulse_store, [{"line": "Audit failed again", "subject": "job:default:41",
                                "incident": {"card": f"pc_{made}"}}], 2000.0)
    assert pulse_store.card(made)["subject"] == "job:default:41"
    assert "subject" not in picks.updated_card({"id": 1, "subject": "item:7", "look": ""},
                                               picks.parse({"line": "x"})[0], "item:8")
    pick, _ = picks.parse({"line": "Audit failed", "subject": "job:default:41"})
    assert picks.resolve(pulse_store, pick, "job:default:41", 3000.0)[0] == picks.DROP


def test_a_card_the_report_closes_says_nothing_still(tmp_path):
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="", kind="noticed", created_at=1000.0)
    pulse_store.add_cards([], updates=[(made, {"news": "Audit failed", "topic": "other", "fallback": {}, "link": None})],
                          now=1500.0)
    row = {"origin": "found", "item_id": None, "ref": "", "kind": "other", "text": "Audit failed"}
    assert pulse.candidates.still_open(pulse_store, [row], 2000.0) == [row]
    assert pulse.candidates.still_open(pulse_store, [row], 2000.0, [made]) == []


def test_a_left_out_pick_brought_up_keeps_its_look_and_subject(tmp_path):
    pulse_store = fresh(tmp_path)
    pick, _ = picks.parse({"line": "Audit failed", "subject": "job:default:41", "incident": {"card": "pc_3"},
                           "shape": "runs", "facts": {"job": "audit", "results": ["ok", "fail"]}})
    found = {"kind": "other", "text": "Audit failed", "why": "", "factor": "", "place": "", "band": "",
             "item_id": None, "chat_id": "", "profile": "", "pick": picks.dumps(pick), "subject": "job:default:41"}
    row = pulse.learning.left_out_card(pulse_store, found, kinds=pulse.report.KINDS, now=1.0,
                                       item_chat_title=lambda item: "")
    assert row["subject"] == "job:default:41" and json.loads(row["look"])["shape"] == "runs"
    assert json.loads(row["look"])["incident"] == {"card": "new"}


def test_a_report_can_update_or_close_a_look_ahead_date_card_by_its_id(tmp_path):
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="deadline:12", created_at=1000.0)
    update, _ = picks.parse({"line": "Passport renewal is due tomorrow", "incident": {"card": f"pc_{made}"}})
    assert picks.resolve(pulse_store, update, "item:12", 2000.0) == (picks.UPDATE, made, "")
    closing, _ = picks.parse({"line": "Passport renewed", "incident": {"close": f"pc_{made}"}})
    assert picks.resolve(pulse_store, closing, "item:12", 2000.0) == (picks.CLOSE, made, "")
    # Two keys of one kind that differ are two things.
    assert picks.resolve(pulse_store, closing, "deadline:13", 2000.0) == (picks.DROP, None, "close_subject")


def test_a_close_that_didnt_come_up_is_still_applied_with_the_new_card_it_let_through(tmp_path):
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="job:default:41", created_at=1000.0)
    from types import SimpleNamespace
    entry = {"line": "Audit failed again", "subject": "job:default:41"}
    [new] = pulse.learning.add_noticed_cards(
        pulse_store, turn=SimpleNamespace(session_id="s", reply_id=1), lines=[("other", entry["line"], None)],
        chat_id="s", chat_title="Pulse", shown={}, kinds=pulse.report.KINDS, item_chat_title=lambda item: "",
        now=2000.0, looks=[picks.dumps(picks.parse(entry)[0])], subjects=[entry["subject"]], closing=[made])
    assert pulse_store.card_open(new) and not pulse_store.card_open(made)


def test_a_card_brought_back_after_an_update_holds_by_when_it_came_back(tmp_path):
    import sqlite3
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="job:default:41", created_at=1000.0)
    pulse_store.add_cards([], updates=[(made, {"news": "Audit failed again", "fallback": {}, "link": None})], now=1500.0)
    later = 1500.0 + 3 * picks.HOLD_S
    with sqlite3.connect(pulse_store.path) as conn:  # as bring_back, return_card and release_card do
        conn.execute("UPDATE cards SET created_at=? WHERE id=?", (later, made))
    pick, _ = picks.parse({"line": "Audit failed", "subject": "job:default:41"})
    assert picks.resolve(pulse_store, pick, "job:default:41", later + 60) == (picks.DROP, made, picks.HOLD)


def test_a_second_update_to_one_card_keeps_the_subject_the_first_gave_it(tmp_path):
    pulse_store = fresh(tmp_path)
    made = card(pulse_store, subject="", created_at=1000.0)
    report_cards(pulse_store, [{"line": "Audit failed", "subject": "job:default:41", "incident": {"card": f"pc_{made}"}},
                               {"line": "Audit failed twice", "incident": {"card": f"pc_{made}"}}], 2000.0)
    assert pulse_store.card(made)["subject"] == "job:default:41"
    assert pulse_store.card(made)["news"] == "Audit failed twice"


def test_one_due_today_comes_once_more_past_its_open_card(tmp_path):
    pulse_store = fresh(tmp_path)
    now = 100 * 86400.0
    made = card(pulse_store, subject="item:7", created_at=now - 20 * 3600)
    row = {"origin": "found", "item_id": None, "due_at": now + 10 * 3600}
    said = pulse.candidates._due_today(pulse_store, row, made, now)
    assert said == now - 20 * 3600
    assert pulse.candidates._due_today(pulse_store, {**row, "due_at": now + 3 * 86400}, made, now) is None
    pick, _ = picks.parse({"line": "Send the deck today", "subject": "item:7"})
    assert picks.resolve(pulse_store, pick, "item:7", now)[0] == picks.DROP
    # Its day: once more, in its open card's place (its words brought up to date).
    assert picks.resolve(pulse_store, {**pick, picks.DUE_AGAIN: said}, "item:7", now) == (
        picks.UPDATE, made, picks.OPEN_SUBJECT)
    # Carded meanwhile (its repeat already said): held again.
    since = card(pulse_store, subject="item:7", created_at=now - 60)
    held = picks.resolve(pulse_store, {**pick, picks.DUE_AGAIN: said}, "item:7", now)
    assert held == (picks.DROP, since, picks.HOLD)


def test_a_card_a_pick_updated_stays_in_the_feed_and_isnt_pruned_however_old(tmp_path):
    pulse_store = fresh(tmp_path)
    old = card(pulse_store, subject="job:default:41", created_at=1000.0)
    newer = [card(pulse_store, subject=f"item:{n}", created_at=2000.0 + n) for n in range(3)]
    assert old not in [entry["id"] for entry in pulse_store.cards(3)]
    pulse_store.add_cards([], updates=[(old, {"news": "Audit failed again", "fallback": {}, "link": None})], now=5000.0)
    listed = [entry["id"] for entry in pulse_store.cards(3)]
    assert old in listed and listed == sorted(listed, reverse=True)  # still listed by when it was made
    pulse_store.prune_cards(3)
    assert pulse_store.card(old) is not None and pulse_store.card(newer[0]) is None


def test_a_card_that_can_hold_a_pick_is_listed_past_the_recent_budget(tmp_path):
    pulse_store = fresh(tmp_path)
    now = 30 * 86400.0
    holding = card(pulse_store, subject="job:default:41", created_at=now - 6 * 3600)
    # One past the day's hold still takes a pick about its subject (an update, OPEN_SUBJECT).
    older = card(pulse_store, subject="job:default:42", created_at=now - 3 * 86400)
    for n in range(40):
        pulse_store.add_cards([{"kind": "noticed", "item_id": None, "level": "screen", "title": "x",
                                "news": f"Something else entirely, number {n}, " + "words " * 30, "why": "x",
                                "created_at": now - 3600 + n, "topic": "other"}])
    text = pulse.candidates.recent_section(pulse_store, None, now)
    assert f"pc_{holding} " in text and f"pc_{older} " in text
    assert "number 0," not in text  # the budget still cuts the others
    assert len(text) <= len(pulse.candidates.RECENT_TITLE) + 1 + pulse.candidates.RECENT_BUDGET \
        + pulse.candidates.HOLDING_BUDGET


def test_a_left_out_candidate_with_no_pick_keeps_its_subject(tmp_path):
    pulse_store = fresh(tmp_path)
    found = {"kind": "other", "text": "Audit failed", "why": "", "factor": "", "place": "", "band": "",
             "item_id": None, "chat_id": "", "profile": "", "pick": "", "subject": "job:default:41"}
    row = pulse.learning.left_out_card(pulse_store, found, kinds=pulse.report.KINDS, now=1.0,
                                       item_chat_title=lambda item: "")
    assert row["subject"] == "job:default:41" and "look" not in row


def test_a_pick_drops_facts_and_words_that_say_nothing_new():
    # Eric's cards (2026-11-09): a due bar from today to today, a date
    # "whose" of "your", and a detail that says the headline again.
    due, _ = picks.parse({"line": "Apple Cash now requires Green Dot ID verification to reload, effective today",
                          "detail": "Verification is required to continue using Apple Cash reloads.",
                          "shape": "due", "facts": {"due": "2026-11-09", "noticed": "2026-11-09"}})
    assert due["facts"] == {"due": "2026-11-09"} and due["detail"] == ""
    earlier, _ = picks.parse({"line": "Renew the passport", "detail": "The form needs a new photo.",
                              "shape": "due", "facts": {"due": "2026-11-20", "noticed": "2026-11-09"}})
    assert earlier["facts"]["noticed"] == "2026-11-09" and earlier["detail"] == "The form needs a new photo."
    for whose, kept in (("your", ""), ("Your", ""), ("the user", ""), ("Kwan", "Kwan")):
        date, _ = picks.parse({"line": "Veterans Day and Duty Day", "shape": "date",
                               "facts": {"day": "2026-11-11", "what": "Duty Day", "whose": whose}})
        assert date["facts"]["whose"] == kept


def test_the_pick_rules_ask_for_a_named_first_step_and_no_repeated_detail():
    rules = picks.rules(())
    assert "never the line said again" in rules and 'never a bare "Do it"' in rules
    assert '"whose": a person\'s name' in rules
    assert "under 15 words" in rules and 'use it rather than "status"' in rules
    assert "find out what's wrong and fix it" in rules  # issue 2082: a problem gets a fix, not a status question


def test_a_short_detail_that_adds_a_word_is_kept():
    for line, detail in (("Pay the rent", "Pay the rent today."), ("Send the report", "Send the report to Sam.")):
        pick, _ = picks.parse({"line": line, "detail": detail})
        assert pick["detail"] == detail
    same, _ = picks.parse({"line": "Pay the rent today", "detail": "Pay the rent."})
    assert same["detail"] == ""
    # "The user's" tells the possessive rule apart from the old strip (notifier#663).
    for whose, kept in (("Kwan's", "Kwan's"), ("Sue", "Sue"), ("yours", ""), ("Hers.", ""),
                        ("The user's", ""), ("The user\u2019s", "")):
        date, _ = picks.parse({"line": "A day", "shape": "date", "facts": {"day": "2026-11-11", "whose": whose}})
        assert date["facts"]["whose"] == kept


def test_number_waiting_and_found_only_for_apps_that_draw_them():
    """Eric, 2026-11-11: a value that moved, someone owing the user
    something and what a watch found get card types of their own, offered
    only once every Conduit that draws cards draws them (an older one would
    show plain words)."""
    number = {"line": "The disk on nas-01 is 91% full", "shape": "number",
              "facts": {"label": "Disk on nas-01", "value": "91", "unit": "%", "was": 78, "limit": 90,
                        "better": "down"}}
    waiting = {"line": "Dana hasn't sent the signed lease", "shape": "waiting",
               "facts": {"person": "Dana", "what": "the signed lease", "since": "2026-11-04"}}
    found = {"line": "Tickets go on sale Friday", "shape": "found",
             "facts": {"asked": "tickets for the show", "answer": "On sale Friday at 10am", "where": "Ticketmaster"}}
    for entry in (number, waiting, found):
        pick, why = picks.parse(entry)
        assert pick["shape"] == "plain" and why == "shape_not_drawn"
    drawn = picks.GATED_SHAPES
    pick, why = picks.parse(number, drawn_types=drawn)
    assert why == "" and pick["facts"] == {"label": "Disk on nas-01", "value": 91, "unit": "%", "was": 78,
                                           "limit": 90, "better": "down"}
    pick, why = picks.parse(waiting, drawn_types=drawn)
    assert why == "" and pick["facts"] == {"person": "Dana", "what": "the signed lease", "since": "2026-11-04"}
    assert picks.look({"look": picks.dumps(pick)})["shape"] == "waiting"
    pick, why = picks.parse(found, drawn_types=drawn)
    assert why == "" and pick["facts"] == found["facts"]
    rules = picks.rules(drawn)
    assert '"number"' in rules and '"waiting"' in rules and '"found"' in rules and '"drawn"' not in rules
    assert '"number"' not in picks.rules(()) and '"waiting"' not in picks.rules(("weather",))
    assert '"drawn"' in picks.rules(("weather",) + drawn)


def test_number_waiting_and_found_facts_must_hold_up():
    drawn = picks.GATED_SHAPES
    for facts, why in (({"label": "Balance", "value": "about a lot"}, "bad_number"),
                       ({"label": "", "value": 3}, "bad_number"),
                       ({"label": "Balance", "value": True}, "bad_number"),
                       ({"label": "Balance", "value": float("nan")}, "bad_number"),
                       # A decimal comma could be read two ways: no number, not a wrong one.
                       ({"label": "Balance", "value": "1.204,50"}, "bad_number"),
                       ({"label": "Balance", "value": "12,5"}, "bad_number"),
                       ({"label": "Balance", "value": 10 ** 400}, "bad_number")):
        pick, said = picks.parse({"line": "x", "shape": "number", "facts": facts}, drawn_types=drawn)
        assert pick["shape"] == "plain" and said == why
    # What it doesn't give is left out, never guessed.
    pick, _ = picks.parse({"line": "Rent went up", "shape": "number",
                           "facts": {"label": "Rent", "value": "1,204.50", "unit": "$ a month",
                                     "was": "n/a", "better": "sideways"}}, drawn_types=drawn)
    assert pick["facts"] == {"label": "Rent", "value": 1204.5, "unit": "$ a month"}
    # An update's newer value doesn't keep the "was" of the value before it.
    assert picks.merged_facts("number", {"label": "Disk", "value": 91, "unit": "%", "was": 78, "limit": 90},
                              {"label": "Disk", "value": 95, "unit": ""}) == {
        "label": "Disk", "value": 95, "unit": "%", "limit": 90}
    assert picks.merged_facts("number", {"label": "Disk", "value": 91, "was": 78},
                              {"label": "Disk", "value": 95, "was": 91})["was"] == 91
    for facts in ({"person": "Dana"}, {"what": "the lease"}):
        pick, why = picks.parse({"line": "x", "shape": "waiting", "facts": facts}, drawn_types=drawn)
        assert pick["shape"] == "plain" and why == "bad_waiting"
    for missing in ("asked", "answer", "where"):
        facts = {"asked": "a table at Nopa", "answer": "A table for two at 7", "where": "Resy"}
        facts[missing] = " "
        pick, why = picks.parse({"line": "x", "shape": "found", "facts": facts}, drawn_types=drawn)
        assert pick["shape"] == "plain" and why == "bad_found"
    pick, _ = picks.parse({"line": "x", "shape": "waiting",
                           "facts": {"person": "Dana", "what": "a reply", "since": "last week"}}, drawn_types=drawn)
    assert pick["facts"] == {"person": "Dana", "what": "a reply"}


def test_the_gated_shapes_wait_for_every_drawing_conduit(monkeypatch, tmp_path):
    features = {picks.LOOKS_FEATURE}

    class Present:
        def __init__(self, home):
            pass

        def has_feature_everywhere(self, feature):
            return feature in features

    monkeypatch.setattr(importlib.import_module("conduit_push.present_store"), "PresentStore", Present)
    assert not set(picks.GATED_SHAPES) & set(picks.drawn_types(tmp_path))
    features.add(picks.MORE_SHAPES_FEATURE)
    assert picks.drawn_types(tmp_path)[-3:] == picks.GATED_SHAPES


def test_one_reminder_carded_under_another_kind_updates_its_open_card(tmp_path):
    # Eric's host, 2026-11-21: one phone reminder ("E5 rankings") carded as a
    # Reminder on Wednesday, then as a Commitment on its due day, with the
    # Reminder card still open and still saying "due tomorrow".
    import sqlite3
    pulse_store = fresh(tmp_path)
    now = 100 * 86400.0
    subject = "reminder:r_e5"
    first = {"line": "E5 rankings are due tomorrow", "subject": subject, "shape": "due",
             "facts": {"due": "1970-04-11", "noticed": "1970-04-08"}}
    [made] = report_cards(pulse_store, [first], now - 2 * 86400)
    with sqlite3.connect(pulse_store.path) as conn:
        conn.execute("UPDATE cards SET topic='reminder' WHERE id=?", (made,))
    again = {"line": "Your E5 rankings are due today", "subject": subject, "incident": {"card": "new"},
             "shape": "due", "facts": {"due": "1970-04-11"}}
    [updated] = report_cards(pulse_store, [again], now)
    assert updated == made
    card_now = pulse_store.card(made)
    assert card_now["news"] == "Your E5 rankings are due today" and card_now["updated_at"] == now
    assert len(pulse_store.open_cards_with([subject], 0.0)) == 1
    assert pulse_store.get(picks.PICK_COUNTS)["1970-04-11"]["update:open_subject"] == 1


def test_a_pick_that_only_finds_an_open_card_by_subject_is_still_kept_out_by_it(tmp_path):
    # Folding into the open card isn't a deliberate update: a reminder whose
    # card still says it stays out until its day (still_open), as before.
    pulse_store = fresh(tmp_path)
    now = 100 * 86400.0
    subject = "reminder:r_e5"
    [candidate_id] = pulse_store.add_candidates("run-1", [{
        "origin": "found", "item_id": None, "kind": "reminder", "profile": "", "chat_id": "", "source": "reminders",
        "area": "work", "due_at": now + 5 * 86400, "actionable": True, "value": 4, "bring_up": True, "skip": "",
        "text": "E5 rankings are due Friday", "why": "", "asked": True, "ref": subject, "subject": subject,
        "decision": pulse.candidates.SURFACED}], now=now - 3 * 86400)
    pulse_store.add_cards([{"kind": "noticed", "level": "screen", "topic": "reminder", "news": "E5 rankings are due Friday",
                            "created_at": now - 3 * 86400, "subject": subject}], links=[candidate_id])
    pick, _ = picks.parse({"line": "Your E5 rankings are due Friday", "subject": subject, "incident": {"card": "new"}})
    row = {"origin": "found", "item_id": None, "kind": "commitment", "profile": "", "chat_id": "",
           "source": "reminders", "area": "work", "due_at": now + 5 * 86400, "actionable": True, "value": 5,
           "bring_up": True, "skip": "", "text": "Your E5 rankings are due Friday", "why": "", "asked": True,
           "ref": subject, "subject": subject, "pick": picks.dumps(pick)}
    pulse.candidates.decide(pulse_store, [row], now=now)
    assert row["skip"] == "raised" and row["decision"] == pulse.candidates.SKIPPED


def test_a_new_pick_held_for_an_open_card_whose_do_it_is_followed_is_underway(tmp_path):
    pulse_store = fresh(tmp_path)
    now = 2000.0
    made = card(pulse_store, subject="job:default:41", created_at=1000.0)
    pick, _ = picks.parse({"line": "Audit failed", "subject": "job:default:41"})
    row = {"origin": "found", "item_id": None, "kind": "watch", "profile": "", "chat_id": "", "source": "jobs",
           "area": "work", "due_at": None, "actionable": True, "value": 4, "bring_up": True, "skip": "",
           "text": "Audit failed", "why": "", "asked": False, "ref": "", "subject": "job:default:41",
           "pick": picks.dumps(pick)}
    held = dict(row)
    pulse.candidates.decide(pulse_store, [held], now=now)
    assert held["skip"] == "raised"
    pulse_store.act_on_card(made, now=1500.0, check_at=now + 3600)
    acting = dict(row)
    pulse.candidates.decide(pulse_store, [acting], now=now)
    assert acting["skip"] == pulse.candidates.UNDERWAY and acting["decision"] == pulse.candidates.SKIPPED


def _asked(pulse_store, text, now=1000.0):
    return pulse_store.add_asked_item({"profile": "", "chat_id": "c1", "message_id": 1, "kind": "commitment",
                                       "text": text, "evidence": text, "due": "", "due_at": None,
                                       "mentioned_at": now, "asked": "chat"}, next_check_at=now + 3600, now=now)


def test_a_brief_line_takes_done_and_not_now(tmp_path):
    """Notifier issue 1447's second half: a line the brief lists under Still
    open has Done (the item closes, its check stops) and Not now (it rests a
    week out of the brief and the report), each with Undo, and the feed
    says so on the brief's look."""
    pulse_store = fresh(tmp_path)
    dentist, deck, other = _asked(pulse_store, "Call the dentist"), _asked(pulse_store, "Send the deck"), \
        _asked(pulse_store, "Not on the brief")
    reply = f"Two things.\nStill open:\n- Call the dentist #{dentist}\n- Send the deck #{deck}"
    brief = card(pulse_store, subject="", kind="brief", look=pulse.brief.look(reply, 0, [dentist, deck]))
    learning = control.pulse_learning
    with pytest.raises(control.Refused):
        control.brief_line(pulse_store, brief, other, "done", now=2000.0)  # not one of its lines
    with pytest.raises(control.Refused):
        control.brief_line(pulse_store, brief, dentist, "later", now=2000.0)
    assert control.brief_line(pulse_store, brief, dentist, "done", now=2000.0)
    assert not control.brief_line(pulse_store, brief, dentist, "done", now=2001.0)
    item = pulse_store.item(dentist)
    assert item["status"] == "done" and item["closed_by"] == learning.BRIEF_LINE_DONE_BY
    assert pulse_store.followup(dentist)["next_check_at"] is None
    assert control.brief_line(pulse_store, brief, deck, "rest", now=2000.0)
    assert deck in pulse_store.resting_items(2500.0, pulse.report.DISMISS_REST_S)
    assert deck not in pulse_store.resting_items(2000.0 + pulse.report.DISMISS_REST_S + 1, pulse.report.DISMISS_REST_S)
    [entry] = [entry for entry in control.feed(pulse_store, looks=True)["cards"] if entry["id"] == brief]
    marks = entry["look"]["facts"]["line_marks"]
    assert marks == {str(dentist): {"what": "done", "at": 2000.0, "by": "user"},
                     str(deck): {"what": "rest", "at": 2000.0, "by": "user"}}
    # Undo puts the item and its check back.
    assert control.brief_line(pulse_store, brief, dentist, None, now=3000.0)
    assert pulse_store.item(dentist)["status"] == "open"
    assert pulse_store.followup(dentist)["next_check_at"] == 4600.0
    assert control.brief_line(pulse_store, brief, deck, None, now=3000.0)
    assert deck not in pulse_store.resting_items(3000.0, pulse.report.DISMISS_REST_S)
    [entry] = [entry for entry in control.feed(pulse_store, looks=True)["cards"] if entry["id"] == brief]
    assert "line_marks" not in entry["look"]["facts"]
    # Done elsewhere (its card, a chat) shows on the line too.
    pulse_store.close_item(deck, status="done", closed_by="chat")
    [entry] = [entry for entry in control.feed(pulse_store, looks=True)["cards"] if entry["id"] == brief]
    assert entry["look"]["facts"]["line_marks"] == {str(deck): {"what": "done", "by": "pulse"}}
    assert entry["look"]["facts"]["open_items"] == [dentist, deck]


def test_two_briefs_marking_one_item_done_keep_it_done_until_both_undo(tmp_path):
    # Greptile on #1459: two briefs naming the same item, marked done on both.
    pulse_store = fresh(tmp_path)
    deck = _asked(pulse_store, "Send the deck")
    reply = f"Two things.\nStill open:\n- Send the deck #{deck}"
    first = card(pulse_store, subject="", kind="brief", look=pulse.brief.look(reply, 0, [deck]))
    second = card(pulse_store, subject="", kind="brief", look=pulse.brief.look(reply, 0, [deck]), created_at=2000.0)
    assert control.brief_line(pulse_store, first, deck, "done", now=2000.0)
    assert control.brief_line(pulse_store, second, deck, "done", now=2100.0)
    assert control.brief_line(pulse_store, first, deck, None, now=3000.0)
    assert pulse_store.item(deck)["status"] == "done"  # the second brief still says done
    assert control.brief_line(pulse_store, second, deck, None, now=3100.0)
    assert pulse_store.item(deck)["status"] == "open"
    assert pulse_store.followup(deck)["next_check_at"] == 4600.0


def test_an_item_put_off_then_done_elsewhere_shows_done(tmp_path):
    pulse_store = fresh(tmp_path)
    deck = _asked(pulse_store, "Send the deck")
    brief = card(pulse_store, subject="", kind="brief",
                 look=pulse.brief.look(f"One thing.\nStill open:\n- Send the deck #{deck}", 0, [deck]))
    assert control.brief_line(pulse_store, brief, deck, "rest", now=2000.0)
    pulse_store.close_item(deck, status="done", closed_by="chat")
    [entry] = [entry for entry in control.feed(pulse_store, looks=True)["cards"] if entry["id"] == brief]
    assert entry["look"]["facts"]["line_marks"] == {str(deck): {"what": "done", "by": "pulse"}}


def test_the_brief_keeps_its_headings_in_english_whatever_its_language():
    # Greptile on #1459: a brief written in Chinese still heads its lines "Today:".
    assert "write both headings in English" in pulse.brief.NOTE
    reply = "今天很轻松。\nToday:\n- 下午三点看牙医 #12\nStill open:\n- 把幻灯片发给 Dan #31"
    facts = pulse.brief.look(reply, held=0, items=[12, 31])["facts"]
    assert facts["today"] == ["下午三点看牙医"] and facts["today_items"] == [12]
    assert facts["open"] == ["把幻灯片发给 Dan"] and facts["open_items"] == [31]
