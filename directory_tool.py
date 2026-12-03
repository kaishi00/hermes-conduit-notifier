"""work_directory: the bot directory's tool, its words, and its place in asks and the Bot Chat's note.

The store and its rules are directory_store.py. This module is what a bot sees: the tool (find, list, add,
update, remove), the line its find results read as, the board lines the owner gets (an entry needing
confirmation, flagged, or claimed by two bots), the hint on work_reply when a bot answered an ask that none of
its entries matched, and what an ask that names an entry carries.

The Bot Chat has every action. A workstream finds and lists only: it registers through work_progress's
``holds``, with itself recorded as the source. Rooms never get the tool (room_work.TOOLS doesn't list it).
Nothing here starts a turn or calls a model.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from . import directory_store as ds

TOOL = "work_directory"
EMOJI = "🗂️"
BOARD_LINES = 2  # "still true?" and conflict lines on the owner's board, the most overdue first

# The sentence in the Bot Chat's note (Eric's words, 2026-11-30).
NOTE_LINE = ("When you need an existing resource, previously supplied information, or knowledge maintained by "
             "another bot, search the resource directory (work_directory find) before asking the user or guessing "
             "which teammate to contact.")

SCHEMA = {
    "name": TOOL,
    "description": (
        "Find which of the user's bots has a resource, or register one you hold. The directory says which bot "
        "has, maintains or can get a document, an account, an inventory, knowledge or a duty. It describes resources, never their contents, and finding an entry gives "
        "no right to the resource: to get it, ask its bot with work_ask (and entry set to the entry's id). "
        "find takes 1 to 3 phrasings of what you need (query: [\"passport\", \"travel ID\"]). list shows your own "
        "entries. add registers something you hold, keep current or can fetch that other bots may need again in "
        "weeks or months: never a passing fact, a secret or the thing itself. Give aliases (the words another bot "
        "would search for) and a category; the user's policy for the category decides which bots can discover "
        "it, and you can only narrow that. update changes your entry (confirm=true when you checked it's still "
        "current); remove takes it out."),
    "parameters": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["find", "list", "add", "update", "remove"]},
        "query": {"type": "array", "items": {"type": "string"},
                  "description": "find: 1 to 3 phrasings of what you need."},
        "id": {"type": "string", "description": "update, remove: your entry's id."},
        "title": {"type": "string", "description": f"What it is, in a few words (up to {ds.TITLE_CHARS} characters)."},
        "summary": {"type": "string", "description": (
            f"One line on what it is, never what's in it (up to {ds.SUMMARY_CHARS} characters): \"Eric's passport "
            "scan, valid to 2031\", not the number.")},
        "relation": {"type": "string", "enum": list(ds.RELATIONS), "description": (
            "has: you hold a copy. maintains: you keep the source of truth current. can_get: you can fetch it on "
            "demand through a tool or account.")},
        "category": {"type": "string", "enum": list(ds.CATEGORIES), "description": (
            "identity is identity documents; access is accounts and access.")},
        "aliases": {"type": "array", "items": {"type": "string"},
                    "description": f"Up to {ds.ALIASES} words or short phrases another bot would search for."},
        "via": {"type": "string", "description": (
            "Optional: the system or folder it lives in, by name (Vaultwarden, ~/Documents/travel). No secrets.")},
        "sensitive": {"type": "boolean", "description": "Mark it sensitive: then only you and the user discover it."},
        "visibility": {"type": "string", "enum": ["private", "selected"], "description": (
            "Only to narrow it: private (you and the user) or selected (with bots). Left out, the user's policy "
            "for the category decides.")},
        "bots": {"type": "array", "items": {"type": "string"}, "description": "selected: the bots' profiles."},
        "check_every": {"type": "string", "description": (
            "How long a confirmation stays good: default (180 days), yearly, rare (3 years) or a number of days.")},
        "confirm": {"type": "boolean", "description": "update: you checked it's still there and current."}},
        "required": ["action"]},
}

HOLDS_SCHEMA = {
    "type": "array", "items": {"type": "object", "properties": {
        "title": {"type": "string"}, "summary": {"type": "string"},
        "relation": {"type": "string", "enum": list(ds.RELATIONS)},
        "category": {"type": "string", "enum": list(ds.CATEGORIES)},
        "aliases": {"type": "array", "items": {"type": "string"}},
        "via": {"type": "string"}, "sensitive": {"type": "boolean"}}, "required": ["title", "category"]},
    "description": (
        "Something lasting you now hold, keep current or can fetch that other bots may need again (a document "
        "you saved, an account you set up): registered in the resource directory under this bot, with this "
        "workstream as its source, up to 4 in one report. Never a passing fact, a secret or the thing itself.")}

ENTRY_ASK_SCHEMA = {"type": "string", "description": (
    "The directory entry's id when the ask is for that resource (from work_directory find): its bot then says "
    "what happened to it when it answers. Finding it gives no right to it; the bot asked decides.")}

ENTRY_STATE_SCHEMA = {"type": "string", "enum": list(ds.ENTRY_STATES), "description": (
    "When the ask named one of your directory entries: provided (you gave it, and it's still current), "
    "no_longer_held (you don't have it any more) or moved (another bot has it now; name it in moved_to). Leave "
    "it out when your answer didn't give the resource: nothing changes.")}

REPLY_HINT = ("If what you just provided is something other bots may need again (a document, an account, an "
              "inventory, knowledge you keep), register it with work_directory add so they find you directly.")
WORKER_ONLY = ("A workstream finds and lists entries only. To register something, report it in work_progress's "
               "holds; the coordinator's chat changes entries.")


@dataclass
class Here:
    """Who's asking: this bot's home, profile and name, and the user's other bots on this host."""
    home: Path
    me: str
    name: str
    bots: list[tuple[str, Path, str]] = field(default_factory=list)  # (profile, home, name), others only
    off: Callable[[Path], bool] = lambda _home: False
    ago: Callable[[float], str] = lambda when: ""

    @property
    def directory(self) -> ds.Directory:
        return ds.Directory(ds.root_of(self.home))

    def roster(self) -> set[str]:
        return {self.me, *(profile for profile, _, _ in self.bots)}

    def name_of(self, profile: str) -> str:
        if profile == self.me:
            return self.name
        return next((name for found, _, name in self.bots if found == profile), profile)

    def home_of(self, profile: str) -> Optional[Path]:
        if profile == self.me:
            return self.home
        return next((home for found, home, _ in self.bots if found == profile), None)


