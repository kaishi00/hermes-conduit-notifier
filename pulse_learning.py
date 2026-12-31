"""What the user's ratings and reasons change (designs/pulse-learning.md).

Everything Pulse brings the user becomes a card (Conduit's Pulse screen
lists them). What the user does with a card changes what Pulse does, in
code, not as a hint to a model:

- A thumbs up or down, Do it and Done are signals (pulse_store's signals):
  pulse_prefs learns from them which kinds, chats and timings are worth
  bringing up and how loudly, slowly and fading, and the report's router
  and the follow-ups use what it learned.
- Each kind has a level on the loudness ladder: ``push`` (a push),
  ``screen`` (a card in the Pulse screen, no push), ``brief`` (a card held
  for the morning brief, which stamps ``briefed_at``; until the brief is
  built it waits in the Pulse screen), ``off`` (not checked at all). The
  level is what the user set, or "too often" set: a ceiling. Learning moves
  things below it, never above.
- A thumbs down can carry a reason, on a follow-up or a report card alike,
  and it acts at once:
  - ``not_relevant``: a rule, "no updates about this": that chat's items are
    closed before Pulse speaks, the report leaves out what comes from it,
    and a follow-up's topic goes to every check;
  - ``already_knew``: checks skip news the user already saw in that chat,
    and the report's list leaves out what its chats show they know;
  - ``too_late``: checks come sooner (half the wait, at most twice), and
    the report counts that kind as due sooner and is told to bring it up
    earlier;
  - ``too_often``: the kind moves to the morning brief at once;
  - ``wrong_time``: the card comes back at a better time
    (pulse_followup.wrong_time_rest), and one that pushed closes the part
    of the day it came in for its kind (``closed_parts``: pulse_hours holds
    its pushes then). It's no thumb: the timing was wrong, not the card.

Each reason's change is a lesson row; the Pulse screen lists them and
undoing one puts Pulse back the way it was for what comes next (promises a
rule already closed stay closed, checks already brought forward stay
sooner). So is a reset (``reset``): it forgets what the signals taught
about one kind, place or timing, a kind's loudness, or everything, and
undoing it counts them again.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping, Optional, Sequence

from . import compaction_skip
from . import pulse_dates as dates
from . import pulse_hours as hours
from . import pulse_picks as picks
from . import pulse_prefs as prefs
from . import pulse_store as store

LEVELS = prefs.LEVELS
# The kinds whose level the user sets: follow-ups, deadlines from the
# Shortcuts inbox (pulse_memory.read_inbox) and next steps (a report's
# "next", after something got done or an event ended), which start held for
# the morning brief, so none pushes on its own until the user turns them up.
DEFAULT_LEVELS = {"followup": "push", "deadline": "brief", "next": "brief"}
RATINGS = ("up", "down")
WRONG_TIME = store.WRONG_TIME
REASONS = ("not_relevant", "already_knew", "too_late", "too_often", WRONG_TIME)
SOONER = 0.5
MAX_SOONER = 2
# The level lessons that set a ceiling: the user's own, and "too often".
# Before learning, two net thumbs stepped a kind along the ladder as a lesson
# (cause STEPPED); the store retires those once, its thumbs being signals now.
SET, TOO_OFTEN = "set", "too often"
STEPPED = store.STEPPED_CAUSES
LEVEL, RULE, SOONER_LESSON, SEEN = "level", "rule", "sooner", "seen"
# "Wrong time": a part of the day (pulse_hours.PARTS, its value) closed for a kind's pushes.
PART = "part"
PART_WORDS = {hours.MORNING: "in the morning", hours.MIDDAY: "in the middle of the day",
              hours.EVENING: "in the evening", hours.NIGHT: "at night"}
# A reset: its kind is what it forgets (pulse_prefs.RESET_SCOPES), its
# value which one ("" for everything).
RESET = store.RESET
TOPIC_LIMIT = 200
CARDS = 100

# How much Pulse nudges, the user's own pick (Settings > Pulse, `pulse nudge`):
# reminders a day, how soon checks come round (times the ratings' pace), the
# follow-up token budget when none is set, and how high the report's bar is.
NUDGES = {
    "gentle": {"reminders": 1, "pace": 1.5, "followup_tokens": 60_000},
    "balanced": {"reminders": 3, "pace": 1.0, "followup_tokens": 150_000},
    "eager": {"reminders": 6, "pace": 0.5, "followup_tokens": 300_000},
}
DEFAULT_NUDGE = "balanced"

KIND_NAMES = {"followup": "Follow-ups", "deadline": "Deadlines", "next": "Next steps"}
LEVEL_NAMES = {"push": "sent with a push", "screen": "shown in Pulse without a push",
               "brief": "held for the morning brief", "off": "off"}
# A place's source in words, where its name alone says too little.
SOURCE_NAMES = {"inbox": "the Shortcuts inbox"}


def _clip(text: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", text if isinstance(text, str) else "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


# A follow-up still open a week on (a watch, a month) with nothing showing it
# happened: the follow-up row keeps this line as its mark (pulse_followup).
STALE_NEWS = "It has been over a week and nothing shows it happened."


def stale_news(text: Any, kind: str = "") -> str:
    """The week-old "still want it?" as its card says it: what was said
    first, so the card stands on its own (Eric, 2026-11-01: "none of them
    really tell me what it is"). ``text``: the item's; a watch waits a
    month."""
    what = _clip(text, 300).rstrip(" .")
    if not what:
        return STALE_NEWS
    span = "month" if kind == "watch" else "week"
    stop = "" if what[-1] in "?!…" else "."
    return f"{what}{stop} That was over a {span} ago, and nothing shows it happened. Still want it?"


def shown_news(pulse_store: store.PulseStore, card: dict) -> str:
    """A card's news as the screen and the brief say it: a week-old ask
    made before it named what it's about says it from its title and its
    item's kind."""
    if card.get("kind") != "followup" or card.get("news") != STALE_NEWS:
        return card.get("news") or ""
    item = pulse_store.item(card["item_id"]) if card.get("item_id") is not None else None
    return stale_news(card.get("title"), (item or {}).get("kind") or "")


# What's in force --------------------------------------------------------------

def level(pulse_store: store.PulseStore, kind: str) -> str:
    """The kind's level, a ceiling: its newest level lesson still in force
    (the user's, or "too often"), else its default."""
    lessons = [lesson for lesson in pulse_store.lessons(kind, LEVEL)
               if lesson["value"] in LEVELS and lesson["cause"] not in STEPPED]
    return lessons[-1]["value"] if lessons else DEFAULT_LEVELS.get(kind, "push")


def nudge(pulse_store: store.PulseStore) -> str:
    value = pulse_store.get("nudge")
    return value if isinstance(value, str) and value in NUDGES else DEFAULT_NUDGE


def nudging(pulse_store: store.PulseStore) -> dict[str, Any]:
    return dict(NUDGES[nudge(pulse_store)])


def pace(pulse_store: store.PulseStore, kind: str) -> float:
    """How much of the usual wait a check waits: the nudge level's share,
    less after "too late" ratings."""
    return nudging(pulse_store)["pace"] * SOONER ** min(len(pulse_store.lessons(kind, SOONER_LESSON)), MAX_SOONER)


def report_pace(pulse_store: store.PulseStore, kind: str) -> float:
    """How much sooner a report kind counts as due after "too late" on its
    cards (pulse_prefs.band's ``pace``): 1, then half, at most a quarter."""
    return SOONER ** min(len(pulse_store.lessons(kind, SOONER_LESSON)), MAX_SOONER)


def report_lessons(pulse_store: store.PulseStore, what: str) -> list[str]:
    """The report kinds with a ``what`` lesson ("already knew": SEEN, "too
    late": SOONER_LESSON) in force, for the report's list to be told."""
    return sorted({lesson["kind"] for lesson in pulse_store.lessons(what=what) if lesson["kind"] != "followup"})


def skips_seen(pulse_store: store.PulseStore, kind: str) -> bool:
    return bool(pulse_store.lessons(kind, SEEN))


def closed_parts(pulse_store: store.PulseStore, kind: str) -> set[str]:
    """The parts of the day "wrong time" closed for the kind's pushes."""
    return {lesson["value"] for lesson in pulse_store.lessons(kind, PART) if lesson["value"] in hours.PARTS}


def habits(pulse_store: store.PulseStore, zone: Any, now: float) -> dict[str, dict[str, tuple[int, int]]]:
    """Each kind's pushes lately by the part of the day they came in, as
    (acted on, counted) (pulse_prefs.habits), without what a reset forgot.
    With the night turned off, its hours count as a part the user may act
    in (issue 1332): they push like the rest of the day."""
    resets = tuple((row["kind"], row["value"], float(row["created_at"])) for row in pulse_store.lessons(what=RESET))
    names = hours.bounds(pulse_store)
    return prefs.habits(pulse_store.signals(now - prefs.HABIT_S - prefs.IGNORED_S), lambda at: hours.part(names, zone, at),
                        now, resets, with_night=hours.night(pulse_store) is None)


def quiet_parts(pulse_store: store.PulseStore, kind: str, zone: Any, now: float,
                parts: Optional[dict[str, tuple[int, int]]] = None) -> set[str]:
    """The parts of the day the user's habits quieted for the kind's
    pushes (pulse_prefs.quiet_parts), never the night, nor one Wrong time
    closed already (that's the user's own word). ``parts``: the kind's
    ``habits``, for a caller that read them already."""
    parts = habits(pulse_store, zone, now).get(kind, {}) if parts is None else parts
    return prefs.quiet_parts(parts) - {hours.NIGHT} - closed_parts(pulse_store, kind)


def rules(pulse_store: store.PulseStore, kind: str) -> list[dict]:
    return pulse_store.lessons(kind, RULE)


def chat_rules(pulse_store: store.PulseStore) -> list[dict]:
    """Every "not relevant" rule in force: one made on a follow-up and one
    made on a report card both cover their chat for both."""
    return rules(pulse_store, "followup") + rules(pulse_store, NOTICED)


def muted_by(pulse_store: store.PulseStore, kind: str, profile: str, chat_id: str) -> Optional[dict]:
    """The rule that closes this chat's items, if any (``chat_rules``;
    ``kind`` is kept for callers)."""
    return next((rule for rule in chat_rules(pulse_store)
                 if rule["chat_id"] and rule["chat_id"] == chat_id and rule["profile"] == profile), None)


# Cards ------------------------------------------------------------------------

def add_card(pulse_store: store.PulseStore, *, kind: str, item: dict, level_name: str, news: str, why: str,
             chat_title: str, now: float, learned: Optional[dict] = None, place: str = "", band: str = "",
             looked: Sequence[str] = (), pick: Optional[dict] = None) -> int:
    """The item's card for this news; the one already there when a crash
    came between making it and closing the item. ``learned``: the biggest
    part learning played in bringing it up (pulse_prefs' Learned.factor),
    for its Why?; ``place`` and ``band``: where it came from and how soon
    it was due as it came up, which its signals carry; ``looked``: what the
    turn that told it looked up (pulse_tools labels), for its Why? too.
    ``pick``: the news's pick (pulse_picks), which the card keeps for the
    app to draw; its subject is the item.

    One open card per thing (pulse_picks.resolve's rule, issue 4310): an
    open card about the item already (by its subject, or by its id on a card
    with none), a report's or an earlier follow-up's, takes the news instead
    of a second card beside it (``retold``)."""
    existing = pulse_store.card_for(kind, item["id"], news)
    if existing is not None:
        return existing
    subject = f"item:{item['id']}"
    row = {
        "kind": kind, "item_id": item["id"], "level": level_name, "title": _clip(item["text"], 300),
        "quote": _clip(item["evidence"], 300), "news": news, "why": why, "profile": item["profile"],
        "chat_id": item["chat_id"], "chat_title": _clip(chat_title, 120), "message_id": item["message_id"],
        "created_at": now, "learned": factor_json(learned), "place": place, "band": band,
        "looked": looked_json(looked), "look": picks.dumps(pick), "subject": subject}
    cards = pulse_store.open_cards_for_item(item["id"], subject)
    # One whose Do it is still being followed takes it first, as fold_item_cards keeps it.
    acting = pulse_store.acted_at([int(card["id"]) for card in cards])
    cards.sort(key=lambda card: int(card["id"]) not in acting)
    for n, card in enumerate(cards):
        if pulse_store.retell_card(int(card["id"]), retold(card, row, pick), now, out=level_name in OUT_LEVELS):
            # The item's other open cards fold into it: one card says it (issue 4446).
            fold_cards(pulse_store, cards[n + 1:], now)
            return int(card["id"])
    return pulse_store.add_card(row)


FOLDED = store.FOLDED


def fold_cards(pulse_store: store.PulseStore, cards: Sequence[dict], now: float) -> int:
    """Puts these cards away as folded into another card about the same
    thing (store.FOLDED): no item closes, nothing is learned, and the feed
    leaves them out. How many it folded."""
    return sum(1 for card in cards if pulse_store.mark_done(int(card["id"]), None, closed_by="", now=now, by=FOLDED))


def fold_item_cards(pulse_store: store.PulseStore, now: float) -> int:
    """One open card per remembered thing (Pulse's open-card rule, issue
    4446): a card tied to an item by its subject alone takes its id, and
    items recorded twice are joined (store.merge_near_items), first;
    then each item's open follow-ups and report items fold into one: the one
    whose Do it is still being followed, else the newest. Catches what came
    in before the rule held (a card from before 0.249.7 beside a follow-up)
    and what slipped past it. How many cards it folded."""
    pulse_store.tie_subject_cards()
    pulse_store.merge_near_items(now)
    groups = [cards for cards in pulse_store.open_cards_by_item().values() if len(cards) > 1]
    if not groups:
        return 0
    acting = pulse_store.acted_at([int(card["id"]) for cards in groups for card in cards])
    folded = 0
    for cards in groups:
        keep = next((card for card in cards if int(card["id"]) in acting), cards[0])
        folded += fold_cards(pulse_store, [card for card in cards if card is not keep], now)
    return folded


# A follow-up told at these levels reached the user now; at "brief" it waits for the morning brief.
OUT_LEVELS = ("push", "screen")


def retold(card: dict, row: dict[str, Any], pick: Optional[dict]) -> dict[str, Any]:
    """The columns a follow-up's news (``row``, the card it would have made,
    with ``pick``) rewrites on ``card``, an open card about the same item:
    its words, look and Why?, as a report's pick updates a card
    (pulse_picks.updated_card), keeping its kind and heading. Told out loud,
    it also takes the follow-up's level and stands on its own, out of any
    brief that brought it, as the follow-up's card would have."""
    change = {key: row[key] for key in ("news", "why", "learned", "place", "band", "looked")}
    change.update(picks.updated_card(card, pick, row["subject"]) if pick is not None else {"look": ""})
    if not card.get("subject"):
        # One with no subject yet (from before picks, or a report line with
        # no pick) takes the item's, so a later pick about it is held for it.
        change["subject"] = row["subject"]
    if card.get("item_id") is None:
        # One tied to the item by its subject alone takes its id now, so Done
        # on it closes the item (not only on the next tick's tie_subject_cards).
        change["item_id"] = row["item_id"]
    # A pick's words are its news; the follow-up's own (a week-old ask's included) say it best.
    change["news"] = row["news"]
    if row["level"] in OUT_LEVELS:
        change.update(level=row["level"], brief="")
    return change


def looked_json(looked: Sequence[str]) -> str:
    """What a Pulse turn looked up, as a card keeps it: JSON, "" for nothing."""
    return json.dumps(list(dict.fromkeys(looked))) if looked else ""


def factor_json(factor: Any) -> str:
    """A factor (pulse_prefs' Learned.factor) as a card or candidate keeps
    it: JSON, "" for none."""
    if isinstance(factor, str):
        return factor
    return json.dumps(factor, sort_keys=True) if isinstance(factor, dict) and factor else ""


def factor_entry(factor: Any) -> Optional[dict]:
    """A kept factor as the app reads it: {"scope", "value", "effect",
    "useful", "votes"}, or None."""
    try:
        found = json.loads(factor) if isinstance(factor, str) and factor else factor
    except ValueError:
        return None
    if not isinstance(found, dict) or found.get("scope") not in ("all",) + prefs.FEATURES:
        return None
    return {key: found.get(key) for key in ("scope", "value", "effect", "useful", "votes")}


# A report or brief as it reached the Pulse chat, on the Pulse screen too.
BRIEF = "brief"
TURN_KINDS = ("report", BRIEF)
TURN_NEWS_LIMIT = 6000


def add_turn_card(pulse_store: store.PulseStore, *, kind: str, chat_id: str, chat_title: str, turn: Any,
                  level_name: str, why: str, now: float, brief: str = "", looked: Sequence[str] = (),
                  look: Optional[dict] = None, text: Optional[str] = None) -> Optional[int]:
    """The card for a delivered report or brief turn (``turn`` is its
    pulse_hermes.TurnRows), once: the one already there for that reply.
    ``brief``: a brief's attempt item id, which its held cards carry too.
    ``looked``: what the turn looked up (pulse_tools labels). ``look``: a
    brief's parts (pulse_brief.look) for apps that lay it out. ``text``:
    the card's words when they aren't the reply's (pulse_brief.plain)."""
    if kind not in TURN_KINDS or not turn.reply or turn.reply_id is None or empty_turn(kind, turn.reply):
        return None
    existing = pulse_store.card_for_message(kind, turn.session_id, turn.reply_id)
    if existing is not None:
        return existing
    news = (text or turn.reply).strip()  # its lines and lists kept, unlike a follow-up's one-line news
    if len(news) > TURN_NEWS_LIMIT:
        news = news[:TURN_NEWS_LIMIT - 1] + "…"
    return pulse_store.add_card({
        "kind": kind, "item_id": None, "level": level_name, "news": news, "why": why,
        "chat_id": turn.session_id or chat_id, "chat_title": _clip(chat_title, 120), "message_id": turn.reply_id,
        "brief": brief, "created_at": now, "looked": looked_json(looked), "look": picks.dumps(look)})


# A report item's line starts with its number ("1. [kind] ..."); a report
# that says it has nothing (pulse_report.REPORT_TEXT's words) and has no item
# brought nothing up.
_REPORT_ITEM = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?\d+[.)]", re.MULTILINE)
_REPORT_NOTHING = re.compile(r"nothing worth bringing up", re.IGNORECASE)


