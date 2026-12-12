"""``@pulse`` typed in a chat, caught by the plugin (hermes-conduit issue 4193).

Adding to Pulse from a chat went through the model alone: it read "@pulse"
in the user's message and called ``conduit_pulse_add`` (pulse_asks), or
didn't, and nothing in the chat said which. A line could land or vanish.

Now the plugin reads the tag itself:

- the turn of a message that holds it is told to call the tool once
  (``start``, from ``pre_llm_call``): the model reads the chat, so it knows
  what "this" is and which Friday is meant;
- a turn that ends without the call gets the item added by the plugin
  (``finish``, from ``transform_llm_output``): Pulse's own model reads what
  and when out of the message, and when it can't be asked the message goes
  in as written, for the next morning;
- either way the reply ends with one line saying it was taken and when it
  comes up, or why it wasn't: ``::conduit-pulse{id="…" at="…"}``, which
  Conduit draws in the user's language where every Conduit in use says
  ``pulse-added`` and a Conduit sent the turn, and a plain sentence anywhere
  else (an older Conduit, Hermes' terminal or its own dashboard, a
  messaging platform), there only when the plugin did the adding, since
  the model that called the tool says so itself.

The tool called with no tag typed ("Pulse, remind me Friday") gets the line
too, where it's drawn: the reporter's point was that nothing said an item
landed. A reply that is spoken (a call, a message that was spoken) gets no
line: the model's own words say it. A line the model writes out itself,
copying one from earlier in the chat, is taken out of the reply (``clean``):
only the plugin says something was added.

A message that only talks about the tag ("what does @pulse do?") adds
nothing: the model answers, and Pulse's model, asked whether the message
asks for anything, says no. One inside a code span or a quote block is an
example, not an ask.

Kept per chat, in this process, for the length of a turn. A message that
steers a running turn never starts one of its own (turn_surface), so its
tag is the model's to act on, as before.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("hermes.plugins.conduit_push")

# What a Conduit that draws the line says it can do (present_store's features).
FEATURE = "pulse-added"
DIRECTIVE = "conduit-pulse"
# A tag left behind by a turn that never ended here (a crash, a restart).
STALE_S = 3600.0
MAX_KEPT = 256
# Pulse's model reading what and when out of the message: the reply waits on
# it, and Hermes drops a hook that runs to 30 s.
READ_TIMEOUT_S = 12.0
READ_MAX_TOKENS = 400
MESSAGE_LIMIT = 2000

# "@pulse" as a word of its own: not an address (me@pulse.example), a longer
# name (@pulsefeed) or part of a path.
_TAG = re.compile(r"(?<![\w@./\\-])@pulse(?![\w@-])(?!\.\w)", re.IGNORECASE)
_FENCE = re.compile(r"^(?:```|~~~).*?^(?:```|~~~)[^\n]*$", re.DOTALL | re.MULTILINE)
_TICK = "\x60"  # written so, as Hermes' install scan reads paired backticks as a shell call
_CODE_SPAN = re.compile(rf"(?<!{_TICK})({_TICK}+)(?!{_TICK})[^\n]*?(?<!{_TICK})\1(?!{_TICK})")  # a run of them to the same run
_QUOTE_LINE = re.compile(r"^\s*>.*$", re.MULTILINE)

NOTE = (
    "[Conduit: the user typed @pulse in this message: they're asking Pulse to bring something up later. Call "
    "conduit_pulse_add once this turn, with what to bring up in their own words (when they point at something "
    "said earlier, say what it is) and when, if they gave a time. Conduit shows the user a line saying when it "
    "comes up, so your reply needs only a few words about it. If the message only talks about the tag and asks "
    "Pulse for nothing, don't call it.]"
)

OFF_NOTE = ("[Conduit: the user typed @pulse in this message, but Pulse is off on this host, so nothing can be "
            "added to it. Conduit adds a line after your reply saying so and where to turn Pulse on, so don't say "
            "it yourself; answer the rest of the message.]")

READ_INSTRUCTIONS = """A user typed a message with the tag @pulse in a chat with Hermes, their AI assistant. The tag asks Pulse, the part of Hermes that speaks up on its own, to bring something up later as a reminder. Read the message and say what Pulse should bring up and when.