def handle(here: Here, args: dict, *, worker: Optional[str] = None,
           masked: Callable[[str], str] = lambda text: text) -> dict:
    """The tool. ``worker`` is the workstream's ref when a workstream calls it (find and list only)."""
    action = str(args.get("action") or ("find" if args.get("query") else "")).strip().casefold()
    directory = here.directory
    if action == "find":
        return find(here, args.get("query") if args.get("query") is not None else args.get("text"))
    if action == "list":
        return {"ok": True, "entries": [_own_row(here, entry) for entry in directory.owned(here.me)],
                "note": (f"Your {len(directory.owned(here.me))} entries (at most {ds.MAX_LIVE}). They describe "
                         "resources, never contents.")}
    if worker is not None:
        return {"ok": False, "error": "workstream", "note": WORKER_ONLY}
    try:
        if action == "add":
            return add(here, args, source="Bot Chat", masked=masked)
        if action == "update":
            refused = _secret(args, masked)
            if refused:
                return refused
            confirm = ds.truthy(args.get("confirm"))
            entry = directory.update(here.me, str(args.get("id") or ""), _fields(args), by="bot", confirm=confirm)
            return {"ok": True, "entry": _own_row(here, entry),
                    "note": "Updated." + (" Confirmed as current." if confirm else "")}
        if action == "remove":
            directory.remove(here.me, str(args.get("id") or ""))
            return {"ok": True, "note": "Removed. Other bots won't find it any more."}
    except ds.DirectoryFull:
        return _full(here)
    except ds.DirectoryError as error:
        return {"ok": False, "error": "refused", "note": f"{error} Nothing was changed."}
    return {"ok": False, "error": "action", "note": "action is find, list, add, update or remove."}


def _fields(args: dict) -> dict:
    keys = ("title", "summary", "relation", "category", "aliases", "via", "sensitive", "visibility", "bots",
            "check_every")
    return {key: args[key] for key in keys if key in args}


