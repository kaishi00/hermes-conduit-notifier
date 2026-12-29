"""The guest-turn sandbox (guest access): what a guest's turn may do on the
owner's bot.

- Hermes' tools that run things on the host (``COMMAND_TOOLS``: the
  terminal, code, scheduled jobs, browser and desktop control) run in a guest's turn
  only when the owner turned the guest's ``commands`` switch on. With it
  off, the file tools also keep out of the Hermes root (``files_block``):
  its config, keys, chats and the guest records are the owner's.
- Conduit's own tools run in a guest turn only if they're on
  ``GUEST_CONDUIT_TOOLS``. Every other tool the plugin registers is blocked,
  by the names ``register`` collected (``naming``), so a new Conduit tool is
  out until it's named here. Hermes' other tools follow the bot's permissions.
- A Private guest's turn writes no memory or skills (the tools room_rules
  keeps a room with other people's agents from), and neither does anything
  else in their chat once the turn is over (Hermes' self-improvement review).
- Past-chat search in a guest's turn keeps only the chats
  ``guest_chats.can_see`` lets that guest see (the one rule: their record,
  their bots, their mode now, and the owner's plain chats only for a Shared
  guest), and only on the turn's own bot, and of those what their pages show
  them (``guest_joined.seen``). The owner's search drops every Private
  chat's sessions.

A guest's turn in a chat the owner started runs with every tool that chat
has, so there each call is also held to the tools the owner chose for guests
in Multiplayer's setup, the ones a chat a guest starts gets
(``owner_chat_block``), and to nothing left over from the owner: no question
or sign-in put to whoever has the chat open, no ``sudo`` on a password the
owner typed there, and no standing "allow for this chat" (``standing``).

Fails closed, the opposite of the owner's push hooks: a turn that can't be
told apart (``UNKNOWN``: the ledger or the session store couldn't be read)
gets no Conduit tool off the list, no memory or skill write, and a search
that keeps nothing. So does a guest turn whose chat has no ledger row,
unless its guest is an active Shared guest (the owner's chats have none). ``__init__`` finds the turn the way its push hooks do
(``_guest_turn``'s lookup) and checks these right after the room rules.

Only codes and tool names are logged, never arguments, results or text.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import chat_done_tool, guest_chats, guest_ledger, guest_records, guest_turns, room_rules, show_tool

REMINDERS_TOOL = "conduit_reminders"
PHONE_TOOL = "conduit_guest_phone"
# Stage 2: cards in the reply and the reply's own marks. Stage 5: the guest's own reminders, which reach only them.
# Stage 6: their own phone's calendar, reminders and location, which that phone answers for.
GUEST_CONDUIT_TOOLS: frozenset[str] = frozenset({show_tool.TOOL_NAME, chat_done_tool.TOOL_NAME, REMINDERS_TOOL,
                                                  PHONE_TOOL})
# Hermes' tools that run things on the host: a guest's turn has them only with the owner's ``commands`` switch on.
# A scheduled job runs later as the owner, with none of the guest's rules.
# ``process`` and ``cronjob`` are an older Hermes' names for ``process_manage`` and ``cronjob_manage``.
# ``browser_exec`` runs any Python on the host (Hermes gives it only to a chat that has the terminal), and the codemode
# plugin's script calls other tools without the hook these rules run in. ``delegate_task`` stays: an agent it starts
# keeps the guest's rules (``__init__._note_guest_child``), so these are off for it too.
COMMAND_TOOLS: frozenset[str] = frozenset({"terminal", "process_manage", "process", "execute_code",
                                           "cronjob_manage", "cronjob", "computer_use", "browser_exec", "codemode"})
# Hermes' file tools: with the switch off, kept out of the Hermes root.
FILE_TOOLS: frozenset[str] = frozenset({"read_file", "write_file", "patch", "search_files"})
COMMANDS_BLOCK = ("{tool} isn't available in this chat: running commands, code and scheduled jobs on this "
                  "computer is off for you. The person who shared this bot can turn it on.")
# Added for a scheduled job: what a guest most often means by one works without the switch.
REMINDERS_HINT = f" To remind them of something, use {REMINDERS_TOOL}."
FILES_BLOCK = ("{tool} can't reach that folder in this chat: it holds the host's own settings and chats. "
               "Other files can be read and written as usual.")
# The owner's, refused to a guest: the guest has their own.
OWNERS_PHONE_TOOLS: frozenset[str] = frozenset({"conduit_calendar", "conduit_location"})
PHONE_HINT = f" For the guest's own calendar, reminders or location, use {PHONE_TOOL}."
# Every Conduit tool's name starts so; a name register didn't see is still taken for one.
CONDUIT_PREFIX = "conduit_"

TOOL_BLOCK = "{tool} isn't available to guests."
# A call that couldn't be told apart (UNKNOWN) is most likely the owner's: these don't call them a guest.
UNKNOWN_BLOCK = "{tool} is paused for a moment while Conduit checks who's asking. Try again."
UNKNOWN_LEARNING_BLOCK = ("Saving to memory or skills is paused for a moment while Conduit checks who's asking. "
                          "Try again.")
LEARNING_TOOLS = room_rules._LEARNING_TOOLS
LEARNING_BLOCK = ("Blocked: nothing from a Private guest's chat is saved to memory or skills. "
                  "What's said here still counts within this chat.")
# Says nothing of a retry, so the model doesn't search again and again in a turn that can't.
SEARCH_FAILED = "Past-chat search isn't available right now."

TOOL_LIST_BLOCK = "{tool} isn't one of the tools the person who shared this bot lets guests use."
ASKS_BLOCK = "{tool} isn't available in this chat right now. Ask in your reply instead."
SUDO_BLOCK = "Commands that need the administrator's password aren't available in this chat."
GONE_BLOCK = "{tool} isn't available: this request was from a guest who no longer has access."
APPROVALS_OFF_BLOCK = ("{tool} isn't available to guests while approvals are turned off in this chat. "
                       "The person who shared this bot can turn them back on.")
# These put a question or a sign-in to whoever has the chat open, the owner included.
ASKING_TOOLS: frozenset[str] = frozenset({"clarify", "manage_connections"})
# Hermes' tool search: these list tools; what tool_call runs is checked by name.
_LISTING_TOOLS: frozenset[str] = frozenset({"tool_search", "tool_describe"})
# Read only, never asked about.
_LOOKING_TOOLS: frozenset[str] = _LISTING_TOOLS | GUEST_CONDUIT_TOOLS | frozenset({
    "web_search", "web_extract", "x_search", "vision_analyze", "session_search", "read_file", "search_files",
    "skills_list", "skill_view"})
# The rule an approval put to a guest over an owner's standing one is asked under, never saved.
ASK_RULE = "conduit-guest-"

_registered: set[str] = set()


class _Unknown:
    def __repr__(self) -> str:
        return "guest_rules.UNKNOWN"


# Whether this is a guest's turn couldn't be told: held as strictly as any guest's would be.
UNKNOWN: Any = _Unknown()


class _Gone:
    def __repr__(self) -> str:
        return "guest_rules.GONE"


# A guest's turn in the owner's chat whose guest may no longer use it: nothing runs.
GONE: Any = _Gone()


class _PrivateChat:
    def __repr__(self) -> str:
        return "guest_rules.PRIVATE_CHAT"


# A Private guest's chat with none of their turns running (the self-improvement review after one).
PRIVATE_CHAT: Any = _PrivateChat()


@dataclass(frozen=True)
class GuestTurn:
    turn: guest_ledger.Turn
    private: bool  # its chat is Private (fixed when the chat started)
    commands: bool = False  # the guest's commands switch, read with the turn
    owner_chat: bool = False  # in a chat the owner started, which runs with all the bot's tools

    @property
    def guest_id(self) -> str:
        return self.turn.guest_id


def guest_record(home: Any, guest_id: str) -> Optional[guest_records.Guest]:
    """The guest's record, read fresh from the Hermes root's guest list (read
    with profile identity checks); None when there is none. Raises when the list can't be read."""
    root = guest_ledger.ledger_root(Path(home))
    records = guest_records.GuestRecords(root, profile_names=set,
                                         profile_identity=lambda bot: guest_records.profile_identity(root, bot))
    return records.get(guest_id)


