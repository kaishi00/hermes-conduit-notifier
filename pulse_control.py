"""Pulse as data, for Conduit's Settings > Pulse page and the CLI alike:
its state, the settings a tester changes, and the backfill's steps. Nothing
here prints; a step Pulse won't take raises Refused with a code that each
caller words its own way."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from . import pulse, pulse_candidates, pulse_delivery, pulse_followup, pulse_hermes, pulse_learning, pulse_memory
from . import pulse_ahead, pulse_claims, pulse_hours, pulse_places, pulse_proposals, pulse_push, pulse_quiet, pulse_spots
from . import pulse_host as host
from . import pulse_access, pulse_prefs
from . import pulse_report
from . import pulse_due, pulse_picks, pulse_background

RECENT = 5
ITEMS = 200
MAX_DAYS = 365


class Refused(Exception):
    """A step Pulse won't take now. ``code`` says why:

    - ``reading``: a backfill is already reading (``from``).
    - ``paused``: an unfinished backfill carries on first (``from``).
    - ``already_read``: memory has read back ``days`` already.
    - ``memory_off``: memory is off.
    - ``pulse_off``: Pulse is off.
    - ``no_home_chat``: Pulse has no home chat (``problem``).
    - ``unreadable``: Hermes's chats couldn't be read (``error``).
    - ``not_running`` / ``nothing_to_cancel``: no backfill to stop or cancel.
    - ``changed``: the backfill, or the list of profiles a setting picks
      one from, changed meanwhile; try again.
    - ``invalid``: a setting's value isn't one Pulse takes (``field``).
    - A suggestion's (pulse_proposals.ProposalError): ``already_added``,
      ``dismissed``, ``expired``, ``not_found``, ``changed``, ``not_added``,
      ``already_undone``, or the phone store's code with its ``note``.
    """

    def __init__(self, code: str, **data: Any) -> None:
        super().__init__(code)
        self.code = code
        self.data = data


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def days_value(value: Any) -> Optional[int]:
    """A backfill's days, 1 to 365, or None."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_DAYS else None


def stored_days(pulse_store: Any) -> int:
    return days_value(pulse_store.get("memory_backfill_days")) or pulse.store.DEFAULTS["memory_backfill_days"]


def daily_tokens(pulse_store: Any) -> int:
    cap = pulse_store.get("memory_daily_tokens")
    return int(cap) if _number(cap) and cap > 0 else pulse.store.DEFAULTS["memory_daily_tokens"]


def _backfills(pulse_store: Any) -> tuple[Any, Optional[dict], Optional[dict]]:
    """The stored value, the backfill if it has a window, and that one if it's reading."""
    stored = pulse_store.get("memory_backfill")
    backfill = stored if pulse_memory.has_window(stored) else None
    return stored, backfill, backfill if backfill and backfill.get("active") else None


def backfill_state(pulse_store: Any) -> dict[str, Any]:
    """{"state": none|reading|paused|done|cancelled, "from", "to", "days",
    "narrow", "unreadable"}; "narrow" when a finished one didn't read a
    profile memory reads now: it read this profile only, or left that one
    out."""
    _, backfill, _ = _backfills(pulse_store)
    if backfill is None:
        return {"state": "none"}
    state = ("cancelled" if backfill.get("cancelled") else "done" if backfill.get("done")
             else "reading" if backfill.get("active") else "paused")
    stalled = pulse_store.get("memory_backfill_unreadable")
    return {"state": state, "from": backfill["from"], "to": backfill["to"],
            "days": days_value(backfill.get("days")),
            "narrow": bool(backfill.get("done")) and not pulse_memory.covers_scope(pulse_store, backfill),
            "unreadable": [str(name) for name in stalled] if state == "reading" and isinstance(stalled, list) else []}


def backfill_stop(pulse_store: Any) -> None:
    _, _, active = _backfills(pulse_store)
    if not active:
        raise Refused("not_running")
    if not pulse_store.swap("memory_backfill", active, {**active, "active": False}):
        raise Refused("changed")


def backfill_cancel(pulse_store: Any) -> None:
    """Drops an unfinished backfill. What it read stays; memory counts as
    read back only to where it began."""
    _, backfill, _ = _backfills(pulse_store)
    if not backfill or backfill.get("done"):
        raise Refused("nothing_to_cancel")
    if not pulse_store.swap("memory_backfill", backfill, {"from": backfill["to"], "to": backfill["to"],
                                                         "active": False, "done": True, "cancelled": True,
                                                         "scope": pulse_memory.scope(pulse_store, backfill),
                                                         "left_out": pulse_memory.leaves_out(pulse_store, backfill)}):
        raise Refused("changed")
    pulse_store.clear_backfill_marks()
    pulse_store.set("memory_backfill_unreadable", [])


def _window(pulse_store: Any, home: Path, days: int, now: float, *, starting: bool) -> tuple[tuple[float, float], Any]:
    """The window ``days`` reads and the home chat, or Refused."""
    _, backfill, active = _backfills(pulse_store)
    if active:
        raise Refused("reading", **{"from": active["from"]})
    if not starting and backfill and not backfill.get("done"):
        raise Refused("paused", **{"from": backfill["from"]})
    if starting and not pulse_store.get("memory"):
        raise Refused("memory_off")
    since = pulse_store.get("memory_since")
    if starting and not _number(since):
        # Memory hasn't run yet: set where live reading starts first (unless its first run
        # just did), so the window ends exactly there.
        pulse_store.swap("memory_since", since, now)
    window = pulse_memory.backfill_window(pulse_store, days, now)
    if window is None:
        raise Refused("already_read", days=days)
    chat, problem = pulse.home_chat(pulse_store, Path(home), looks_elsewhere=True)
    if chat is None:
        raise Refused("no_home_chat", problem=problem)
    return window, chat