def _secret(args: dict, masked: Callable[[str], str]) -> Optional[dict]:
    for key in ("title", "summary", "via", "aliases"):
        value = args.get(key)
        texts = value if isinstance(value, list) else [value]
        for text in texts:
            if isinstance(text, str) and text and masked(text) != text:
                return {"ok": False, "error": "secret",
                        "note": f"The {key} looks like it holds a secret. An entry describes a resource, never its "
                                "contents or credentials. Nothing was changed."}
    return None


def add(here: Here, args: dict, *, source: str, masked: Callable[[str], str] = lambda text: text) -> dict:
    refused = _secret(args, masked)
    if refused:
        return refused
    directory = here.directory
    try:
        entry = directory.add(here.me, _fields(args), source=source)
    except ds.DirectoryFull:
        return _full(here)
    except ds.DirectoryError as error:
        return {"ok": False, "error": "refused", "note": f"{error} Nothing was registered."}
    directory.count("registered")
    note = f"Registered. {_who_sees(here, entry, directory)}"
    clash = directory.conflicts(entry, viewer=here.me, roster=here.roster())
    if clash:
        other = clash[0]
        note += (f" {here.name_of(other['owner'])} already maintains «{other['title']}». If you only hold a copy or "
                 "can fetch it, change relation to has or can_get; if it moved to you, tell them with work_tell. "
                 "Both show as a conflict until one changes.")
    return {"ok": True, "id": entry["id"], "entry": _own_row(here, entry), "note": note}


def _full(here: Here) -> dict:
    entries = sorted(here.directory.owned(here.me),
                     key=lambda entry: (int(entry.get("asked") or 0), float(entry.get("confirmed_at") or 0)))
    oldest = [{"id": entry["id"], "title": entry["title"], "asked": entry["asked"],
               "confirmed": here.ago(entry["confirmed_at"])} for entry in entries[:5]]
    return {"ok": False, "error": "full", "least_used": oldest,
            "note": (f"You already have {ds.MAX_LIVE} entries, the most a bot keeps. Remove one that's no longer "
                     "true or needed first (least asked and longest unconfirmed listed), or tell the user. Nothing "
                     "was registered.")}


def _who_sees(here: Here, entry: dict, directory: Optional[ds.Directory] = None) -> str:
    directory = directory or here.directory
    level, bots = directory.visibility(entry)
    category = ds.CATEGORY_NAMES.get(entry["category"], entry["category"])
    if level == "my_bots":
        who = "all of the user's bots can discover it"
    elif level == "selected":
        who = "only " + ", ".join(here.name_of(bot) for bot in sorted(bots)) + " can discover it"
    else:
        who = "only you and the user can discover it"
    why = "the user's policy for " + category if entry["visibility"] == "category" or entry.get(
        "visibility_by") == "user" else "your narrowing"
    return f"Visibility: {ds.LEVEL_NAMES[level]} ({why}): {who}."


