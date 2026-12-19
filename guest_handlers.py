"""What the guest loop does with each request a guest sends (guest access, stage 2).

``guest_loop.GuestLoop`` opens an envelope, checks the guest's record and the
reply cache, then calls the handler for its kind with the loop, the guest, the
device (``GuestPeer``) and the parsed request. A handler returns the
``guest.reply`` body to answer with, or None when its answer is a turn's own
envelopes. The loop sends the reply and keeps it for ``req``'s redeliveries,
except for codes that may pass (``TRANSIENT_CODES``).

A send (``on_send``) is checked in this order: a turn id the ledger already
has (the guest's own is answered by ``answer_existing``, another guest's is
``not_yours``), text starting with ``/`` (``slash_refused``), the daily cap
(``cap_reached``), the bot and the chat (``not_yours``), and a guest turn
running in the chat (``busy``). Then a ``"new"`` chat is made, the turn goes
into the ledger, and the loop runs it.

Only codes and sizes are logged, never a name or a message.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from . import guest_chats, guest_ledger, guest_protocol, guest_records, guest_turns

if TYPE_CHECKING:  # pragma: no cover
    from .guest_lane import GuestPeer
    from .guest_loop import GuestLoop

logger = logging.getLogger(__name__)

# Refusals worth asking again about: they aren't kept for the request's redeliveries.
# cap_reached passes at midnight: a send refused then and asked again tomorrow runs.
TRANSIENT_CODES = frozenset({"unavailable", "busy", "cap_reached", "api_server_off", "api_key_refused",
                             "create_failed", "list_failed", "read_failed", "get_failed", "too_large"})
_LOST_STATE = {"done": "done", "failed": "failed", "started": "unknown"}


def refused(request: dict, code: str) -> dict:
    return guest_protocol.reply_body(request["req"], code=code)


def framed_message(name: str, text: str) -> str:
    """What a guest's turn sends Hermes: the framing line, then their text."""
    return f"[{name} is writing.]\n{text}"


def names(loop: "GuestLoop") -> dict[str, str]:
    """Guest id to display name, for the chats' ``started_by`` and authors."""
    return {guest.id: guest.name for guest in loop.records.all()}


# --- Ended turns ------------------------------------------------------------------


def lost_tools(turn: guest_ledger.Turn) -> list[dict]:
    """A lost turn's tools as the guest hears them: done and failed as
    recorded, a call that started and never ended ``unknown``."""
    return [{"name": name, "state": _LOST_STATE.get(state, "unknown")} for _, name, state in turn.tools]


def close_bodies(turn: guest_ledger.Turn) -> list[tuple[str, dict]]:
    """The envelopes that closed an ended turn, with the ids they first went
    with (none for a turn still running). A done turn's parts end at
    ``last_n``; a failed or lost turn's ``guest.failed`` is ``last_n``."""
    if turn.state == "done":
        text, usage = turn.text or "", turn.usage or {}
        count = len(guest_protocol.done_parts(turn.id, 0, text, usage))
        first_n = max(0, turn.last_n - count + 1)
        return [(guest_protocol.DONE, body) for body in guest_protocol.done_parts(turn.id, first_n, text, usage)]
    if turn.state == "failed":
        return [(guest_protocol.FAILED, guest_protocol.failed_body(turn.id, turn.last_n,
                                                                    turn.failure or "turn_failed"))]
    if turn.state == "lost":
        return [(guest_protocol.FAILED, guest_protocol.failed_body(turn.id, turn.last_n, "lost",
                                                                    tools=lost_tools(turn)))]
    return []


def answer_existing(loop: "GuestLoop", peer: "GuestPeer", turn: guest_ledger.Turn) -> None:
    """A send whose turn the ledger already has: an ended turn's close goes
    again with its first ids (the mailbox and the guest drop a repeat), and a
    running one carries on. Task 7 makes this the sync path."""
    for kind, body in close_bodies(turn):
        loop.lane.send(peer, kind, guest_protocol.message_id(turn.id, body["n"]), body)