# --- The plugin's own tools ---------------------------------------------------------------


def note_tool(name: Any) -> None:
    if isinstance(name, str) and name:
        _registered.add(name)


class _Naming:
    """Hermes' plugin context, with every ``register_tool`` call's name noted
    for ``conduit_tool_names`` on its way through."""

    def __init__(self, ctx: Any) -> None:
        object.__setattr__(self, "_ctx", ctx)

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._ctx, name)
        if name != "register_tool":
            return value

        def register_tool(*args: Any, **kwargs: Any) -> Any:
            note_tool(kwargs.get("name", args[0] if args else None))
            return value(*args, **kwargs)

        return register_tool

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._ctx, name, value)

    def __delattr__(self, name: str) -> None:
        delattr(self._ctx, name)


def naming(ctx: Any) -> Any:
    """``ctx`` as ``register`` hands it to the plugin's modules."""
    return ctx if isinstance(ctx, _Naming) else _Naming(ctx)


def conduit_tool_names() -> frozenset[str]:
    """Every tool name the plugin registered with Hermes (collected at ``register``)."""
    return frozenset(_registered)


def is_conduit_tool(name: Any) -> bool:
    name = str(name or "")
    return name in _registered or name.startswith(CONDUIT_PREFIX)


def _named(tool_name: Any, args: Any) -> list[str]:
    """The tools a call runs: itself, or for Tool Search's ``tool_call`` the
    tools it names (room_rules reads them as Hermes does)."""
    name = str(tool_name or "")
    if name == room_rules.BRIDGE_CALL:
        return room_rules._called_names(args)
    return [name]


