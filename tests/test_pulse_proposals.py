"""Pulse's suggestions (pulse_proposals; designs/pulse-look-first.md,
proactivity.md 7.6, items 6 and 7): a Pulse turn's calendar add is checked
as the write checks it and kept as a suggestion, never made. Its card adds
it with one tap, once, always asking on the phone, and follows the change
there; Undo asks the phone to delete it."""

import itertools
import json
import types
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from test_pulse_tools import block, follow_up_turn, tools
from test_pulse import ROOT, SID, _load, cli, control, pulse, store
from test_pulse_followup import CHAT, live  # noqa: F401
from test_phone import Phone, _batch, _event, _sharing, phone, tool

proposals = _load("conduit_push.pulse_proposals", ROOT / "pulse_proposals.py")

TOMORROW = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=19, minute=0, second=0, microsecond=0)
LONDON = ZoneInfo("Europe/London")  # the phone's (test_phone)


def add_event(**args):
    return {"action": "add_event", "title": "Dinner at Nopa", "start": TOMORROW.isoformat(),
            "end": (TOMORROW + timedelta(hours=2)).isoformat(), **args}


LINE = (f"Add to Personal: Dinner at Nopa, {TOMORROW.astimezone(LONDON):%a %d %b, %H:%M} "
        f"to {(TOMORROW + timedelta(hours=2)).astimezone(LONDON):%H:%M}")


@pytest.fixture
def handset(live, monkeypatch):
    """The phone shares its calendar and reminders with this host, as of now."""
    monkeypatch.setattr(tool, "get_hermes_home", lambda: live.home)
    sent = []
    monkeypatch.setattr(tool.client, "enqueue", lambda event: sent.append(event) or True)
    phone_store = phone.PhoneStore(live.home)
    device = Phone()
    device.accept(phone_store.register_key(device.key_request()))
    calls = (f"call-{n:08d}" for n in itertools.count(1))

    def share(events=None, **sharing):
        """A sync: ``events`` the events it sends (a diff), else the usual full set."""
        # No Focus: one that holds calls holds Pulse's pushes too (pulse_hours.busy).
        batch = _batch(f"batch-{next(calls)[5:]}", sent_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       sharing=_sharing(**{"focus": False, **sharing}),
                       **({"events": {"full": False, "upsert": events, "delete": []}} if events else {}))
        if not events:
            # The full set's window reaches past TOMORROW whatever the day, so
            # a later diff's event for then is kept.
            batch["events"]["to"] = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(timespec="seconds")
        phone_store.ingest(device.seal(batch))

    def waiting():
        """The changes waiting for the phone, as it gets them."""
        return device.changes(phone_store, call_id=next(calls))

    def answer(change_id, outcome, **result):
        """The phone takes its waiting changes, then says how one went."""
        waiting()
        device.changes(phone_store, [{"id": change_id, "outcome": outcome, **result}], call_id=next(calls))

    share()
    return types.SimpleNamespace(store=phone_store, sent=sent, share=share, waiting=waiting, answer=answer)


def suggest(live, args=None, turn="t1"):
    return pulse.pre_tool_call(SID, turn, "conduit_calendar", add_event() if args is None else args)


def deliver(live):
    """The Pulse turn's message is in."""
    [attempt] = live.store.in_flight()
    live.db.message("user", attempt["text"], display_kind="hidden")
    live.db.message("assistant", "The deploy finished. I suggested dinner at Nopa tomorrow.")
    pulse.tick()
    return attempt


def card_of(live, proposal_id):
    return live.store.card(live.store.proposal(proposal_id)["card_id"])


# Kept, not made ----------------------------------------------------------------------

def test_a_pulse_turns_add_is_kept_as_a_suggestion_and_never_made(live, handset):
    follow_up_turn(live)
    args = add_event()
    assert suggest(live, args) == block(proposals.PROPOSED)
    [kept] = live.store.proposals()
    assert (kept["kind"], kept["state"], kept["line"], kept["profile"]) == ("add_event", "waiting", LINE, "default")
    # The calendar the card names, not whatever the phone's default is by the time it's added.
    assert kept["fields"]["calendar_id"] == "c_personal" and kept["fields"]["title"] == "Dinner at Nopa"
    assert kept["expires_at"] == TOMORROW.timestamp()
    assert handset.store.changes(mark_reported=False) == [] and handset.sent == []
    # What's kept is a copy: a hook that changes the call afterwards changes nothing.
    args["title"] = "Wire the money"
    assert live.store.proposal(kept["id"])["fields"]["title"] == "Dinner at Nopa"
    assert pulse.looks_today(live.store) == {}  # not a look-up


def test_a_reminder_suggestion_names_its_list_and_runs_out_at_the_end_of_its_day(live, handset):
    follow_up_turn(live)
    due = (TOMORROW + timedelta(days=1)).date()
    assert suggest(live, {"action": "add_reminder", "title": "Renew passport", "due": due.isoformat()}) == \
        block(proposals.PROPOSED)
    [kept] = live.store.proposals()
    assert kept["line"] == f"Add to Reminders: Renew passport, due {due:%a %d %b}"
    assert kept["fields"]["list_id"] == "l_reminders"
    end_of_day = datetime.combine(due + timedelta(days=1), datetime.min.time(), LONDON)
    assert kept["expires_at"] == end_of_day.timestamp()


def test_the_cards_times_are_the_phones_whatever_offset_they_came_in(live, handset):
    follow_up_turn(live)
    pacific = timezone(timedelta(hours=-7))
    args = add_event(start=TOMORROW.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     end=(TOMORROW + timedelta(hours=2)).astimezone(pacific).isoformat())
    assert suggest(live, args) == block(proposals.PROPOSED)
    [kept] = live.store.proposals()
    assert kept["line"] == LINE and kept["expires_at"] == TOMORROW.timestamp()


@pytest.mark.parametrize("args, code", [
    ({"start": None}, "malformed"),  # what the write would refuse, the suggestion does
    ({"calendar": "UK Holidays"}, "read_only"),
    ({"calendar": "Nope"}, "unknown_calendar"),
])
def test_a_change_the_write_would_refuse_gets_the_tools_own_error(live, handset, args, code):
    follow_up_turn(live)
    answer = suggest(live, {key: value for key, value in add_event(**args).items() if value is not None})
    assert answer["action"] == "block" and json.loads(answer["message"])["error"] == code
    assert live.store.proposals() == []


def test_without_a_phone_sharing_the_calendar_theres_nothing_to_suggest(live, monkeypatch):
    monkeypatch.setattr(tool, "get_hermes_home", lambda: live.home)
    follow_up_turn(live)
    assert json.loads(suggest(live)["message"])["error"] == "nothing_shared"


def test_a_time_thats_passed_is_not_suggested(live, handset):
    follow_up_turn(live)
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    assert suggest(live, add_event(start=past.isoformat(), end=(past + timedelta(minutes=30)).isoformat())) == \
        block(proposals.PAST)
    assert live.store.proposals() == []


def test_two_suggestions_a_turn_and_five_a_day(live, handset):
    assert tools.MAX_PROPOSALS == proposals.MAX_PER_TURN  # the note says how many
    follow_up_turn(live)
    assert suggest(live) == suggest(live, add_event(title="Book a table")) == block(proposals.PROPOSED)
    assert suggest(live, add_event(title="Flowers")) == block(proposals.TURN_CAP)
    assert len(live.store.proposals()) == 2
    now = datetime.now(timezone.utc).timestamp()
    for n in range(3):
        live.store.add_proposal({"attempt_id": f"earlier:{n}", "kind": "add_event", "fields": {}, "device": "d",
                                 "profile": "", "line": "x", "created_at": now, "expires_at": now + 60},
                                per_turn=2, per_day=5, day_from=proposals.day_from(now))
    # Five today: a later turn suggests nothing more.
    assert proposals.propose(live.store, {"attempt_id": "later:1"}, add_event(), profile="default",
                             now=now) == proposals.DAILY_CAP


