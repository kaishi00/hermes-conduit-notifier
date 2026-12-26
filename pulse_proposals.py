"""Pulse's suggestions (proactivity.md 7.6, items 6 and 7; designs/pulse-look-first.md).

A Pulse turn never changes the phone. An add_event or add_reminder it asks
for is checked as conduit_calendar's write checks it (phone_tool.
proposed_add), not written, and kept here as a suggestion; the model is told
it suggested it. Once the turn's message is in, each suggestion becomes a
card with Add and Not now. Add approves that one suggestion, once, and the
plugin asks the phone for the change from the stored fields, with no model
in between and never in the "add without asking" tier. The card follows
the change on the phone by its id, and Undo asks the phone to delete what
it added. A change its phone never comes for gives the card its buttons back
(UNCLAIMED_S): a phone set up again is a new device here, and the old one
never checks in.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from datetime import date, datetime, time as clock, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from . import phone_tool
from . import pulse_report as report
from . import pulse_store as store
from .phone_store import LOST_NOTE, PhoneError, PhoneStore, new_change_id
from .phone_store import store_for as phone_store_for

logger = logging.getLogger(__name__)

# A suggestion's card kind.
PROPOSAL = "proposal"
KINDS = ("add_event", "add_reminder")
# Suggestions a turn may make, and a day's (UTC days, as for look-ups).
MAX_PER_TURN = 2
DAILY = 5
# A suggestion lasts until its card is dismissed, its time has passed, or the
# phone's own wait for a change (phone_store.CHANGE_TTL_S).
KEEP_S = 7 * 86400.0
# Kept this long, while its card is.
PRUNE_S = 30 * 86400.0
# Add's change and Undo's delete get their ids before the phone store is
# asked for them. One the phone store still doesn't have after this was
# never written (the process stopped in between): it can be tapped again,
# and asking again uses the same id, so the phone gets one change.
STALE_S = 300.0
# A change no phone has come for this long after Add (as long as the app that
# tapped Add applies it without the phone's own card): Add and Not now come
# back. It still waits for its phone, which may only be offline, until one of
# them is tapped.
UNCLAIMED_S = 900.0
# A phone that was offered the change, then went quiet this long without
# saying how it went (pulse_access's two days): nobody knows whether it added
# it, so nothing asks again.
QUIET_S = 2 * 86400.0
# A card that offers another phone has an id of its own, its suggestion's plus
# this for each offer it has had: the apps send back the id they show, so a tap
# on a card read before the offer still means the first phone, and one on an
# offer that's gone means nothing. The desktop's numbers hold it exactly up to
# 2**53, two million offers.
OFFER_IDS = 2 ** 32
WAITING, APPROVED, DISMISSED, EXPIRED = "waiting", "approved", "dismissed", "expired"

PROPOSED = "Suggested, not added: the user gets an Add button for it. Say you suggested it; don't say it's done."
TURN_CAP = "That's the most suggestions a Pulse turn makes: mention anything else worth adding in your message."
DAILY_CAP = "Pulse has made today's suggestions: mention it in your message, and the user can add it."
PAST = "That time has passed, so there's nothing to suggest."
# The change's reason on the phone's card, and Undo's.
REASON = "Pulse suggested it, and you tapped Add."
UNDO_REASON = "You tapped Undo on Pulse's suggestion."
# After what a card adds, while its change waits for a phone that doesn't come:
# in its line, which every app shows. The second when another phone is in use,
# by the name it gave; whether that's the same phone set up again isn't known.
UNCLAIMED = "Your phone hasn't picked this up yet. Add asks it again."
ELSEWHERE = "The phone this was sent to hasn't picked it up. Add sends it to {name}, the phone in use now, instead."
QUIET_NOTE = "Your phone got this, then went quiet. Check your phone to see whether it was added."
# The same for an added one's Undo. Never another phone: only the one that added
# it knows it by that id.
UNDO_UNCLAIMED = "Your phone hasn't picked up the removal yet. Undo asks it again."
UNDO_QUIET = "Your phone got the removal, then went quiet. Check your phone to see whether it's gone."
OUT_OF_DATE = "This suggestion changed since the card was shown. Look at it again."
# What Hermes reads on a change that was taken back, and what tells the next read
# how to finish a tap that stopped halfway (finish).
NOT_NOW_NOTE = "The user tapped Not now on Pulse's suggestion before the phone got it."
MOVED_NOTE = "The phone never picked this up, and the user sent it to another one from Pulse's suggestion."
EXPIRED_NOTE = "The time of Pulse's suggestion passed before the phone got it."
REFUSED_NOTE = "The phone never picked this up, and asking it again was refused."
# Why? on a suggestion's card, by its turn's kind.
WHY = {"report": "Pulse suggested this in its report.", "followup": "Pulse suggested this in a follow-up.",
       "brief": "Pulse suggested this in your morning brief.",
       "moment": "Pulse suggested this with something it held for a place."}


class ProposalError(Exception):
    """Why a suggestion can't be added, dismissed or undone: "not_found",
    "already_added", "dismissed", "expired", "not_added", "changed" (the
    card tapped is out of date), or the phone's own code (PhoneError), with its words in ``note``."""

    def __init__(self, code: str, note: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.note = note


def day_from(now: float) -> float:
    """The start of ``now``'s UTC day."""
    return now - now % 86400.0


def propose(pulse_store: store.PulseStore, attempt: dict, args: Any, *, profile: str, now: float) -> str:
    """Keeps an add a Pulse turn asked for as a suggestion, checked as the
    calendar tool's write checks it, and says what the hook answers the
    model: a change that fails the checks gets the tool's own error, so the
    model can fix it. Kept from a copy of ``args``, so nothing that changes
    them after this check changes what's kept."""
    args = copy.deepcopy(args) if isinstance(args, dict) else {}
    turn, day = pulse_store.proposal_counts(attempt["attempt_id"], day_from(now))
    if turn >= MAX_PER_TURN:
        return TURN_CAP
    if day >= DAILY:
        return DAILY_CAP
    try:
        checked = phone_tool.proposed_add(args)
    except PhoneError as error:
        return phone_tool.refusal(error)
    expires = expires_at(checked, now)
    if expires <= now:
        return PAST
    added = pulse_store.add_proposal({
        "attempt_id": attempt["attempt_id"], "kind": checked["kind"], "fields": checked["fields"],
        "device": checked["device_id"], "profile": profile, "line": line(checked), "created_at": now,
        "expires_at": expires}, per_turn=MAX_PER_TURN, per_day=DAILY, day_from=day_from(now))
    if added is None:  # another call on this turn got there first
        return TURN_CAP if pulse_store.proposal_counts(attempt["attempt_id"], day_from(now))[0] >= MAX_PER_TURN \
            else DAILY_CAP
    return PROPOSED


def line(checked: dict) -> str:
    """What a suggestion's card says, written from its fields alone, never
    the model's words: "Add to Personal: Dinner at Nopa, Sat 25 Oct, 19:00
    to 21:00", "Add to Errands: Renew passport, due Fri 31 Oct"."""
    fields = checked["fields"]
    event = checked["kind"] == "add_event"
    where = checked.get("calendar") or ("your calendar" if event else "your reminders")
    title = fields.get("title") or ("Event" if event else "Reminder")
    # Times as the phone's calendar shows them, whatever offset they came in.
    zone = _zone(checked.get("time_zone"), None)
    if event:
        when = _span(_parsed(fields.get("start"), zone), _parsed(fields.get("end"), zone))
    else:
        when = _when(_parsed(fields.get("due"), zone))
        when = f"due {when}" if when else ""
    return f"Add to {where}: {title}" + (f", {when}" if when else "")


def _parsed(value: Any, zone: Any = None) -> Optional[date | datetime]:
    """A field's date, or its time (in ``zone`` when that's known). The
    fields are the phone store's, so a time has its offset ("Z" is
    "+00:00" by then)."""
    if not isinstance(value, str):
        return None
    try:
        moment = date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
    except ValueError:
        return None
    if zone is not None and isinstance(moment, datetime) and moment.tzinfo is not None:
        return moment.astimezone(zone)
    return moment


def _when(moment: Optional[date | datetime]) -> str:
    if isinstance(moment, datetime):
        return moment.strftime("%a %d %b, %H:%M")
    return moment.strftime("%a %d %b") if moment is not None else ""


def _span(begins: Optional[date | datetime], ends: Optional[date | datetime]) -> str:
    if begins is None:
        return ""
    if ends is None or ends == begins:
        return _when(begins)
    if isinstance(begins, datetime) and isinstance(ends, datetime) and ends.date() == begins.date():
        return f"{_when(begins)} to {ends:%H:%M}"
    return f"{_when(begins)} to {_when(ends)}"


def expires_at(checked: dict, now: float) -> float:
    """When a suggestion runs out: when its event starts or its reminder is
    due (a day's, at the end of that day in the phone's time zone), or after
    KEEP_S, whichever comes first."""
    fields = checked["fields"]
    moment = _parsed(fields.get("start") if checked["kind"] == "add_event" else fields.get("due"))
    zone = _zone(checked.get("time_zone"))
    if isinstance(moment, datetime):
        at = (moment if moment.tzinfo else moment.replace(tzinfo=zone)).timestamp()
    elif isinstance(moment, date):
        at = datetime.combine(moment + timedelta(days=1), clock(), zone).timestamp()
    else:
        return now + KEEP_S
    return min(now + KEEP_S, at)


def _zone(name: Any, unknown: Any = timezone.utc) -> Any:
    """The phone's time zone, or ``unknown`` when it names none this host
    knows (phone_tool._zone, which is always UTC then)."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name) if isinstance(name, str) and name else unknown
    except Exception:  # noqa: BLE001 — a zone this host doesn't know
        return unknown


def profile_name(home: Path) -> str:
    """The Hermes profile a home belongs to: "default" for the root, else its folder's name."""
    home = Path(home)
    return home.name if home.parent.name == "profiles" else "default"


def phone_home(home: Path, profile: str) -> Optional[Path]:
    """The Hermes home whose phone store a suggestion goes to: Pulse's own,
    or a profile beside it (pulse_report.profile_homes)."""
    home = Path(home)
    if profile in ("", profile_name(home)):
        return home
    return next((path for name, path in report.profile_homes(home) if name == profile), None)


# From memory ------------------------------------------------------------------
#
# A turn's add_event or add_reminder was the only way a suggestion was made,
# and on Eric's host none ever was in six weeks: the model never called the
# tool (2026-12-03). Code makes them now from what memory kept: a dated thing
# the user said they'd do, with nothing on the phone for it yet, as a
# reminder, or as a calendar entry when it's somewhere to be at a time (stage
# 5 of the proactive-agents picks, 2026-12-05). Memory reads a chat with a
# day or a time in it two minutes after it goes quiet, so the card comes while
# the user is still on it (pulse_memory.DATED_IDLE_S).

MEMORY_PREFIX = "memory:"
# At most this many from one pass, within the day's DAILY.
MEMORY_PER_PASS = 2
# Said lately: an old one was either handled or let go.
MEMORY_FRESH_S = 2 * 86400.0
# Not for something about to happen.
MEMORY_LEAD_S = 1800.0
# An entry for somewhere to be at a time (an appointment, a meeting) lasts
# this long: nobody said when it ends, and the card shows the span.
MEMORY_EVENT_S = 3600.0
# What the user said they'd do, as a reminder's title: "The user will check
# the post by tomorrow" is "Check the post by tomorrow". Anything else is left
# out rather than titled badly.
_DOER = re.compile(r"^(?:the user|user)\s+(?:will|needs to|has to|must|wants to|plans to|is going to|intends to)\s+"
                   r"(?P<rest>.+)$", re.IGNORECASE)
# Already on the phone or asked for: Hermes set it, or a reminder was asked
# of Hermes, whose own tool adds it.
_ALREADY = re.compile(r"\b(?:reminder|calendar|event|alarm)s?\b.*\b(?:set|added|created|scheduled)\b|"
                      r"\b(?:set|added|created|scheduled)\b.*\b(?:reminder|calendar|event|alarm)s?\b|"
                      # The user said they'd put it in themselves: "I'll add it to my calendar".
                      r"\b(?:add|adds|adding|put|puts|putting|schedule|schedules|scheduling|set|sets|setting)\b"
                      r".*\b(?:reminder|calendar|alarm)s?\b|\badd(?:s|ing)? an? event\b|"
                      r"\b(?:in|on|to|into) (?:my|their|his|her|the user's) (?:calendar|reminders|events)\b|"
                      r"\breminded\b|\bremind (?:me|them|the user)\b|\bwants a reminder\b|\basked for a reminder\b",
                      re.IGNORECASE)
_WORD = re.compile(r"[a-z0-9][a-z0-9'-]{3,}")
_STOP = frozenset({"will", "with", "that", "this", "their", "they", "from", "about", "after", "before", "today",
                   "tomorrow", "tonight", "week", "weekend", "user", "into", "have", "when", "what", "then"})
# A phone that refused one (it shares no reminders, say) is asked again
# after this, not every tick.
MEMORY_RETRY_S = 3600.0
_REFUSED: dict[str, float] = {}
MEMORY_WHY = "You said it in a chat, and nothing on your phone has it yet."


def memory_title(text: Any) -> str:
    """A reminder's title from a memory item's words, "" when they aren't
    "the user will ..."."""
    found = _DOER.match(" ".join(str(text or "").split()))
    if not found:
        return ""
    rest = found.group("rest").rstrip(" .")
    return (rest[:1].upper() + rest[1:])[:120] if rest else ""


def _words(text: Any) -> set[str]:
    return {word for word in _WORD.findall(str(text or "").lower()) if word not in _STOP}


def _on_phone(phone: PhoneStore, title: str, due_at: float) -> bool:
    """Whether an open reminder or an entry near ``due_at`` shares the
    title's words: the user has it already."""
    wanted = _words(title)
    if not wanted:
        return True
    near = lambda words: len(wanted & words) >= min(2, len(wanted))
    with phone.reader("reminders") as opened:
        if opened is not None:
            db, device = opened
            found, _ = phone.reminders(db, device["id"], limit=200)
            if any(near(_words(item.get("title"))) for item in found):
                return True
    with phone.reader("events") as opened:
        if opened is not None:
            db, device = opened
            found, _ = phone.events(db, device["id"], int(due_at - 86400 * 1.5), int(due_at + 86400 * 1.5), limit=200)
            if any(near(_words(event.get("title"))) for event in found):
                return True
    return False


def from_memory(pulse_store: store.PulseStore, home: Path, now: float, zone: Any = timezone.utc) -> list[int]:
    """Suggests a reminder for what the user said they'd do by a time, as
    memory kept it (an explicit commitment, said in the last two days, due
    at least half an hour off), or a calendar entry for somewhere they said
    they'd be at a time (one memory kept an entry's title for, an hour
    long), when the phone shares reminders or its calendar and has nothing
    like it; each a card with Add and Not now at once, saying what was
    said. ``zone`` is the one memory dated it in (Pulse's). The ids of
    the cards made."""
    profile = profile_name(Path(home))
    phone = _phone(profile, Path(home))
    if phone is None:
        return []
    made: list[int] = []
    for key in [key for key, until in _REFUSED.items() if until <= now]:
        del _REFUSED[key]
    for item in pulse_store.open_items("commitment", 50):
        if len(made) >= MEMORY_PER_PASS:
            break
        due_at = item.get("due_at")
        due = str(item.get("due") or "")
        # A date is due through the end of its day.
        ends_at = None if due_at is None else float(due_at) + (0 if "T" in due else 86400)
        refused = f"{home}:{item.get('id')}"
        if (not item.get("explicit") or ends_at is None or ends_at < now + MEMORY_LEAD_S
                or _REFUSED.get(refused, 0) > now
                or float(item.get("mentioned_at") or 0) < now - MEMORY_FRESH_S
                or _ALREADY.search(str(item.get("text") or "")) or _ALREADY.search(str(item.get("evidence") or ""))):
            continue
        attempt_id = f"{MEMORY_PREFIX}{item['id']}"
        turn, day = pulse_store.proposal_counts(attempt_id, day_from(now))
        if turn or day >= DAILY:
            continue
        # Somewhere to be at a time (memory kept its entry's title): an
        # entry for the calendar; else a reminder of what they'll do.
        entry_title = str(item.get("calendar") or "") if "T" in due else ""
        title = entry_title or memory_title(item.get("text"))
        if not title or not due:
            continue
        try:
            if _on_phone(phone, title if _words(title) else memory_title(item.get("text")) or title, float(due_at)):
                continue
            # Memory's due is local to ``zone``: the phone takes it with its offset.
            starts = datetime.fromtimestamp(float(due_at), zone)
            if entry_title:
                args = {"action": "add_event", "title": entry_title, "start": starts.isoformat(timespec="minutes"),
                        "end": (starts + timedelta(seconds=MEMORY_EVENT_S)).isoformat(timespec="minutes")}
            else:
                args = {"action": "add_reminder", "title": title,
                        "due": starts.isoformat(timespec="minutes") if "T" in due else due[:10]}
                if "T" not in due:
                    args["due_all_day"] = True
            checked = phone_tool.proposed_add(args, store=phone)
        except PhoneError:
            _REFUSED[refused] = now + MEMORY_RETRY_S
            continue
        expires = expires_at(checked, now)
        if expires <= now:
            continue
        proposal_id = pulse_store.add_proposal({
            "attempt_id": attempt_id, "kind": checked["kind"], "fields": checked["fields"],
            "device": checked["device_id"], "profile": profile, "line": line(checked), "created_at": now,
            "expires_at": expires}, per_turn=1, per_day=DAILY, day_from=day_from(now))
        if proposal_id is None:
            continue
        evidence = " ".join(str(item.get("evidence") or "").split())[:200]
        why = MEMORY_WHY + (f' You said: "{evidence}"' if evidence else "")
        card = pulse_store.add_proposal_card(proposal_id, {
            "kind": PROPOSAL, "level": "screen", "title": line(checked), "why": why,
            "profile": str(item.get("profile") or ""), "chat_id": str(item.get("chat_id") or ""),
            "created_at": now, "proposal": proposal_id})
        if card:
            made.append(int(card))
    return made


# Cards ------------------------------------------------------------------------

def settle(pulse_store: store.PulseStore, home: Path, now: float) -> None:
    """Each suggestion whose turn's message is in becomes its card; those of
    turns that ended without one, and waiting ones past their time, expire,
    a change no phone came for with them; old ones go once their card has."""
    ended = []
    for proposal in pulse_store.proposals(state=WAITING, uncarded=True):
        attempt = pulse_store.attempt(proposal["attempt_id"])
        if attempt is None or attempt["state"] in (store.REFUSED, store.NOT_ADMITTED, store.FAILED):
            ended.append(proposal["attempt_id"])
        elif attempt["state"] == store.DELIVERED and proposal["expires_at"] > now:
            pulse_store.add_proposal_card(proposal["id"], card_row(pulse_store, proposal, attempt, now))
    pulse_store.expire_proposals(now, attempts=sorted(set(ended)))
    for proposal in pulse_store.proposals(state=APPROVED):
        # While the phone store may still have its change waiting.
        if proposal["expires_at"] <= now < (proposal["decided_at"] or 0) + KEEP_S:
            finish(pulse_store, proposal, home, now)
    pulse_store.prune_proposals(now - PRUNE_S)


def card_row(pulse_store: store.PulseStore, proposal: dict, attempt: dict, now: float) -> dict[str, Any]:
    """A suggestion's card: on the screen, never pushed (its turn's message
    was), saying what its turn looked up first, as that turn's cards do."""
    from . import pulse_learning as learning

    return {"kind": PROPOSAL, "level": "screen", "title": proposal["line"], "why": WHY.get(attempt["kind"], ""),
            "chat_id": attempt["session_key"], "chat_title": pulse_store.get("home_title") or "Pulse",
            "created_at": now, "looked": learning.looked_json(store.looked_labels(attempt.get("looked"))),
            "proposal": proposal["id"]}


def entry(proposal: dict, home: Path, now: float) -> dict[str, Any]:
    """A suggestion as its card shows it: what it adds and where it stands
    ("waiting", "adding", "added", "changed" on the phone, "failed" with the
    phone's reason, "not_added", "expired", "removing" or "removed" after
    Undo), with the change's id once it's asked for, which the app that
    tapped Add applies without the phone's own card. "waiting" again for a
    change no phone came for, its line saying so and what Add does now;
    "added" or "changed" again, the same way, for an Undo no phone came for."""
    state, note = _state(proposal, home, now)
    answer: dict[str, Any] = {"id": proposal["id"], "kind": proposal["kind"], "line": proposal["line"],
                              "state": state, "expires_at": proposal["expires_at"]}
    if state == WAITING and note:
        shown = proposal["offer"] or proposal
        answer["id"], answer["line"] = shown["id"], f"{shown['line']}. {note}"
    elif note:
        answer["note"] = note
    waits = _undo_waits(proposal, home, now) if state in ("added", "changed") else ""
    if waits:
        answer["line"] = f"{proposal['line']}. {waits}"
    for key in ("change_id", "undo_id"):
        if proposal[key]:
            answer[key] = proposal[key]
    return answer


_OUTCOMES = {"pending": "adding", "applied": "added", "edited": "changed", "dismissed": "not_added",
             "failed": "failed", "expired": "expired", "lost": "failed"}


def _state(proposal: dict, home: Path, now: float) -> tuple[str, str]:
    # A card that offers another phone does until that one's change is written.
    offer = ELSEWHERE.format(name=proposal["offer"]["name"]) if proposal["offer"] else ""
    if proposal["state"] == WAITING:
        return ("expired", "") if proposal["expires_at"] <= now else (WAITING, offer)
    if proposal["state"] != APPROVED:
        return ("not_added" if proposal["state"] == DISMISSED else EXPIRED), ""
    phone = _phone(proposal["profile"], home)
    outcome = phone.change_outcome(proposal["change_id"]) if phone is not None else None
    if outcome is None:
        if proposal["asked_at"] is not None:
            return "failed", "The phone no longer has this change."
        # Approved, and its change is on its way to the phone store; one never
        # written (STALE_S) can be tapped again while the suggestion lasts.
        if (proposal["decided_at"] or 0) >= now - STALE_S:
            return "adding", ""
        return ("expired", "") if proposal["expires_at"] <= now else (WAITING, offer)
    if _unclaimed(proposal, outcome, now):
        if proposal["expires_at"] <= now:
            return "expired", ""
        return WAITING, offer or UNCLAIMED
    if outcome["state"] == "pending" and outcome["offered_at"] and now - QUIET_S >= max(
            outcome["offered_at"], outcome["device_seen"] or 0):
        return "failed", QUIET_NOTE
    if proposal["undo_id"] and outcome["state"] in ("applied", "edited"):
        undone = phone.change_outcome(proposal["undo_id"])
        if undone is None and (proposal["undo_at"] or 0) >= now - STALE_S:
            return "removing", ""  # on its way to the phone store
        if undone is not None and undone["state"] in ("pending", "applied") \
                and not _undo_stalled(proposal, undone, now):
            return ("removing" if undone["state"] == "pending" else "removed"), ""
    note = LOST_NOTE if outcome["state"] == "lost" else outcome["note"] or ""
    return _OUTCOMES.get(outcome["state"], "adding"), note if outcome["state"] in ("edited", "failed", "lost") else ""


def _unclaimed(proposal: dict, outcome: dict, now: float) -> bool:
    """Whether an approved suggestion's change waits for a phone that hasn't
    come for it in UNCLAIMED_S. One already offered to the phone never
    counts: it may be there, on its card."""
    return outcome["state"] == "pending" and not outcome["offered_at"] \
        and (proposal["decided_at"] or 0) <= now - UNCLAIMED_S


def _undo_waits(proposal: dict, home: Path, now: float) -> str:
    """What an added suggestion's card says about its Undo (_undo_stalled)."""
    phone = _phone(proposal["profile"], home) if proposal["undo_id"] else None
    undone = phone.change_outcome(proposal["undo_id"]) if phone is not None else None
    return _undo_stalled(proposal, undone, now) if undone is not None else ""


def _undo_stalled(proposal: dict, undone: dict, now: float) -> str:
    """What the card says when Undo's delete still waits for its phone and
    can be asked for again: the phone never came for it (UNCLAIMED_S), or got
    it and went quiet (QUIET_S). "" otherwise."""
    if undone["state"] != "pending":
        return ""
    asked = proposal["undo_at"] or 0
    if not undone["offered_at"]:
        return UNDO_UNCLAIMED if asked <= now - UNCLAIMED_S else ""
    return UNDO_QUIET if max(asked, undone["offered_at"], undone["device_seen"] or 0) <= now - QUIET_S else ""


def finish(pulse_store: store.PulseStore, proposal: dict, home: Path, now: float) -> dict:
    """The suggestion, with what a stop left halfway done. A change that was
    taken back says why in its note: Not now's card goes, and one on its way
    to another phone waits, offering that phone as before, until it's tapped
    again. Once the other phone's change is written, it's that phone's. One
    past its time that no phone came for is taken back here, so it can't
    arrive later."""
    if proposal["state"] != APPROVED:
        return proposal
    phone = _phone(proposal["profile"], home)
    outcome = phone.change_outcome(proposal["change_id"]) if phone is not None else None
    if outcome is None:
        return proposal
    if proposal["offer"] and outcome["device"] == proposal["offer"]["device"]:
        pulse_store.swap_proposal(proposal["id"], {"state": APPROVED, "change_id": proposal["change_id"]},
                                  asked_at=now, **_theirs(proposal["offer"]))
        proposal = pulse_store.proposal(proposal["id"]) or proposal
    if outcome["offered_at"]:
        return proposal
    if outcome["state"] == "dismissed":
        return _taken_back(pulse_store, proposal, outcome["note"], now)
    # Not before its phone had UNCLAIMED_S to come, for an Add tapped in the last minutes.
    if proposal["expires_at"] <= now and _unclaimed(proposal, outcome, now) \
            and phone.withdraw_change(proposal["change_id"], EXPIRED_NOTE):
        return _taken_back(pulse_store, proposal, EXPIRED_NOTE, now)
    return proposal


def _theirs(offer: dict) -> dict[str, Any]:
    """The columns of a suggestion that went to the phone its card offered."""
    return {"device": offer["device"], "fields": json.dumps(offer["fields"]), "line": offer["line"], "offer": ""}


def _taken_back(pulse_store: store.PulseStore, proposal: dict, note: Any, now: float) -> dict:
    """The suggestion once its change was taken back for ``note``: by the tap
    that did it or, when that stopped, by whoever reads it next. Whichever
    comes second finds it done."""
    was = {"state": APPROVED, "change_id": proposal["change_id"]}
    if note == NOT_NOW_NOTE:
        pulse_store.dismiss_card(proposal["card_id"], True, now)  # first: the state says it's all done
        pulse_store.swap_proposal(proposal["id"], was, state=DISMISSED, decided_at=now, offer="")
    elif note in (MOVED_NOTE, REFUSED_NOTE):
        pulse_store.swap_proposal(proposal["id"], was, state=WAITING, change_id="", decided_at=None, asked_at=None)
    elif note == EXPIRED_NOTE:
        pulse_store.swap_proposal(proposal["id"], was, state=EXPIRED, decided_at=now, offer="")
    return pulse_store.proposal(proposal["id"]) or proposal


def look_elsewhere(pulse_store: store.PulseStore, proposal: dict, home: Path, now: float) -> dict:
    """The suggestion as its card is about to show it. When its phone never
    came for the change and has gone quiet (UNCLAIMED_S), and another one has
    been in touch since both that and Add, that's where Add sends it next:
    kept with it (``offer``), so a tap does what the card said. Nothing moves
    until that tap."""
    if proposal["state"] != APPROVED or proposal["offer"] or proposal["expires_at"] <= now:
        return proposal
    phone = _phone(proposal["profile"], home)
    outcome = phone.change_outcome(proposal["change_id"]) if phone is not None else None
    if outcome is None or not _unclaimed(proposal, outcome, now):
        return proposal
    quiet_from = max(proposal["decided_at"] or 0, outcome["device_seen"] or 0)
    if quiet_from > now - UNCLAIMED_S:
        return proposal
    kind, fields = proposal["kind"], proposal["fields"]
    try:
        try:
            checked = phone.check_change(kind, fields)
        except PhoneError as error:
            if error.code not in ("unknown_calendar", "unknown_list", "read_only"):
                raise
            # Not a calendar of that phone's: its default, which the line names.
            checked = phone.check_change(kind, {key: value for key, value in fields.items()
                                                if key not in ("calendar_id", "list_id")})
    except PhoneError:
        return proposal
    if checked["device_id"] == proposal["device"] or (checked["device_seen"] or 0) <= quiet_from:
        return proposal
    checked = phone_tool.naming_calendar(checked)
    count = proposal["offers"] + 1
    offer = {"id": proposal["id"] + OFFER_IDS * count, "device": checked["device_id"],
             "name": checked["device_name"], "fields": checked["fields"], "line": line(checked)}
    pulse_store.swap_proposal(proposal["id"], {"state": APPROVED, "change_id": proposal["change_id"],
                                               "decided_at": proposal["decided_at"], "offer": "",
                                               "offers": proposal["offers"]},
                              offer=json.dumps(offer), offers=count)
    return pulse_store.proposal(proposal["id"]) or proposal


def _phone(profile: str, home: Path) -> Optional[PhoneStore]:
    """The profile's phone store, or the one another profile on this host
    shares with it (phone_store.store_for), as Pulse read it."""
    path = phone_home(home, profile)
    phone = phone_store_for(path)[0] if path is not None else None
    return phone if phone is not None and phone.exists() else None


# One tap -------------------------------------------------------------------------

def add(pulse_store: store.PulseStore, proposal_id: Any, home: Path, now: float) -> dict[str, Any]:
    """Add on a suggestion's card: approves it, once (a second tap, a retry
    or another device gets "already_added"), then asks the phone for the
    change from the stored fields, always asking there. A change the phone
    store refuses puts the suggestion back, with the reason. For one no phone
    came for, asks again for the same change, or, when the card tapped
    offered another phone (its id says so), takes it back and asks that one:
    the suggestion is that phone's once its change is written, so a stop in
    between leaves every card meaning the phone it names. Its entry."""
    proposal = _open(pulse_store, proposal_id, home, now)
    phone = _written(proposal, home)
    offer = None
    if proposal_id != proposal["id"]:
        offer = proposal["offer"]
        if not offer or offer["id"] != proposal_id:
            raise ProposalError("changed", OUT_OF_DATE)
        proposal = _free_to_move(pulse_store, proposal, phone, home, now)
    elif phone is not None:
        return _ask_again(pulse_store, proposal, phone, home, now)
    # The change's id goes with the approval, before the phone store is asked:
    # asking again for one never written uses that id, and the phone store
    # keeps one change per id.
    change_id = proposal["change_id"] or new_change_id()
    if not pulse_store.swap_proposal(proposal["id"], {"state": proposal["state"], "decided_at": proposal["decided_at"]},
                                     state=APPROVED, change_id=change_id, decided_at=now,
                                     **({} if offer else {"offer": ""})):
        raise ProposalError(_taken(pulse_store, proposal["id"]))
    to = offer or proposal
    path = phone_home(home, proposal["profile"])
    try:
        if path is None:
            raise PhoneError("nothing_shared", "The Hermes profile this suggestion was for is gone")
        change = phone_store_for(path)[0].add_change(proposal["kind"], to["fields"], None, reason=REASON,
                                             session_title=pulse_store.get("home_title") or "Pulse",
                                             device=to["device"], ask=True, change_id=change_id)
    except PhoneError as error:
        pulse_store.swap_proposal(proposal["id"], {"state": APPROVED, "decided_at": now}, state=WAITING,
                                  change_id="", decided_at=None)
        raise ProposalError(error.code, str(error)) from None
    pulse_store.swap_proposal(proposal["id"], {"change_id": change_id}, asked_at=now,
                              **(_theirs(offer) if offer else {}))
    phone_tool.nudge(change, proposal["profile"] or "default")
    return entry(pulse_store.proposal(proposal["id"]), home, now)


def _written(proposal: dict, home: Path) -> Optional[PhoneStore]:
    """The phone store that has an approved suggestion's change, or None
    while there's no such change."""
    phone = _phone(proposal["profile"], home) if proposal["state"] == APPROVED else None
    return phone if phone is not None and phone.change_outcome(proposal["change_id"]) is not None else None


def _ask_again(pulse_store: store.PulseStore, proposal: dict, phone: PhoneStore, home: Path,
               now: float) -> dict[str, Any]:
    """Add again on a change its phone hasn't come for: the same change and
    id, so a phone that was only offline gets it once, and a new push unless
    Not now or the phone got there first. Any offer of another phone is
    looked for afresh the next time nobody comes. A refusal takes the change
    back, unless there's another phone to offer, and the suggestion waits as
    before Add."""
    try:
        checked = phone.check_change(proposal["kind"], proposal["fields"], device=proposal["device"])
    except PhoneError as error:
        proposal = look_elsewhere(pulse_store, proposal, home, now)
        if not proposal["offer"] and phone.withdraw_change(proposal["change_id"], REFUSED_NOTE):
            _taken_back(pulse_store, proposal, REFUSED_NOTE, now)
        raise ProposalError(error.code, str(error)) from None
    if not pulse_store.swap_proposal(proposal["id"], {"state": APPROVED, "decided_at": proposal["decided_at"]},
                                     decided_at=now, offer=""):
        raise ProposalError(_taken(pulse_store, proposal["id"]))
    _nudge_again(phone, proposal, proposal["change_id"], proposal["kind"], checked["summary"], now)
    return entry(pulse_store.proposal(proposal["id"]), home, now)


def _free_to_move(pulse_store: store.PulseStore, proposal: dict, phone: Optional[PhoneStore], home: Path,
                  now: float) -> dict:
    """The suggestion, waiting again so Add can ask the phone its card
    offered, its old change (in ``phone``, if there is one) taken back first:
    "already_added" when the old phone came for it after all. It's checked
    for the new phone before that, so a refusal leaves the old change waiting
    (and the next look offers what's in use)."""
    offer = proposal["offer"]
    store_of = phone or _phone(proposal["profile"], home)
    try:
        if store_of is None:
            raise PhoneError("nothing_shared", "The phone this was for no longer shares with Hermes")
        store_of.check_change(proposal["kind"], offer["fields"], device=offer["device"])
    except PhoneError as error:
        pulse_store.swap_proposal(proposal["id"], {"state": proposal["state"], "change_id": proposal["change_id"]},
                                  offer="")
        raise ProposalError(error.code, str(error)) from None
    if phone is None:
        return proposal
    if not phone.withdraw_change(proposal["change_id"], MOVED_NOTE):
        raise ProposalError("already_added")
    freed = _taken_back(pulse_store, proposal, MOVED_NOTE, now)
    if freed["state"] != WAITING:
        raise ProposalError(_taken(pulse_store, proposal["id"]))
    return freed


def dismiss(pulse_store: store.PulseStore, proposal_id: Any, home: Path, now: float) -> dict[str, Any]:
    """Not now on a suggestion's card: it won't be added, and its card goes.
    A change no phone came for is taken back first, so a phone that turns up
    later doesn't get it; "already_added" when it just did."""
    proposal = _open(pulse_store, proposal_id, home, now)
    phone = _written(proposal, home)
    if phone is not None:
        if not phone.withdraw_change(proposal["change_id"], NOT_NOW_NOTE):
            raise ProposalError("already_added")
        proposal = _taken_back(pulse_store, proposal, NOT_NOW_NOTE, now)
        if proposal["state"] != DISMISSED:
            raise ProposalError(_taken(pulse_store, proposal["id"]))
        return entry(proposal, home, now)
    if not pulse_store.swap_proposal(proposal["id"], {"state": proposal["state"], "decided_at": proposal["decided_at"]},
                                     state=DISMISSED, decided_at=now):
        raise ProposalError(_taken(pulse_store, proposal["id"]))
    pulse_store.dismiss_card(proposal["card_id"], True, now)
    return entry(pulse_store.proposal(proposal["id"]), home, now)


def undo(pulse_store: store.PulseStore, proposal_id: Any, home: Path, now: float) -> dict[str, Any]:
    """Undo on an added suggestion's card: asks the phone to delete what it
    added, never in the auto tier: the app that tapped Undo applies it
    without the phone's own card, as for Add, and another device asks first.
    One Undo at a time: a second tap, a retry or another device gets
    "already_undone" while the delete is on its way or done. One its phone
    never came for is asked for again as the same delete, of the same phone."""
    proposal = pulse_store.proposal(proposal_id)
    if proposal is None:
        raise ProposalError("not_found")
    proposal = finish(pulse_store, proposal, home, now)
    phone = _phone(proposal["profile"], home) if proposal["state"] == APPROVED and proposal["change_id"] else None
    outcome = phone.change_outcome(proposal["change_id"]) if phone is not None else None
    if outcome is None or outcome["state"] not in ("applied", "edited") or not outcome["item_id"]:
        raise ProposalError("not_added")
    # The delete's id is taken before the phone store is asked, as Add's is.
    undo_id = proposal["undo_id"]
    if undo_id:
        undone = phone.change_outcome(undo_id)
        if undone is not None and _undo_stalled(proposal, undone, now):
            return _undo_again(pulse_store, proposal, phone, outcome["item_id"], home, now)
        if (undone is None and (proposal["undo_at"] or 0) >= now - STALE_S) \
                or (undone is not None and undone["state"] in ("pending", "applied")):
            raise ProposalError("already_undone")
        if undone is not None:  # that delete didn't happen: a new one
            undo_id = ""
    undo_id = undo_id or new_change_id()
    was = {"undo_id": proposal["undo_id"], "undo_at": proposal["undo_at"]}
    if not pulse_store.swap_proposal(proposal["id"], was, undo_id=undo_id, undo_at=now):
        raise ProposalError("already_undone")
    event = proposal["kind"] == "add_event"
    try:
        change = phone.add_change("delete_event" if event else "delete_reminder", None,
                                  {"event_id" if event else "reminder_id": outcome["item_id"]}, reason=UNDO_REASON,
                                  session_title=pulse_store.get("home_title") or "Pulse", device=proposal["device"],
                                  ask=True, change_id=undo_id)
    except PhoneError as error:
        pulse_store.swap_proposal(proposal["id"], {"undo_id": undo_id, "undo_at": now}, **was)  # tap again
        raise ProposalError(error.code, str(error)) from None
    phone_tool.nudge(change, proposal["profile"] or "default")
    return entry(pulse_store.proposal(proposal["id"]), home, now)


def _undo_again(pulse_store: store.PulseStore, proposal: dict, phone: PhoneStore, item_id: str, home: Path,
                now: float) -> dict[str, Any]:
    """Undo again on a delete still waiting for its phone: a new push for it,
    unless the phone answered meanwhile."""
    kind, key = ("delete_event", "event_id") if proposal["kind"] == "add_event" else ("delete_reminder", "reminder_id")
    try:
        checked = phone.check_change(kind, None, {key: item_id}, device=proposal["device"])
    except PhoneError as error:
        raise ProposalError(error.code, str(error)) from None
    if not pulse_store.swap_proposal(proposal["id"], {"undo_id": proposal["undo_id"], "undo_at": proposal["undo_at"]},
                                     undo_at=now):
        raise ProposalError("already_undone")
    _nudge_again(phone, proposal, proposal["undo_id"], kind, checked["summary"], now)
    return entry(pulse_store.proposal(proposal["id"]), home, now)


def _nudge_again(phone: PhoneStore, proposal: dict, change_id: str, kind: str, summary: str, now: float) -> None:
    """Another push for a change that still waits, with an id of its own."""
    if (phone.change_outcome(change_id) or {}).get("state") == "pending":
        phone_tool.nudge({"id": change_id, "kind": kind, "auto": False, "summary": summary},
                         proposal["profile"] or "default", again=str(int(now)))


def _open(pulse_store: store.PulseStore, proposal_id: Any, home: Path, now: float) -> dict:
    """The suggestion Add or Not now names, while its card stands and it
    still waits (or its approval's change was never written, or no phone
    came for it)."""
    proposal = _usable(pulse_store, proposal_id, home, now)
    shown = _state(proposal, home, now)[0]
    if shown != WAITING:
        raise ProposalError(EXPIRED if shown == "expired" else _taken(pulse_store, proposal["id"]))
    return proposal


def _usable(pulse_store: store.PulseStore, proposal_id: Any, home: Path, now: float) -> dict:
    """The suggestion a card's button names, while its card stands: by its
    id, or by its offer's (OFFER_IDS). Finished first, if a tap on it stopped
    halfway."""
    known = isinstance(proposal_id, int) and not isinstance(proposal_id, bool) and 0 < proposal_id < 2 ** 53
    proposal = pulse_store.proposal(proposal_id % OFFER_IDS) if known else None
    if proposal is None or proposal["card_id"] is None:
        raise ProposalError("not_found")
    proposal = finish(pulse_store, proposal, home, now)
    card = pulse_store.card(proposal["card_id"])
    if card is None:
        raise ProposalError("not_found")
    if proposal["state"] == WAITING and proposal["expires_at"] <= now:
        pulse_store.expire_proposals(now)
        raise ProposalError(EXPIRED)
    if card["dismissed_at"] is not None and card["rest_until"] is None:
        raise ProposalError(DISMISSED)
    return proposal


def _taken(pulse_store: store.PulseStore, proposal_id: int) -> str:
    """Why a suggestion that moved meanwhile can't move now."""
    proposal = pulse_store.proposal(proposal_id)
    state = proposal["state"] if proposal else ""
    return {APPROVED: "already_added", DISMISSED: DISMISSED, EXPIRED: EXPIRED,
            WAITING: "changed"}.get(state, "not_found")