def may_block(tool_name: Any, args: Any = None) -> bool:
    """Whether a guest turn could be refused this call: only then is the turn looked up."""
    if str(tool_name or "") == room_rules.BRIDGE_CALL:
        return True
    return ((is_conduit_tool(tool_name) and tool_name not in GUEST_CONDUIT_TOOLS) or tool_name in LEARNING_TOOLS
            or tool_name in COMMAND_TOOLS or tool_name in FILE_TOOLS)


def commands_block(tool_name: Any, turn: Any, args: Any = None, home: Any = None) -> Optional[str]:
    """``COMMANDS_BLOCK`` for a command tool, and ``FILES_BLOCK`` for a file
    tool reaching into the Hermes root (``home``'s), in a guest's turn whose
    ``commands`` switch is off (``UNKNOWN_BLOCK`` in one that can't be told
    apart); else None."""
    if turn is UNKNOWN:
        message = UNKNOWN_BLOCK
    elif isinstance(turn, GuestTurn) and not turn.commands:
        message = None
    else:
        return None
    if str(tool_name or "") == room_rules.BRIDGE_CALL:
        calls = room_rules._called_calls(args)
        if not calls:
            return (message or COMMANDS_BLOCK).format(tool=str(tool_name))  # its tools can't be read
    else:
        calls = [(str(tool_name or ""), args)]
    for name, called_args in calls:
        if name in COMMAND_TOOLS:
            return (message or COMMANDS_BLOCK).format(tool=name) + (
                REMINDERS_HINT if message is None and name in ("cronjob_manage", "cronjob") else "")
        if name in FILE_TOOLS and _reaches_root(name, called_args, home) \
                and not _reads_a_file_sent_here(name, called_args, home, turn):
            return (message or FILES_BLOCK).format(tool=name)
    return None


def guest_tools() -> frozenset[str]:
    """The tools a chat a guest starts gets: Hermes' API server's, as
    Multiplayer's setup saved them for this profile. Raises when they can't be read."""
    from hermes_cli.config import load_config_readonly

    try:
        from tools.toolsets import _get_platform_tools, resolve_toolset
    except ImportError:  # before v1.1
        from hermes_cli.tools_config import _get_platform_tools
        from toolsets import resolve_toolset
    return frozenset(name for toolset in _get_platform_tools(load_config_readonly(), "api_server")
                     for name in resolve_toolset(toolset))