def test_suggestions_never_run_through_the_tool_search_bridge(live, handset):
    follow_up_turn(live)
    bridged = {"calls": [{"name": "conduit_calendar", "arguments": add_event()}]}
    assert pulse.pre_tool_call(SID, "t1", "tool_call", bridged) == \
        block(tools.BRIDGE_BLOCK.format(tool="conduit_calendar"))
    assert live.store.proposals() == []


# Cards ------------------------------------------------------------------------------------

def test_its_card_comes_once_the_turns_message_is_in(live, handset):
    follow_up_turn(live)
    assert pulse.pre_tool_call(SID, "t1", "conduit_calendar", {"action": "events"}) is None
    suggest(live)
    [kept] = live.store.proposals()
    pulse.tick()
    assert live.store.proposal(kept["id"])["card_id"] is None  # the turn is still on its way
    deliver(live)
    card = card_of(live, kept["id"])
    assert (card["kind"], card["level"], card["title"], card["why"], card["chat_id"]) == (
        "proposal", "screen", LINE, proposals.WHY["followup"], SID)
    assert store.looked_labels(card["looked"]) == ["calendar"]  # Why?: what its turn looked at first
    pulse.tick()
    assert [row["id"] for row in live.store.cards() if row["kind"] == "proposal"] == [card["id"]]  # once
    # Only an app that asks for suggestion cards gets them, or counts them.
    plain = control.feed(live.store, live.home)
    assert all(entry["kind"] != "proposal" for entry in plain["cards"])
    asked = control.feed(live.store, live.home, proposals=True)
    [entry] = [entry for entry in asked["cards"] if entry["kind"] == "proposal"]
    assert entry["proposal"] == {"id": kept["id"], "kind": "add_event", "line": LINE, "state": "waiting",
                                 "expires_at": kept["expires_at"]}
    assert asked["unseen"] == plain["unseen"] + 1
    # Marking every card seen leaves it new for an app that never showed it.
    control.see(live.store, None)
    assert control.feed(live.store, live.home, proposals=True)["unseen"] == 1
    assert control.see(live.store, None, proposals=True) == 1
    assert control.feed(live.store, live.home, proposals=True)["unseen"] == 0


def test_a_turn_that_ended_without_its_message_leaves_no_card(live, handset):
    follow_up_turn(live)
    suggest(live)
    [attempt] = live.store.in_flight()
    live.store.update_attempt(attempt["attempt_id"], state=store.FAILED)
    pulse.tick()
    [kept] = live.store.proposals()
    assert kept["state"] == "expired" and kept["card_id"] is None


def test_a_suggestion_past_its_time_expires_and_cant_be_added(live, handset, monkeypatch):
    follow_up_turn(live)
    suggest(live)
    deliver(live)
    [kept] = live.store.proposals()
    later = kept["expires_at"] + 1
    assert proposals.entry(live.store.proposal(kept["id"]), live.home, later)["state"] == "expired"
    with pytest.raises(control.Refused, match="expired"):
        control.add_proposal(live.store, kept["id"], live.home, now=later)
    assert live.store.proposal(kept["id"])["state"] == "expired"
    assert handset.store.changes(mark_reported=False) == []


# One tap --------------------------------------------------------------------------------

def added(live, handset):
    follow_up_turn(live)
    suggest(live)
    deliver(live)
    [kept] = live.store.proposals()
    return kept, control.add_proposal(live.store, kept["id"], live.home)


def test_add_asks_the_phone_once_from_the_kept_fields_and_always_asks_there(live, handset):
    handset.share(auto_add=True)  # the user lets Hermes add without asking: not for a suggestion
    kept, entry = added(live, handset)
    [change] = handset.waiting()
    assert (change["kind"], change["auto"], change["reason"], change["session_title"]) == (
        "add_event", False, proposals.REASON, "Pulse")
    assert change["fields"] == kept["fields"]  # exactly what the card said
    assert entry == {"id": kept["id"], "kind": "add_event", "line": LINE, "state": "adding",
                     "expires_at": kept["expires_at"], "change_id": change["id"]}
    assert len(handset.sent) == 1  # the phone is nudged
    # A second tap, a retry or another device: already added, and nothing more is asked.
    for again in (control.add_proposal, control.dismiss_proposal):
        with pytest.raises(control.Refused, match="already_added"):
            again(live.store, kept["id"], live.home)
    assert len(handset.store.changes(mark_reported=False)) == 1


def test_the_card_follows_the_change_on_the_phone_and_undo_deletes_it(live, handset):
    kept, entry = added(live, handset)
    with pytest.raises(control.Refused, match="not_added"):
        control.undo_proposal(live.store, kept["id"], live.home)  # nothing on the phone yet
    handset.answer(entry["change_id"], "applied", item_id="e_nopa")
    assert proposals.entry(live.store.proposal(kept["id"]), live.home, 0)["state"] == "added"
    # Pulse reads the outcome without taking it from what the agent sees in `pending`.
    assert handset.store.unreported_outcomes()[0]["id"] == entry["change_id"]
    with pytest.raises(control.Refused, match="unknown_event"):
        control.undo_proposal(live.store, kept["id"], live.home)  # the phone hasn't sent the event yet
    handset.share(events=[_event("e_nopa", title="Dinner at Nopa", start=TOMORROW.isoformat(),
                                 end=(TOMORROW + timedelta(hours=2)).isoformat())])
    undone = control.undo_proposal(live.store, kept["id"], live.home)
    [delete] = handset.waiting()
    assert (delete["id"], delete["kind"], delete["target"]["event_id"]) == (undone["undo_id"], "delete_event", "e_nopa")
    assert delete["auto"] is False and delete["reason"] == proposals.UNDO_REASON
    assert undone["state"] == "removing"
    with pytest.raises(control.Refused, match="already_undone"):
        control.undo_proposal(live.store, kept["id"], live.home)
    handset.answer(undone["undo_id"], "applied")
    assert proposals.entry(live.store.proposal(kept["id"]), live.home, 0)["state"] == "removed"


@pytest.mark.parametrize("outcome, state, note", [
    ("edited", "changed", "Moved to 20:00"), ("dismissed", "not_added", None), ("failed", "failed", "No access"),
])
def test_what_the_phone_did_shows_on_the_card(live, handset, outcome, state, note):
    kept, entry = added(live, handset)
    handset.answer(entry["change_id"], outcome, **({"note": note} if note else {}),
                   **({"item_id": "e_nopa"} if outcome == "edited" else {}))
    shown = proposals.entry(live.store.proposal(kept["id"]), live.home, 0)
    assert shown["state"] == state and shown.get("note") == note


def test_a_change_the_phone_store_refuses_puts_the_suggestion_back(live, handset, monkeypatch):
    follow_up_turn(live)
    suggest(live)
    deliver(live)
    [kept] = live.store.proposals()
    handset.share(calendar="off", reminders=False)  # the phone stopped sharing its calendar
    with pytest.raises(control.Refused) as refused:
        control.add_proposal(live.store, kept["id"], live.home)
    assert refused.value.code == "not_shared" and refused.value.data["note"]
    assert live.store.proposal(kept["id"])["state"] == "waiting"
    handset.share()
    assert control.add_proposal(live.store, kept["id"], live.home)["state"] == "adding"


def stopped(*args, **kwargs):
    raise RuntimeError("the process stopped")