def backfill_estimate(pulse_store: Any, home: Path, days: Optional[int] = None,
                      now: Optional[float] = None) -> dict[str, Any]:
    """What reading back ``days`` (else the last asked) would cost:
    {"days", "from", "to", "chats", "chars", "chunks", "tokens",
    "daily_tokens", "days_needed", "unreadable"}. Remembers the days, so a
    start without them reads what was shown."""
    now = time.time() if now is None else now
    days = days_value(days) or stored_days(pulse_store)
    window, chat = _window(pulse_store, home, days, now, starting=False)
    try:
        cost = pulse_memory.estimate(pulse.memory_sources(pulse_store, Path(home), chat.chat_id), window)
    except pulse_hermes.HermesUnreadable as error:
        raise Refused("unreadable", error=type(error).__name__)
    pulse_store.set("memory_backfill_days", days)
    cap = daily_tokens(pulse_store)
    return {"days": days, "from": window[0], "to": window[1], "chats": cost["chats"], "chars": cost["chars"],
            "chunks": cost["chunks"], "tokens": cost["tokens"], "daily_tokens": cap,
            "days_needed": -(-cost["tokens"] // cap), "unreadable": list(cost["unreadable"])}


def backfill_start(pulse_store: Any, home: Path, days: Optional[int] = None,
                   now: Optional[float] = None) -> dict[str, Any]:
    """Starts (or carries on) reading back ``days`` (else the last asked):
    {"from", "to", "days", "resumed"}."""
    now = time.time() if now is None else now
    asked = days_value(days)
    days = asked or stored_days(pulse_store)
    stored, backfill, _ = _backfills(pulse_store)
    window, _ = _window(pulse_store, home, days, now, starting=True)
    resuming = isinstance(backfill, dict) and not backfill.get("done") \
        and (backfill.get("from"), backfill.get("to")) == window
    if resuming:
        days = days_value(backfill.get("days")) or days
    if not pulse_store.swap("memory_backfill", stored, {"from": window[0], "to": window[1], "days": days,
                                                       "active": True, "done": False, "started_at": now,
                                                       "scope": pulse_memory.scope(pulse_store,
                                                                                   backfill if resuming else None),
                                                       "left_out": pulse_memory.leaves_out(
                                                           pulse_store, backfill if resuming else None)}):
        raise Refused("changed")
    if not resuming:  # older windows' marks count as none; drop them
        pulse_store.clear_backfill_marks(keep_window=window[0])
    if asked:  # a later estimate or start without days reads the same
        pulse_store.set("memory_backfill_days", asked)
    pulse_store.set("memory_requested", True)
    return {"from": window[0], "to": window[1], "days": days, "resumed": resuming}


# The most profiles left out by name, and a name's length (pulse_report.profile_homes clips them to it).
EXCLUDED_LIMIT = 64
PROFILE_NAME_LIMIT = 40

SETTINGS = ("enabled", "memory", "followups", "daily_report", "report_profiles", "excluded_profiles",
            "exclude_profile", "include_profile", "report_times",
            "time_zone",
            "brief_time", "model", "nudge", "memory_daily_tokens", "followup_daily_tokens", "note",
            "quiet_days", "quiet_until", "night", "look_ahead", "inbox_deadlines", "look_first", "where",
            "private_pushes", "spots")
# What a daily token budget may be set to.
MIN_DAILY_TOKENS = 10_000
MAX_DAILY_TOKENS = 5_000_000
# How long the user's note to Pulse may be: a few paragraphs, and a bounded
# share of every prompt it goes into.
NOTE_LIMIT = 1_500


def _toggled(excluded: list[str], field: str, name: str) -> list[str]:
    """``excluded`` with ``name`` left out ("exclude_profile") or read again."""
    kept = [each for each in excluded if each != name]
    return kept + [name] if field == "exclude_profile" else kept


def _encodes(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def update(pulse_store: Any, body: Any, home: Any = None) -> None:
    """Applies the settings in ``body`` (any of SETTINGS). Every value is
    checked before any is written, so a bad one changes nothing; any other
    key is refused too. Values: booleans for "enabled", "memory", "followups", "daily_report", "look_ahead"
    (the daily look ahead, pulse_ahead), "inbox_deadlines" (memory keeps
    deadlines from the Shortcuts inbox, pulse_memory.read_inbox),
    "look_first" (Pulse's turns may look things up, pulse_tools), "where"
    (Pulse reads where the user is, pulse_places), "private_pushes" (Hide
    private reminders on the Lock Screen, pulse_push) and "spots" (the
    phone watches shops for what waits for one, pulse_spots); "all" or "this"
    for "report_profiles"; a list of at most EXCLUDED_LIMIT profile names
    for "excluded_profiles", the other profiles "all" leaves out (the whole
    list; a name kept for a profile that isn't there now stays, when
    ``home`` can tell); one profile name for "exclude_profile" or
    "include_profile", which leaves it out or reads it again and keeps the
    rest of the stored list as it is, so a pick from a page read before
    another device changed the list drops nothing (hermes-conduit issue
    3269); a list of "HH:MM" for "report_times"; an IANA
    name, or "" for the phone's, for "time_zone"; {"provider", "model"} for
    "model" (the model Pulse's turns run on), or null for the chat's own;
    "gentle", "balanced" or "eager" for "nudge"; a whole number of tokens,
    MIN_DAILY_TOKENS to MAX_DAILY_TOKENS, for "memory_daily_tokens" and
    "followup_daily_tokens" (null for follow-ups: the nudge level's); a
    string of at most NOTE_LIMIT characters for "note", what the user asked
    of Pulse in their own words ("" clears it); a list of weekdays (Monday
    0 to Sunday 6) for "quiet_days", when Pulse keeps to itself; null,
    "today", a day (YYYY-MM-DD) or epoch seconds for "quiet_until", when a
    quiet spell ends, in the user's time zone (``home`` finds it); two
    "HH:MM" (from, to) for "night", when nothing pushes (pulse_hours), or
    [] for none."""
    if not isinstance(body, dict):
        raise Refused("invalid", field="")
    for field in body:
        if field not in SETTINGS:
            raise Refused("invalid", field=str(field)[:64])
    changes: dict[str, Any] = {}
    for field in ("enabled", "memory", "followups", "daily_report", "look_ahead", "inbox_deadlines", "look_first",
                  "where", "private_pushes", "spots"):
        if field in body:
            if not isinstance(body[field], bool):
                raise Refused("invalid", field=field)
            changes[field] = body[field]
    if "report_profiles" in body:
        if body["report_profiles"] not in ("all", "this"):
            raise Refused("invalid", field="report_profiles")
        changes["report_profiles"] = body["report_profiles"]
    if "excluded_profiles" in body:
        names = body["excluded_profiles"]
        if not isinstance(names, list) or len(names) > EXCLUDED_LIMIT or not all(
                isinstance(name, str) and name and len(name) <= PROFILE_NAME_LIMIT and _encodes(name)
                for name in names):
            raise Refused("invalid", field="excluded_profiles")
        # The app sends the profiles it listed. A name left out earlier whose
        # profile isn't there now (a folder moved away, a disk not mounted)
        # stays left out for when it's back.
        there = {name for name, _ in pulse.report.profile_homes(Path(home))} if home is not None else None
        gone = [name for name in pulse_store.excluded_profiles() if there is not None and name not in there]
        kept = list(dict.fromkeys(names + gone))
        if len(kept) > EXCLUDED_LIMIT:  # never a kept name dropped quietly
            raise Refused("invalid", field="excluded_profiles")
        changes["report_excluded"] = kept
    toggle: tuple[str, str] | None = None  # (field, name): one name in or out
    for field in ("exclude_profile", "include_profile"):
        if field not in body:
            continue
        name = body[field]
        if "excluded_profiles" in body or toggle is not None or not (
                isinstance(name, str) and name and len(name) <= PROFILE_NAME_LIMIT and _encodes(name)):
            raise Refused("invalid", field=field)
        toggle = (field, name)
    if "report_times" in body:
        times = body["report_times"]
        parsed = pulse.report.parse_times(",".join(times)) if isinstance(times, list) and 0 < len(times) <= 12 \
            and all(isinstance(value, str) and len(value) <= 5 for value in times) else None
        if parsed is None:
            raise Refused("invalid", field="report_times")
        changes["report_time"] = parsed
    if "brief_time" in body:
        value = body["brief_time"]
        parsed = pulse.report.parse_times(value) if isinstance(value, str) and len(value) <= 5 else None
        if parsed is None or "," in parsed:
            raise Refused("invalid", field="brief_time")
        changes["brief_time"] = parsed
    if "time_zone" in body:
        zone = body["time_zone"]
        if not isinstance(zone, str) or len(zone) > 64 or (zone and not pulse.report.known_zone(zone)):
            raise Refused("invalid", field="time_zone")
        changes["time_zone"] = zone
    if "model" in body:
        changes[pulse.MODEL] = _model(body["model"])
    if "nudge" in body:
        if not isinstance(body["nudge"], str) or body["nudge"] not in pulse_learning.NUDGES:
            raise Refused("invalid", field="nudge")
        changes["nudge"] = body["nudge"]
    for field in ("memory_daily_tokens", "followup_daily_tokens"):
        if field in body:
            value = body[field]
            if value is None and field == "followup_daily_tokens":
                changes[field] = None
            elif isinstance(value, int) and not isinstance(value, bool) \
                    and MIN_DAILY_TOKENS <= value <= MAX_DAILY_TOKENS:
                changes[field] = value
            else:
                raise Refused("invalid", field=field)
    if "note" in body:
        value = body["note"].strip() if isinstance(body["note"], str) else None
        # Prose only: no control characters but line breaks and tabs, and
        # nothing UTF-8 can't carry (an unpaired surrogate from JSON).
        if value is None or len(value) > NOTE_LIMIT or any(ord(ch) < 32 and ch not in "\n\t" for ch in value) \
                or not _encodes(value):
            raise Refused("invalid", field="note")
        changes["note"] = value
    if "quiet_days" in body:
        value = body["quiet_days"]
        if not isinstance(value, list) or len(value) > len(pulse_quiet.DAYS) or any(
                isinstance(day, bool) or not isinstance(day, int) or not 0 <= day < len(pulse_quiet.DAYS)
                for day in value):
            raise Refused("invalid", field="quiet_days")
        changes["quiet_days"] = sorted(set(value))
    if "quiet_until" in body:
        changes["quiet_until"] = _quiet_until(pulse_store, body["quiet_until"], home)
    if "night" in body:
        night = pulse_hours.parse_night(body["night"])
        if night is None:
            raise Refused("invalid", field="night")
        changes[pulse_hours.SETTING] = night
    if toggle is not None:
        # Changed against the list as it is when written, so two devices
        # picking at once both keep their pick. First, so a refusal here
        # leaves the request's other settings unwritten too.
        for _ in range(8):
            raw = pulse_store.get("report_excluded")
            value = _toggled(pulse_store.excluded_profiles(), *toggle)
            if len(value) > EXCLUDED_LIMIT:
                raise Refused("invalid", field=toggle[0])
            if pulse_store.swap("report_excluded", raw, value):
                break
        else:
            # Lost to other writers every time: the pick is never dropped without a word.
            raise Refused("changed")
    for key, value in changes.items():
        pulse_store.set(key, value)
    if changes.get("inbox_deadlines") is False:
        pulse_memory.stop_inbox(pulse_store)  # off forgets what it kept from the inbox
    if changes.get("where") is False or changes.get("enabled") is False:
        # Off keeps nothing of where the user was: no tick runs to prune it.
        pulse_store.clear_moments()
    if changes.get("spots") is False:
        pulse_store.clear_spot_entries()  # off forgets the shops come near
    if changes.get("enabled") is False:
        pulse_claims.stop(pulse_store)  # the ledger stops recording


def _quiet_until(pulse_store: Any, value: Any, home: Any) -> Optional[float]:
    """When a quiet spell ends: None clears it; "today" is the end of
    today, or the spell already set when that ends later (Quiet for today
    never shortens a vacation); a day (YYYY-MM-DD) is its start; a number
    is epoch seconds. In the user's zone, ahead of now by at most
    pulse_quiet.MAX_AHEAD_S."""
    if value is None:
        return None
    now = time.time()
    zone = pulse.report_zone(pulse_store, Path(home) if home else Path("."), now)
    if value == "today":
        end = pulse_quiet.next_midnight(zone, now)
        current = pulse_quiet.until(pulse_store)
        return current if current is not None and current > end else end
    if isinstance(value, str):
        at = pulse_quiet.day_start(zone, value)
    else:
        at = pulse_quiet.seconds(value)
    if at is None or not now < at <= now + pulse_quiet.MAX_AHEAD_S:
        raise Refused("invalid", field="quiet_until")
    return at


def _model(value: Any) -> Optional[dict[str, str]]:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"provider", "model"}:
        raise Refused("invalid", field="model")
    name, provider = value.get("model"), value.get("provider", "")
    if not isinstance(name, str) or not isinstance(provider, str) or not name.strip() \
            or len(name) > 200 or len(provider) > 100 or not host.plain_flag_value(name) \
            or (provider and not host.plain_flag_value(provider)):
        raise Refused("invalid", field="model")
    return {"provider": provider, "model": name}


def request_report(pulse_store: Any) -> None:
    if not pulse_store.get("enabled"):
        raise Refused("pulse_off")
    pulse_store.set("report_requested", True)


def forget(pulse_store: Any, item_id: Any) -> bool:
    if not isinstance(item_id, int) or isinstance(item_id, bool) or item_id < 1:
        raise Refused("invalid", field="id")
    return pulse_store.close_item(item_id, status="cancelled", closed_by="user")


def items(pulse_store: Any, kind: str = "", home: Any = None) -> list[dict[str, Any]]:
    """Open memory items, most recently mentioned first. A fact about a date
    that comes back every year has its month and day in ``every_year``
    ("MM-DD", or "YYYY-MM-DD" with the year it began) and what it is in
    ``occasion`` (pulse_dates); "" for the rest. A deadline memory kept from
    the Shortcuts inbox has ``from_inbox`` true, ``sender`` (who its event
    is from) and ``logged_at`` (when it was logged), and no chat. A
    commitment or promise said for a place has ``place``: {"words" as said,
    "on" ("arrive" or "leave"), "saved": the name of the saved place they
    match on the location ``home`` reads, or null for none}; null for the
    rest."""
    if kind and kind not in pulse_memory.ALL_KINDS:
        raise Refused("invalid", field="kind")
    found = pulse_store.open_items(kind, limit=ITEMS)
    saved = pulse_places.saved(pulse_places.view(Path(home) if home is not None else None)) \
        if any(pulse_followup.waits_for_place(item) for item in found) else []
    return [{"id": item["id"], "kind": item["kind"], "text": item["text"], "evidence": item["evidence"],
             "explicit": bool(item["explicit"]), "due": item["due"], "due_at": item["due_at"],
             "mentioned_at": item["mentioned_at"], "profile": item["profile"], "chat_id": item["chat_id"],
             "every_year": item["every_year"], "occasion": item["occasion"],
             "from_inbox": bool(item["from_inbox"]), "sender": item["sender"], "asked": item.get("asked") or "",
             "logged_at": item["valid_from"] if item["from_inbox"] else None,
             "place": {"words": item["place_words"], "on": item["place_on"] or "arrive",
                       "saved": pulse_places.place_for(item["place_words"], saved)}
             if pulse_followup.waits_for_place(item) else None}
            for item in found]


def ask(pulse_store: Any, home: Any, what: Any, when: Any = None, at: Any = None) -> dict[str, Any]:
    """Something the user asks Pulse to bring up later, from the Pulse
    screen (pulse_asks.add): {"id", "text", "due", "due_at", "at"}. ``when``
    is in Pulse's zone; ``at`` (epoch seconds) is a moment, over ``when``; Refused ``invalid`` (``field``), ``past``,
    ``too_far``, ``pulse_off`` or ``reminders_off``."""
    from . import pulse_asks

    try:
        item = pulse_asks.add(pulse_store, Path(home), what=what, when=when if at is None else at,
                              source=pulse_asks.SCREEN)
    except pulse_asks.Refused as refused:
        raise Refused(refused.code, **refused.data) from None
    return {key: item[key] for key in ("id", "text", "due", "due_at", "at")}


def followups(pulse_store: Any, limit: int = ITEMS) -> list[dict[str, Any]]:
    """Promises Pulse checks on, most recently decided first: the journal."""
    out = []
    for row in pulse_store.followups(limit):
        item = pulse_store.item(row["item_id"])
        out.append({"id": row["item_id"], "text": item["text"] if item else "", "evidence": item["evidence"] if item else "",
                    "profile": item["profile"] if item else "", "chat_id": item["chat_id"] if item else "",
                    "message_id": item["message_id"] if item else None,
                    "decision": row["decision"] or "waiting", "why": row["why"], "news": row["news"],
                    "checks": row["checks"], "next_check_at": row["next_check_at"], "updated_at": row["updated_at"]})
    return out


def _card_events(home: Path, cards: list[dict]) -> dict[str, dict]:
    """The phone's calendar entries the cards are about, by id, for their
    Join links; {} when the phone shares no calendar."""
    ids = [event_id for event_id in (pulse_picks.calendar_event_id(card.get("subject")) for card in cards) if event_id]
    if not ids:
        return {}
    try:
        from .phone_store import store_for as phone_store_for
        phone = phone_store_for(home)[0]
        if not phone.exists():
            return {}
        with phone.reader("events") as opened:
            if opened is None:
                return {}
            db, device = opened
            return phone.events_by_id(db, device["id"], ids)
    except Exception:  # noqa: BLE001 — the screen goes without Join
        return {}


def _do_it_elsewhere(home: Optional[Path], cards: list[dict], chat: Any, workers: dict,
                     now: float) -> dict[tuple[str, str], str]:
    """The cards' chats Do it goes past by default (pulse_followup.do_it_elsewhere),
    never Pulse's own chat (in the main profile) or a Kanban task's worker."""
    if home is None:
        return {}
    skip = list(workers) + ([("", chat.chat_id)] if chat else [])
    return pulse_followup.do_it_elsewhere(Path(home), cards, now=now, skip=skip)


def _do_it_route(like: dict, chat: Any, workers: dict) -> dict[str, str]:
    """Where a Do it that got its card done went (pulse_store.routes_that_worked),
    as the feed's "do_it_like": a Bot Chat the app named ("bot", with its
    profile), a new chat ("new": one opened in place of the card's chat, or
    for a card from no chat, Pulse's own or a Kanban worker's), or the
    card's own chat ("own")."""
    if like["chat_id"]:
        return {"route": "bot", "profile": like["chat_profile"]}
    own = (like["own_profile"], like["own_chat"])
    no_chat = not own[1] or (chat is not None and own == ("", chat.chat_id)) or own in workers
    return {"route": "new" if like["new_chat"] or no_chat else "own", "profile": ""}


def _do_it_likes(pulse_store: Any, home: Optional[Path], cards: list[dict], chat: Any, workers: dict,
                 elsewhere: dict[tuple[str, str], str], now: float) -> dict[int, dict[str, str]]:
    """The cards' "do_it_like", by card id: where Do it went the last time
    it got a card of the same kind (pulse_learning.lesson_kind) done, within
    DO_IT_LIKE_S; a card's own Do it is no lesson for itself, and "own" is
    left out for a card from a scheduled job's run (``elsewhere``), which
    takes no messages."""
    worked = pulse_store.routes_that_worked([pulse_learning.lesson_kind(card) for card in cards], now - DO_IT_LIKE_S)
    if not worked:
        return {}
    # A worked card can be older than the cards shown: its chat may be a worker's too.
    more = [{"profile": like["own_profile"], "chat_id": like["own_chat"]} for like in worked.values()
            if like["own_chat"] and (like["own_profile"], like["own_chat"]) not in workers]
    if home is not None and more:
        workers = {**workers, **pulse_followup.worker_tasks(Path(home), more)}
    out: dict[int, dict[str, str]] = {}
    for card in cards:
        like = worked.get(pulse_learning.lesson_kind(card))
        if like is not None and like["card_id"] != card["id"]:
            route = _do_it_route(like, chat, workers)
            own = (card.get("profile") or "", card.get("chat_id") or "")
            if route["route"] != "own" or elsewhere.get(own) != pulse_followup.CRON:
                out[card["id"]] = route
    return out


# How far back Do it's last route that got a card of a kind done is offered
# first for that kind ("do_it_like").
DO_IT_LIKE_S = 60 * 86400.0


def feed(pulse_store: Any, home: Optional[Path] = None, limit: int = pulse_learning.CARDS,
         proposals: bool = False, looks: bool = False) -> dict[str, Any]:
    """The Pulse screen: what Pulse brought the user, newest first, how many
    are unseen, each kind's loudness, and the Pulse chat's id ("" when
    there's none), which Conduit keeps behind the screen. ``proposals``:
    the app shows suggestion cards (pulse_proposals), each with its
    "proposal"; an app that doesn't ask gets none, nor counts them. A card
    from a Kanban task's worker has "kanban_task", the task's id ("" when
    unknown): the app shows the task, and Do it starts a new chat. A card
    whose chat Do it goes past by default has "do_it_elsewhere" ("gateway"
    for a messaging platform's chat, "idle" for one quiet for three days,
    "cron" for a scheduled job's run): the app opens a new chat, or Settings
    > Pulse's Bot Chat, in its place, and a long press can still pick the
    card's own chat (issue 3827), but not a job's run, which takes no
    messages (hermes-conduit issue 5522).
    A card of a kind Do it got done lately has "do_it_like": {"route":
    "bot", "new" or "own", "profile": the bot's profile for "bot"}, where
    Do it went the last time it got one done (pulse_store.routes_that_worked,
    within DO_IT_LIKE_S), for the app to offer first.
    ``looks``: the app draws each card from its pick (pulse_picks): every
    card gets "look" (shape, facts, actions, line and detail; "plain" for
    one from before picks), "card_ref" (its permanent "pc_<id>") and
    "subject"; an app that doesn't ask gets the cards as before. A morning
    brief's look whose lines name remembered items (facts' today_items and
    open_items) has facts' "line_marks": each named item's state by its id
    (pulse_learning.brief_line_states), for its lines' Done and Not now."""
    # Pulse off: no chat stands behind the screen, whatever is titled Pulse.
    on = home is not None and pulse_store.get("enabled")
    chat = pulse.home_chat(pulse_store, Path(home))[0] if on else None
    without = () if proposals else (pulse_proposals.PROPOSAL,)
    cards = pulse_store.cards(limit, without=without)
    marks = pulse_store.done_marks([card["id"] for card in cards])
    acts = pulse_store.acted_at([card["id"] for card in cards])
    now = time.time()
    zone = pulse.report_zone(pulse_store, Path(home) if home is not None else Path("."), now)
    # A card from a Kanban task's worker names the task (pulse_followup.worker_tasks).
    workers = pulse_followup.worker_tasks(Path(home), cards) if home is not None else {}
    events = _card_events(Path(home), cards) if looks and home is not None else {}
    # A card whose chat is a messaging platform's, has gone quiet or is a
    # scheduled job's run: Do it opens a new chat by default (issue 3827),
    # the chat itself one pick away unless it's a job's run (issue 5522).
    elsewhere = _do_it_elsewhere(home, cards, chat, workers, now)
    # Where Do it last got a card of the same kind done: the app offers it first.
    likes = _do_it_likes(pulse_store, home, cards, chat, workers, elsewhere, now)
    line_states = pulse_learning.brief_line_states(pulse_store, cards) if looks else {}
    entries = []
    for card in cards:
        entry = pulse_learning.card_entry(card, marks.get(card["id"]), acts.get(card["id"]))
        entry["news"] = pulse_learning.shown_news(pulse_store, card)  # a week-old ask names what it's about
        task = workers.get((card.get("profile") or "", card.get("chat_id") or ""))
        if task is not None:
            entry["kanban_task"] = task
        reason = elsewhere.get((card.get("profile") or "", card.get("chat_id") or ""))
        if reason:
            entry["do_it_elsewhere"] = reason
        if card["id"] in likes:
            entry["do_it_like"] = likes[card["id"]]
        proposal = pulse_store.proposal(card.get("proposal")) if card["kind"] == pulse_proposals.PROPOSAL else None
        if proposal is not None and home is not None:
            proposal = pulse_proposals.finish(pulse_store, proposal, Path(home), now)
            proposal = pulse_proposals.look_elsewhere(pulse_store, proposal, Path(home), now)
        if proposal is not None:
            entry["proposal"] = pulse_proposals.entry(proposal, Path(home) if home is not None else Path("."), now)
        if looks:
            shown = pulse_picks.look(card)
            event_id = pulse_picks.calendar_event_id(card.get("subject"))
            if event_id:
                shown = pulse_picks.calendar_look(shown, events.get(event_id))
            if card["id"] in line_states and isinstance(shown.get("facts"), dict):
                shown = {**shown, "facts": {**shown["facts"], "line_marks": line_states[card["id"]]}}
            entry.update(look=shown, card_ref=pulse_picks.card_id_text(card["id"]),
                         subject=card.get("subject") or "", updated_at=card.get("updated_at"))
            if on and (spec := pulse_background.offer(entry, pulse_proposals.profile_name(Path(home)))):
                entry["background"] = spec
        entries.append(entry)
    return {"cards": entries,
            "unseen": pulse_store.unseen_cards(without=without),
            # How many are urgent or due (pulse_due), for the app icon's number.
            "due": len(pulse_due.due_cards(pulse_store, zone, now, cards=cards)), "levels": pulse_learning.levels(pulse_store),
            "home_chat_id": chat.chat_id if chat else "",
            # The profile Pulse runs in, whose chats it reads: Conduit makes,
            # hides and opens Pulse's chat there (issue 1681).
            "profile": pulse_proposals.profile_name(Path(home)) if home is not None else "default",
            # The screen says when Pulse is quiet (pulse_quiet) and until when.
            "quiet_now": pulse_quiet.why(pulse_store, zone, now),
            "quiet_ends_at": pulse_quiet.ends_at(pulse_store, zone, now),
            # Its turns failing in a row (pulse.turn_trouble), for a banner
            # on the Pulse screen: the line, or "" while they get through.
            "trouble": ((pulse.turn_trouble(pulse_store, zone) or {}).get("line", "") if on else ""),
            # What Pulse lost sight of (pulse_access): a shared source that
            # stopped syncing, which the apps word in a banner of their own.
            "lost_access": pulse_access.lost(pulse_store, home, now) if on else [],
            # The night (pulse_hours): Not now's "later today" ends when it starts,
            # and at night it's just before the morning brief.
            "night": pulse_hours.night_text(pulse_store),
            "night_now": pulse_hours.is_night(pulse_store, zone, now),
            "brief_time": pulse.report.clock_text(pulse_store.get("brief_time") or pulse.brief.DEFAULT_TIME)}


def see(pulse_store: Any, ids: Any, now: Optional[float] = None, proposals: Any = False) -> int:
    """Marks cards seen: a list of ids, or for None every card the app's feed
    shows, so suggestion cards only with ``proposals``, as `feed`."""
    if ids is not None and not (isinstance(ids, list) and len(ids) <= 500 and all(
            isinstance(value, int) and not isinstance(value, bool) for value in ids)):
        raise Refused("invalid", field="ids")
    if not isinstance(proposals, bool):
        raise Refused("invalid", field="proposals")
    return pulse_store.see_cards(ids, time.time() if now is None else now,
                                 without=() if proposals else (pulse_proposals.PROPOSAL,))


def _learning(action: Any) -> Any:
    try:
        return action()
    except pulse_learning.Invalid as error:
        raise Refused("invalid", field=error.field) from None


def add_proposal(pulse_store: Any, proposal_id: Any, home: Any, now: Optional[float] = None) -> dict[str, Any]:
    """Add on a suggestion's card (pulse_proposals.add): the suggestion as
    the feed shows it, with the phone change's "change_id". Refused with
    "already_added" for a second tap, "dismissed", "expired" or
    "not_found", or the phone store's code and its "note"."""
    return _proposal(lambda: pulse_proposals.add(pulse_store, proposal_id, Path(home),
                                                 time.time() if now is None else now))


def dismiss_proposal(pulse_store: Any, proposal_id: Any, home: Any, now: Optional[float] = None) -> dict[str, Any]:
    """Not now on a suggestion's card: it won't be added, and the card goes.
    Refused with "already_added" once Add was tapped, "dismissed" for a
    second tap, "expired" or "not_found"."""
    return _proposal(lambda: pulse_proposals.dismiss(pulse_store, proposal_id, Path(home),
                                                     time.time() if now is None else now))


def undo_proposal(pulse_store: Any, proposal_id: Any, home: Any, now: Optional[float] = None) -> dict[str, Any]:
    """Undo on an added suggestion's card: asks the phone to delete it, once.
    Refused with "not_added" when there's nothing on the phone to delete,
    "already_undone" while a delete is on its way or done, or the phone
    store's code and its "note"."""
    return _proposal(lambda: pulse_proposals.undo(pulse_store, proposal_id, Path(home),
                                                  time.time() if now is None else now))


def _proposal(action: Any) -> dict[str, Any]:
    try:
        return action()
    except pulse_proposals.ProposalError as error:
        raise Refused(error.code, **({"note": error.note} if error.note else {})) from None


def rate(pulse_store: Any, card_id: Any, rating: Any, reason: Any = "", now: Optional[float] = None,
         home: Any = None) -> list[dict]:
    """Rates a card; the lessons it made, as `learned` lists them. Refused
    while Pulse is off, as setting a level is: a rating can move one.
    "Wrong time" swipes the card away until a better time
    (pulse_followup.wrong_time_rest) in the user's time zone (``home``
    gives it: pulse.report_zone)."""
    if not pulse_store.get("enabled"):
        raise Refused("pulse_off")
    now = time.time() if now is None else now
    zone = pulse.report_zone(pulse_store, Path(home) if home else Path("."), now)
    rest_until = pulse_followup.wrong_time_rest(pulse_store, zone, now) if reason == pulse_learning.WRONG_TIME \
        else None
    made = _learning(lambda: pulse_learning.rate(pulse_store, card_id, rating, reason, now=now, zone=zone,
                                                 rest_until=rest_until))
    return [pulse_learning.lesson_entry(lesson) for lesson in made if lesson]


def done(pulse_store: Any, card_id: Any, is_done: Any = True, now: Optional[float] = None) -> bool:
    """Marks a follow-up or report item card done (a promise behind it
    closes, no rating), or Undo with False; whether it changed."""
    return _learning(lambda: pulse_learning.done(pulse_store, card_id, is_done,
                                                 now=time.time() if now is None else now))


def dismiss(pulse_store: Any, card_id: Any, dismissed: Any = True, now: Optional[float] = None,
            until: Any = None, home: Any = None) -> bool:
    """Swipes a card away ("Not now", nothing learned) for half an hour,
    until later today, tomorrow or next week (``until``, pulse_followup.RESTS: it comes back
    as new then) or for good, or puts it back with False; whether it
    changed. ``home`` gives the user's time zone (pulse.report_zone)."""
    now = time.time() if now is None else now
    rest_until = None
    if until is not None and dismissed is True:
        if not isinstance(until, str) or until not in pulse_followup.RESTS:
            raise Refused("invalid", field="until")
        if not isinstance(card_id, int) or isinstance(card_id, bool) or pulse_store.card(card_id) is None:
            raise Refused("invalid", field="card")  # before the zone is read for a card that isn't there
        zone = pulse.report_zone(pulse_store, Path(home) if home else Path("."), now)
        rest_until = pulse_followup.rest_time(until, now, zone, pulse_store)
    return _learning(lambda: pulse_learning.dismiss(pulse_store, card_id, dismissed, now=now, rest_until=rest_until))


def brief_line(pulse_store: Any, card_id: Any, item_id: Any, mark: Any, now: Optional[float] = None) -> bool:
    """Done ("done") or Not now ("rest") on a morning brief's line about a
    remembered item, or Undo (None); whether it changed
    (pulse_learning.mark_brief_line)."""
    return _learning(lambda: pulse_learning.mark_brief_line(pulse_store, card_id, item_id, mark,
                                                            now=time.time() if now is None else now))


def acted(pulse_store: Any, card_id: Any, now: Optional[float] = None, chat: Any = None,
          new_chat: Any = False) -> bool:
    """Do it on a follow-up or report item card: Pulse reads the chat Do it
    opened once it has answered and marks the card done if it got done;
    whether a check was booked. ``chat``: {"profile", "id"} of the chat Do
    it used when it isn't the card's own (a bot's Bot Chat), when the app
    names one. ``new_chat``: true when Do it opened a new chat in place of
    the card's own chat (issue 3827), which the check finds by its subject."""
    return _learning(lambda: pulse_followup.act(pulse_store, card_id, now=time.time() if now is None else now,
                                                chat=pulse_followup.act_chat(chat), new_chat=new_chat is True))


def learned(pulse_store: Any, home: Optional[Path] = None, now: Optional[float] = None) -> dict[str, Any]:
    """What ratings taught Pulse, newest first, each kind's loudness, and
    what learning holds about each thing it has votes for, strongest first
    (pulse_prefs' Learned.preferences), a chat's with its profile, id and
    title, as What Pulse left out names it (``_chat_title``). A reset
    lesson about a chat carries the same. Then each kind whose habits hold
    its pushes (``habit_entries``), with no votes or effect: its quiet parts,
    the ones the user acts in and the counts behind them."""
    now = time.time() if now is None else now
    found = pulse_store.learned(now).preferences()
    for entry in found:
        if entry["scope"] == "place":
            entry.update(_chat_of(pulse_store, home, entry["value"]))
    zone = pulse.report_zone(pulse_store, Path(home), now) if home else pulse_report.zone_for(pulse_store.get("time_zone"))
    found += habit_entries(pulse_store, zone, now)
    lessons = [_reset_entry(pulse_store, home, lesson) for lesson in pulse_learning.learned(pulse_store)]
    return {"lessons": lessons, "levels": pulse_learning.levels(pulse_store), "preferences": found}


def habit_entries(pulse_store: Any, zone: Any, now: float) -> list[dict]:
    """Each kind whose habits hold its pushes (pulse_learning.quiet_parts),
    for What Pulse learned: {"scope": "habit", "value": kind, "quiet": the
    parts its pushes wait past, "acts_in": the parts the user acts on them
    in, "parts": {part: {"acted", "pushes"}}}, by kind. An app from before
    habits (no `pulse_habits` capability) skips the scope."""
    out = []
    for kind, parts in sorted(pulse_learning.habits(pulse_store, zone, now).items()):
        quiet = pulse_learning.quiet_parts(pulse_store, kind, zone, now, parts)
        if not quiet:
            continue
        acts = sorted((part for part, (done, total) in parts.items()
                       if total >= pulse_prefs.HABIT_MIN and done >= pulse_prefs.HABIT_ACTS * total),
                      key=pulse_hours.PARTS.index)
        out.append({"scope": pulse_prefs.HABIT, "value": kind, "quiet": sorted(quiet, key=pulse_hours.PARTS.index),
                    "acts_in": acts, "parts": {part: {"acted": done, "pushes": total}
                                               for part, (done, total) in sorted(parts.items())}})
    return out


def _reset_entry(pulse_store: Any, home: Optional[Path], lesson: dict) -> dict:
    """A lesson as `learned` lists it: a reset about a chat with the chat's
    profile, id and title, and its text naming the chat."""
    if lesson["what"] == pulse_learning.RESET and lesson["kind"] == "place" and lesson["value"].startswith("chat:"):
        lesson.update(_chat_of(pulse_store, home, lesson["value"]))
        lesson["text"] = pulse_learning.describe(lesson)
    return lesson


def _chat_of(pulse_store: Any, home: Optional[Path], place: str) -> dict[str, str]:
    """A chat place's profile, id and title (pulse_prefs.place); {} for
    another place, or one that names no chat."""
    parts = place.split(":", 2)
    if parts[0] != "chat" or len(parts) != 3:
        return {}
    _, profile, chat_id = parts
    return {"profile": profile, "chat_id": chat_id,
            "chat_title": _chat_title(pulse_store, home, profile, chat_id) if chat_id else ""}


def reset(pulse_store: Any, scope: Any, value: Any = "", now: Optional[float] = None,
          home: Optional[Path] = None) -> dict:
    """Forgets what learning holds about one thing, or everything
    (pulse_learning.reset); the lesson, which Undo takes back. Refused
    while Pulse is off, as a rating is."""
    if not pulse_store.get("enabled"):
        raise Refused("pulse_off")
    lesson = _learning(lambda: pulse_learning.reset(pulse_store, scope, value, time.time() if now is None else now))
    return _reset_entry(pulse_store, home, pulse_learning.lesson_entry(lesson))


# What Pulse left out: the journal's candidates from the last LEFT_OUT_S
# (or its latest report's, when that's older) that didn't come up, at most
# LEFT_OUT of them, those learning or the user's own rules kept out first.
LEFT_OUT_S = 86400.0
LEFT_OUT = 100
# The journal rows read for it, newest first: far more than a day's lists
# hold, so the order above is kept whatever ``limit`` cuts.
LEFT_OUT_ROWS = 5000
# What left a candidate out (an entry's "from").
REPORT, LOOK_AHEAD = "report", "look_ahead"
LEFT_OUT_ORDER = (pulse_candidates.QUIETED, pulse_candidates.MUTED, pulse_candidates.OFF,
                  pulse_candidates.OVER_LIMIT, pulse_candidates.SKIPPED, pulse_candidates.NOT_PICKED,
                  pulse_candidates.RESTING, pulse_candidates.UNANSWERED)


def _on_the_way(pulse_store: Any) -> str:
    """The report run whose picks are on their way to the Pulse screen, its
    list made and its report ready or sent, not refused: what it picked has
    come up already, though its cards haven't landed. What a run that was
    dropped or refused picked never came up. "" for none."""
    run = pulse_store.get(pulse.REPORT_RUN)
    run = run if isinstance(run, dict) else {}
    going = run.get("state") in (pulse.RUN_READY, pulse.RUN_SENT) and not run.get("refused")
    return str(run.get("id") or "") if going else ""


def _left_out_since(pulse_store: Any, now: float) -> float:
    """Where What Pulse left out starts: the last day, or the latest report
    when that's older."""
    latest = pulse_store.latest_candidate_at()
    return min(now - LEFT_OUT_S, latest) if latest is not None else now - LEFT_OUT_S


def left_out(pulse_store: Any, home: Optional[Path] = None, now: Optional[float] = None,
             limit: int = LEFT_OUT) -> list[dict[str, Any]]:
    """What the latest reports and look aheads (pulse_ahead) considered and
    left out, and why, for What Pulse left out, each saying which of the two
    (``from``): each thing once (a remembered item, or the same text, by its
    newest decision), not one that came up in that run or later, learning's
    and the user's rules' first, then the rest, newest and most valued first
    within each. One brought up (``bring_up``) says which card it became,
    whichever run's candidate was brought up, however long ago."""
    seen: set[Any] = set()
    out = []
    for row in pulse_store.left_out(_left_out_since(pulse_store, time.time() if now is None else now), LEFT_OUT_ROWS,
                                    _on_the_way(pulse_store)):
        # One report can know a thing as a remembered item and another as
        # words alone, and an item's words can change: it is one thing.
        if row["thing"] in seen or row["later"] or not row["text"]:
            continue
        seen.add(row["thing"])
        out.append({"id": row["id"], "created_at": row["created_at"], "kind": row["kind"], "text": row["text"],
                    "why": row["why"], "decision": row["decision"], "skip": row["skip"], "value": row["value"],
                    "learned": pulse_learning.factor_entry(row["factor"]), "origin": row["origin"],
                    "source": row["source"], "area": row["area"], "profile": row["profile"] or "",
                    "chat_id": row["chat_id"] or "", "chat_title": "", "item_id": row["item_id"],
                    "due_at": row["due_at"], "card_id": row["card_id"],
                    # Which part of Pulse left it out: a report, or the daily look ahead.
                    "from": LOOK_AHEAD if str(row["run_id"]).startswith(pulse_ahead.RUN_PREFIX) else REPORT})
    order = {decision: n for n, decision in enumerate(LEFT_OUT_ORDER)}
    out.sort(key=lambda entry: (order.get(entry["decision"], len(order)), -entry["created_at"],
                                -(entry["value"] or 0), entry["id"]))
    out = out[:limit]
    # Titles only for what's listed: each can be a read of Hermes's chats.
    titles: dict[tuple[str, str], str] = {}
    for entry in out:
        chat = (entry["profile"], entry["chat_id"])
        if chat[1] and chat not in titles:
            titles[chat] = _chat_title(pulse_store, home, *chat)
        entry["chat_title"] = titles.get(chat, "")
    return out


def _chat_title(pulse_store: Any, home: Optional[Path], profile: str, chat_id: str) -> str:
    """A chat's title as What Pulse learned names it, the one its newest
    card gave it, or as Hermes has it for a chat no card came from yet."""
    return pulse_store.card_chat_title(profile, chat_id) or (
        pulse_followup.chat_title(Path(home), {"profile": profile, "chat_id": chat_id}) if home is not None else "")


def bring_up(pulse_store: Any, candidate_id: Any, home: Optional[Path] = None,
             now: Optional[float] = None) -> dict[str, Any]:
    """Makes a card on the Pulse screen of something a report left out
    (``left_out``), as a report card: its thumbs, Do it and Done teach Pulse
    about things like it. The card it already became, if it or another
    candidate about the same thing did. Refused while Pulse is off, and for
    a candidate whose thing came up or the journal no longer has."""
    if not pulse_store.get("enabled"):
        raise Refused("pulse_off")
    if not isinstance(candidate_id, int) or isinstance(candidate_id, bool):
        raise Refused("invalid", field="id")
    found = pulse_store.candidate(candidate_id)
    if found is None or found["decision"] == pulse_candidates.SURFACED or not found["text"]:
        raise Refused("invalid", field="id")
    now = time.time() if now is None else now
    row = pulse_learning.left_out_card(
        pulse_store, found, kinds=pulse_report.KINDS, now=now,
        item_chat_title=lambda item: _chat_title(pulse_store, home, item["profile"], item["chat_id"]))
    card_id = pulse_store.bring_up(candidate_id, row, _left_out_since(pulse_store, now), _on_the_way(pulse_store))
    card = pulse_store.card(card_id) if card_id is not None else None
    if card is None:
        raise Refused("invalid", field="id")
    entry = pulse_learning.card_entry(card, pulse_store.done_marks([card["id"]]).get(card["id"]),
                                      pulse_store.acted_at([card["id"]]).get(card["id"]))
    # As the feed lists it: a card from a Kanban task's worker names the task,
    # one whose chat Do it goes past says so (issue 3827), and one of a kind
    # Do it got done lately says where.
    key = (card.get("profile") or "", card.get("chat_id") or "")
    workers = pulse_followup.worker_tasks(Path(home), [card]) if home is not None else {}
    task = workers.get(key)
    if task is not None:
        entry["kanban_task"] = task
    chat = pulse.home_chat(pulse_store, Path(home))[0] if home is not None else None
    elsewhere = _do_it_elsewhere(home, [card], chat, workers, now)
    reason = elsewhere.get(key)
    if reason:
        entry["do_it_elsewhere"] = reason
    like = _do_it_likes(pulse_store, home, [card], chat, workers, elsewhere, now).get(card["id"])
    if like is not None:
        entry["do_it_like"] = like
    return entry


def undo(pulse_store: Any, lesson_id: Any, now: Optional[float] = None) -> bool:
    return _learning(lambda: pulse_learning.undo(pulse_store, lesson_id, time.time() if now is None else now))


def set_level(pulse_store: Any, kind: Any, level: Any, now: Optional[float] = None) -> Optional[dict]:
    if not pulse_store.get("enabled"):
        raise Refused("pulse_off")
    lesson = _learning(lambda: pulse_learning.set_level(pulse_store, kind, level,
                                                        time.time() if now is None else now))
    return pulse_learning.lesson_entry(lesson) if lesson else None


def state(pulse_store: Any, home: Path, now: Optional[float] = None) -> dict[str, Any]:
    """Everything Settings > Pulse shows, as data. Times are epoch seconds."""
    now = time.time() if now is None else now
    chat, problem = pulse.home_chat(pulse_store, Path(home), looks_elsewhere=True)
    ticked = pulse_store.get("last_tick_at")
    running = pulse.recently_ticked(ticked, now)
    lease = pulse_store.get(pulse_delivery.store.LEADER)
    zone = pulse.report_zone(pulse_store, Path(home), now)
    trouble = pulse.turn_trouble(pulse_store, zone) if pulse_store.get("enabled") else None
    usage = pulse_store.get("memory_usage")
    usage = usage if isinstance(usage, dict) else {}
    day = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
    used, _ = pulse._spent_today(pulse_store, "memory", day)
    follow_used, follow_cap = pulse._spent_today(pulse_store, "followup", day)
    profiles = pulse_store.get("report_profiles")
    others = [name for name, _ in pulse.report.profile_homes(Path(home))]
    left_out = set(pulse_store.excluded_profiles())
    follow_usage = pulse_store.get("followup_usage")
    follow_usage = follow_usage if isinstance(follow_usage, dict) else {}
    return {
        "enabled": bool(pulse_store.get("enabled")),
        "running": bool(running),
        "stale_build": bool(running and pulse.lease_on_older_build(lease)),
        # Why this dashboard can't run it, as Settings says it (notifier#513).
        "host_problem": "" if running else pulse.host_problem(),
        "home_chat": {"id": chat.chat_id, "title": chat.title, "pinned": bool(chat.pinned)} if chat else None,
        # Its turns failing in a row (pulse.turn_trouble) is said here too, so
        # every Settings > Pulse that shows the chat's problem shows it.
        "home_problem": "\n".join(part for part in (problem, (trouble or {}).get("line", "")) if part),
        "turn_trouble": trouble,
        "home_title": pulse_store.get("home_title") or "Pulse",
        # The profile Pulse runs in: Set up Pulse makes the chat there (issue 1681).
        "profile": pulse_proposals.profile_name(Path(home)),
        "model": pulse.turn_model(pulse_store),
        # What "Default" runs on: the model Pulse's own chat is set to; None, Hermes's main model.
        "default_model": pulse.chat_model(Path(home), chat.chat_id) if chat else None,
        "checks": pulse_store.counts(pulse.PROBE),
        "recent": [{"at": row["created_at"], "kind": row["kind"], "state": row["state"],
                    "detail": row.get("detail") or ""} for row in pulse_store.recent(RECENT)],
        "daily_report": bool(pulse_store.get("daily_report")),
        "report_times": [f"{hour:02d}:{minute:02d}"
                         for hour, minute in pulse.report.report_times(pulse_store.get("report_time"))],
        "time_zone": str(zone),
        "time_zone_set": pulse_store.get("time_zone") or "",
        "next_report_at": pulse.report.next_time(now, zone, pulse_store.get("report_time"))
        if pulse_store.get("daily_report") else None,
        "report_profiles": "all" if profiles == "all" else "this",
        # The other profiles it reads, and the ones left out by name that
        # are there now (issue 3241); a plugin without the second can't leave any out.
        "other_profiles": [name for name in others if name not in left_out] if profiles == "all" else [],
        "excluded_profiles": [name for name in others if name in left_out],
        "memory": bool(pulse_store.get("memory")),
        "memory_counts": pulse_store.item_counts(),
        "followups": bool(pulse_store.get("followups")),
        # Follow-ups run with memory, which finds the promises: off without it.
        "followups_active": bool(pulse_store.get("enabled") and pulse_store.get("followups")
                                 and pulse_store.get("memory")),
        "followup_counts": pulse_store.followup_counts(),
        # The daily look ahead (pulse_ahead): runs with memory, like follow-ups.
        "look_ahead": pulse_ahead.enabled(pulse_store),
        # Deadlines from the Shortcuts inbox (pulse_memory.read_inbox): read with memory too.
        "inbox_deadlines": pulse_memory.inbox_on(pulse_store),
        # Whether Pulse's turns may look things up first (pulse_tools).
        "look_first": pulse.looks_first(pulse_store),
        # Where you are (pulse_places), and whether the phone shares its
        # location in the background, which it needs.
        "where": pulse_places.on(pulse_store),
        "where_ready": pulse_places.background(pulse_places.view(Path(home)), now),
        # Hide private reminders on the Lock Screen (pulse_push).
        "private_pushes": pulse_push.hides_private(pulse_store),
        # Walking past (pulse_spots): with Where you are, the phone watches shops.
        "spots": pulse_spots.on(pulse_store),
        "followup_usage": {key: int(follow_usage.get(key, 0) or 0) for key in ("checks", "tokens", "failed")},
        "followup_daily_tokens": follow_cap,
        "followup_tokens_today": follow_used,
        # Whether the budget was set, or comes with the nudge level.
        "followup_daily_tokens_set": _number(pulse_store.get("followup_daily_tokens")),
        "nudge": pulse_learning.nudge(pulse_store),
        "note": pulse.report.note(pulse_store),
        "levels": pulse_learning.levels(pulse_store),
        "unseen_cards": pulse_store.unseen_cards(),
        "brief_time": pulse.report.clock_text(pulse_store.get("brief_time") or pulse.brief.DEFAULT_TIME),
        # Quiet times (pulse_quiet): the weekdays, the spell set, and whether it's quiet now and until when.
        "quiet_days": pulse_quiet.days(pulse_store),
        "quiet_until": pulse_quiet.until(pulse_store),
        "quiet_now": pulse_quiet.why(pulse_store, zone, now),
        "quiet_ends_at": pulse_quiet.ends_at(pulse_store, zone, now),
        # The night (pulse_hours): ["22:00", "07:00"], or [] for none; and whether it's night now.
        "night": pulse_hours.night_text(pulse_store),
        "night_now": pulse_hours.is_night(pulse_store, zone, now),
        "held_cards": pulse_store.held_count(),
        "memory_chunks": int(usage.get("chunks", 0) or 0),
        "memory_tokens": int(usage.get("tokens", 0) or 0),
        "daily_tokens": daily_tokens(pulse_store),
        "tokens_today": used,
        "backfill": backfill_state(pulse_store),
        "backfill_days": stored_days(pulse_store),
        "ratings": {kind: {"yes": yes, "no": no} for kind, (yes, no) in pulse.rating_counts(pulse_store).items()},
    }