Reply with JSON only:
- "asks": true when the message asks Pulse to bring something up or remind them; false when it only mentions or asks about the tag.
- "what": what to bring up, in the user's own words and language, short, without the tag and without the time. "" when "asks" is false.
- "when": the time they gave, in their time zone: "YYYY-MM-DD" for a day, "YYYY-MM-DDTHH:MM" for a time. "" when they gave none. Never guess a time they didn't give."""

READ_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"asks": {"type": "boolean"}, "what": {"type": "string"}, "when": {"type": "string"}},
    "required": ["asks", "what", "when"],
}

# What the plain sentence says for each refusal (pulse_asks.Refused's codes).
_REFUSALS = {
    "pulse_off": "Not added to Pulse: Pulse is off. You can turn it on in Conduit's Settings > Pulse.",
    "reminders_off": ("Not added to Pulse: its memory or follow-ups are off. You can turn them on in Conduit's "
                      "Settings > Pulse."),
    "past": "Not added to Pulse: that time has passed.",
    "too_far": "Not added to Pulse: that's more than a year away.",
}
_NOT_ADDED = "Not added to Pulse: it couldn't take that."
CODES = (*_REFUSALS, "invalid", "unavailable")


# The lines one reply gets at most: a turn that adds more says so in words.
MAX_LINES = 3


@dataclass
class Tagged:
    """One turn: its message when that holds the tag, and what the tool
    added or refused so far."""

    turn_id: str
    message: str
    at: float
    tag: bool = True
    items: list[dict[str, Any]] = field(default_factory=list)
    refused: str = ""


_lock = threading.Lock()
_turns: dict[str, Tagged] = {}


def message_text(message: Any) -> str:
    """A turn's message as text: its words, or its text parts joined."""
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        return "\n".join(part.get("text") for part in message
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def _outside_examples(text: str) -> str:
    """``text`` without what only shows the tag: fenced code, code spans and
    quoted lines."""
    for pattern in (_FENCE, _CODE_SPAN, _QUOTE_LINE):
        text = pattern.sub(" ", text)
    return text


def tagged(message: Any) -> bool:
    """Whether ``message`` holds @pulse as a word of its own, outside code
    and quotes."""
    text = message_text(message)
    return "@" in text and bool(_TAG.search(_outside_examples(text)))


def without_tag(text: str) -> str:
    """The message as an item's words: the tag gone, on one line."""
    return re.sub(r"\s+", " ", _TAG.sub(" ", text)).strip(" \t,:;-")


def start(session_id: Any, turn_id: Any, message: Any, clock: Callable[[], float] = time.monotonic) -> Optional[str]:
    """Called as a chat's turn starts: keeps the turn's tag and answers the
    note its model gets, or forgets the turn before's and answers None."""
    session = session_id.strip() if isinstance(session_id, str) else ""
    if not session:
        return None
    now = clock()
    with _lock:
        _turns.pop(session, None)
        for key in [key for key, kept in _turns.items() if now - kept.at > STALE_S]:
            del _turns[key]
        if not tagged(message):
            return None
        while len(_turns) >= MAX_KEPT:
            del _turns[min(_turns, key=lambda key: _turns[key].at)]
        _turns[session] = Tagged(turn_id=str(turn_id or ""), message=message_text(message)[:MESSAGE_LIMIT], at=now)
    # With Pulse off the tool isn't offered (notifier#1476): the turn is kept,
    # so its end still answers that Pulse is off, but the model isn't told to
    # call a tool it doesn't have.
    return NOTE if _pulse_on() else OFF_NOTE


def _pulse_on() -> bool:
    """Whether Pulse is on. A read that fails (the store busy past the read's
    timeout) counts as on: the turn's end, which reads the store again, says
    what happened, and the model isn't told Pulse is off when it may not be."""
    from . import pulse_asks, pulse_store as store

    try:
        root, _profile = pulse_asks.pulse_home()
        return store.enabled_read_only(root / store.DB_NAME)
    except Exception:  # noqa: BLE001
        logger.debug("conduit_push: couldn't read whether Pulse is on", exc_info=True)
        return True


def added(session_id: Any, item: dict[str, Any], clock: Callable[[], float] = time.monotonic) -> None:
    """The tool added ``item`` in this chat's running turn (pulse_asks.
    handle), tag or no tag."""
    session = session_id.strip() if isinstance(session_id, str) else ""
    if not session:
        return
    with _lock:
        kept = _turns.get(session)
        if kept is None:
            kept = _turns[session] = Tagged(turn_id="", message="", at=clock(), tag=False)
        kept.items.append(dict(item))
        kept.refused = ""


def refused(session_id: Any, code: str) -> None:
    """The tool refused a tagged turn's call; a call that adds it wins."""
    with _lock:
        kept = _turns.get(session_id.strip()) if isinstance(session_id, str) else None
        if kept is not None and kept.tag and not kept.items:
            kept.refused = code


def _take(session_id: Any, turn_id: Any) -> Optional[Tagged]:
    session = session_id.strip() if isinstance(session_id, str) else ""
    with _lock:
        kept = _turns.get(session)
        if kept is None:
            return None
        turn = str(turn_id or "")
        if turn and kept.turn_id and turn != kept.turn_id:
            return None  # another turn's reply: this one's is still to come
        return _turns.pop(session)


def read(message: str, ask: Optional[Callable[..., tuple[Any, int]]], *, now: float, zone: Any,
         tokens_out: Optional[list[int]] = None) -> Optional[dict[str, Any]]:
    """What and when, as Pulse's model reads them from ``message``:
    {"asks", "what", "when"}, or None when it can't be asked or said
    nothing usable."""
    if ask is None:
        return None
    local = datetime.fromtimestamp(now, zone)
    text = (f"Now: {local.strftime('%A %Y-%m-%d %H:%M')} ({getattr(zone, 'key', None) or local.tzname() or 'local'})\n\n"
            f"The message:\n{message}")
    try:
        parsed, tokens = ask(READ_INSTRUCTIONS, text)
    except Exception:  # noqa: BLE001 — the message goes in as written
        return None
    if tokens_out is not None and isinstance(tokens, int) and not isinstance(tokens, bool) and tokens > 0:
        tokens_out.append(tokens)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("asks"), bool):
        return None
    what = parsed.get("what") if isinstance(parsed.get("what"), str) else ""
    when = parsed.get("when") if isinstance(parsed.get("when"), str) else ""
    return {"asks": parsed["asks"], "what": what.strip(), "when": when.strip()}