def _state(here: Here, entry: dict, now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    owner = here.name_of(entry["owner"])
    if entry["flag"] == "no_longer_held":
        return f"{owner} said it no longer holds this"
    if entry["flag"] == "moved":
        return f"{owner} said it moved" + (f" to {entry['flag_detail']}" if entry.get("flag_detail") else "")
    checked = ""
    if entry.get("checked_at"):
        checked = ("file present " if entry.get("check_ok") else "file missing ") + here.ago(entry["checked_at"])
    if ds.needs_confirmation(entry, now):
        last = f"last confirmed {here.ago(entry['confirmed_at'])}"
        return "needs confirmation (" + "; ".join(part for part in (checked, last) if part) + ")"
    line = f"confirmed by {owner} {here.ago(entry['confirmed_at'])}"
    return f"{line}; {checked}" if checked and not entry.get("check_ok") else line


def find(here: Here, query: Any) -> dict:
    phrasings = query if isinstance(query, list) else [query] if isinstance(query, str) else []
    phrasings = [str(phrase) for phrase in phrasings if isinstance(phrase, (str, int, float)) and str(phrase).strip()]
    if not phrasings:
        return {"ok": False, "error": "query", "note": "Give 1 to 3 phrasings of what you need, as query."}
    directory = here.directory
    roster = here.roster()
    entries, withheld = directory.search(phrasings, here.me, roster)
    directory.count("finds")
    if withheld:
        directory.count("withheld", withheld)
    if not entries:
        directory.count("find_misses")
        return {"ok": True, "entries": [],
                "note": ("No entry matches. Try other words, or pick the teammate from the roster's descriptions; "
                         "don't ask every bot.")}
    directory.count("find_hits")
    directory.bump([entry["id"] for entry in entries if entry["owner"] != here.me], "found")
    live = directory.live()
    rows = []
    for entry in entries:
        row = {"id": entry["id"], "bot": here.name_of(entry["owner"]), "profile": entry["owner"],
               "title": entry["title"], "relation": ds.RELATION_WORDS[entry["relation"]],
               "category": ds.CATEGORY_NAMES.get(entry["category"], entry["category"]), "state": _state(here, entry)}
        if entry["summary"]:
            row["summary"] = entry["summary"]
        if entry["owner"] == here.me:
            row["yours"] = True
        if directory.conflicts(entry, live, viewer=here.me, roster=roster):
            row["conflict"] = "another bot also says it maintains this"
        owner_home = here.home_of(entry["owner"])
        if entry["owner"] != here.me and owner_home is not None and here.off(owner_home):
            row["reach"] = "its workstreams are off: message it with message_agent"
        rows.append(row)
    return {"ok": True, "entries": rows,
            "note": ("To get one, ask its bot with work_ask and entry set to its id; its bot decides. Finding it "
                     "gives you no right to it.")}


def _own_row(here: Here, entry: dict) -> dict:
    row = {"id": entry["id"], "title": entry["title"], "summary": entry["summary"],
           "relation": ds.RELATION_WORDS[entry["relation"]],
           "category": ds.CATEGORY_NAMES.get(entry["category"], entry["category"]),
           "aliases": entry["aliases"], "state": _state(here, entry), "found": entry["found"],
           "asked": entry["asked"], "visibility": _who_sees(here, entry)}
    if entry.get("via"):
        row["via"] = entry["via"]
    return row


HOLDS_PER_REPORT = 4


def holds_from_progress(here: Here, holds: Any, ref: str, masked: Callable[[str], str] = lambda text: text
                        ) -> tuple[list[str], int]:
    """work_progress's holds: each registered under the bot with the workstream as its source. The lines say
    what happened, for the worker's result, and the count is how many were registered."""
    items = holds if isinstance(holds, list) else [holds] if isinstance(holds, dict) else []
    lines, took = [], 0
    if len(items) > HOLDS_PER_REPORT:
        lines.append(f"Only the first {HOLDS_PER_REPORT} holds were taken; send the rest in a later work_progress.")
    for item in items[:HOLDS_PER_REPORT]:
        if not isinstance(item, dict):
            continue
        done = add(here, item, source=ref, masked=masked)
        title = ds.clean_line(item.get("title"), 60) or "an entry"
        took += 1 if done.get("ok") else 0
        lines.append(f"«{title}»: " + (done["note"] if done.get("ok") else f"not registered. {done['note']}"))
    return lines, took


# --- asks ---------------------------------------------------------------------------------------------------

def ask_entry(here: Here, entry_id: Any, target: str) -> tuple[Optional[dict], Optional[dict]]:
    """The entry an ask names, checked: one this bot may discover and the bot asked owns. (entry, refusal)."""
    if not entry_id:
        return None, None
    directory = here.directory
    entry = directory.get(str(entry_id))
    if entry is None or entry.get("deleted") or not directory.can_discover(entry, here.me):
        return None, {"ok": False, "error": "entry",
                      "note": "No entry you can find has that id. Leave entry out, or find it again. Nothing was sent."}
    if entry["owner"] != target:
        return None, {"ok": False, "error": "entry",
                      "note": (f"That entry is {here.name_of(entry['owner'])}'s, not this bot's. Ask "
                               f"{here.name_of(entry['owner'])}, or leave entry out. Nothing was sent.")}
    return entry, None


def ask_sent(here: Here, entry: Optional[dict]) -> None:
    """Counts an ask that named an entry, once it went: demand for the entry and the stage 3 metric."""
    if entry is None:
        return
    try:
        here.directory.bump([entry["id"]], "asked")
        here.directory.count("asks_from_find")
    except Exception:  # noqa: BLE001 — a count never fails the ask
        pass


def ask_line(entry: dict) -> str:
    return (f" It's about your directory entry «{entry['title']}» ({entry['id']}): when you answer, say what "
            "happened with entry_state (provided, no_longer_held or moved). Being found gives them no right to "
            "it; you decide.")


def reply_entry(here: Here, entry_id: Any, state: Any, moved_to: Any = "") -> str:
    """What the owner said of the entry an ask named; returns a line for its result."""
    if not entry_id:
        return ""
    if not state:
        return ""
    state = str(state).strip().casefold()
    if state not in ds.ENTRY_STATES:
        return " entry_state is provided, no_longer_held or moved; the entry wasn't changed."
    directory = here.directory
    entry = directory.get(str(entry_id))
    if entry is None or entry["owner"] != here.me:
        return ""
    removed = " You removed that directory entry since the ask, so nothing changed there."
    if entry.get("deleted"):
        return removed
    if directory.mark(entry["id"], state=state, detail=str(moved_to or "")) is None:
        return removed
    directory.count(f"entry_{state}")
    if state == "provided":
        return f" «{entry['title']}» is confirmed as current."
    if state == "moved":
        return (f" «{entry['title']}» is marked as moved. Remove it with work_directory remove once the bot that "
                "has it registered it.")
    return f" «{entry['title']}» is marked as no longer held. Remove it with work_directory remove."


_ASK_FILLER = frozenset({"have", "does", "what", "where", "which", "with", "your", "about", "again",
                         "could", "would", "there", "this", "that", "know", "anyone", "please", "need"})


def reply_hint(here: Here, ask_text: str, had_entry: bool) -> str:
    """The hint on work_reply when the ask named no entry and none of this bot's entries matches it."""
    if had_entry:
        return ""
    words = [word for word in ds.words(ask_text) if len(word) > 3 and word not in _ASK_FILLER][:8]
    if not words:
        return ""
    # Any two neighbouring words of the ask matching one of this bot's entries means it has one for this.
    pairs = [" ".join(words[i:i + 2]) for i in range(max(1, len(words) - 1))]
    try:
        entries = []
        for start in range(0, len(pairs), ds.PHRASINGS):
            entries, _ = here.directory.search(pairs[start:start + ds.PHRASINGS], here.me, {here.me}, limit=1)
            if entries:
                break
    except Exception:  # noqa: BLE001 — a hint is never worth failing a reply
        return ""
    return "" if entries else " " + REPLY_HINT


# --- the board ----------------------------------------------------------------------------------------------

def board_lines(here: Here) -> list[str]:
    """The owner's lines on its Bot Chat note: at most two, flagged first, then the most overdue."""
    directory = here.directory
    try:
        directory.sweep_files(here.me, here.home)
        mine = directory.owned(here.me)
    except Exception:  # noqa: BLE001 — the note never fails for it
        return []
    if not mine:
        return []
    now = time.time()
    live = directory.live()
    roster = here.roster()
    lines: list[tuple[int, float, str]] = []
    for entry in mine:
        title = entry["title"]
        if entry["flag"] == "no_longer_held":
            lines.append((0, 0.0, f"- Directory: you said you no longer hold «{title}» ({entry['id']}): remove it."))
        elif entry["flag"] == "moved":
            to = f" to {entry['flag_detail']}" if entry.get("flag_detail") else ""
            lines.append((0, 0.0, f"- Directory: «{title}» ({entry['id']}) moved{to}: remove or update yours."))
        elif entry["flag"] == "check_failed":
            lines.append((1, 0.0, f"- Directory: {entry.get('via') or 'the file'} for «{title}» ({entry['id']}) "
                                  "is missing: update or remove the entry."))
        else:
            clash = directory.conflicts(entry, live, viewer=here.me, roster=roster)
            if clash:
                lines.append((2, 0.0, f"- Directory: {here.name_of(clash[0]['owner'])} also says it maintains "
                                      f"«{clash[0]['title']}», like your «{title}» ({entry['id']}): one of you "
                                      "should change to has or can_get, or remove it."))
            elif ds.needs_confirmation(entry, now):
                overdue = now - float(entry["confirmed_at"]) - int(entry["check_days"]) * 86400.0
                lines.append((3, -overdue, f"- Directory: still true? «{title}» ({entry['id']}), last confirmed "
                                           f"{here.ago(entry['confirmed_at'])}. Confirm with work_directory update "
                                           "confirm=true, or remove it."))
    lines.sort(key=lambda item: (item[0], item[1]))
    return [line for _, _, line in lines[:BOARD_LINES]]