def owner_chat_block(tool_name: Any, turn: Any, args: Any = None,
                     allowed: Callable[[], frozenset[str]] = guest_tools) -> Optional[str]:
    """Why a call in a guest's turn in a chat the owner started is refused, or
    None. A turn there that can't be told apart gets nothing."""
    calls = room_rules._called_calls(args) if str(tool_name or "") == room_rules.BRIDGE_CALL \
        else [(str(tool_name or ""), args)]
    if turn is GONE or not isinstance(turn, GuestTurn):
        return (GONE_BLOCK if turn is GONE else UNKNOWN_BLOCK).format(tool=str(tool_name))
    if not turn.owner_chat:
        return None
    if not calls:
        return TOOL_LIST_BLOCK.format(tool=str(tool_name))  # a tool_call whose tools can't be read
    names: Optional[frozenset[str]] = None
    for name, called_args in calls:
        if name in ASKING_TOOLS:
            return ASKS_BLOCK.format(tool=name)
        if name in _LISTING_TOOLS or name in GUEST_CONDUIT_TOOLS:
            continue
        if names is None:
            try:
                names = allowed()
            except Exception as exc:  # noqa: BLE001 - what can't be read allows nothing
                room_rules.warn_often("guest tools", "conduit_push: couldn't read the tools guests may use (%s)",
                                      type(exc).__name__, exc_info=False)
                names = frozenset()
        if name not in names:
            return TOOL_LIST_BLOCK.format(tool=name)
        if name == "terminal" and "sudo" in str((called_args or {}).get("command") if isinstance(called_args, dict)
                                                else called_args):
            return SUDO_BLOCK
    return None


def standing(tool_name: Any, args: Any = None) -> Optional[tuple[str, str]]:
    """What the owner already allowed for the whole chat this call runs in,
    when it could answer for the guest: ``("off", tool)`` with approvals off in
    the chat, ``("ask", what)`` when the guest must be asked first, else None.
    Raises when Hermes' approvals can't be read."""
    from approval import gate
    from approval.context import get_current_session_key

    key = get_current_session_key()
    off = gate.is_session_yolo_enabled(key)
    with gate._lock:
        granted = bool(gate._session_approved.get(gate._session_grant_key(key)))
    if not off and not granted:
        return None
    calls = room_rules._called_calls(args) if str(tool_name or "") == room_rules.BRIDGE_CALL \
        else [(str(tool_name or ""), args)]
    for name, called_args in calls:
        if name in _LOOKING_TOOLS:
            continue
        what = name
        if name == "terminal" and isinstance(called_args, dict) and isinstance(called_args.get("command"), str):
            covered = [text for pattern, text in gate._command_findings(called_args["command"])
                       if off or gate._approval_scope(key, pattern) == "session"]
            if not covered:
                continue  # nothing Hermes would ask about, or it asks (the guest) itself
            what = f"{'; '.join(covered)}: {called_args['command']}"
        return ("off", name) if off else ("ask", what)
    return None


def _reads_a_file_sent_here(name: str, args: Any, home: Any, turn: Any) -> bool:
    """A ``read_file`` of a guest upload sent in this turn's chat (or by this
    turn's guest): the files a guest sends live in the Hermes root's
    ``conduit/guest-files``, and the bot reads them as it reads any file. Only
    that tool, only that file; an unreadable ledger reads as no."""
    if name != "read_file" or not isinstance(turn, GuestTurn) or not isinstance(args, dict):
        return False
    path = args.get("path")
    if not isinstance(path, str) or not os.path.isabs(os.path.expanduser(path.strip())) or home is None:
        return False
    root = guest_ledger.ledger_root(Path(home))
    kept = _real(root / "conduit" / "guest-files")
    target = _real(Path(os.path.expanduser(path.strip())))
    if target.parent.parent != kept or not target.is_file():
        return False
    try:
        upload = guest_ledger.upload_for_hook(Path(home), target.parent.name)
    except Exception:  # noqa: BLE001 - what can't be checked stays blocked
        return False
    return (upload is not None and upload["name"] == target.name
            and (turn.turn.chat_id in upload["chats"] or upload["guest"] == turn.guest_id))


_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)
_PATCH_MOVE = re.compile(r"^\*\*\* Move to: (.+)$", re.M)