def empty_turn(kind: str, reply: Optional[str]) -> bool:
    """A report that brought nothing up: no card, it would only crowd the
    ones that did. Nor does Hermes' status line for a turn its compaction
    ended before the model ran, a report's or a brief's (compaction_skip)."""
    if compaction_skip.notice((reply or "").strip()):
        return True
    return kind == "report" and bool(_REPORT_NOTHING.search(reply or "")) and not _REPORT_ITEM.search(reply or "")


def drop_empty_turns(pulse_store: store.PulseStore) -> int:
    """Takes away the cards of reports that brought nothing up, and any card
    whose words were only Hermes' status line for a turn its compaction
    ended (a report's, a brief's, a held pick's moment; made before those
    stopped getting one)."""
    return pulse_store.drop_cards([card["id"] for card in pulse_store.turn_cards()
                                   if empty_turn(card["kind"], card["news"])])


# One item of a report, as its own card (the report's lines, split).
NOTICED = store.NOTICED
NOTICED_NEWS_LIMIT = 1200


def add_noticed_cards(pulse_store: store.PulseStore, *, turn: Any, lines: list[tuple[str, str, Optional[int]]],
                      chat_id: str, chat_title: str, shown: Mapping[int, str], kinds: tuple[str, ...],
                      item_chat_title: Callable[[dict], str], now: float, attempt: str = "",
                      marks: tuple[str, ...] = (), keep: int = 50, links: Sequence[int] = (),
                      found_in: Sequence[tuple[str, str]] = (), whys: Sequence[str] = (),
                      levels: Sequence[str] = (), factors: Sequence[str] = (),
                      attrs: Sequence[tuple[str, str]] = (), looked: Sequence[str] = (),
                      looks: Sequence[str] = (), subjects: Sequence[str] = (),
                      closing: Sequence[int] = ()) -> list[int]:
    """A delivered report's items (its candidate list's picks, as
    pulse_candidates.lines gives them) as cards, one each, all
    at once, marked as ``add_cards`` marks them. An item drawn from a
    remembered thing (its "#n", shown in the report; what replaced it since,
    if anything) points at the chat that thing came from; one the report
    found in a chat (``found_in``: each line's profile and chat, "" for none)
    points at that chat; the rest point at the report in the Pulse chat.
    Done and Do it work on all of them (``action_card``). ``whys``: each
    line's reason (why now, where it came from), the card's Why?; a report
    written without a candidate list has none. ``levels``: how loudly each
    came up (pulse_candidates.levels: push, screen or brief); "screen" for
    one without. ``factors``: the biggest part learning played in each
    (pulse_candidates.factors), for its Why?; ``attrs``: each one's place
    and band as it came up (pulse_candidates.card_attrs), which its signals
    carry. ``shown``: the remembered items the report showed, each with
    the kind it showed. A line's kind, if one of ``kinds``, is its card's
    topic, but deadline only for a line naming a deadline the report showed,
    as for a rating typed after it (pulse_report.ratings_after): a line the
    report found, or one naming something else Pulse remembers, gets "other"
    (pulse_dates.DEADLINE: a model's finds never make one). ``looked``: what
    the turn looked up first (pulse_tools labels), on every card, for Why?.
    ``item_chat_title`` gives a chat's title from its profile and chat_id.
    ``looks``: each line's pick (pulse_picks, JSON; "" for none) and
    ``subjects`` its subject: the card keeps both, its news is the pick's
    words, and a pick that updates or closes an open card by its id does
    that instead of adding one (in the same write). ``closing``: cards the
    report's list closes besides, by picks that didn't come up."""
    rows, row_links, updates, counted = [], [], [], []
    replaced: list[dict] = []  # a feed's cards that a later report's take the place of
    # Every close first: a new incident about a card this report closes isn't
    # held by it, whichever comes first in the report.
    closes = picks.closed_in(pulse_store, [(picks.loads(looks[n]) if n < len(looks) else None,
                                            subjects[n] if n < len(subjects) else "") for n in range(len(lines))], now)
    closes += [target for target in closing if target not in closes]
    for n, (kind, text, ref) in enumerate(lines):
        current = pulse_store.current_item(ref) if ref is not None and ref in shown else None
        item = pulse_store.item(current) if current is not None else None
        profile, found = found_in[n] if n < len(found_in) else ("", "")
        level_name = levels[n] if n < len(levels) and levels[n] in ("push", "screen", "brief") else "screen"
        topic = kind if kind in kinds else "other"
        if topic == dates.DEADLINE and (ref is None or shown.get(ref) != dates.DEADLINE):
            topic = "other"
        row: dict[str, Any] = {
            "kind": NOTICED, "level": level_name, "topic": topic,
            "news": _clip(text, NOTICED_NEWS_LIMIT), "why": whys[n] if n < len(whys) else "", "created_at": now,
            "learned": factor_json(factors[n]) if n < len(factors) else "", "looked": looked_json(looked)}
        if n < len(attrs):
            row["place"], row["band"] = attrs[n]
        if item is not None:
            row.update(item_id=item["id"], title=_clip(item["text"], 300), quote=_clip(item["evidence"], 300),
                       profile=item["profile"], chat_id=item["chat_id"], message_id=item["message_id"],
                       chat_title=_clip(item_chat_title(item), 120))
        elif found:
            row.update(item_id=None, title=_clip(text, 300), profile=profile, chat_id=found,
                       chat_title=_clip(item_chat_title({"profile": profile, "chat_id": found}), 120))
        else:
            row.update(item_id=None, title=_clip(text, 300), chat_id=turn.session_id or chat_id,
                       message_id=turn.reply_id, chat_title=_clip(chat_title, 120))
        pick = picks.loads(looks[n]) if n < len(looks) else None
        subject = subjects[n] if n < len(subjects) else ""
        if item is not None and not subject:
            # A line about a remembered item is about it, pick or not (issue
            # 4446), so the open-card rule below holds it like any other.
            subject = f"{picks.ITEM_SUBJECT}{item['id']}"
        link = links[n] if n < len(links) else None
        if pick is None and looks:
            counted.append("plain:no_pick")  # it came up with no pick behind it
        if pick is None and item is not None:
            row["subject"] = subject
            action, target, _ = picks.resolve(pulse_store, {}, subject, now, closes)
            if action == picks.DROP:
                # Its card from the last day says it still.
                counted.append("held_open_subject")
                continue
            if action == picks.UPDATE and target is not None and pulse_store.acted_at([target]):
                # Its card whose Do it is being followed stays (fold_item_cards):
                # the line's words go on it, plain, rather than on a card that folds.
                if all(t != target for t, _ in updates):
                    updates.append((target, {"news": row["news"], "why": row["why"], "subject": subject, "look": "",
                                             "item_id": item["id"], "fallback": row, "link": link}))
                    counted.append("update")
                else:
                    # The card already takes this report's first line about it.
                    counted.append("held_open_subject")
                continue
            # An older open card about it folds into this one on the next tick
            # (fold_item_cards): the line's words come up as new, not onto a
            # card resting with Not now.
        if pick is not None:
            row.update(look=picks.dumps(pick), subject=subject, news=_clip(picks.news(pick), NOTICED_NEWS_LIMIT))
            action, target, why = picks.resolve(pulse_store, pick, subject, now, closes)
            counted += [f"shape:{pick.get('shape')}"] + ([f"plain:{pick['dropped']}"] if pick.get("dropped") else [])
            if why:
                # Named as decide counts them (pulse_candidates.decide).
                counted.append("held_open_subject" if why == picks.HOLD
                               else f"dropped:{why}" if action == picks.DROP else f"{action}:{why}")
            if action == picks.CLOSE and target is not None:
                counted.append("close")
                continue
            if action == picks.DROP:
                continue
            if action == picks.UPDATE and target is not None:
                card = pulse_store.card(target)
                if card is not None:
                    named = any(t == target for t, _ in updates)
                    if picks.moves_on(card, pick, subject) and not named:
                        # Another report of its feed, maybe about something
                        # else (notifier issue 2154): a card of its own, and
                        # the earlier one goes, so nothing of it (its buttons,
                        # its Do it, its Not now) lands on this one. One whose
                        # Do it is being followed stays until that ends.
                        if not pulse_store.acted_at([target]):
                            replaced.append(card)
                        rows.append(row)
                        row_links.append(link)
                        counted.append("moved")
                        continue
                    # A second update to the same card in this report builds
                    # on the first (its run history kept), in its place.
                    earlier = next((n for n, (t, _) in enumerate(updates) if t == target), None)
                    if earlier is not None:
                        card = {**card, "look": updates[earlier][1]["look"],
                                "subject": updates[earlier][1].get("subject") or card.get("subject") or "",
                                "item_id": updates[earlier][1].get("item_id") or card.get("item_id")}
                    update = (target, {**picks.updated_card(card, pick, subject), "fallback": row, "link": link})
                    about = str(update[1].get("subject") or card.get("subject") or "")
                    about_id = (picks.ref_id(about[len(picks.ITEM_SUBJECT):])
                                if about.startswith(picks.ITEM_SUBJECT) else None)
                    if (item is not None and card.get("item_id") is None and about_id is not None
                            and pulse_store.current_item(about_id) == item["id"]):
                        # A card found by its item's subject alone takes the
                        # item standing for it now (what replaced it, as the
                        # line's ref is read), not the subject's on the next
                        # tick (tie_subject_cards); one keyed by another
                        # subject (a look ahead's fact) isn't tied to an item
                        # it isn't about.
                        update[1]["item_id"] = item["id"]
                    if earlier is not None:
                        # A plain line's update ties the card to its item;
                        # the pick that replaces it keeps that tie.
                        for key in ("subject", "item_id"):
                            if key in updates[earlier][1] and key not in update[1]:
                                update[1][key] = updates[earlier][1][key]
                        updates[earlier] = update
                    else:
                        updates.append(update)
                    counted.append("update")
                    continue
        rows.append(row)
        row_links.append(link)
    ids = pulse_store.add_cards(rows, attempt=attempt, marks=marks, keep=keep,
                                links=row_links if links else (), updates=updates, closes=closes, now=now)
    if ids:
        for card in replaced:
            pulse_store.mark_done(card["id"], None, closed_by="", now=now, by=FOLDED, replacing=card)
    # Counted once: a tick that finds the attempt already landed (another
    # process's) adds nothing and counts nothing; one whose picks all
    # dropped had nothing to add and still counts them.
    if ids or closes or not (rows or updates):
        picks.count(pulse_store, now, counted)
    return ids