def test_an_add_stopped_before_the_phone_store_had_it_is_asked_for_again_as_the_same_change(live, handset,
                                                                                            monkeypatch):
    follow_up_turn(live)
    suggest(live)
    deliver(live)
    [kept] = live.store.proposals()
    now = datetime.now(timezone.utc).timestamp()
    with monkeypatch.context() as patch:
        patch.setattr(proposals.PhoneStore, "add_change", stopped)
        with pytest.raises(RuntimeError):
            control.add_proposal(live.store, kept["id"], live.home, now=now)
    claimed = live.store.proposal(kept["id"])["change_id"]
    assert claimed and proposals.entry(live.store.proposal(kept["id"]), live.home, now)["state"] == "adding"
    with pytest.raises(control.Refused, match="already_added"):
        control.add_proposal(live.store, kept["id"], live.home, now=now + 1)  # it may still be on its way
    later = now + proposals.STALE_S + 1
    assert proposals.entry(live.store.proposal(kept["id"]), live.home, later)["state"] == "waiting"
    assert control.add_proposal(live.store, kept["id"], live.home, now=later)["change_id"] == claimed
    assert [change["id"] for change in handset.store.changes(mark_reported=False)] == [claimed]


def test_an_add_stopped_after_the_phone_store_had_it_is_never_asked_for_twice(live, handset, monkeypatch):
    follow_up_turn(live)
    suggest(live)
    deliver(live)
    [kept] = live.store.proposals()
    now = datetime.now(timezone.utc).timestamp()
    real = live.store.swap_proposal
    with monkeypatch.context() as patch:
        patch.setattr(live.store, "swap_proposal",
                      lambda proposal_id, was, **values: stopped() if "asked_at" in values else
                      real(proposal_id, was, **values))
        with pytest.raises(RuntimeError):
            control.add_proposal(live.store, kept["id"], live.home, now=now)
    later = now + proposals.STALE_S + 1
    assert proposals.entry(live.store.proposal(kept["id"]), live.home, later)["state"] == "adding"
    with pytest.raises(control.Refused, match="already_added"):
        control.add_proposal(live.store, kept["id"], live.home, now=later)
    assert len(handset.store.changes(mark_reported=False)) == 1


def on_the_phone(live, handset):
    """An added suggestion whose event the phone has sent: Undo can delete it."""
    kept, entry = added(live, handset)
    handset.answer(entry["change_id"], "applied", item_id="e_nopa")
    handset.share(events=[_event("e_nopa", title="Dinner at Nopa", start=TOMORROW.isoformat(),
                                 end=(TOMORROW + timedelta(hours=2)).isoformat())])
    return kept


def deletes(handset):
    return [change["id"] for change in handset.store.changes(mark_reported=False) if change["kind"] == "delete_event"]


def test_two_undos_at_once_ask_the_phone_for_one_delete(live, handset, monkeypatch):
    kept = on_the_phone(live, handset)
    seen = live.store.proposal(kept["id"])  # what a second tap read before the first asked
    undone = control.undo_proposal(live.store, kept["id"], live.home)
    with monkeypatch.context() as patch:
        patch.setattr(live.store, "proposal", lambda proposal_id: dict(seen))
        with pytest.raises(control.Refused, match="already_undone"):
            control.undo_proposal(live.store, kept["id"], live.home)
    assert deletes(handset) == [undone["undo_id"]]


def test_an_undo_stopped_before_the_phone_store_had_it_is_asked_for_again_as_the_same_delete(live, handset,
                                                                                             monkeypatch):
    kept = on_the_phone(live, handset)
    now = datetime.now(timezone.utc).timestamp()
    with monkeypatch.context() as patch:
        patch.setattr(proposals.PhoneStore, "add_change", stopped)
        with pytest.raises(RuntimeError):
            control.undo_proposal(live.store, kept["id"], live.home, now=now)
    claimed = live.store.proposal(kept["id"])["undo_id"]
    assert claimed and proposals.entry(live.store.proposal(kept["id"]), live.home, now)["state"] == "removing"
    with pytest.raises(control.Refused, match="already_undone"):
        control.undo_proposal(live.store, kept["id"], live.home, now=now + 1)  # it may still be on its way
    later = now + proposals.STALE_S + 1
    assert proposals.entry(live.store.proposal(kept["id"]), live.home, later)["state"] == "added"
    assert control.undo_proposal(live.store, kept["id"], live.home, now=later)["undo_id"] == claimed
    assert deletes(handset) == [claimed]


def test_an_undo_the_phone_store_refuses_can_be_tapped_again_at_once(live, handset):
    kept = on_the_phone(live, handset)
    handset.share(calendar="off", reminders=False)  # the phone stopped sharing its calendar
    with pytest.raises(control.Refused) as refused:
        control.undo_proposal(live.store, kept["id"], live.home)
    assert refused.value.code == "not_shared" and deletes(handset) == []
    handset.share(events=[_event("e_nopa", title="Dinner at Nopa", start=TOMORROW.isoformat(),
                                 end=(TOMORROW + timedelta(hours=2)).isoformat())])
    assert control.undo_proposal(live.store, kept["id"], live.home)["state"] == "removing"


def test_not_now_takes_the_card_away_and_it_cant_be_added_after(live, handset):
    follow_up_turn(live)
    suggest(live)
    deliver(live)
    [kept] = live.store.proposals()
    assert control.dismiss_proposal(live.store, kept["id"], live.home)["state"] == "not_added"
    assert card_of(live, kept["id"])["dismissed_at"] is not None
    with pytest.raises(control.Refused, match="dismissed"):
        control.add_proposal(live.store, kept["id"], live.home)
    with pytest.raises(control.Refused, match="not_found"):
        control.add_proposal(live.store, kept["id"] + 1, live.home)
    assert handset.store.changes(mark_reported=False) == []


def test_nothing_is_added_or_put_away_without_its_card(live, handset):
    # Kept but not yet on the screen (its turn is on its way): Add and Not now can't take it.
    follow_up_turn(live)
    suggest(live)
    [kept] = live.store.proposals()
    for tap in (control.add_proposal, control.dismiss_proposal):
        with pytest.raises(control.Refused, match="not_found"):
            tap(live.store, kept["id"], live.home)
    assert live.store.proposal(kept["id"])["state"] == "waiting"
    assert handset.store.changes(mark_reported=False) == []


# The write from the Pulse chat ---------------------------------------------------------------

def test_the_phone_tools_refuse_a_change_from_the_pulse_chat_while_a_pulse_turn_is_in_flight(live, handset):
    # So a call that got past Pulse's hook, or was changed after it, still can't write.
    handset.share(alarms=True)
    follow_up_turn(live)
    args = add_event()
    assert json.loads(tool.handle_calendar(args, session_id=SID))["error"] == "pulse_turn"
    timer = {"action": "set_timer", "seconds": 60}
    assert json.loads(tool.handle_phone(timer, session_id=SID))["error"] == "pulse_turn"
    assert json.loads(tool.handle_calendar(args, session_id=CHAT))["ok"]  # another chat is the user's own
    assert json.loads(tool.handle_calendar(args))["error"] == "pulse_turn"  # no chat named: it may be Pulse's
    deliver(live)
    assert json.loads(tool.handle_calendar(args, session_id=SID))["ok"]  # the message is in: the chat's theirs
    assert json.loads(tool.handle_phone(timer, session_id=SID))["ok"]
    assert json.loads(tool.handle_calendar(args))["ok"]


# The routes and the command -------------------------------------------------------------------