def _reaches_root(name: str, args: Any, home: Any) -> bool:
    """Whether a file tool's call could touch the Hermes root: a path in it, or
    (a search) a folder holding it. A call whose paths can't be read is taken
    to reach it. A relative path is checked from every folder it could start
    in (this process's, the user's home, the terminal's)."""
    if home is None or not isinstance(args, dict):
        return True
    paths: list[str] = []
    if name == "patch" and isinstance(args.get("patch"), str):
        paths += _PATCH_FILE.findall(args["patch"]) + _PATCH_MOVE.findall(args["patch"])
    path = args.get("path", "." if name == "search_files" else None)
    if path is not None:
        paths.append(path)
    if not paths or not all(isinstance(p, str) and p.strip() for p in paths):
        return True
    root = _real(guest_ledger.ledger_root(Path(home)))
    starts = {os.getcwd(), str(Path.home()), os.environ.get("TERMINAL_CWD") or os.getcwd()}
    for raw in paths:
        expanded = os.path.expanduser(raw.strip())
        for start in starts:
            target = _real(Path(start, expanded))
            if target == root or root in target.parents:
                return True
            if name == "search_files" and target in root.parents:
                return True  # a search over a folder holding the root searches it too
    return False


def _real(path: Path) -> Path:
    try:
        return Path(os.path.realpath(path))
    except (OSError, ValueError):
        return Path(os.path.abspath(path))


def may_learn(tool_name: Any, args: Any = None) -> bool:
    """Whether the call writes memory or skills (or is a ``tool_call`` that may)."""
    if str(tool_name or "") == room_rules.BRIDGE_CALL:
        names = _named(tool_name, args)
        return not names or any(name in LEARNING_TOOLS for name in names)
    return tool_name in LEARNING_TOOLS


def tool_block(tool_name: Any, turn: Any, args: Any = None) -> Optional[str]:
    """``TOOL_BLOCK`` for a Conduit tool off the list in a guest's turn
    (``UNKNOWN_BLOCK`` in one that can't be told apart from one), else None."""
    if not (isinstance(turn, GuestTurn) or turn is UNKNOWN):
        return None
    message = UNKNOWN_BLOCK if turn is UNKNOWN else TOOL_BLOCK
    names = _named(tool_name, args)
    if not names:
        return message.format(tool=str(tool_name))  # a tool_call whose tools can't be read
    for name in names:
        if is_conduit_tool(name) and name not in GUEST_CONDUIT_TOOLS:
            return message.format(tool=name) + (PHONE_HINT if message is TOOL_BLOCK and name in OWNERS_PHONE_TOOLS else "")
    return None


def learning_block(tool_name: Any, turn: Any, args: Any = None) -> Optional[str]:
    """``LEARNING_BLOCK`` for a memory or skill write in a Private guest's
    turn or chat (``UNKNOWN_LEARNING_BLOCK`` in one that can't be told
    apart), else None."""
    if not ((isinstance(turn, GuestTurn) and turn.private) or turn is UNKNOWN or turn is PRIVATE_CHAT):
        return None
    if any(name in LEARNING_TOOLS for name in _named(tool_name, args)):
        return UNKNOWN_LEARNING_BLOCK if turn is UNKNOWN else LEARNING_BLOCK
    return None


# --- Past-chat search ---------------------------------------------------------------------


def _failed() -> str:
    return json.dumps({"success": False, "error": SEARCH_FAILED})


def _no_lineage(session_id: str, home: Path) -> list[str]:
    return []