def left_out_card(pulse_store: store.PulseStore, found: dict, *, kinds: tuple[str, ...], now: float,
                  item_chat_title: Callable[[dict], str]) -> dict[str, Any]:
    """The card for something a report left out that the user brought up
    (pulse_control.bring_up): a report card shown without a push, as
    ``add_noticed_cards`` makes one from ``found``, its journaled
    candidate, keeping its reason, the part learning played and how it came
    up. One from no chat points at none, so Do it starts a new chat."""
    kind = found["kind"]
    row: dict[str, Any] = {
        "kind": NOTICED, "level": "screen", "topic": kind if kind in kinds else "other",
        "news": _clip(found["text"], NOTICED_NEWS_LIMIT), "why": found["why"] or "", "created_at": now,
        "learned": found["factor"] or "", "place": found["place"] or "", "band": found["band"] or ""}
    current = pulse_store.current_item(found["item_id"]) if found["item_id"] is not None else None
    item = pulse_store.item(current) if current is not None else None
    if item is not None:
        row.update(item_id=item["id"], title=_clip(item["text"], 300), quote=_clip(item["evidence"], 300),
                   profile=item["profile"], chat_id=item["chat_id"], message_id=item["message_id"],
                   chat_title=_clip(item_chat_title(item), 120))
    elif found["chat_id"]:
        row.update(item_id=None, title=_clip(found["text"], 300), profile=found["profile"], chat_id=found["chat_id"],
                   chat_title=_clip(item_chat_title({"profile": found["profile"], "chat_id": found["chat_id"]}), 120))
    else:
        row.update(item_id=None, title=_clip(found["text"], 300))
    # Its subject, so the next report's hold sees it, and its pick, as the
    # report would have carded it (a new card: the incident it named may
    # have moved on since).
    row["subject"] = str(found.get("subject") or "")
    pick = picks.loads(found.get("pick"))
    if pick is not None:
        row.update(look=picks.dumps({**pick, "incident": {"card": "new"}}),
                   news=_clip(picks.news(pick), NOTICED_NEWS_LIMIT))
    return row


