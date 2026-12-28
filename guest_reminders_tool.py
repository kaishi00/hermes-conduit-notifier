"""A guest asks their bot to remind them (guest access, stage 5): ``conduit_reminders``.

Only a guest's turn may use it, and only on that guest's own reminders
(guest_reminders): whose turn a call is in is asked fresh, by the lookup the
guest rules use, and one that can't be told apart gets nothing. In the
owner's turns, rooms and scheduled jobs it refuses and names what to use
instead. It's offered only on a host that has a guest.

It needs no ``commands`` switch: a reminder runs nothing on the host. It is
in the toolset room setup already keeps for every shared bot
(``conduit_rooms``), so no bot needs setting up again.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import guest_lane, guest_ledger, guest_records, guest_reminder_times as times, guest_reminders, guest_rules

logger = logging.getLogger("hermes.plugins.conduit_push")

TOOL_NAME = guest_rules.REMINDERS_TOOL
TOOLSET = "conduit_rooms"
ACTIONS = ("create", "list", "update", "pause", "resume", "delete")
REPEATS = {"once": None, "hourly": "hour", "daily": "day", "weekdays": "week", "weekly": "week", "monthly": "month",
           "yearly": "year"}
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

DESCRIPTION = (
    "Set, list, change, pause or delete a guest's reminders. For the guest you're talking to, someone the owner "
    "shared you with, whenever they ask to be reminded of something; it reaches the guest's own "
    "phone or computer and never the owner's. Never use cronjob_manage for that: it belongs to the owner. Times are the guest's local time: if you don't know the "
    "time where they are, call list first, which says it. The result says when it will go and how it reaches them; "
    "tell them both. A reminder is fixed words: nothing is looked up or done when it comes."
)

SCHEMA: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "text": {"type": "string", "maxLength": guest_reminders.MAX_TEXT,
                     "description": "What they'll read when it comes, written to them (\"Time to pick up the kids\")."},
            "at": {"type": "string", "description": "When, or the first time it comes: 2026-12-26T17:00, their local "
                                                    "time, no offset."},
            "in_minutes": {"type": "integer", "minimum": 1, "maximum": 10080,
                           "description": "Instead of at, for \"in 20 minutes\"."},
            "repeat": {"type": "string", "enum": list(REPEATS), "description": "Default once."},
            "every": {"type": "integer", "minimum": 1, "maximum": times.MAX_INTERVAL,
                      "description": "With repeat: every so many (2 with weekly: every other week)."},
            "days": {"type": "array", "items": {"type": "string", "enum": list(DAYS)},
                     "description": "With weekly: which days."},
            "how": {"type": "string", "enum": list(guest_reminders.HOWS),
                    "description": "notification (default), message to also write it in their chat with you, or call "
                                   "to ring their phone or computer and say it aloud when they answer."},
            "id": {"type": "string", "description": "Which one, from list. For update, pause, resume and delete."},
        },
        "required": ["action"],
    },
}

NOT_A_GUEST = ("conduit_reminders only sets reminders for a guest, in that guest's own chat. For the user, use "
               "cronjob_manage, or conduit_calendar for a reminder on their iPhone.")
UNSURE = "Couldn't check whose chat this is just now. Try again in a moment."
_ERRORS = {
    "full": f"They already have {guest_reminders.MAX_PER_GUEST} reminders, the most there can be. Offer to delete one.",
    "gone": "They have no reminder with that id. Call list to see theirs.",
    "going": "That one is going out right now, so its words and how it arrives can't change. Offer to set another.",
    "past": "That time has already passed where they are. Check now and ask them which day they mean.",
    "too_far": f"That's more than {times.MAX_YEARS} years away. Check the year.",
    "bad_time": "at is their local date and time, like 2026-12-26T17:00, with no offset.",
    "two_times": "Give at or in_minutes, not both.",
    "bad_repeat": "repeat, every or days can't be read.",
    "bad_how": "how is notification, message or call.",
    "bad_text": f"text is 1 to {guest_reminders.MAX_TEXT} characters.",
}


def available() -> bool:
    """Offered only on a host with a guest, or an invite waiting for one:
    Hermes keeps this answer for half a minute, and someone who has just
    joined may ask at once."""
    try:
        from hermes_constants import get_hermes_home

        root = guest_ledger.ledger_root(Path(get_hermes_home()))
        if not (root / guest_lane.DIRECTORY / guest_records.FILE_NAME).exists():
            return False
        return guest_records.GuestRecords(root, profile_names=set).has_any()
    except Exception:  # noqa: BLE001 - a list that can't be read: the call itself says so
        return False


def register(ctx: Any, *, whose: Callable[[dict], Any]) -> None:
    """Registers the tool, if this Hermes supports plugin tools. ``whose``
    answers whose turn a call is in, as the guest rules have it."""
    if not hasattr(ctx, "register_tool"):
        return

    def handler(args: Any, session_id: Any = None, task_id: Any = None, turn_id: Any = None, **_: Any) -> str:
        return handle(args, turn=lambda: whose({"session_id": session_id, "task_id": task_id, "turn_id": turn_id}))

    tool = {"name": TOOL_NAME, "toolset": TOOLSET, "schema": SCHEMA, "handler": handler, "check_fn": available}
    try:
        try:
            ctx.register_tool(**tool, description=DESCRIPTION, emoji="⏰")
        except TypeError:
            ctx.register_tool(**tool)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: could not register %s", TOOL_NAME, exc_info=True)


def _say(**fields: Any) -> str:
    return json.dumps(fields, ensure_ascii=False)


def handle(args: Any, *, turn: Callable[[], Any], home: Any = None, clock: Callable[[], float] = time.time) -> str:
    args = args if isinstance(args, dict) else {}
    try:
        found = turn()
        if found is guest_rules.UNKNOWN or found is guest_rules.GONE:
            return _say(error=UNSURE)
        if not isinstance(found, guest_rules.GuestTurn):
            return _say(error=NOT_A_GUEST)
        if home is None:
            from hermes_constants import get_hermes_home

            home = get_hermes_home()
        guest = guest_rules.guest_record(home, found.guest_id)
        if guest is None or not guest.active or found.turn.profile not in guest.live_bots:
            return _say(error=UNSURE)
        store = guest_reminders.Store(guest_ledger.ledger_root(Path(home)), clock=clock)
        return _answer(args, guest, found, store, clock(), home)
    except guest_reminders.ReminderError as exc:
        return _say(error=_ERRORS.get(exc.code, "That reminder couldn't be kept."))
    except Exception as exc:  # noqa: BLE001 - never what was asked: only the error's type is logged
        logger.warning("conduit_push: a guest's reminder call failed (%s)", type(exc).__name__)
        return _say(error="Reminders can't be reached right now. Tell them it wasn't set, and try again in a moment.")


ZONE_UNKNOWN = "Their device hasn't said where it is, so this is the host's time zone. Check the time with them."


def _answer(args: dict, guest: guest_records.Guest, found: guest_rules.GuestTurn, store: guest_reminders.Store,
            now: float, home: Any) -> str:
    action = args.get("action")
    if action not in ACTIONS:
        return _say(error=f"action is one of {', '.join(ACTIONS)}.")
    known = store.zone_for(guest.id, found.turn.id)
    zone = known or host_zone()
    here = {"now": times.words(now, zone), "time_zone": zone}
    if known is None:
        here["time_zone_note"] = ZONE_UNKNOWN
    if action == "list":
        return _say(reminders=[_shown(r) for r in store.of(guest)], **here)
    if action == "delete":
        store.delete(guest, args.get("id"))
        return _say(deleted=True, **here)
    if action in ("pause", "resume"):
        return _say(reminder=_shown(getattr(store, action)(guest, args.get("id"))), **here)
    start, exact = _start(args, zone, now)
    how = args.get("how")
    if action == "create":
        if start is None:
            return _say(error=_ERRORS["bad_time"], **here)
        kept = store.add(guest, found.turn.profile, found.turn.chat_id, text=args.get("text"), start=start, zone=zone,
                         repeat=_repeat(args), how="notification" if how is None else how, exact=exact)
        # A revoke deletes a guest's reminders after it marks them: either it finds this one, or this read sees it.
        if not guest_reminders.granted(guest_rules.guest_record(home, guest.id), kept):
            store.drop(kept.id)
            return _say(error=UNSURE)
    else:
        old = next((r for r in store.of(guest) if r.id == args.get("id")), None)
        kept = store.update(guest, args.get("id"), text=args.get("text"), start=start, zone=zone, how=how, exact=exact,
                            repeat=_changed_repeat(args, old, start) if old is not None else ...)
    return _say(reminder=_shown(kept), reaches_them=_reach(guest, kept, store, home), **here)


def _changed_repeat(args: dict, old: guest_reminders.Reminder, start: Optional[str]) -> Any:
    """The repeat an update leaves: only what it names changes. ``...`` for as it was."""
    if args.get("repeat") is not None:
        return _repeat(args)
    every, days = args.get("every"), args.get("days")
    if every is None and not days:
        # Tuesdays, moved to a Wednesday: Wednesdays. Days they chose stay.
        if start is not None and old.repeat and old.repeat.get("days") == [times.wall(old.start).weekday()]:
            return {"unit": "week", "interval": old.repeat["interval"]}
        return ...
    weekly = old.repeat is not None and old.repeat["unit"] == "week"
    if days:
        return _repeat({"repeat": "weekly", "days": days,
                        "every": every if every is not None else old.repeat["interval"] if weekly else 1})
    if old.repeat is None:
        raise guest_reminders.ReminderError("bad_repeat")
    return {**old.repeat, "interval": every}


def _start(args: dict, zone: str, now: float) -> tuple[Optional[str], Optional[int]]:
    """The wall clock it starts at, and for ``in_minutes`` the instant too: minutes are minutes, also on the
    night the clocks change."""
    minutes = args.get("in_minutes")
    if args.get("at") is not None:
        if minutes is not None:
            raise guest_reminders.ReminderError("two_times")
        return args["at"], None
    if minutes is None:
        return None, None
    if type(minutes) is not int or not 1 <= minutes <= 10080:
        raise guest_reminders.ReminderError("bad_time")
    # Rounded up to the minute: "in a minute" is never already past.
    exact = -(-(int(now) + minutes * 60) // 60) * 60
    return times.local(exact, zone).strftime("%Y-%m-%dT%H:%M"), exact


def _repeat(args: dict) -> Optional[dict]:
    name = args.get("repeat") or ("weekly" if args.get("days") else "once")
    if name == "once" and args.get("every") not in (None, 1):
        raise guest_reminders.ReminderError("bad_repeat")  # every two of what?
    if name not in REPEATS:
        raise guest_reminders.ReminderError("bad_repeat")
    unit = REPEATS[name]
    if unit is None:
        return None
    repeat: dict = {"unit": unit, "interval": 1 if args.get("every") is None else args["every"]}
    if name == "weekdays":
        repeat["days"] = [0, 1, 2, 3, 4]
    elif unit == "week" and args.get("days"):
        days = args["days"]
        if not isinstance(days, list) or not all(day in DAYS for day in days):
            raise guest_reminders.ReminderError("bad_repeat")
        repeat["days"] = [DAYS.index(day) for day in days]
    return repeat


def _shown(r: guest_reminders.Reminder) -> dict:
    shown: dict = {"id": r.id, "text": r.text, "how": r.how}
    if r.paused:
        shown["paused"] = True
    elif r.next_at is not None:
        shown["next"] = times.words(r.next_at, r.zone)
    if r.repeat:
        shown["repeats"] = {"every": r.repeat["interval"], "unit": r.repeat["unit"],
                            **({"days": [DAYS[day] for day in r.repeat["days"]]} if "days" in r.repeat else {})}
    return shown


def _reach(guest: guest_records.Guest, r: guest_reminders.Reminder, store: guest_reminders.Store, home: Any) -> str:
    """How it gets to them as things are now, for the bot to tell them."""
    push = any(isinstance(d.push, dict) and d.push.get("e2e") for d in guest.devices)
    app = any(d.id in store.shows_on(guest.id) for d in guest.devices)
    chat = guest_ledger.Ledger(guest_ledger.ledger_root(Path(home))).chat(r.chat)
    here = chat is not None and chat.started_by == guest.id
    turn_on = "on an iPhone or iPad they can turn notifications on in Conduit's Settings, Notifications."
    ways = []
    if push:
        ways.append("A notification on their phone")
    elif app:
        ways.append("In their Conduit app when it's open")
    if guest_reminders.can_post() and (r.how == "message" or here and not ways):
        ways.append("a message in this chat" if here else "a message in a chat of their own with you, not this one")
    if not ways:
        return "Nothing on their side can show it yet. They need Conduit's newest version, and " + turn_on
    if r.how == "call":
        return _rings(guest, store, ways, turn_on)
    said = ", and ".join(ways)
    return f"{said[0].upper()}{said[1:]}." + ("" if push else f" For a notification too, {turn_on}")


def _rings(guest: guest_records.Guest, store: guest_reminders.Store, ways: list[str], turn_on: str) -> str:
    """How a reminder that calls gets to them: never more than their apps can do now."""
    can = store.rings_on(guest)
    if not can:
        return (f"It can't ring yet: they need Conduit's newest version, opened once. Until then: {ways[0]}.")
    if any(d.id in can and isinstance(d.push, dict) and d.push.get("e2e") for d in guest.devices):
        return ("It rings on their devices for up to a minute, with Answer and Decline, and says it aloud once they "
                "answer. On an iPhone it's a ringing notification, so Silent mode silences it. Not answered, it stays "
                "there to read.")
    # Another phone of theirs may have notifications on: not one that rings.
    return f"It rings while Conduit is open on their device, and says it aloud once they answer. To ring when it's closed, {turn_on}"


def host_zone() -> str:
    try:
        from hermes_time import get_timezone_name

        name = times.zone_name(get_timezone_name())
        if name:
            return name
    except Exception:  # noqa: BLE001 - an older Hermes, or none set
        pass
    try:
        return times.zone_name(str(Path("/etc/localtime").resolve()).split("zoneinfo/", 1)[1]) or "UTC"
    except (OSError, IndexError):
        return "UTC"