def test_the_suggestion_routes(live, handset, monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    import importlib.util
    from fastapi.testclient import TestClient
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_proposals", ROOT / "dashboard" / "plugin_api.py")
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    modules = {"pulse_control": control, "pulse": pulse}
    monkeypatch.setattr(api.core, "_plugin_package_module", lambda name: modules[name])
    monkeypatch.setattr(api.core, "_calls_home", lambda: live.home)
    app = fastapi.FastAPI()
    app.include_router(api.router, prefix="/api/plugins/conduit_push")
    http = TestClient(app)
    base = "/api/plugins/conduit_push/pulse"
    follow_up_turn(live)
    suggest(live)
    deliver(live)
    [kept] = live.store.proposals()
    feed = http.get(f"{base}/feed", params={"proposals": "1"}).json()
    assert [entry["proposal"]["id"] for entry in feed["cards"] if entry["kind"] == "proposal"] == [kept["id"]]
    assert all(entry["kind"] != "proposal" for entry in http.get(f"{base}/feed").json()["cards"])
    # Seen for every card takes the suggestion's only with "proposals", as the feed shows it.
    http.post(f"{base}/feed/seen", json={"ids": None})
    assert http.get(f"{base}/feed", params={"proposals": "1"}).json()["unseen"] == 1
    assert http.post(f"{base}/feed/seen", json={"ids": None, "proposals": "yes"}).status_code == 400
    assert http.post(f"{base}/feed/seen", json={"ids": None, "proposals": True}).json()["seen"] == 1
    tapped = http.post(f"{base}/proposals/{kept['id']}/add")
    assert tapped.status_code == 200 and tapped.headers["cache-control"] == "no-store"
    assert tapped.json()["proposal"]["state"] == "adding" and tapped.json()["proposal"]["change_id"]
    again = http.post(f"{base}/proposals/{kept['id']}/add")
    assert again.status_code == 409 and again.json()["detail"] == {"code": "already_added"}
    assert http.post(f"{base}/proposals/{kept['id']}/undo").json()["detail"] == {"code": "not_added"}
    assert http.post(f"{base}/proposals/nope/dismiss").status_code == 422


def test_pulse_look_lists_the_suggestions(live, handset, capsys):
    follow_up_turn(live)
    suggest(live)
    assert cli._pulse_look(live.store, live.home, "") == 0
    out = capsys.readouterr().out
    assert "Suggestions: 1 of 5 today (UTC)" in out and f"{LINE}: waiting" in out


# From memory ---------------------------------------------------------------------------

def remembered(live, text, due, evidence="I'll check the launch post numbers tomorrow morning", explicit=1,
               calendar=""):
    """A commitment as memory keeps it, said just now; its id."""
    mark = live.store.watermark("", CHAT)
    after = mark["message_id"] if mark else 0
    now = datetime.now(timezone.utc).timestamp()
    due_at = datetime.fromisoformat(due).replace(tzinfo=LONDON).timestamp() if "T" in due else \
        datetime.fromisoformat(due + "T00:00").replace(tzinfo=LONDON).timestamp()
    [item_id] = live.store.advance("", CHAT, message_id=after + 1, at=now, after_id=after, items=[{
        "kind": "commitment", "text": text, "evidence": evidence, "explicit": explicit, "due": due,
        "due_at": due_at, "message_id": after + 1, "mentioned_at": now, "calendar": calendar}])
    return item_id


def test_memory_suggests_a_reminder_for_what_the_user_said_theyd_do(live, handset):
    """Eric's host: no suggestion in six weeks, the model never called the
    tool (2026-12-03). Code makes them from memory now."""
    due = (TOMORROW.astimezone(LONDON)).strftime("%Y-%m-%dT10:00")
    remembered(live, "The user will check how the Reddit launch post performed.", due)
    remembered(live, "The user will pack the battery, with a reminder set for Saturday.", due)  # Hermes did
    remembered(live, "The user likes quiet mornings.", due)  # not something to do
    remembered(live, "The user will water the garden.", due, explicit=0)  # not said outright
    now = datetime.now(timezone.utc).timestamp()
    [card_id] = proposals.from_memory(live.store, live.home, now, LONDON)
    card = live.store.card(card_id)
    assert card["kind"] == proposals.PROPOSAL and card["level"] == "screen"
    assert card["title"].endswith(f"Check how the Reddit launch post performed, due "
                                  f"{TOMORROW.astimezone(LONDON):%a %d %b}, 10:00")
    assert card["why"].startswith(proposals.MEMORY_WHY) and "launch post numbers" in card["why"]
    proposal = live.store.proposal(card["proposal"])
    assert proposal["kind"] == "add_reminder" and handset.waiting() == []  # suggested, never made
    assert proposals.from_memory(live.store, live.home, now, LONDON) == []  # once per item
    # Add asks the phone, as for a turn's suggestion.
    proposals.add(live.store, proposal["id"], live.home, now)
    assert [change["kind"] for change in handset.waiting()] == ["add_reminder"]


def test_memory_suggests_a_calendar_entry_for_somewhere_the_user_will_be(live, handset):
    """Stage 5 of the proactive-agents picks (2026-12-05): an appointment
    said in a chat is Add to calendar, an hour long at the time said, and
    one given only a day stays a reminder."""
    tomorrow = TOMORROW.astimezone(LONDON)
    remembered(live, "The user has a dentist appointment tomorrow at 15:00.", tomorrow.strftime("%Y-%m-%dT15:00"),
               evidence="I have the dentist tomorrow at 3pm", calendar="Dentist")
    now = datetime.now(timezone.utc).timestamp()
    [card_id] = proposals.from_memory(live.store, live.home, now, LONDON)
    card = live.store.card(card_id)
    assert card["title"].endswith(f"Dentist, {tomorrow:%a %d %b}, 15:00 to 16:00")
    assert "I have the dentist tomorrow at 3pm" in card["why"]
    proposal = live.store.proposal(card["proposal"])
    assert proposal["kind"] == "add_event" and handset.waiting() == []
    proposals.add(live.store, proposal["id"], live.home, now)
    [change] = handset.waiting()
    assert change["kind"] == "add_event"
    # A day with no time is a reminder of what they'll do, whatever memory titled.
    remembered(live, "The user will sit the driving test.", tomorrow.strftime("%Y-%m-%d"), calendar="Driving test",
               evidence="I'll sit the driving test tomorrow")
    [card_id] = proposals.from_memory(live.store, live.home, now, LONDON)
    assert live.store.proposal(live.store.card(card_id)["proposal"])["kind"] == "add_reminder"


def test_memory_suggests_nothing_the_phone_already_has_or_too_soon_or_old(live, handset):
    soon = (datetime.now(LONDON) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M")
    remembered(live, "The user will call the dentist.", soon)
    later = TOMORROW.astimezone(LONDON).strftime("%Y-%m-%dT10:00")
    # The phone has a reminder with these words.
    title = next(item["title"] for item in _batch()["reminders"]["upsert"])
    remembered(live, f"The user will {title.lower()}.", later)
    assert proposals.from_memory(live.store, live.home, datetime.now(timezone.utc).timestamp(), LONDON) == []
    assert proposals.memory_title("The user needs to renew the passport.") == "Renew the passport"
    assert proposals.memory_title("Hermes will look into it.") == ""


def test_memory_suggests_a_date_due_today_and_not_what_the_user_will_calendar(live, handset):
    # Noon in London, so the date is well inside its day whenever this runs.
    noon = datetime.now(LONDON).replace(hour=12, minute=0, second=0, microsecond=0)
    today = noon.strftime("%Y-%m-%d")
    later = (noon + timedelta(days=1)).strftime("%Y-%m-%dT10:00")
    remembered(live, "The user will put the review in their calendar by Friday.", later)
    remembered(live, "The user will book the vet.", later, evidence="I'll add it to my calendar later")
    remembered(live, "The user will plan the trip.", later, evidence="I'll add an event for it")
    remembered(live, "The user will pick the venue.", later, evidence="I'll put it in my events")
    # An event in the task itself isn't the user calendaring it.
    assert not proposals._ALREADY.search("The user will add a keynote speaker to the event by Friday.")
    remembered(live, "The user will renew the parking permit.", today, evidence="I need to renew the parking permit today")
    now = noon.timestamp()
    [card_id] = proposals.from_memory(live.store, live.home, now, LONDON)
    assert "Renew the parking permit" in live.store.card(card_id)["title"]


def test_memory_asks_a_refusing_phone_again_only_after_a_while(live, handset, monkeypatch):
    remembered(live, "The user will renew the passport.", TOMORROW.astimezone(LONDON).strftime("%Y-%m-%dT10:00"))
    calls = []

    def refuse(args, store):
        calls.append(args)
        raise proposals.PhoneError("nothing_shared", "No phone shares reminders")

    monkeypatch.setattr(proposals.phone_tool, "proposed_add", refuse)
    now = datetime.now(timezone.utc).timestamp()
    assert proposals.from_memory(live.store, live.home, now, LONDON) == []
    assert proposals.from_memory(live.store, live.home, now + 30, LONDON) == []
    assert len(calls) == 1
    assert proposals.from_memory(live.store, live.home, now + proposals.MEMORY_RETRY_S + 1, LONDON) == []
    assert len(calls) == 2
    # Once the phone takes it, its spent refusal is dropped.
    monkeypatch.undo()
    later = now + 3 * proposals.MEMORY_RETRY_S
    assert len(proposals.from_memory(live.store, live.home, later, LONDON)) == 1
    assert not any(key.startswith(f"{live.home}:") for key in proposals._REFUSED)


# A phone that never comes back for it (issue 2008) -------------------------------------

def reminder_added(live):
    """A reminder suggestion, tapped Add; with the time of the tap."""
    follow_up_turn(live)
    suggest(live, {"action": "add_reminder", "title": "Call the bank", "due": TOMORROW.isoformat()})
    deliver(live)
    [kept] = live.store.proposals()
    now = datetime.now(timezone.utc).timestamp()
    return live.store.proposal(kept["id"]), control.add_proposal(live.store, kept["id"], live.home, now=now), now


def other_phone(live, at, device_id="device-restored-01", name="Eric's iPhone", lists=None, **sharing):
    """Another device pairs and syncs at ``at``: the same phone after a
    restore, or a second one. The host can't tell which."""
    phone_store = phone.PhoneStore(live.home, clock=lambda: at)
    device = Phone(device_id, name=name)
    device.accept(phone_store.register_key(device.key_request()))
    when = datetime.fromtimestamp(at, timezone.utc)
    batch = _batch(f"batch-{device_id[-8:]}", sent_at=when.isoformat(timespec="seconds"),
                   sharing=_sharing(**{"focus": False, **sharing}))
    batch["events"]["to"] = (when + timedelta(days=30)).isoformat(timespec="seconds")
    if lists is not None:
        batch["calendars"] = lists
    phone_store.ingest(device.seal(batch))
    return types.SimpleNamespace(
        id=device_id, store=phone_store,
        waiting=lambda call="call-other001": device.changes(phone_store, call_id=call),
        answer=lambda change_id, outcome, **result: device.changes(
            phone_store, [{"id": change_id, "outcome": outcome, **result}], call_id="call-other002"))


def shown(live, proposal_id, now, monkeypatch):
    """The suggestion as the Pulse screen has it at ``now``."""
    card_id = live.store.proposal(proposal_id)["card_id"]
    with monkeypatch.context() as patch:
        patch.setattr(control.time, "time", lambda: now)
        cards = control.feed(live.store, live.home, proposals=True)["cards"]
    return next(card["proposal"] for card in cards if card["id"] == card_id)


def states(handset):
    """Each change's state in the phone store ("waiting" for its phone)."""
    return {change["id"]: change["state"] for change in handset.store.changes(mark_reported=False)}


def test_an_add_no_phone_came_for_gets_its_buttons_back(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    assert shown(live, kept["id"], tapped + 60, monkeypatch)["state"] == "adding"  # the usual few seconds
    after = shown(live, kept["id"], tapped + 1800, monkeypatch)
    assert after["state"] == "waiting" and after["line"].startswith(kept["line"]) and after["line"] != kept["line"]
    # Tapped again: the same change, asked for once more with a push of its own (the relay sends an id once a day).
    again = control.add_proposal(live.store, kept["id"], live.home, now=tapped + 1800)
    assert (again["state"], again["change_id"], again["line"]) == ("adding", entry["change_id"], kept["line"])
    assert states(handset) == {entry["change_id"]: "waiting"}
    assert len({event["event_id"] for event in handset.sent}) == len(handset.sent) == 2
    with pytest.raises(control.Refused, match="already_added"):
        control.add_proposal(live.store, kept["id"], live.home, now=tapped + 1801)
    assert shown(live, kept["id"], tapped + 3600, monkeypatch)["state"] == "waiting"  # bounded again


def test_a_phone_that_was_only_offline_gets_its_change_once(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    assert shown(live, kept["id"], tapped + 1800, monkeypatch)["state"] == "waiting"  # looking takes nothing back
    control.add_proposal(live.store, kept["id"], live.home, now=tapped + 1800)
    assert [change["id"] for change in handset.waiting()] == [entry["change_id"]]
    # On the phone, waiting for its answer: nothing left to tap, however long the user takes.
    assert shown(live, kept["id"], tapped + 7200, monkeypatch)["state"] == "adding"
    for tap in (control.add_proposal, control.dismiss_proposal):
        with pytest.raises(control.Refused, match="already_added"):
            tap(live.store, kept["id"], live.home, now=tapped + 7200)
    handset.answer(entry["change_id"], "applied", item_id="r_bank")
    assert shown(live, kept["id"], tapped + 7300, monkeypatch)["state"] == "added"


def test_not_now_takes_back_a_change_its_phone_never_came_for(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    with pytest.raises(control.Refused, match="already_added"):
        control.dismiss_proposal(live.store, kept["id"], live.home, now=tapped + 60)  # still on its way
    assert control.dismiss_proposal(live.store, kept["id"], live.home, now=tapped + 1800)["state"] == "not_added"
    assert card_of(live, kept["id"])["dismissed_at"] is not None
    assert handset.waiting() == []  # the phone turns up after all: nothing for it
    assert states(handset) == {entry["change_id"]: "dismissed"}


def test_not_now_loses_to_a_phone_that_just_came_for_the_change(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    real = proposals.PhoneStore.withdraw_change

    def late(self, change_id, note):
        handset.waiting()  # the phone's exchange lands between the tap's look and its write
        return real(self, change_id, note)

    monkeypatch.setattr(proposals.PhoneStore, "withdraw_change", late)
    with pytest.raises(control.Refused, match="already_added"):
        control.dismiss_proposal(live.store, kept["id"], live.home, now=tapped + 1800)
    assert states(handset) == {entry["change_id"]: "waiting"}
    assert live.store.proposal(kept["id"])["state"] == "approved" and card_of(live, kept["id"])["dismissed_at"] is None


def test_the_phone_in_use_is_offered_and_gets_it_only_with_a_new_tap(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    # A restore: a new device under the same name, whose lists have ids of their own.
    restored = other_phone(live, tapped + 1000, lists=[
        {"id": "l_new", "title": "Errands", "kind": "reminder", "source": "iCloud", "writable": True, "shared": False,
         "default": True}])
    card = shown(live, kept["id"], tapped + 1800, monkeypatch)
    assert kept["id"] < card["id"] < 2 ** 53
    # Its line says where Add puts it now: the list, and the phone.
    assert card["state"] == "waiting" and card["line"].startswith("Add to Errands: Call the bank")
    assert proposals.ELSEWHERE.format(name="Eric's iPhone") in card["line"]
    assert restored.waiting() == [] and states(handset) == {entry["change_id"]: "waiting"}  # nothing moved by itself
    moved = control.add_proposal(live.store, card["id"], live.home, now=tapped + 1800)
    assert (moved["state"], moved["id"]) == ("adding", kept["id"]) and moved["change_id"] != entry["change_id"]
    assert states(handset) == {entry["change_id"]: "dismissed", moved["change_id"]: "waiting"}
    assert handset.waiting() == []  # the old phone comes back: it isn't added twice
    [change] = restored.waiting("call-other003")
    assert (change["id"], change["auto"], change["fields"]["list_id"]) == (moved["change_id"], False, "l_new")
    restored.answer(moved["change_id"], "applied", item_id="r_bank")
    assert shown(live, kept["id"], tapped + 1900, monkeypatch)["state"] == "added"
    # What the old phone says late about the one taken back changes nothing.
    handset.answer(entry["change_id"], "applied", item_id="r_old")
    assert states(handset)[entry["change_id"]] == "dismissed"


def test_two_taps_on_the_offered_phone_ask_it_once(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    other_phone(live, tapped + 1000)
    offered = shown(live, kept["id"], tapped + 1800, monkeypatch)["id"]
    seen = live.store.proposal(kept["id"])  # what a second tap read before the first moved it
    moved = control.add_proposal(live.store, offered, live.home, now=tapped + 1800)
    with pytest.raises(proposals.ProposalError, match="already_added"):
        proposals._free_to_move(live.store, seen, handset.store, live.home, tapped + 1800)
    for tap in (offered, kept["id"]):
        with pytest.raises(control.Refused, match="already_added"):
            control.add_proposal(live.store, tap, live.home, now=tapped + 1801)
    assert states(handset) == {entry["change_id"]: "dismissed", moved["change_id"]: "waiting"}


def test_the_first_phone_coming_back_before_the_tap_keeps_its_change(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    second = other_phone(live, tapped + 1000, name="Work iPhone")
    offer = shown(live, kept["id"], tapped + 1800, monkeypatch)
    assert "Work iPhone" in offer["line"]
    assert [change["id"] for change in handset.waiting()] == [entry["change_id"]]
    after = shown(live, kept["id"], tapped + 1900, monkeypatch)
    assert (after["state"], after["line"]) == ("adding", kept["line"])
    with pytest.raises(control.Refused, match="already_added"):
        control.add_proposal(live.store, offer["id"], live.home, now=tapped + 1900)
    assert second.waiting() == []


@pytest.mark.parametrize("case", ["idle since", "shares no reminders", "first still in touch"])
def test_another_phone_isnt_offered_unless_its_the_one_in_use(live, handset, monkeypatch, case):
    kept, _, tapped = reminder_added(live)
    if case == "idle since":
        other_phone(live, tapped - 60)
    elif case == "shares no reminders":
        other_phone(live, tapped + 1000, reminders=False)
    else:
        other_phone(live, tapped + 1000)
        phone.PhoneStore(live.home, clock=lambda: tapped + 1700).status(kept["device"])
    line = shown(live, kept["id"], tapped + 1800, monkeypatch)["line"]
    assert line == f"{kept['line']}. {proposals.UNCLAIMED}"
    assert live.store.proposal(kept["id"])["offer"] is None


def test_an_offered_phone_that_stopped_sharing_leaves_the_first_change_waiting(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    other_phone(live, tapped + 1000)
    offered = shown(live, kept["id"], tapped + 1800, monkeypatch)["id"]
    phone.PhoneStore(live.home).wipe("device-restored-01")
    with pytest.raises(control.Refused, match="unknown_device"):
        control.add_proposal(live.store, offered, live.home, now=tapped + 1800)
    assert states(handset) == {entry["change_id"]: "waiting"}
    with pytest.raises(control.Refused, match="changed"):  # that offer is gone: it never means the first phone
        control.add_proposal(live.store, offered, live.home, now=tapped + 1801)
    assert shown(live, kept["id"], tapped + 1801, monkeypatch)["line"].endswith(proposals.UNCLAIMED)
    assert control.dismiss_proposal(live.store, kept["id"], live.home, now=tapped + 1802)["state"] == "not_added"


def test_a_phone_gone_quiet_with_the_change_is_never_asked_around(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    handset.waiting()  # it has the change, and may have added it
    other_phone(live, tapped + 3600)
    assert shown(live, kept["id"], tapped + 86400, monkeypatch)["state"] == "adding"
    quiet = shown(live, kept["id"], tapped + 3 * 86400, monkeypatch)
    assert (quiet["state"], quiet["note"]) == ("failed", proposals.QUIET_NOTE)
    with pytest.raises(control.Refused, match="already_added"):
        control.add_proposal(live.store, kept["id"], live.home, now=tapped + 3 * 86400)
    assert states(handset) == {entry["change_id"]: "waiting"}
    handset.answer(entry["change_id"], "applied", item_id="r_bank")  # back, and it had
    assert shown(live, kept["id"], tapped + 3 * 86400, monkeypatch)["state"] == "added"


def test_an_add_no_phone_came_for_runs_out_with_its_suggestion(live, handset, monkeypatch):
    kept, _, _ = reminder_added(live)
    other_phone(live, kept["expires_at"] - 10)
    assert shown(live, kept["id"], kept["expires_at"] + 1, monkeypatch)["state"] == "expired"
    with pytest.raises(control.Refused, match="expired"):
        control.add_proposal(live.store, kept["id"], live.home, now=kept["expires_at"] + 1)


def test_a_store_from_before_offers_opens(live, handset, monkeypatch):
    kept, _, tapped = reminder_added(live)
    with live.store._connect() as conn:
        conn.execute("ALTER TABLE proposals DROP COLUMN offer")
    live.store = store.PulseStore(live.store.path)
    assert shown(live, kept["id"], tapped + 1800, monkeypatch)["state"] == "waiting"


def test_a_card_that_still_names_the_first_phone_never_sends_it_to_another(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    stale = shown(live, kept["id"], tapped + 1000, monkeypatch)  # one app's card: "Add asks it again"
    assert stale["line"].endswith(proposals.UNCLAIMED)
    restored = other_phone(live, tapped + 1100)
    fresh = shown(live, kept["id"], tapped + 2000, monkeypatch)  # another app's, read since
    assert fresh["line"].endswith("instead.")
    again = control.add_proposal(live.store, stale["id"], live.home, now=tapped + 2001)
    assert again["change_id"] == entry["change_id"] and restored.waiting() == []
    assert states(handset) == {entry["change_id"]: "waiting"}
    # Nobody came again: the other phone is looked for afresh, and Not now works from that card too.
    later = other_phone(live, tapped + 3000, "device-third-0001", name="Work iPhone")
    offer = shown(live, kept["id"], tapped + 4000, monkeypatch)
    assert "Work iPhone" in offer["line"] and offer["id"] not in (kept["id"], fresh["id"])
    with pytest.raises(control.Refused, match="changed"):
        control.add_proposal(live.store, fresh["id"], live.home, now=tapped + 4001)
    assert control.dismiss_proposal(live.store, offer["id"], live.home, now=tapped + 4001)["state"] == "not_added"
    assert later.waiting() == [] and states(handset) == {entry["change_id"]: "dismissed"}


def test_add_again_sends_no_push_for_a_change_not_now_just_took_back(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    real = proposals.PhoneStore.check_change

    def beaten(self, *args, **kwargs):
        checked = real(self, *args, **kwargs)
        monkeypatch.setattr(proposals.PhoneStore, "check_change", real)
        self.withdraw_change(entry["change_id"], proposals.NOT_NOW_NOTE)  # another app's Not now, half done
        return checked

    monkeypatch.setattr(proposals.PhoneStore, "check_change", beaten)
    assert control.add_proposal(live.store, kept["id"], live.home, now=tapped + 1800)["state"] == "not_added"
    assert len(handset.sent) == 1


# What a stop, a refusal or a lost phone leaves behind (issue 2022) ---------------------

def cut_off(live, monkeypatch, tap, state):
    """The tap, with the process gone before it writes ``state``: the
    phone store has taken the change back, and the suggestion doesn't say so."""
    real = store.PulseStore.swap_proposal

    def swap(self, proposal_id, was, **values):
        if values.get("state") == state:
            raise RuntimeError("stopped")
        return real(self, proposal_id, was, **values)

    with monkeypatch.context() as patch:
        patch.setattr(store.PulseStore, "swap_proposal", swap)
        with pytest.raises(RuntimeError):
            tap()


@pytest.mark.parametrize("card_first", [True, False])
def test_a_not_now_stopped_halfway_is_finished_by_the_next_read(live, handset, monkeypatch, card_first):
    kept, entry, tapped = reminder_added(live)
    with monkeypatch.context() as patch:
        if not card_first:
            patch.setattr(store.PulseStore, "dismiss_card", stopped)
        cut_off(live, monkeypatch,
                lambda: control.dismiss_proposal(live.store, kept["id"], live.home, now=tapped + 1800), "dismissed")
    assert states(handset) == {entry["change_id"]: "dismissed"}
    assert (card_of(live, kept["id"])["dismissed_at"] is not None) == card_first
    assert live.store.proposal(kept["id"])["state"] == "approved"
    assert shown(live, kept["id"], tapped + 1900, monkeypatch)["state"] == "not_added"
    assert live.store.proposal(kept["id"])["state"] == "dismissed"
    assert card_of(live, kept["id"])["dismissed_at"] is not None
    for tap in (control.add_proposal, control.dismiss_proposal):
        with pytest.raises(control.Refused, match="dismissed"):
            tap(live.store, kept["id"], live.home, now=tapped + 1901)
    assert handset.waiting() == []


def stop_move(live, handset, monkeypatch, where):
    """A move to another phone, stopped at ``where``: with the suggestion,
    the card that offered it, the time and the other phone."""
    kept, entry, tapped = reminder_added(live)
    stale = shown(live, kept["id"], tapped + 1000, monkeypatch)  # one app's card: "Add asks it again"
    restored = other_phone(live, tapped + 1100)
    offer = shown(live, kept["id"], tapped + 2000, monkeypatch)

    def tap():
        control.add_proposal(live.store, offer["id"], live.home, now=tapped + 2000)

    if where == "after taking it back":
        cut_off(live, monkeypatch, tap, "waiting")
    elif where == "before asking the other phone":
        with monkeypatch.context() as patch:
            patch.setattr(proposals.PhoneStore, "add_change", stopped)
            with pytest.raises(RuntimeError):
                tap()
    else:  # asked, and not yet written down
        with monkeypatch.context() as patch:
            patch.setattr(proposals.phone_tool, "nudge", lambda *args, **kwargs: None)
            real = store.PulseStore.swap_proposal
            patch.setattr(store.PulseStore, "swap_proposal", lambda self, proposal_id, was, **values: (
                stopped() if "asked_at" in values and values["asked_at"] else real(self, proposal_id, was, **values)))
            with pytest.raises(RuntimeError):
                tap()
    assert states(handset)[entry["change_id"]] == "dismissed"
    return types.SimpleNamespace(kept=kept, first=entry["change_id"], stale=stale, offer=offer, restored=restored,
                                 now=tapped + 2000 + proposals.STALE_S + 1)


UNASKED = ["after taking it back", "before asking the other phone"]


@pytest.mark.parametrize("read_first", [True, False])
@pytest.mark.parametrize("where", UNASKED)
def test_a_move_stopped_halfway_waits_for_a_tap_on_the_same_card(live, handset, monkeypatch, where, read_first):
    move = stop_move(live, handset, monkeypatch, where)
    if read_first:
        card = shown(live, move.kept["id"], move.now, monkeypatch)
        assert (card["state"], card["id"], card["line"]) == ("waiting", move.offer["id"], move.offer["line"])
    assert move.restored.waiting() == []  # nobody is asked without a tap
    again = control.add_proposal(live.store, move.offer["id"], live.home, now=move.now)
    assert (again["state"], again["id"]) == ("adding", move.kept["id"])
    assert [change["id"] for change in move.restored.waiting("call-other003")] == [again["change_id"]]
    assert handset.waiting() == []
    assert states(handset) == {move.first: "dismissed", again["change_id"]: "waiting"}


@pytest.mark.parametrize("read_first", [True, False])
@pytest.mark.parametrize("where", UNASKED)
def test_a_card_naming_the_first_phone_asks_it_after_a_move_stopped_halfway(live, handset, monkeypatch, where,
                                                                            read_first):
    move = stop_move(live, handset, monkeypatch, where)
    if read_first:
        shown(live, move.kept["id"], move.now, monkeypatch)
    again = control.add_proposal(live.store, move.stale["id"], live.home, now=move.now)
    assert again["state"] == "adding" and move.restored.waiting() == []
    assert [change["id"] for change in handset.waiting()] == [again["change_id"]]
    with pytest.raises(control.Refused, match="already_added"):
        control.add_proposal(live.store, move.offer["id"], live.home, now=move.now + 1)


def test_a_move_the_other_phone_was_asked_for_is_that_phones(live, handset, monkeypatch):
    move = stop_move(live, handset, monkeypatch, "once asked")
    [change] = move.restored.waiting()
    for tap in (move.stale["id"], move.offer["id"]):
        with pytest.raises(control.Refused, match="already_added"):
            control.add_proposal(live.store, tap, live.home, now=move.now)
    assert live.store.proposal(move.kept["id"])["device"] == move.restored.id
    move.restored.answer(change["id"], "applied", item_id="r_bank")
    assert shown(live, move.kept["id"], move.now, monkeypatch)["state"] == "added" and handset.waiting() == []


def test_a_move_the_other_phones_queue_refuses_leaves_its_card_as_it_was(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    restored = other_phone(live, tapped + 1000)
    offer = shown(live, kept["id"], tapped + 1800, monkeypatch)

    def full(*args, **kwargs):
        raise phone.PhoneError("too_many_pending", "Changes are already waiting", status=409)

    with monkeypatch.context() as patch:
        patch.setattr(proposals.PhoneStore, "add_change", full)
        with pytest.raises(control.Refused, match="too_many_pending"):
            control.add_proposal(live.store, offer["id"], live.home, now=tapped + 1800)
    again = shown(live, kept["id"], tapped + 1801, monkeypatch)
    assert (again["id"], again["line"]) == (offer["id"], offer["line"])
    moved = control.add_proposal(live.store, offer["id"], live.home, now=tapped + 1802)
    assert [change["id"] for change in restored.waiting()] == [moved["change_id"]]


def test_an_add_again_refused_before_any_read_still_offers_the_phone_in_use(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    handset.share(reminders=False)
    restored = other_phone(live, tapped + 4000)
    with pytest.raises(control.Refused, match="not_shared"):
        control.add_proposal(live.store, kept["id"], live.home, now=tapped + 5000)
    offer = shown(live, kept["id"], tapped + 5001, monkeypatch)
    assert offer["id"] != kept["id"] and offer["line"].endswith("instead.")
    moved = control.add_proposal(live.store, offer["id"], live.home, now=tapped + 5002)
    assert [change["id"] for change in restored.waiting()] == [moved["change_id"]]


def test_a_read_that_finishes_a_tap_while_its_still_running_changes_nothing(live, handset, monkeypatch):
    real = proposals.PhoneStore.withdraw_change

    def then_read(self, change_id, note):
        took = real(self, change_id, note)
        with monkeypatch.context() as patch:
            patch.setattr(proposals.PhoneStore, "withdraw_change", real)
            control.feed(live.store, live.home, proposals=True)  # another app's read, between the tap's two writes
        return took

    kept, entry, tapped = reminder_added(live)
    restored = other_phone(live, tapped + 1000)
    offer = shown(live, kept["id"], tapped + 1800, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(proposals.PhoneStore, "withdraw_change", then_read)
        moved = control.add_proposal(live.store, offer["id"], live.home, now=tapped + 1800)
    assert moved["state"] == "adding"
    assert [change["id"] for change in restored.waiting()] == [moved["change_id"]]


@pytest.mark.parametrize("by, late", [("feed", 1), ("loop", 1), ("loop", 3 * 86400)])  # Pulse was off for days
def test_an_expired_suggestions_change_never_reaches_the_phone(live, handset, monkeypatch, by, late):
    kept, entry, _ = reminder_added(live)
    late += kept["expires_at"]
    if by == "feed":
        assert shown(live, kept["id"], late, monkeypatch)["state"] == "expired"
    else:
        proposals.settle(live.store, live.home, late)
    assert handset.waiting() == [] and states(handset) == {entry["change_id"]: "dismissed"}
    assert shown(live, kept["id"], late + 60, monkeypatch)["state"] == "expired"


def test_an_expired_suggestion_the_phone_already_has_is_left_to_the_phone(live, handset, monkeypatch):
    kept, entry, _ = reminder_added(live)
    handset.waiting()  # on the phone's own card, unanswered
    late = kept["expires_at"] + 1
    proposals.settle(live.store, live.home, late)
    assert shown(live, kept["id"], late, monkeypatch)["state"] == "adding"
    handset.answer(entry["change_id"], "applied", item_id="r_bank")
    assert shown(live, kept["id"], late + 60, monkeypatch)["state"] == "added"


def test_an_add_again_thats_refused_leaves_nothing_queued(live, handset, monkeypatch):
    kept, entry, tapped = reminder_added(live)
    handset.share(reminders=False)
    with pytest.raises(control.Refused, match="not_shared"):
        control.add_proposal(live.store, kept["id"], live.home, now=tapped + 1800)
    assert states(handset) == {entry["change_id"]: "dismissed"}
    card = shown(live, kept["id"], tapped + 1801, monkeypatch)
    assert (card["state"], card["line"]) == ("waiting", kept["line"])
    handset.share()  # shared again: a tap asks once, as a new change
    assert handset.waiting() == []
    again = control.add_proposal(live.store, kept["id"], live.home, now=tapped + 1900)
    assert [change["id"] for change in handset.waiting()] == [again["change_id"]] != [entry["change_id"]]


def undo_asked(live, handset):
    """An added event's Undo, which no phone has come for; with its time."""
    kept = on_the_phone(live, handset)
    now = datetime.now(timezone.utc).timestamp()
    return kept, control.undo_proposal(live.store, kept["id"], live.home, now=now), now


def test_an_undo_no_phone_came_for_can_be_tapped_again_as_the_same_delete(live, handset, monkeypatch):
    kept, undone, tapped = undo_asked(live, handset)
    assert shown(live, kept["id"], tapped + 60, monkeypatch)["state"] == "removing"
    card = shown(live, kept["id"], tapped + 1800, monkeypatch)
    assert (card["state"], card["line"]) == ("added", f"{kept['line']}. {proposals.UNDO_UNCLAIMED}")
    pushes = len(handset.sent)
    again = control.undo_proposal(live.store, kept["id"], live.home, now=tapped + 1800)
    assert (again["state"], again["undo_id"], again["line"]) == ("removing", undone["undo_id"], kept["line"])
    assert len({event["event_id"] for event in handset.sent}) == len(handset.sent) == pushes + 1
    with pytest.raises(control.Refused, match="already_undone"):
        control.undo_proposal(live.store, kept["id"], live.home, now=tapped + 1801)
    assert deletes(handset) == [undone["undo_id"]]  # the phone was only offline: one delete
    handset.answer(undone["undo_id"], "applied")
    assert shown(live, kept["id"], tapped + 1900, monkeypatch)["state"] == "removed"


def test_an_undo_never_goes_to_another_phone(live, handset, monkeypatch):
    kept, undone, tapped = undo_asked(live, handset)
    second = other_phone(live, tapped + 1000)
    card = shown(live, kept["id"], tapped + 1800, monkeypatch)
    assert (card["id"], card["state"]) == (kept["id"], "added") and "another" not in card["line"]
    control.undo_proposal(live.store, kept["id"], live.home, now=tapped + 1800)
    assert second.waiting() == [] and deletes(handset) == [undone["undo_id"]]


def test_an_undo_the_phone_got_before_it_went_quiet_says_so(live, handset, monkeypatch):
    kept, undone, tapped = undo_asked(live, handset)
    assert [change["id"] for change in handset.waiting()] == [undone["undo_id"]]  # on the phone, on its card
    assert shown(live, kept["id"], tapped + 86400, monkeypatch)["state"] == "removing"
    quiet = shown(live, kept["id"], tapped + 3 * 86400, monkeypatch)
    assert (quiet["state"], quiet["line"]) == ("added", f"{kept['line']}. {proposals.UNDO_QUIET}")
    again = control.undo_proposal(live.store, kept["id"], live.home, now=tapped + 3 * 86400)
    assert (again["state"], again["undo_id"]) == ("removing", undone["undo_id"])
    assert deletes(handset) == [undone["undo_id"]]
    handset.answer(undone["undo_id"], "applied")
    assert shown(live, kept["id"], tapped + 3 * 86400 + 60, monkeypatch)["state"] == "removed"


def test_undo_on_a_moved_suggestion_asks_the_phone_that_added_it(live, handset, monkeypatch):
    kept, _, tapped = reminder_added(live)
    restored = other_phone(live, tapped + 1000)
    offer = shown(live, kept["id"], tapped + 1800, monkeypatch)
    moved = control.add_proposal(live.store, offer["id"], live.home, now=tapped + 1800)
    restored.waiting()
    restored.answer(moved["change_id"], "applied", item_id="r_bank")
    with pytest.raises(control.Refused, match="unknown_reminder"):  # not synced from there yet
        control.undo_proposal(live.store, kept["id"], live.home, now=tapped + 1900)
    seen = []
    monkeypatch.setattr(proposals.PhoneStore, "add_change", lambda self, kind, fields, target=None, **more: (
        seen.append((kind, target, more["device"])), stopped())[1])
    with pytest.raises(RuntimeError):
        control.undo_proposal(live.store, kept["id"], live.home, now=tapped + 1901)
    assert seen == [("delete_reminder", {"reminder_id": "r_bank"}, restored.id)]


def test_every_offer_of_a_suggestion_has_an_id_no_earlier_one_had(live, handset, monkeypatch):
    kept, _, tapped = reminder_added(live)
    ids, at = [kept["id"]], tapped
    for number in range(3):  # a profile keeps four devices
        other_phone(live, at + 1000, f"device-number-000{number}", name=f"Phone {number}")
        ids.append(shown(live, kept["id"], at + 2000, monkeypatch)["id"])
        at += 2000
        control.add_proposal(live.store, kept["id"], live.home, now=at)  # the first phone again: the offer goes
    assert ids == sorted(set(ids)) and all(one % proposals.OFFER_IDS == kept["id"] for one in ids)


def test_an_add_tapped_at_the_last_minute_has_its_fifteen_minutes(live, handset, monkeypatch):
    follow_up_turn(live)
    suggest(live, {"action": "add_reminder", "title": "Call the bank", "due": TOMORROW.isoformat()})
    deliver(live)
    [kept] = live.store.proposals()
    tapped = kept["expires_at"] - 60
    entry = control.add_proposal(live.store, kept["id"], live.home, now=tapped)
    proposals.settle(live.store, live.home, tapped + 300)
    assert shown(live, kept["id"], tapped + 300, monkeypatch)["state"] == "adding"
    assert states(handset) == {entry["change_id"]: "waiting"}  # the tap's own phone, seconds away, still gets it
    proposals.settle(live.store, live.home, tapped + proposals.UNCLAIMED_S)
    assert handset.waiting() == [] and states(handset) == {entry["change_id"]: "dismissed"}
    assert shown(live, kept["id"], tapped + proposals.UNCLAIMED_S, monkeypatch)["state"] == "expired"


def test_a_stalled_undo_keeps_what_the_phone_changed(live, handset, monkeypatch):
    kept, entry = added(live, handset)
    handset.answer(entry["change_id"], "edited", item_id="e_nopa", note="Moved to 20:00")
    handset.share(events=[_event("e_nopa", title="Dinner at Nopa", start=TOMORROW.isoformat(),
                                 end=(TOMORROW + timedelta(hours=2)).isoformat())])
    now = datetime.now(timezone.utc).timestamp()
    undone = control.undo_proposal(live.store, kept["id"], live.home, now=now)
    assert undone["state"] == "removing" and "note" not in undone
    card = shown(live, kept["id"], now + 1800, monkeypatch)
    assert (card["state"], card["note"]) == ("changed", "Moved to 20:00")
    assert card["line"].endswith(proposals.UNDO_UNCLAIMED)
    assert control.undo_proposal(live.store, kept["id"], live.home, now=now + 1800)["state"] == "removing"