def card_entry(card: dict, done: Optional[dict] = None, acted_at: Optional[float] = None) -> dict[str, Any]:
    """``done``: its done mark, as ``done_marks`` gives it. ``acted_at``:
    when Do it was last tapped on it, as ``acted_at`` gives it, or None: the
    app keeps a card tapped Do it on up, in progress, until it's done, put
    away or back (notifier issue 1234). ``learned``: the
    biggest part learning played in bringing it up (``factor_entry``), or
    None. ``back``: why it came back after a Do it that stalled
    (pulse_followup.UNSENT, NOT_DONE, or ""), and ``back_acted_at`` when
    that Do it was tapped, so the app can say so in its own language."""
    entry = {key: card[key] for key in ("id", "kind", "item_id", "level", "title", "quote", "news", "why", "profile",
                                        "chat_id", "chat_title", "message_id", "topic", "created_at", "seen_at",
                                        "briefed_at", "brief", "dismissed_at", "rest_until", "rating", "reason",
                                        "rated_at", "back", "back_acted_at")}
    return {**entry, "done_at": done["done_at"] if done else None, "done_by": done["done_by"] if done else "",
            "acted_at": acted_at,
            "learned": factor_entry(card.get("learned")), "looked": store.looked_labels(card.get("looked"))}


# Done -------------------------------------------------------------------------