def filter_search(result: Any, home: Any, turn: Any, *, profile: Any = None, roles: Any = None,
                  lineage: Callable[[str, Path], list[str]] = _no_lineage) -> Optional[str]:
    """A session_search result as this turn may see it, or None to leave it
    as it is.

    - A guest's turn keeps only what ``guest_chats.can_see`` lets that guest
      see, on the turn's own bot: nothing when their record is gone, revoked
      or unreadable, or the search names another profile.
    - Any other turn (the owner's) drops every Private chat's sessions.
    - ``UNKNOWN`` (or a check that fails) keeps nothing: a failed search.

    A hit's sessions are its own id, its parent's (dropping only) and the
    chats it continues through compaction (``lineage(session_id, home)``,
    which raises when the session store can't be read). A read of a session
    not kept is Hermes' own "not found"; a result in a shape this doesn't
    know is a failed search when it could hold one. Hermes' own errors and an
    empty result pass as they are. ``roles`` is the search's ``role_filter``."""
    if not isinstance(result, str):
        return None
    try:
        payload = json.loads(result)
    except (ValueError, RecursionError):
        payload = None
    if isinstance(payload, dict) and payload.get("success") is not True and "error" in payload:
        return None  # Hermes' own error, passed on as it is
    mode = payload.get("mode") if isinstance(payload, dict) else None
    results = payload.get("results") if isinstance(payload, dict) else None
    if mode not in ("read", "scroll") and isinstance(results, list) and not results:
        return None  # nothing found: nothing to keep from anyone
    if turn is UNKNOWN or home is None:
        room_rules.warn_often("guest search unknown", "conduit_push: couldn't tell whose turn a past-chat search "
                              "is in, so it went to the agent as a failed search", exc_info=False)
        return _failed()
    try:
        return _filtered(result, payload, Path(home), turn, profile, lineage,
                         tuple(role.strip() for role in roles.split(",") if role.strip()) or None if isinstance(roles, str) else None)
    except Exception as exc:  # noqa: BLE001 — never let a Private chat through unchecked
        room_rules.warn_often("guest search check", "conduit_push: couldn't check a past-chat search for Private "
                              "guests' chats (%s), so it went to the agent as a failed search",
                              type(exc).__name__, exc_info=False)
        return _failed()


class _Refused(Exception):
    """The guest may see nothing of this search (gone, revoked, another bot)."""


def _filtered(result: str, payload: Any, home: Path, turn: Any, profile: Any,
              lineage: Callable[[str, Path], list[str]], roles: Optional[tuple[str, ...]]) -> Optional[str]:
    searched = room_rules._profile_home(home, profile)
    if searched is None:
        raise ValueError("profile")
    if isinstance(turn, GuestTurn):
        shown = _guest_view(home, turn, searched, lineage)
        guest = True
        hidden: frozenset[str] = frozenset()
    else:
        guest = False
        hidden = guest_ledger.private_sessions_for_hooks(home)
        if not hidden:
            return None

        def shown(session_id: str, parent: str) -> bool:
            if session_id in hidden or parent in hidden:
                return False
            return not any(hop in hidden for hop in lineage(session_id, searched))

    if not isinstance(payload, dict):
        return _failed() if guest or any(session in result for session in hidden) else None
    mode = payload.get("mode")
    if mode in ("read", "scroll"):
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return _failed()
        if shown(session_id, ""):
            return _as_guests_see(payload, home, searched, payload) if guest else None
        return json.dumps({"success": False, "error": f"session_id not found: {session_id}"}, ensure_ascii=False)
    results = payload.get("results")
    if not isinstance(results, list) or not all(
            isinstance(entry, dict) and isinstance(entry.get("session_id"), str) and entry["session_id"]
            for entry in results):
        return _failed() if guest or any(session in result for session in hidden) else None
    kept = [entry for entry in results
            if shown(entry["session_id"], str(entry.get("parent_session_id") or ""))]
    if guest:
        return _as_guests_see({**payload, "results": kept, **({"count": len(kept)} if "count" in payload else {})}, home, searched, payload, roles)
    if len(kept) == len(results):
        return None
    payload["results"] = kept
    if "count" in payload:
        payload["count"] = len(kept)
    return json.dumps(payload, ensure_ascii=False)


# The lists of stored messages a past-chat search gives, in a chat it read or in each one it found.
_MESSAGE_LISTS = ("bookend_start", "messages", "bookend_end", "later_user_messages")
_MATCH = re.compile(r">>>(.*?)<<<", re.DOTALL)
_BEFORE_MATCH, _AFTER_MATCH = 100, 200