# --- Handlers ---------------------------------------------------------------------


def on_send(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    ledger = loop.ledger
    turn_id, chat_id = request["turn"], request["chat"]
    existing = ledger.get(turn_id)
    if existing is not None:
        if existing.guest_id != guest.id:
            return refused(request, "not_yours")
        answer_existing(loop, peer, existing)
        return None
    if request["text"].startswith("/"):
        return refused(request, "slash_refused")
    if guest.cap_per_day is not None and ledger.usage_today(guest.id)["turns"] >= guest.cap_per_day:
        return refused(request, "cap_reached")
    try:
        if chat_id == "new":
            profile = request["bot"]
            if profile not in guest.bots:
                return refused(request, "not_yours")
            endpoint = guest_turns.api_endpoint(loop.profile_home(profile), profile)
        else:
            chat = ledger.chat(chat_id)
            if chat is not None:
                if not guest_chats.can_see(guest, chat, None, ledger) or request.get("bot") not in (None, chat.profile):
                    return refused(request, "not_yours")
                profile = chat.profile
                endpoint = guest_turns.api_endpoint(loop.profile_home(profile), profile)
            elif guest.mode == "private":
                return refused(request, "not_yours")
            else:
                profile, endpoint = guest_chats._find_owner_chat(guest, chat_id, ledger, loop.home)
                if request.get("bot") not in (None, profile):
                    return refused(request, "not_yours")
            if ledger.active_guest_turn(chat_id) is not None:
                return refused(request, "busy")
        if not loop.holding():
            return refused(request, "unavailable")  # the lease went while this was checked: nothing starts
        if chat_id == "new":
            chat_id = guest_turns.create_chat(*endpoint, guest_id=guest.id)
            try:
                ledger.add_chat(guest_ledger.Chat(chat_id, profile, guest.id, guest.mode, int(loop.clock())))
            except Exception:
                guest_turns.delete_chat(*endpoint, chat_id)
                raise
    except guest_chats.GuestRefused as exc:
        return refused(request, exc.code)
    except guest_turns.GuestTurnError as exc:
        return refused(request, exc.code)
    message = framed_message(guest.name, request["text"])
    turn, made = ledger.begin(turn_id, guest.id, chat_id, profile, retry_of=request.get("retry_of"),
                              prompt_sha=guest_turns.prompt_digest(message))
    if not made:
        if turn.guest_id != guest.id:
            return refused(request, "not_yours")
        answer_existing(loop, peer, turn)
        return None
    loop.start_turn(guest, peer, turn, endpoint, message)
    return None


def on_chats(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    try:
        rows = guest_chats.list_for(guest, request["bot"], loop.ledger, loop.home, names=names(loop))
    except (guest_chats.GuestRefused, guest_turns.GuestTurnError) as exc:
        return refused(request, exc.code)
    return guest_protocol.reply_body(request["req"], {"chats": rows})


def on_page(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    try:
        page = guest_chats.page_for(guest, request["chat"], request.get("before"), loop.ledger, loop.home,
                                    names=names(loop))
    except (guest_chats.GuestRefused, guest_turns.GuestTurnError) as exc:
        return refused(request, exc.code)
    return _fitted(request["req"], page)


def _fitted(req: str, page: dict) -> dict:
    """A page reply that fits one envelope: the oldest messages go first, and
    ``more`` then says they're there."""
    messages = list(page.get("messages") or [])
    more = bool(page.get("more"))
    while True:
        body = guest_protocol.reply_body(req, {**page, "messages": messages, "more": more})
        if guest_protocol.encoded_len(body) <= guest_protocol.DONE_PART_BYTES:
            return body
        if len(messages) <= 1:
            return guest_protocol.reply_body(req, code="too_large")
        messages, more = messages[1:], True


HANDLERS: dict[str, Any] = {
    guest_protocol.SEND: on_send,
    guest_protocol.CHATS: on_chats,
    guest_protocol.PAGE: on_page,
}