# Who closed an item the user marked done on the Pulse screen; Undo only puts
# back an item this still holds closed.
DONE_BY = "user: done on the Pulse screen"
# Pulse marked it, having read the chat get it done after Do it (pulse_followup).
ACT_DONE_BY = "pulse: done in the chat after Do it"
# Pulse marked it, having read it get done while the card waited for the brief.
HELD_DONE_BY = "pulse: done before the morning brief"
RESTED_DONE_BY = "pulse: done before it came back from Not now"
# A follow-up's check found it done ("<CHECKED_BY>: <why>", pulse_followup).
CHECKED_BY = "pulse follow-up check"
# Pulse closed a promise or a watch by telling the user ("<TOLD_BY>", or with
# its level: "<TOLD_BY> (screen)"): the news was the follow-up itself.
TOLD_BY = "pulse follow-up"


def told(closed_by: Any) -> bool:
    """Whether an item was closed by Pulse telling the user (``TOLD_BY``)."""
    return isinstance(closed_by, str) and (closed_by == TOLD_BY or closed_by.startswith(f"{TOLD_BY} ("))


def action_card(pulse_store: store.PulseStore, card_id: Any) -> dict:
    """The card ``card_id`` names, if Done and Do it take it (a follow-up or
    a report item, whether or not something remembered is behind it), or
    Invalid("card")."""
    card = pulse_store.card(card_id) if isinstance(card_id, int) and not isinstance(card_id, bool) else None
    if card is None or card["kind"] not in ("followup", NOTICED):
        raise Invalid("card")
    return card


