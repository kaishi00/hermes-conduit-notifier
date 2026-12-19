"""The guest-turn sandbox (guest access): what a guest's turn may do on the
owner's bot.

- Conduit's own tools run in a guest turn only if they're on
  ``GUEST_CONDUIT_TOOLS``. Every other tool the plugin registers is blocked,
  by the names ``register`` collected (``naming``), so a new Conduit tool is
  out until it's named here. Hermes' own tools follow the bot's permissions.
- A Private guest's turn writes no memory or skills (the tools room_rules
  keeps a room with other people's agents from), and neither does anything
  else in their chat once the turn is over (Hermes' self-improvement review).
- Past-chat search in a Private guest's turn keeps only that guest's chats.
  Every other search (the owner's, a Shared guest's) drops every Private
  chat's sessions.

Fails closed, the opposite of the owner's push hooks: a turn that can't be
told apart (``UNKNOWN``: the ledger or the session store couldn't be read)
gets no Conduit tool off the list, no memory or skill write, and a search
that keeps nothing. ``__init__`` finds the turn the way its push hooks do
(``_guest_turn``'s lookup) and checks these right after the room rules.

Only codes and tool names are logged, never arguments, results or text.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import chat_done_tool, guest_ledger, room_rules, show_tool

# Stage 2: cards in the reply and the reply's own marks. Later stages add theirs.
GUEST_CONDUIT_TOOLS: frozenset[str] = frozenset({show_tool.TOOL_NAME, chat_done_tool.TOOL_NAME})
# Every Conduit tool's name starts so; a name register didn't see is still taken for one.
CONDUIT_PREFIX = "conduit_"

TOOL_BLOCK = "{tool} isn't available to guests."
LEARNING_TOOLS = room_rules._LEARNING_TOOLS
LEARNING_BLOCK = ("Blocked: nothing from a Private guest's chat is saved to memory or skills. "
                  "What's said here still counts within this chat.")
SEARCH_FAILED = room_rules.SEARCH_FAILED

_registered: set[str] = set()


class _Unknown:
    def __repr__(self) -> str:
        return "guest_rules.UNKNOWN"


# Whether this is a guest's turn couldn't be told: held as strictly as any guest's would be.
UNKNOWN: Any = _Unknown()


class _PrivateChat:
    def __repr__(self) -> str:
        return "guest_rules.PRIVATE_CHAT"


# A Private guest's chat with none of their turns running (the self-improvement review after one).
PRIVATE_CHAT: Any = _PrivateChat()


@dataclass(frozen=True)
class GuestTurn:
    turn: guest_ledger.Turn
    private: bool  # its chat is Private (fixed when the chat started)

    @property
    def guest_id(self) -> str:
        return self.turn.guest_id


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
    return (is_conduit_tool(tool_name) and tool_name not in GUEST_CONDUIT_TOOLS) or tool_name in LEARNING_TOOLS


def may_learn(tool_name: Any, args: Any = None) -> bool:
    """Whether the call writes memory or skills (or is a ``tool_call`` that may)."""
    if str(tool_name or "") == room_rules.BRIDGE_CALL:
        names = _named(tool_name, args)
        return not names or any(name in LEARNING_TOOLS for name in names)
    return tool_name in LEARNING_TOOLS


def tool_block(tool_name: Any, turn: Any, args: Any = None) -> Optional[str]:
    """``TOOL_BLOCK`` for a Conduit tool off the list in a guest's turn (or
    one that can't be told apart from one), else None."""
    if not (isinstance(turn, GuestTurn) or turn is UNKNOWN):
        return None
    names = _named(tool_name, args)
    if not names:
        return TOOL_BLOCK.format(tool=str(tool_name))  # a tool_call whose tools can't be read
    for name in names:
        if is_conduit_tool(name) and name not in GUEST_CONDUIT_TOOLS:
            return TOOL_BLOCK.format(tool=name)
    return None


def learning_block(tool_name: Any, turn: Any, args: Any = None) -> Optional[str]:
    """``LEARNING_BLOCK`` for a memory or skill write in a Private guest's
    turn or chat (or one that can't be told apart), else None."""
    if not ((isinstance(turn, GuestTurn) and turn.private) or turn is UNKNOWN or turn is PRIVATE_CHAT):
        return None
    if any(name in LEARNING_TOOLS for name in _named(tool_name, args)):
        return LEARNING_BLOCK
    return None


# --- Past-chat search ---------------------------------------------------------------------


def _failed() -> str:
    return json.dumps({"success": False, "error": SEARCH_FAILED})


def _no_lineage(session_id: str, home: Path) -> list[str]:
    return []


def filter_search(result: Any, home: Any, turn: Any, *, profile: Any = None,
                  lineage: Callable[[str, Path], list[str]] = _no_lineage) -> Optional[str]:
    """A session_search result as this turn may see it, or None to leave it
    as it is.

    - A Private guest's turn keeps only the sessions of chats they started.
    - Any other turn drops every Private chat's sessions.
    - ``UNKNOWN`` (or a check that fails) keeps nothing: a failed search.

    A hit's sessions are its own id, its parent's (dropping only) and the
    chats it continues through compaction (``lineage(session_id, home)``,
    which raises when the session store can't be read). A read of a session
    not kept is Hermes' own "not found"; a result in a shape this doesn't
    know is a failed search when it could hold one. Hermes' own errors and an
    empty result pass as they are."""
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
        return _filtered(result, payload, Path(home), turn, profile, lineage)
    except Exception as exc:  # noqa: BLE001 — never let a Private chat through unchecked
        room_rules.warn_often("guest search check", "conduit_push: couldn't check a past-chat search for Private "
                              "guests' chats (%s), so it went to the agent as a failed search",
                              type(exc).__name__, exc_info=False)
        return _failed()


def _filtered(result: str, payload: Any, home: Path, turn: Any, profile: Any,
              lineage: Callable[[str, Path], list[str]]) -> Optional[str]:
    private = isinstance(turn, GuestTurn) and turn.private
    if private:
        mine = guest_ledger.guest_sessions_for_hooks(home, turn.guest_id)
        hidden: frozenset[str] = frozenset()
    else:
        mine = frozenset()
        hidden = guest_ledger.private_sessions_for_hooks(home)
        if not hidden:
            return None
    searched = room_rules._profile_home(home, profile)
    if searched is None:
        raise ValueError("profile")

    def shown(session_id: str, parent: str) -> bool:
        if private:
            return session_id in mine or any(hop in mine for hop in lineage(session_id, searched))
        if session_id in hidden or parent in hidden:
            return False
        return not any(hop in hidden for hop in lineage(session_id, searched))

    if not isinstance(payload, dict):
        return _failed() if private or any(session in result for session in hidden) else None
    mode = payload.get("mode")
    if mode in ("read", "scroll"):
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return _failed()
        if shown(session_id, ""):
            return None
        return json.dumps({"success": False, "error": f"session_id not found: {session_id}"}, ensure_ascii=False)
    results = payload.get("results")
    if not isinstance(results, list) or not all(
            isinstance(entry, dict) and isinstance(entry.get("session_id"), str) and entry["session_id"]
            for entry in results):
        return _failed() if private or any(session in result for session in hidden) else None
    kept = [entry for entry in results
            if shown(entry["session_id"], str(entry.get("parent_session_id") or ""))]
    if len(kept) == len(results):
        return None
    payload["results"] = kept
    if "count" in payload:
        payload["count"] = len(kept)
    return json.dumps(payload, ensure_ascii=False)