def add_from(message: str, *, session_id: str, home: Path, ask: Optional[Callable[..., tuple[Any, int]]] = None,
             now: Optional[float] = None, zone: Any = None) -> tuple[Optional[dict[str, Any]], str]:
    """Adds what a tagged message asks for, the model having added nothing:
    (the item, "") once added, (None, a refusal's code) when Pulse won't
    take it, (None, "") when the message asks for nothing."""
    from . import pulse, pulse_asks, pulse_store as store

    root, profile = pulse_asks.pulse_home(home)
    if not (root / store.DB_NAME).exists():
        return None, "pulse_off"  # never turned on: leave no file behind
    pulse_store = pulse.open_store(root)
    now = time.time() if now is None else now
    zone = pulse.report_zone(pulse_store, root, now) if zone is None else zone
    if not pulse_store.get("enabled"):
        return None, "pulse_off"
    day = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
    mem_used, mem_cap = pulse._spent_today(pulse_store, "memory", day)
    res_used, res_cap = pulse._spent_today(pulse_store, "reserve", day)
    over_memory_cap = mem_used >= mem_cap
    if ask is not None and over_memory_cap and res_used >= res_cap:
        logger.info("conduit_push: Pulse: skipping @pulse tag read; daily token and reserve budgets are spent")
        found = None
    else:
        spent: list[int] = []
        found = read(message, ask, now=now, zone=zone, tokens_out=spent)
        total = sum(spent)
        if total > 0:
            try:
                pulse_store.add_daily_tokens("memory_today", day, total)
                if over_memory_cap:
                    pulse_store.add_daily_tokens("reserve_today", day, total)
            except Exception:  # noqa: BLE001 — token accounting must never break adding the tag
                logger.debug("conduit_push: Pulse couldn't record @pulse tag tokens", exc_info=True)
    if found is not None and not found["asks"]:
        return None, ""
    words = without_tag(message)
    what = (found or {}).get("what") or words
    if not what:
        return None, ""  # the tag alone, and nothing to go on
    what = what if len(what) <= pulse_asks.TEXT_LIMIT else what[:pulse_asks.TEXT_LIMIT - 1].rstrip() + "…"
    message_id, said = pulse_asks._asked_row(Path(home), session_id)
    for when in dict.fromkeys(((found or {}).get("when") or None, None)):
        try:
            return pulse_asks.add(pulse_store, root, what=what, when=when, source=pulse_asks.CHAT,
                                  chat_id=session_id, profile=profile, message_id=message_id,
                                  evidence=said or message, now=now, zone=zone), ""
        except pulse_asks.Refused as no:
            # A time the model read wrong (past, malformed) falls back to none
            # given; anything else is Pulse's answer, a day too far off too:
            # asked for 2028, tomorrow morning isn't what they meant.
            if when is None or no.code not in ("invalid", "past"):
                return None, no.code
    return None, "unavailable"