def done(pulse_store: store.PulseStore, card_id: Any, is_done: Any, *, now: float) -> bool:
    """Marks a card done, or takes the mark off (Undo); whether it changed.
    Done closes the promise behind it as done and stops its checks, without
    a rating: Pulse was right to bring it up, the user just hadn't said. A
    report item Pulse found on its own has nothing behind it: Done marks the
    card, which the next report reads (pulse_candidates.recent_section).
    Undo puts the promise and its checks back as they were; taking off a
    mark Pulse made, it keeps Pulse from marking the card again from its
    chat (pulse_followup.read_first)."""
    card = action_card(pulse_store, card_id)
    if not isinstance(is_done, bool):
        raise Invalid("done")
    if is_done:
        return pulse_store.mark_done(card["id"], card["item_id"], closed_by=DONE_BY, now=now)
    return pulse_store.unmark_done(card["id"], card["item_id"],
                                   closed_by=(DONE_BY, ACT_DONE_BY, HELD_DONE_BY, RESTED_DONE_BY), now=now)


# Not now ----------------------------------------------------------------------

def dismiss(pulse_store: store.PulseStore, card_id: Any, dismissed: Any, *, now: float,
            rest_until: Optional[float] = None) -> bool:
    """Swipes a card away ("Not now"), or puts it back; whether it changed.
    Nothing is learned: the kind keeps its loudness and no rating counts.
    With ``rest_until`` (pulse_followup.rest_time: half an hour, later
    today, tomorrow or next week) the card comes back as new at that time,
    its chat read first (pulse_followup.return_rested, check_rested), and the
    remembered thing behind it rests until then; without one it stays away,
    and the thing rests a week (pulse_report.DISMISS_REST_S). A held card swiped away
    stays out of the morning brief while it's away."""
    card = pulse_store.card(card_id) if isinstance(card_id, int) and not isinstance(card_id, bool) else None
    if card is None:
        raise Invalid("card")
    if not isinstance(dismissed, bool):
        raise Invalid("dismissed")
    return pulse_store.dismiss_card(card["id"], dismissed, now, rest_until if dismissed else None)


# A morning brief's lines -----------------------------------------------------

BRIEF_LINE_DONE_BY = "user: done in the morning brief"
BRIEF_LINE_MARKS = ("done", "rest")


def brief_line_items(card: dict) -> list[int]:
    """The remembered items a brief card's lines name (pulse_brief.look's
    today_items and open_items)."""
    facts = (picks.loads(card.get("look")) or {}).get("facts") or {}
    named = [*(facts.get("today_items") or []), *(facts.get("open_items") or [])]
    return [value for value in named if isinstance(value, int) and not isinstance(value, bool)]


def mark_brief_line(pulse_store: store.PulseStore, card_id: Any, item_id: Any, mark: Any, *, now: float) -> bool:
    """Done or Not now on a morning brief's line about a remembered item, or
    Undo (``mark`` None); whether it changed. Done closes the item as done
    and stops its checks, as Done on its card would; Not now keeps it out of
    the brief and the report for a week, unless it comes up in a chat again,
    as a plain Not now on its card would (pulse_report.DISMISS_REST_S).
    Neither teaches anything: a line isn't a card Pulse chose to bring up.
    Undo puts the item and its checks back as they were. Only an item the
    brief's own lines name."""
    card = pulse_store.card(card_id) if isinstance(card_id, int) and not isinstance(card_id, bool) else None
    if card is None or card["kind"] != BRIEF:
        raise Invalid("card")
    if not isinstance(item_id, int) or isinstance(item_id, bool) or item_id not in brief_line_items(card):
        raise Invalid("item")
    if mark is None:
        return pulse_store.unmark_brief_line(card["id"], item_id, closed_by=BRIEF_LINE_DONE_BY, now=now)
    if mark not in BRIEF_LINE_MARKS:
        raise Invalid("mark")
    return pulse_store.mark_brief_line(card["id"], item_id, mark, closed_by=BRIEF_LINE_DONE_BY, now=now)