def _as_guests_see(payload: dict, home: Path, searched: Path, given: dict,
                   roles: Optional[tuple[str, ...]] = None) -> Optional[str]:
    """A search result with its chats' messages as their pages show them to a guest (``guest_joined``): what a user and
    the bot said and the tools it used. No hidden note, compaction summary, tool's answer or what a tool was called with,
    nor a match in one. None when that's all it had. ``given``: the result before its chats were chosen; ``roles``: whose
    messages the search asked for."""
    from . import guest_joined  # Hermes' store loads with it

    def sent(text: str) -> bool:
        return guest_ledger.sent_for_hooks(home, guest_turns.prompt_digest(text))

    found = isinstance(payload.get("results"), list)
    chats = payload["results"] if found else [payload]
    rows = guest_joined.seen(searched, [message["id"] for chat in chats for name in _MESSAGE_LISTS
                                        for message in chat.get(name) or () if type(message.get("id")) is int], sent)
    out = []
    for chat in chats:
        # What search finds comes back without what looks like a key: words read again here need the same.
        chat = {**chat, **{name: [part for message in chat[name] for part in _shown_message(message, rows, found)]
                           for name in _MESSAGE_LISTS if isinstance(chat.get(name), list)}}
        for name in [name for name, value in chat.items() if name not in _MESSAGE_LISTS and isinstance(value, list)]:
            del chat[name]  # nothing a Hermes that adds a list hasn't had checked
        if chat.get("preview"):
            start = " ".join(str(chat["preview"]).removesuffix("...").split())
            if not any(start in " ".join(text.split()) for text in guest_joined.first_words(searched, chat["session_id"], sent)):
                chat["preview"] = ""
        if found and "snippet" in chat and chat.get("matched_role") != "session_title":
            chat = _shown_match(chat, rows, payload.get("query"), payload.get("relaxed_from") is not None, roles)
        if chat is not None:
            out.append(chat)
    if found:
        # Nor is it said that something hidden matched.
        payload = {**payload, "results": out, **{name: len(out) for name in ("count", "sessions_searched")
                                                 if name in payload and len(out) != len(given["results"])}}
    else:
        payload, = out
    return None if payload == given else json.dumps(payload, ensure_ascii=False)


def _shown_message(message: dict, rows: dict, redacted: bool) -> list[dict]:
    row = rows.get(message.get("id"))
    if row is None:
        return []
    message = dict(message)
    calls = message.pop("tool_calls", None)
    if row.role == "assistant" and isinstance(calls, list):
        names = [{"function": {"name": name}} for name in guest_turns._tool_names(calls)]
        message.update({"tool_calls": names} if names else {})
    if row.as_stored or not row.texts:
        return [message if row.as_stored else {**message, "content": ""}] if row.as_stored or message.get("tool_calls") else []
    content = message.get("content")
    longest = len(content) if message.pop("content_truncated", None) and isinstance(content, str) else None
    message.pop("original_content_chars", None)
    texts = [_without_keys(text) if redacted else text for text in row.texts]
    return [{**message, "content": text if longest is None or len(text) <= longest else text[:longest] + "\u2026"}
            for text in texts if text]


def _shown_match(chat: dict, rows: dict, query: Any, relaxed: bool, roles: Optional[tuple[str, ...]]) -> Optional[dict]:
    """The chat a search found with its match in words a guest sees, or None when what was asked for isn't in any of the
    messages it came with: not even that something else has it."""
    given = str(chat.get("snippet") or "")
    marked = [term for term in dict.fromkeys(_MATCH.findall(given)) if term.strip()]
    words, every = _asked_for(query)
    match, ids = chat.get("match_message_id"), []
    for name in _MESSAGE_LISTS:
        ids += [(message["id"], bool(message.get("tool_calls"))) for message in chat.get(name) or ()]
    for message, called in sorted(dict.fromkeys(ids), key=lambda one: one[0] != match):
        row = rows[message]
        if message != match and roles is not None and row.role not in roles:
            continue
        if message == match and row.as_stored and not called:
            return chat  # nothing of it is hidden
        for text in map(_without_keys, row.texts):  # whole: what the result has of it can be cut short
            low = text.lower()
            hits = [word in low for word in words]
            if not hits or not (all(hits) if every and not relaxed else any(hits)):
                continue
            terms = [term for term in dict.fromkeys([*(term.lower() for term in marked), *words]) if term in low]
            at = min(low.find(term) for term in terms)
            start, end = max(0, at - _BEFORE_MATCH), at + _AFTER_MATCH
            window = re.sub("|".join(re.escape(term) for term in sorted(terms, key=len, reverse=True)),
                            lambda found: f">>>{found.group(0)}<<<", text[start:end], flags=re.IGNORECASE)
            return {**chat, "match_message_id": message, "matched_role": row.role,
                    "snippet": ("..." if start else "") + window + ("..." if end < len(text) else "")}
    return None


