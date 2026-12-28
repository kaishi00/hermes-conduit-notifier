"""Something the user asks Pulse to bring up later (notifier issue 1274).

Pulse finds on its own what the user forgot to follow up on; this is the
other way round, the user knowing already: "@pulse bring this up Friday",
said in any chat (typed or spoken: the ``conduit_pulse_add`` tool), or
written on the Pulse screen (POST /pulse/asks, Conduit's +).

It's kept as an open commitment memory said outright, marked ``asked``,
with its follow-up check due at the time the user gave (pulse_followup):
that check reads the chat it came from and tells it unless it was done or
called off meanwhile, never waits, and never waits for one of the day's
reminder slots. The reminder then goes out as any Pulse reminder does: a
turn in the Pulse chat, its push and its card. With no time given, it comes
at REMIND_HOUR the next day. Settings > Pulse > What Pulse remembers lists
it, and Forget there takes it back.

Pulse is one per host, in the root Hermes home; a chat in another profile
asks there, the item naming that profile so its check reads that chat.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("hermes.plugins.conduit_push")

TOOL_NAME = "conduit_pulse_add"
TOOLSET = "conduit"
TEXT_LIMIT = 300
EVIDENCE_LIMIT = 300
# Further out than this is a calendar entry, not something to come back to.
MAX_AHEAD_S = 366 * 86400.0
CHAT, SCREEN = "chat", "screen"

DESCRIPTION = (
    "Add something to Pulse for the user to come back to later. Pulse brings it up as a reminder (its card on "
    "the Pulse screen and a push) at the time asked, unless this chat shows it done or called off by then. Use "
    "it when the user addresses Pulse: types @pulse, or says \"Pulse, bring this up Friday\", \"remind me in "
    "Pulse tomorrow to call Sam\", \"have Pulse come back to this next week\". Not for Hermes's scheduled jobs, "
    "or the phone's Reminders or calendar, unless the user asks for those. Pass what to bring up in the user's "
    "own words, short, and when: the time they gave, in their time zone. Leave when out when they gave none: "
    "it comes the next morning. Tell the user when it will come, as the result says."
)

SCHEMA: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "what": {"type": "string",
                     "description": f"What to bring up, in the user's own words, at most {TEXT_LIMIT} characters: "
                                    "\"Call Sam about the contract\"."},
            "when": {"type": "string",
                     "description": "When to bring it up, in the user's time zone: \"YYYY-MM-DD\" for a day (it "
                                    "comes that morning) or \"YYYY-MM-DDTHH:MM\" for a time. Leave out when the "
                                    "user gave none."},
        },
        "required": ["what"],
    },
}


class Refused(Exception):
    """Pulse won't take it: ``code`` is ``invalid`` (``field``), ``past``,
    ``too_far``, ``pulse_off`` or ``reminders_off`` (memory or follow-ups,
    which bring it up, are off)."""

    def __init__(self, code: str, **data: Any) -> None:
        super().__init__(code)
        self.code = code
        self.data = data


def pulse_home(home: Optional[Path] = None) -> tuple[Path, str]:
    """Where Pulse is (the root Hermes home) and the profile ``home`` is
    there: "" for the root itself, else its name."""
    from .room_identity import root_home

    home = Path(home) if home is not None else _hermes_home()
    root = root_home(home)
    try:
        same = home.resolve() == root.resolve()
    except OSError:
        same = home == root
    return root, "" if same else home.name


def _hermes_home() -> Path:
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home())


def due_for(when: Any, *, now: float, zone: Any) -> tuple[str, float, float]:
    """``when`` as an item keeps it: (due as given, due_at, when its check
    comes). A day is that day's midnight in ``zone`` and comes at
    REMIND_HOUR; a time comes then; epoch seconds are that moment. None
    or "" is tomorrow at REMIND_HOUR."""
    from . import pulse_followup as followup

    local = datetime.fromtimestamp(now, zone)
    if isinstance(when, (int, float)) and not isinstance(when, bool):
        # A moment (the Pulse screen's picker, epoch seconds): that time in ``zone``.
        try:
            when = datetime.fromtimestamp(float(when), zone).strftime("%Y-%m-%dT%H:%M")
        except (OverflowError, OSError, ValueError):
            raise Refused("invalid", field="when") from None
    if when is None or (isinstance(when, str) and not when.strip()):
        day = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        due = day.strftime("%Y-%m-%d")
    else:
        if not isinstance(when, str):
            raise Refused("invalid", field="when")
        due = when.strip().replace(" ", "T")[:16]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2})?", due):
            raise Refused("invalid", field="when")
        try:
            day = datetime.strptime(due, "%Y-%m-%dT%H:%M" if "T" in due else "%Y-%m-%d").replace(tzinfo=zone)
        except ValueError:
            raise Refused("invalid", field="when") from None
    due_at = day.timestamp()
    check_at = due_at if "T" in due else followup.remind_on(due_at, zone)
    if "T" in due and check_at < now - 60.0 or "T" not in due and day.date() < local.date():
        raise Refused("past")
    if check_at - now > MAX_AHEAD_S:
        raise Refused("too_far")
    return due, due_at, max(check_at, now)


def add(pulse_store: Any, home: Path, *, what: Any, when: Any = None, source: str = SCREEN, chat_id: str = "",
        profile: str = "", message_id: int = 0, evidence: str = "", now: Optional[float] = None,
        zone: Any = None) -> dict[str, Any]:
    """Keeps it and answers {"id", "text", "due", "due_at", "at"}: ``at``
    is when it comes. ``chat_id`` (in ``profile``) and ``message_id`` are
    where the user asked, ``evidence`` their words; none for the screen."""
    from . import pulse, pulse_followup as followup

    text = re.sub(r"\s+", " ", what).strip() if isinstance(what, str) else ""
    if not text or len(text) > TEXT_LIMIT:
        raise Refused("invalid", field="what")
    if not pulse_store.get("enabled"):
        raise Refused("pulse_off")
    if not pulse_store.get("memory") or not pulse_store.get("followups"):
        raise Refused("reminders_off")
    now = time.time() if now is None else now
    zone = pulse.report_zone(pulse_store, home, now) if zone is None else zone
    due, due_at, at = due_for(when, now=now, zone=zone)
    said = followup._clip(evidence, EVIDENCE_LIMIT) if evidence else ""
    item_id = pulse_store.add_asked_item({
        "profile": profile, "chat_id": chat_id, "message_id": int(message_id or 0), "kind": followup.COMMITMENT,
        "text": text, "evidence": said or text, "due": due, "due_at": due_at, "mentioned_at": now,
        "asked": source}, next_check_at=at, now=now)
    if at - now <= 2 * pulse.TICK_S:
        pulse.wake()  # due before the loop would look again
    return {"id": item_id, "text": text, "due": due, "due_at": due_at, "at": at,
            "at_local": datetime.fromtimestamp(at, zone).strftime("%A %d %B, %H:%M")}


# The tool ------------------------------------------------------------------------


def available() -> bool:
    """Shown to the model only while Pulse is on for this host: with it off the tool only refuses
    (notifier#1476). An "@pulse" the user types still reaches Pulse's answer (pulse_tag). Off only
    when the read says so (or there's no store, or a store that isn't a database or was never set up);
    a read that fails for now (the store busy past its timeout) counts as on, so the offer and pulse_tag's note agree, and the tool's own answer says what
    happened."""
    try:
        from . import pulse_store as store

        root, _profile = pulse_home()
        return store.enabled_read_only(root / store.DB_NAME)
    except Exception:  # noqa: BLE001
        logger.debug("conduit_push: couldn't read whether Pulse is on", exc_info=True)
        return True


def register(ctx: Any, *, is_child: Callable[[Any], bool]) -> None:
    """Registers the tool, if this Hermes supports plugin tools."""
    if not hasattr(ctx, "register_tool"):
        return

    def handler(args: Any, session_id: Any = None, **_: Any) -> str:
        return handle(args, session_id=session_id, is_child=is_child)

    tool = {"name": TOOL_NAME, "toolset": TOOLSET, "schema": SCHEMA, "handler": handler, "check_fn": available}
    try:
        try:
            ctx.register_tool(**tool, description=SCHEMA["description"], emoji="💓")
        except TypeError:
            ctx.register_tool(**tool)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: could not register %s", TOOL_NAME, exc_info=True)


def _answer(**fields: Any) -> str:
    return json.dumps(fields, ensure_ascii=False)


_NOTES = {
    "past": "That time has passed. Ask the user when they meant.",
    "too_far": "That's more than a year away: offer a calendar event or a reminder on their phone instead.",
    "pulse_off": "Pulse is off. Tell the user they can turn it on in Conduit's Settings > Pulse.",
    "reminders_off": ("Pulse's memory or follow-ups are off, and they bring this up. Tell the user they can turn "
                      "them on in Conduit's Settings > Pulse."),
}


def _asked_row(home: Path, chat_id: str) -> tuple[int, str]:
    """The user's newest line in the chat (its row id and words), which
    asked: (0, "") when it can't be read."""
    from . import pulse_hermes as hermes

    try:
        row = hermes.user_row_before(home, chat_id=chat_id, before_id=2 ** 62, max_chars=EVIDENCE_LIMIT)
    except hermes.HermesUnreadable:
        return 0, ""
    return (int(row["id"]), row["content"] or "") if row is not None else (0, "")


def handle(args: Any, *, session_id: Any = None, is_child: Callable[[Any], bool] = lambda _: False,
           home: Optional[Path] = None, now: Optional[float] = None, zone: Any = None) -> str:
    from . import pulse, pulse_tag

    session = session_id.strip() if isinstance(session_id, str) else ""
    try:
        args = args if isinstance(args, dict) else {}
        if session and is_child(session):
            return _answer(ok=False, error="subagent",
                           note="Only the main conversation can add to Pulse. Report back instead.")
        here = Path(home) if home is not None else _hermes_home()
        root, profile = pulse_home(here)
        message_id, said = _asked_row(here, session) if session else (0, "")
        item = add(pulse.open_store(root), root, what=args.get("what"), when=args.get("when"), source=CHAT,
                   chat_id=session, profile=profile, message_id=message_id, evidence=said, now=now, zone=zone)
        # The reply's line says it was taken and when it comes (pulse_tag).
        pulse_tag.added(session, item)
        return _answer(ok=True, id=item["id"], comes_at=item["at_local"],
                       note=(f"Added to Pulse: it comes up {item['at_local']}, unless this chat shows it done "
                             "by then. Tell the user when in a few words. They can take it back in Settings > "
                             "Pulse > What Pulse remembers."))
    except Refused as refused:
        pulse_tag.refused(session, refused.code)
        if refused.code == "invalid":
            field = refused.data.get("field")
            note = (f"what is the thing to bring up, 1 to {TEXT_LIMIT} characters." if field == "what"
                    else "when is \"YYYY-MM-DD\" or \"YYYY-MM-DDTHH:MM\" in the user's time zone, or left out.")
            return _answer(ok=False, error="invalid", field=field, note=note)
        return _answer(ok=False, error=refused.code, note=_NOTES.get(refused.code, "Tell the user it wasn't added."))
    except Exception:  # noqa: BLE001 — a tool must never raise
        logger.warning("conduit_pulse_add failed", exc_info=True)
        pulse_tag.refused(session, "unavailable")
        return _answer(ok=False, error="unavailable", note="Pulse couldn't add it. Tell the user.")