def brief_line_states(pulse_store: store.PulseStore, cards: Sequence[dict]) -> dict[int, dict[str, dict]]:
    """For each brief card among ``cards`` whose lines name items, each
    named item's state by its id as text: {"what": "done" or "rest", "at",
    "by": "user"} for a line marked on the Pulse screen, or {"what":
    "done", "by": "pulse"} for an item closed as done elsewhere (a chat, its
    card); an item still open has none."""
    named = {card["id"]: brief_line_items(card) for card in cards if card["kind"] == BRIEF}
    named = {card_id: ids for card_id, ids in named.items() if ids}
    if not named:
        return {}
    marks = pulse_store.brief_line_marks(list(named))
    statuses = pulse_store.item_statuses(sorted({item for ids in named.values() for item in ids}))
    states: dict[int, dict[str, dict]] = {}
    for card_id, ids in named.items():
        for item in ids:
            mark = marks.get(card_id, {}).get(item)
            # Done since it was put off (a chat, its card) shows as done.
            if mark is not None and not (mark["what"] == "rest" and statuses.get(item) == "done"):
                states.setdefault(card_id, {})[str(item)] = {**mark, "by": store.USER}
            elif statuses.get(item) == "done":
                states.setdefault(card_id, {})[str(item)] = {"what": "done", "by": store.PULSE}
    return states


# Rating -----------------------------------------------------------------------

class Invalid(ValueError):
    """A rating Pulse doesn't take: ``field`` names what's wrong."""

    def __init__(self, field: str) -> None:
        super().__init__(field)
        self.field = field


def _lesson(pulse_store: store.PulseStore, kind: str, what: str, *, value: str = "", card: Optional[dict] = None,
            cause: str, now: float, unless: tuple = (), limit: int = 0,
            chat: Optional[tuple[str, str]] = None) -> Optional[dict]:
    """The lesson added, or None when ``limit`` like it are in force already
    (or, for a level, when the kind is at that level already). ``chat``: a
    rule's (profile, chat id), when it isn't the card's own."""
    profile, chat_id = chat if chat is not None else ((card["profile"], card["chat_id"]) if card else ("", ""))
    row = {"kind": kind, "what": what, "value": value, "profile": profile if card or chat else "",
           "chat_id": chat_id if what == RULE else "", "card_id": card["id"] if card else None,
           "cause": cause, "created_at": now}
    changes_from = DEFAULT_LEVELS.get(kind, "push") if what == LEVEL else None
    lesson_id = pulse_store.add_lesson(row, unless=unless, limit=limit, changes_from=changes_from)
    if lesson_id is None:
        return None
    row["id"] = lesson_id
    return row


def set_level(pulse_store: store.PulseStore, kind: str, level_name: str, now: float, *,
              cause: str = SET, card: Optional[dict] = None) -> Optional[dict]:
    """Sets the kind's level, a ceiling (the user's, or "too often" with
    ``card``); the lesson, or None when it's there already. Only the
    levels of follow-ups, deadlines and next steps are set by the user
    (DEFAULT_LEVELS); "too often" sets a report kind's."""
    if not isinstance(kind, str) or (kind not in DEFAULT_LEVELS and (cause == SET or not kind)):
        raise Invalid("kind")
    if not isinstance(level_name, str) or level_name not in LEVELS:
        raise Invalid("level")
    if level(pulse_store, kind) == level_name:
        return None
    return _lesson(pulse_store, kind, LEVEL, value=level_name, card=card, cause=cause, now=now)


def lesson_kind(card: dict) -> str:
    """The kind a card's reasons teach about: a follow-up's, or a report
    item's own kind (its topic)."""
    return (card["topic"] or "other") if card["kind"] == NOTICED else card["kind"]


def source_chat(pulse_store: store.PulseStore, card: dict) -> Optional[tuple[str, str]]:
    """The chat a card's thing came from, as (profile, chat id): a
    follow-up's, a report item's candidate's (none when it came from the
    calendar, reminders or notes), or once the journal no longer has it, the
    chat of the remembered thing behind it or the one it was found in (the
    card points there, with no message of Pulse's turn). None when there's
    no chat."""
    if card["kind"] != NOTICED:
        return (card["profile"], card["chat_id"]) if card["chat_id"] else None
    found = pulse_store.card_candidate(card["id"])
    if found is not None:
        return (found["profile"], found["chat_id"]) if found["chat_id"] else None
    in_chat = card["item_id"] is not None or card["message_id"] is None
    return (card["profile"], card["chat_id"]) if in_chat and card["chat_id"] else None


def rate(pulse_store: store.PulseStore, card_id: Any, rating: Any, reason: Any = "", *,
         now: float, zone: Any = None, rest_until: Optional[float] = None) -> list[dict]:
    """Records a rating (a signal pulse_prefs learns from, slowly) and acts
    on its reason at once; the lessons it made. Rating a card again replaces
    its signal; lessons an earlier rating made stay until undone. "Wrong
    time" swipes the card away until ``rest_until``
    (pulse_followup.wrong_time_rest), and closes the part of the day it
    pushed in, in ``zone``, for its kind."""
    card = pulse_store.card(card_id) if isinstance(card_id, int) and not isinstance(card_id, bool) else None
    if card is None:
        raise Invalid("card")
    if rating not in RATINGS:
        raise Invalid("rating")
    reason = reason or ""
    if reason not in ("",) + REASONS or (reason and rating != "down"):
        raise Invalid("reason")
    if card["kind"] not in DEFAULT_LEVELS and card["kind"] != NOTICED:  # checked before the rating is kept
        raise Invalid("card")
    while not pulse_store.rate_card(card, rating=rating, reason=reason, now=now):
        card = pulse_store.card(card["id"])  # rated meanwhile: count from what it says now
        if card is None:
            raise Invalid("card")
    if reason == WRONG_TIME and rest_until is not None:
        pulse_store.dismiss_card(card["id"], True, now, rest_until)
    if card["rating"] == rating and card["reason"] == reason:
        return []
    kind = lesson_kind(card)
    made: list[dict] = []
    if reason == "not_relevant":
        chat = source_chat(pulse_store, card)
        if chat is not None:  # a rule needs a chat: one from the calendar or notes counts as the thumb only
            made.append(_lesson(pulse_store, card["kind"], RULE, value=_clip(card["title"] or card["news"], TOPIC_LIMIT),
                                card=card, cause="not relevant", now=now, unless=("profile", "chat_id", "value"),
                                limit=1, chat=chat))
    elif reason == "already_knew":
        made.append(_lesson(pulse_store, kind, SEEN, card=card, cause="already knew", now=now, limit=1))
    elif reason == "too_late":
        sooner = _lesson(pulse_store, kind, SOONER_LESSON, card=card, cause="too late", now=now, limit=MAX_SOONER)
        made.append(sooner)
        if sooner and kind == "followup":  # checks already booked come sooner too
            pulse_store.sooner_followups(SOONER, now)
    elif reason == "too_often" and LEVELS.index(level(pulse_store, kind)) < LEVELS.index("brief"):
        made.append(set_level(pulse_store, kind, "brief", now, cause=TOO_OFTEN, card=card))
    elif reason == WRONG_TIME and card["level"] == "push" and zone is not None:
        # Only a push came at a time: a card on the screen or in the brief waited for the user.
        made.append(_lesson(pulse_store, kind, PART, value=hours.part_of(pulse_store, zone, float(card["created_at"])),
                            card=card, cause="wrong time", now=now, unless=("value",), limit=1))
    return made


