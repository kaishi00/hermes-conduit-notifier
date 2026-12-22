"""Keeping a film's Plan written down from the chat a bot talks about it in.

Conduit Studio's Plan is the film written down: pages of Markdown (Start
here, Script, Characters and look, Decisions and any the person names) that
the next agent reads on join and the person reads in the Plan tab. The person
settles most of it by talking with the bot in the film's chat ("<film> ·
Studio", which Studio pins the bot to), and nothing there reminded the bot to
write it down (Eric, 2026-12-16: "there's nothing that really enforces or
reminds the agent to actually fill out the stuff in the left").

So a turn of a film's chat is told up to three things (``note``):

- what the Plan is and what goes on which page, as standing guidance, told
  once while the chat still holds it (standing_notes);
- every ``NUDGE_EVERY`` of the user's messages since the chat last wrote a
  page, a short nudge naming the starter pages still unwritten. Each nudge
  is told on its own turn only, so the chat holds one every few messages at
  most, never one a turn;
- where the Cut lags behind what the user approved (Studio's ``outOfStep``
  in the film's view: a shot playing an older version than one approved,
  approved work nothing plays), told again only when that changes, since
  nothing approved on the shelf reaches the Cut by itself (Eric,
  2026-12-16: "nothing really tells it to keep stage and cut up to date").

Which chat is a film's comes from the films' copies on this host
(studio_store.FilmStore): each film's record lists its agents, a Hermes bot
with the chat Studio pinned it to (``chat``, its session id) and the title
Studio gave that chat (``chatName``, which a compaction carries into the new
session). Only what the note needs is read from a record, once per write of
it.
"""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import standing_notes, work_coord
from .studio_store import FILMS, ID_RE, _summary, host_root

TOOL = "conduit_studio"
# The pages every film starts with, as Studio names them (desktop's PAGE_STARTERS).
START_HERE = "Start here"
STARTERS = (START_HERE, "Script", "Characters and look", "Decisions")
# The user's messages between nudges, counted since the chat last wrote a page.
NUDGE_EVERY = 3
# The most films read for a turn.
MAX_FILMS = 200
# The most of Studio's lines on where the Cut lags that a note carries, and the longest.
MAX_LINES = 10
MAX_LINE = 300


def _films_plan(record: Any) -> Optional[dict[str, Any]]:
    """What the note needs of a film's record: its title, its Hermes bots'
    chats and its pages' names."""
    if not isinstance(record, dict):
        return None
    view = record.get("view") if isinstance(record.get("view"), dict) else {}
    bots = []
    for agent in view.get("agents") or ():
        if not isinstance(agent, dict) or agent.get("kind") != "hermes" or agent.get("state") == "gone":
            continue
        chat = agent.get("chat") if isinstance(agent.get("chat"), str) else ""
        name = agent.get("chatName") if isinstance(agent.get("chatName"), str) else ""
        if chat or name:
            bots.append({"chat": chat, "chat_name": name,
                         "profile": agent.get("profile") if isinstance(agent.get("profile"), str) else ""})
    pages = [p.get("name") for p in view.get("pages") or ()
             if isinstance(p, dict) and isinstance(p.get("name"), str) and str(p.get("text") or "").strip()]
    # where the Cut lags behind what the user approved, as Studio works it out (Production.outOfStep)
    lines = view.get("outOfStep")
    kept = (line for line in (lines if isinstance(lines, list) else []) if isinstance(line, str) and line.strip())
    behind = [" ".join(line.split())[:MAX_LINE] for line in itertools.islice(kept, MAX_LINES)]
    return {"title": " ".join(str(record.get("title") or view.get("title") or "").split()) or "Film",
            "bots": bots, "pages": pages, "behind": behind}


def film_of(home: Path | str, session_id: str, profile: str, title: Callable[[str], str]) -> Optional[dict[str, Any]]:
    """The film whose chat this session is, for this profile's bot, or None.
    A session Studio pinned is matched by its id; one a compaction started
    by the title Studio gave the chat (``title`` reads it, only when some
    film of this profile's could match that way)."""
    if not session_id:
        return None
    root = host_root(home) / "conduit-studio" / FILMS
    if not root.is_dir():
        return None
    by_name = []
    # the films' lock files sit beside their folders: only film folders count toward the limit
    folders = sorted(folder for folder in root.iterdir() if ID_RE.match(folder.name) and folder.is_dir())
    read = 0
    for folder in folders:
        film = _summary(folder / "film.json", _films_plan)
        if not film:
            continue
        read += 1
        if read > MAX_FILMS:
            break
        for bot in film["bots"]:
            if bot["profile"] and profile and bot["profile"] != profile:
                continue
            if bot["chat"] == session_id:
                return film
            if bot["chat_name"]:
                by_name.append((bot["chat_name"], film))
    if by_name:
        named = title(session_id)
        for chat_name, film in by_name:
            if named and named == chat_name:
                return film
    return None