def _asked_for(query: Any) -> tuple[list[str], bool]:
    """The words and quoted phrases a search asked for, lower case, and whether it asked for all of them."""
    words, every, skip = [], True, False
    for phrase, word in re.findall(r'"([^"]*)"|([^\s"()]+)', query if isinstance(query, str) else ""):
        if word in ("AND", "OR", "NOT", "NEAR"):
            every, skip = every and word != "OR", word == "NOT"
            continue
        word = (phrase or word).strip("*^:;,.!?+- ").lower()
        if word and not skip:
            words.append(word)
        skip = False
    return words, every


def _without_keys(text: str) -> str:
    """The text as Hermes' search gives one: "" when this Hermes' own way of taking keys out can't be used."""
    try:
        from agent.redact import redact_derived_text

        return str(redact_derived_text(text))
    except Exception:  # noqa: BLE001 — never unredacted
        return ""


def _guest_view(home: Path, turn: GuestTurn, searched: Path,
                lineage: Callable[[str, Path], list[str]]) -> Callable[[str, str], bool]:
    """Whether the turn's guest may see a hit, by ``guest_chats.can_see``.
    Raises (a failed search) when they may see nothing of it: no record, a
    revoked one, a bot that isn't theirs, or another bot's store searched."""
    guest = guest_record(home, turn.guest_id)
    bot = turn.turn.profile
    if guest is None or not guest.active or bot not in guest.live_bots:
        raise _Refused("guest")
    if Path(searched).resolve() != guest_chats._profile_home(home, bot).resolve():
        raise _Refused("profile")
    chats, moved = guest_ledger.chats_for_hooks(home)
    private_ids = guest_ledger.private_sessions_for_hooks(home)
    workstreams: list[frozenset] = []

    def plain_chats() -> frozenset:
        if not workstreams:
            workstreams.append(guest_chats._workstream_ids(searched))
        return workstreams[0]

    def shown(session_id: str, parent: str) -> bool:
        chain = [session_id, *lineage(session_id, searched)]
        for hop in chain:
            chat = chats.get(hop) or chats.get(moved.get(hop, ""))
            if chat is not None:
                # The same id on another bot's list isn't this chat (guest_chats.list_for).
                return chat.profile == bot and guest_chats.can_see(guest, chat, None, None)
        # The owner's own chat, by its first session.
        if guest.mode == "private" or parent in private_ids or any(hop in private_ids for hop in chain):
            return False
        row = _session_row(searched, chain[-1])
        if row is None:
            return False
        return guest_chats.can_see(guest, None, row, None, home=searched, workstreams=plain_chats(),
                                   private_ids=private_ids)

    return shown


_ROW_COLUMNS = ("source", "parent_session_id", "title", "hidden", "archived")


def _session_row(home: Path, session_id: str) -> Optional[dict]:
    """A session's row in ``home``'s store as guest_chats reads Hermes' metadata
    (``{id, source, parent_session_id, title, hidden, archived}``), or None when
    there is none. Raises when the store can't be read."""
    import sqlite3

    path = Path(home) / "state.db"
    if not path.exists():
        return None
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    try:
        columns = {str(row[1]) for row in db.execute("PRAGMA table_info(sessions)")}
        select = ", ".join(column if column in columns else "NULL" for column in _ROW_COLUMNS)
        row = db.execute(f"SELECT {select} FROM sessions WHERE id = ?", (session_id,)).fetchone()
    finally:
        db.close()
    if row is None:
        return None
    source, parent, title, hidden_, archived = row
    return {"id": session_id, "source": source, "parent_session_id": parent, "title": title,
            "hidden": bool(hidden_), "archived": bool(archived)}