def undo(pulse_store: store.PulseStore, lesson_id: Any, now: float) -> bool:
    if not isinstance(lesson_id, int) or isinstance(lesson_id, bool):
        raise Invalid("lesson")
    return pulse_store.undo_lesson(lesson_id, now)


RESET_VALUE_LIMIT = 300
# The places a reset can name, as pulse_prefs.place writes them.
_RESET_PLACE = re.compile(r"chat:[^:]*:.+|area:.+|source:.+", re.S)


def _plain(text: str) -> bool:
    """No control characters (the C0 set, DEL and the C1 set, which the CLI
    and the app would otherwise echo back), and nothing UTF-8 can't carry
    (an unpaired surrogate from JSON)."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return not any(ord(ch) < 32 or 0x7f <= ord(ch) <= 0x9f for ch in text)


def reset(pulse_store: store.PulseStore, scope: Any, value: Any, now: float) -> dict:
    """Forgets what learning holds about one thing (pulse_prefs.forget): a
    kind, a place or a timing (``scope`` "kind", "place" or "timely", with
    the attribute's value as pulse_prefs.preferences gives it), a kind's
    loudness ("loud", with the kind; "quiet", as What Pulse learned lists
    a kind its ignored pushes made quieter, is the same reset), a kind's
    habits ("habit", with the kind: when its pushes may go), or everything
    ("everything", no value). The lesson; undoing it counts the
    signals again."""
    scope = prefs.LOUD if scope == prefs.QUIET else scope
    if not isinstance(scope, str) or scope not in prefs.RESET_SCOPES:
        raise Invalid("scope")
    value = value if isinstance(value, str) else None
    if value is None or (scope == prefs.EVERYTHING) != (value == "") or len(value) > RESET_VALUE_LIMIT \
            or not _plain(value) or (scope == "timely" and value not in ("yes", "no")) \
            or (scope == "place" and not _RESET_PLACE.fullmatch(value)):
        raise Invalid("value")
    row = _lesson(pulse_store, scope, RESET, value=value, cause="reset", now=now)
    assert row is not None  # no limit: always added
    return row


# Listing ----------------------------------------------------------------------

def describe(lesson: dict) -> str:
    kind = KIND_NAMES.get(lesson["kind"], lesson["kind"])
    what = lesson["what"]
    if what == LEVEL:
        text = f"{kind}: {LEVEL_NAMES.get(lesson['value'], lesson['value'])}"
    elif what == RULE:
        text = f"{kind}: no updates about \"{lesson['value']}\""
    elif what == SOONER_LESSON:
        text = f"{kind}: check sooner"
    elif what == SEEN:
        text = f"{kind}: skip what you already saw in the chat"
    elif what == PART:
        text = f"{kind}: no pushes {PART_WORDS.get(lesson['value'], lesson['value'])}"
    elif what == RESET:
        return "Forgot everything learned before this" if lesson["kind"] == prefs.EVERYTHING \
            else f"Forgot what was learned about {preference_words(lesson['kind'], lesson['value'], lesson.get('chat_title'))}"
    else:
        text = f"{kind}: {what}"
    return text + (f" ({lesson['cause']})" if lesson["cause"] and lesson["cause"] != "set" else "")


def preference_words(scope: str, value: str, chat_title: Optional[str] = None) -> str:
    """What a preference or a reset is about, in words for `pulse learned`;
    ``chat_title``: a chat place's title, when it's known."""
    if scope in (prefs.LOUD, prefs.QUIET):
        return f"how loudly {KIND_NAMES.get(value, value)} come up"
    if scope == prefs.HABIT:
        return f"when you act on {KIND_NAMES.get(value, value)}"
    if scope == "kind":
        return f"{KIND_NAMES.get(value, value)} items"
    if scope == "timely":
        return prefs.TIMELY_WORDS.get(value, value)
    if scope == "place":
        return (f"things from {chat_title or 'a chat'}" if value.startswith("chat:")
                else f"things about {value[5:]}" if value.startswith("area:")
                else f"things from {SOURCE_NAMES.get(value[7:], value[7:])}" if value.startswith("source:") else value)
    return "what Pulse brings up" if scope == "all" else value


def lesson_entry(lesson: dict) -> dict[str, Any]:
    return {"id": lesson["id"], "kind": lesson["kind"], "what": lesson["what"], "value": lesson["value"],
            "chat_id": lesson["chat_id"], "profile": lesson["profile"], "card_id": lesson["card_id"],
            "cause": lesson["cause"], "created_at": lesson["created_at"], "text": describe(lesson)}


def learned(pulse_store: store.PulseStore) -> list[dict]:
    """The lessons in force, newest first. A level lesson an even newer one
    replaced is left out (undoing that newer one brings it back), and so is
    a two-thumb step from before learning, which ``level`` ignores too."""
    current = {}
    for lesson in pulse_store.lessons(what=LEVEL):
        if lesson["cause"] not in STEPPED:
            current[lesson["kind"]] = lesson["id"]
    return [lesson_entry(lesson) for lesson in reversed(pulse_store.lessons())
            if lesson["what"] != LEVEL or current.get(lesson["kind"]) == lesson["id"]]


def levels(pulse_store: store.PulseStore) -> dict[str, str]:
    return {kind: level(pulse_store, kind) for kind in DEFAULT_LEVELS}