def _args(call: Any) -> dict[str, Any]:
    function = call.get("function") if isinstance(call, dict) else None
    if not isinstance(function, dict) or function.get("name") != TOOL:
        return {}
    args = function.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args, strict=False)
        except (ValueError, RecursionError):
            return {}
    return args if isinstance(args, dict) else {}


def _failed(content: Any) -> bool:
    """Whether a ``conduit_studio`` result says the call didn't go through:
    ``ok: false``, or not the tool's JSON at all (a failure Hermes wrote)."""
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return True
    return isinstance(content, dict) and content.get("ok") is False


STUDIO_SAYS = ("[Conduit Studio]", "Conduit Studio:")  # how Studio's own notes and handoff start
# A note of Studio's that quotes the person (an answer, or a batch's changes) closes its last quote with
# `". Call <its notes tool> `: the note runs from its start to there, whatever the quotes hold (an odd `"`,
# line breaks, a `". Call ` of the person's own), and on through the older notes it names after that
# ("Still open from before: …"), which quote too. The tool names and closing sentence are the engine's
# (studio_engine/studio-engine.mjs deliver() and stillOpen(); tests/test_studio_plan_note.py ties them).
_STUDIO_NOTES_CALLS = ("conduit_studio with action notes", "studio_notes")
_QUOTING_NOTE = re.compile(
    r'^[ \t]*(?:\[Conduit Studio\]|Conduit Studio:)[^\n]*?".*?"\. Call (?:'
    + "|".join(map(re.escape, _STUDIO_NOTES_CALLS)) + r') to (?:read the whole thread|get them)'
    r'(?:[^\n]*? Still open from before: .*?The same call returns them; close each once it is handled\.|[^\n]*)',
    re.S | re.M,
)


def steered_words(text: str) -> str:
    """The user's own words in a steered row: Hermes' out-of-band wrapper
    and any Studio note steered with them taken out, or '' when the row
    holds only Studio's note (work_tool quotes them, notifier #1727's
    review)."""
    # Only the wrapper's markers go: a steer that opens with indented code keeps that line's indent
    said = work_coord.STEER_OPEN_INLINE.sub("", text).replace(work_coord.STEER_CLOSE, "")
    # Studio quotes the person in its note ("…"), line breaks and all: those lines are its note's
    said = _QUOTING_NOTE.sub(STUDIO_SAYS[1], said)
    # The user's lines as they wrote them (code keeps its indent); stripped only to find Studio's
    kept = [line for line in said.splitlines() if not line.strip().startswith(STUDIO_SAYS)]
    return "\n".join(kept).strip("\n").rstrip()


def _not_theirs(message: dict[str, Any]) -> bool:
    """A row the user didn't write: a hidden turn (Studio's handoff, a poke),
    Studio's note steered into a running turn (Hermes wraps a steer in its
    out-of-band markers), a row of another kind Hermes or Conduit writes (a
    finished background task), or one Hermes writes itself with none (its
    compaction summary, its continue nudges). The user's own steered words
    count, also when Hermes saved them in one row with Studio's note."""
    shown, text = message.get("display_kind"), _text(message.get("content"))
    if shown == "steer":
        # an empty steer holds nothing the user said either
        return not steered_words(text)
    # as work_coord reads the user's words: only rows with no kind, and not Hermes' own
    return shown is not None or work_coord.hermes_own(text)


def messages_since_page(history: Iterable[Any]) -> int:
    """The user's messages in *history* since this chat last wrote a page of
    the Plan (``conduit_studio`` with action page and text, whose result
    came back and didn't say it failed), newest last. Rows the user didn't
    write (Studio's hidden handoff and pokes, its steered notes, Hermes' own
    summary and nudges) aren't the user's and don't count. The whole history
    is read until that write, so a long chat keeps the nudge's cadence.
    Hermes hands the hook a history that ends with this turn's own message;
    ``note`` counts it when one doesn't."""
    count = 0
    done: set[Any] = set()  # results come after their call, so the reverse walk sees them first
    for message in reversed(list(history or ())):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "tool":
            if message.get("tool_call_id") and not _failed(message.get("content")):
                done.add(message.get("tool_call_id"))
        elif role == "assistant":
            for call in message.get("tool_calls") or ():
                args = _args(call)
                if (args.get("action") == "page" and isinstance(args.get("text"), str)
                        and isinstance(call, dict) and call.get("id") in done):
                    return count
        elif role == "user" and not _not_theirs(message):
            count += 1
    return count