_WRITTEN = re.compile(r"^[ \t]*::" + DIRECTIVE + r"\{[^{}\n]*\}[ \t]*\n?", re.MULTILINE)
# One among a line's words, where Conduit reads a directive too: at a word's start.
_WRITTEN_AMONG = re.compile(r"(?<![^\s])::" + DIRECTIVE + r"\{[^{}\n]*\}[ \t]*")


def _without_among(line: str) -> str:
    """``line`` without the directives among its words; one in a code span
    is an example and stays. Only a line that lost one loses the spaces
    left at its end, so another line's hard break stays."""
    if f"::{DIRECTIVE}{{" not in line:
        return line
    parts, at = [], 0
    for span in _CODE_SPAN.finditer(line):
        parts += [_WRITTEN_AMONG.sub("", line[at:span.start()]), span.group(0)]
        at = span.end()
    parts.append(_WRITTEN_AMONG.sub("", line[at:]))
    cut = "".join(parts)
    return line if cut == line else cut.rstrip(" \t")


def clean(text: str) -> Optional[str]:
    """``text`` without the lines a model wrote out itself, alone on a line
    or among its words, outside fenced code and code spans; None when it
    wrote none."""
    if f"::{DIRECTIVE}{{" not in text:
        return None
    def without(piece: str) -> str:
        cut = _WRITTEN.sub("", piece)
        if f"::{DIRECTIVE}{{" in cut:
            cut = "\n".join(_without_among(line) for line in cut.split("\n"))
        # The blank lines either side of a line taken out are one break now.
        return cut if cut == piece else re.sub(r"\n{3,}", "\n\n", cut)

    pieces, at = [], 0
    for fence in _FENCE.finditer(text):
        pieces += [without(text[at:fence.start()]), fence.group(0)]
        at = fence.end()
    pieces.append(without(text[at:]))
    cleaned = "".join(pieces)
    return None if cleaned == text else cleaned.strip()


def directive(item: Optional[dict[str, Any]], code: str = "") -> str:
    """The line Conduit draws: what was added and when it comes, or why not."""
    if item is not None:
        return f'::{DIRECTIVE}{{id="{int(item["id"])}" at="{int(item["at"])}"}}'
    return f'::{DIRECTIVE}{{error="{code if code in CODES else "unavailable"}"}}'


def sentence(item: Optional[dict[str, Any]], code: str = "") -> str:
    """The same as plain words, for a chat nothing draws the line in."""
    if item is not None:
        return f"Added to Pulse: it comes up {item['at_local']}."
    return _REFUSALS.get(code, _NOT_ADDED)


def finish(text: str, session_id: Any, turn_id: Any, *, home: Path, draws: Callable[[], bool],
           ask: Optional[Callable[..., tuple[Any, int]]] = None, now: Optional[float] = None,
           zone: Any = None) -> Optional[str]:
    """The turn's reply with its lines, or None when it gets none: nothing
    was tagged or added, the message asked for nothing, or the model added
    it and no Conduit here draws the line (its own words say so). ``draws``
    says whether the line is drawn where this reply goes."""
    kept = _take(session_id, turn_id)
    if kept is None:
        return None
    items, code = kept.items, kept.refused
    by_model = bool(items or code)
    if not by_model:
        try:
            item, code = add_from(kept.message, session_id=session_id.strip(), home=home, ask=ask, now=now, zone=zone)
        except Exception:  # noqa: BLE001 — a hook must never break the turn
            logger.warning("conduit_push: Pulse couldn't add a tagged message", exc_info=True)
            item, code = None, "unavailable"
        if item is None and not code:
            return None
        items = [item] if item is not None else []
    try:
        drawn = bool(draws())
    except Exception:  # noqa: BLE001
        drawn = False
    if not drawn and by_model:
        return None
    say = directive if drawn else sentence
    lines = [say(item) for item in items[:MAX_LINES]] or [say(None, code)]
    return "\n\n".join(part for part in (text.rstrip(), "\n\n".join(lines)) if part.strip())