def guidance(film: str) -> str:
    """What the Plan is and what goes on which page: the same every turn."""
    return (
        f"[Conduit Studio's Plan for “{film}”: this chat is the film's chat in Studio, and its Plan (the pages "
        "the user sees on the left of Studio's Plan tab) is the film written down, what the next agent reads to "
        "know it and what the user reads to see you understood. When you and the user settle something here, write "
        f"it on its page with {TOOL} (action page, page, text; append=true adds to the end) in that same turn, not "
        "later: what the film is, where it stands, what's next and the rules anyone working on it keeps on Start "
        "here; dialogue, narration, lyrics with their times and on-screen text on Script; who is in it and how it "
        "looks (palette, style, references) on Characters and look; what was chosen or turned down and why on "
        "Decisions. Read a page before replacing it; nothing settled, nothing to write. The Stage and the Cut play "
        "the plan, and nothing the user approves on the shelf reaches it by itself: when they approve a version, put "
        f"it in the plan ({TOOL}, action plan) in that turn too.]"
    )


def behind(film: dict[str, Any]) -> Optional[str]:
    """Where the film's Cut lags behind what the user approved, or None when
    it's in step: told again only when that changes (``unless_told``), since
    nothing the user approves on the shelf reaches the Cut by itself."""
    if not film.get("behind"):
        return None
    return (f"[Conduit Studio: the Cut of “{film['title']}” is behind what the user approved. "
            + " ".join(film["behind"])
            + f" Put each in the plan with {TOOL} (action plan; a scene's asset is the slot, with its version) in "
            "this turn, or tell the user why it stays out.]")


def nudge(film: dict[str, Any], since: int) -> Optional[str]:
    """The nudge for a turn ``since`` user messages after the chat's last page
    write (this turn's counted), or None on the turns between."""
    if since < NUDGE_EVERY or since % NUDGE_EVERY:
        return None
    written = {name.lower() for name in film["pages"]}
    unwritten = [name for name in STARTERS if name.lower() not in written]
    missing = ""
    if unwritten:
        names = ", ".join(unwritten[:-1]) + (" and " if len(unwritten) > 1 else "") + unwritten[-1]
        missing = f" {names} {'is' if len(unwritten) == 1 else 'are'} not written yet."
    return (
        f"[Conduit Studio's Plan: the user has sent {since} messages in this chat since it last wrote a page of the Plan.{missing} "
        "If anything was settled since (a line of the script, a look, a decision), write it on its page now, in "
        "this turn; if nothing was, carry on.]"
    )


def _text(content: Any) -> str:
    """A message's text, from a string or a list of content blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part["text"] for part in content
                       if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str))
    return ""


def _this_turn(history: list[Any], user_message: Any) -> Optional[dict[str, Any]]:
    """The row in *history* that is this turn's own message, as Hermes hands
    it, or None when the history doesn't end with it."""
    for message in reversed(history):
        if isinstance(message, dict) and message.get("role") == "user":
            if user_message is None:
                return message
            content, said = _text(message.get("content")), _text(user_message)
            return message if content == said or (said.strip() != "" and content.endswith(said)) else None
        if isinstance(message, dict) and message.get("role") == "assistant":
            return None
    return None


def note(home: Path | str, session_id: str, profile: str, history: Any, title: Callable[[str], str],
         told: standing_notes.Told = standing_notes.never_told, user_message: Any = None) -> Optional[str]:
    """This turn's Plan note for a film's chat, or None for any other chat."""
    film = film_of(home, session_id, profile, title)
    if film is None:
        return None
    rows = history if isinstance(history, list) else []
    turn = _this_turn(rows, user_message)
    since = messages_since_page(rows) + (0 if turn is not None else 1)
    # a hidden turn (Studio's handoff or a poke) isn't the user talking: the nudge waits for them
    hidden = turn is not None and _not_theirs(turn)
    lag = behind(film)
    parts = [standing_notes.unless_told(guidance(film["title"]), told), None if hidden else nudge(film, since),
             standing_notes.unless_told(lag, told) if lag else None]
    return "\n\n".join(part for part in parts if part) or None
