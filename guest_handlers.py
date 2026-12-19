"""What the guest loop does with each request a guest sends (guest access, stage 2).

``guest_loop.GuestLoop`` opens an envelope, checks the guest's record and the
reply cache, then calls the handler for its kind with the loop, the guest, the
device (``GuestPeer``) and the parsed request. A handler returns the
``guest.reply`` body to answer with, or None when its answer is a turn's own
envelopes. The loop sends the reply and keeps it for ``req``'s redeliveries,
except for codes that may pass (``TRANSIENT_CODES``).

A send (``on_send``) is checked in this order: a turn id the ledger already
has (one still the guest's is answered as a sync from the start; another
guest's, or one on a bot or in a chat they can't reach any more, is
``not_yours``), text starting with ``/`` (``slash_refused``), the daily cap
(``cap_reached``), a retry's earlier attempt, the bot and the chat
(``not_yours``), and a guest turn running in the chat (``busy``). Then a
``"new"`` chat is made, the turn goes into the ledger, and the loop runs it.
A second retry of one attempt is refused ``already_retried`` in the same
ledger write that would begin it.

A dropped connection is answered from the ledger, never by running a turn
again (``on_sync``, and a repeated send):

- Reconnect: a running or waiting turn's kept batches after ``after`` go
  again with their own ids (the mailbox and the guest drop a repeat), and the
  live pump carries on, to the device that asked too (one of the guest's
  other devices included). A waiting turn's open ``guest.prompt`` goes again too.

An approval in a guest's turn is the guest's (``guest_loop``): it comes as a
``guest.prompt``, and ``on_answer`` takes once, always or deny for an open
prompt of the guest's own turn (``prompt_closed`` otherwise, ``bad_choice``
for any other choice). Always allow reaches Hermes as once and is kept by the
ledger for that guest on that bot, never in Hermes' allowlist. ``on_stop``
stops the guest's own running turn, which then closes failed ``stopped``.
- Recover: an ended turn's close goes again with the ids it first went with:
  a done turn's parts, a failed turn's ``guest.failed``, and a lost turn's
  ``guest.failed`` with code ``lost`` and its tools, each done, failed or
  unknown.
- An unknown turn is answered ``unknown``; the app may resend its send.

Only a guest's explicit Retry (a send with ``retry_of``) runs a message
again, as a turn of its own, only after an attempt that failed or was lost,
and once per attempt. Its framing tells the bot what the attempts before it
(the whole retry_of chain) finished, what failed, and what they started with
an outcome nobody can know, so the bot checks before doing any of it again. The owner never re-runs a turn by itself.

Only codes and sizes are logged, never a name or a message.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any, Optional

from . import guest_chats, guest_ledger, guest_protocol, guest_records, guest_turns

if TYPE_CHECKING:  # pragma: no cover
    from .guest_lane import GuestPeer
    from .guest_loop import GuestLoop

logger = logging.getLogger(__name__)

# Refusals worth asking again about: they aren't kept for the request's redeliveries.
# cap_reached passes at midnight: a send refused then and asked again tomorrow runs.
# unknown and not_ended pass too: a turn the ledger lacks may arrive with a resent send, and a
# running attempt ends.
# approval_failed: Hermes answered an approval with an error that may pass; the prompt stays open.
TRANSIENT_CODES = frozenset({"unavailable", "busy", "cap_reached", "api_server_off", "api_key_refused",
                             "create_failed", "list_failed", "read_failed", "get_failed", "too_large",
                             "unknown", "not_ended", "approval_failed"})
_LIVE = ("running", "waiting")
_LOST_STATE = {"done": "done", "failed": "failed", "started": "unknown"}


def refused(request: dict, code: str) -> dict:
    return guest_protocol.reply_body(request["req"], code=code)


def framed_message(name: str, text: str, note: Optional[str] = None) -> str:
    """What a guest's turn sends Hermes: the framing line, a retry's note
    (``retry_note``) when there is one, then their text."""
    if note:
        return f"[{name} is writing.]\n{note}\n{text}"
    return f"[{name} is writing.]\n{text}"


def retry_note(earlier: guest_ledger.Turn, ledger: Optional[guest_ledger.Ledger] = None) -> str:
    """What a retry tells the bot about the attempts it repeats: the tools
    they finished, those that failed, and those they started whose outcome
    nobody knows (an action can succeed before its result is saved). With
    ``ledger``, every attempt of the retry_of chain counts, oldest first, so a
    tool left unknown by one attempt stays named after a later one ran none."""
    groups: dict[str, list[str]] = {"done": [], "failed": [], "unknown": []}
    for attempt in reversed(_attempts(earlier, ledger)):
        for tool in lost_tools(attempt):
            groups[tool["state"]].append(tool["name"])
    if not any(groups.values()):
        return "[An earlier attempt at this message stopped before it finished, before running any tools.]"
    note = "[An earlier attempt at this message stopped before it finished."
    if groups["done"]:
        note += f" It finished: {', '.join(groups['done'])}."
    if groups["failed"]:
        note += f" It failed: {', '.join(groups['failed'])}."
    if groups["unknown"]:
        note += (f" It started these, and whether they went through is unknown: {', '.join(groups['unknown'])}."
                 " Check whether each happened before doing it again.")
    return note + "]"


def _attempts(earlier: guest_ledger.Turn, ledger: Optional[guest_ledger.Ledger]) -> list[guest_ledger.Turn]:
    """``earlier`` and the attempts it retried in turn, newest first: the
    same guest's, each read once, until one the ledger no longer has."""
    attempts, seen = [earlier], {earlier.id}
    while ledger is not None and attempts[-1].retry_of and attempts[-1].retry_of not in seen:
        prior = ledger.get(attempts[-1].retry_of)
        if prior is None or prior.guest_id != earlier.guest_id:
            break
        seen.add(prior.id)
        attempts.append(prior)
    return attempts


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


def sync_turn(loop: "GuestLoop", peer: "GuestPeer", turn: guest_ledger.Turn, after: int) -> None:
    """Sends the guest what it lacks of one of its turns, from the ledger,
    with the ids each envelope first went with.

    A running or waiting turn (Reconnect): its kept batches after ``after``,
    and a waiting turn's ``guest.prompt`` batches still open (unanswered),
    whatever their n. The device
    that asked joins the live pump's audience (``GuestLoop.live_audience``),
    so the rest and the close go to it too, the guest's other devices
    included. The batches and the turn's state are read, and the device
    joins, under the audience's lock, which the pump holds while it keeps a
    batch or ends the turn: a batch is either among those read here or goes
    to this device live, so none falls between (one may go twice, with its
    own id, which the mailbox drops). If the turn has ended, its close goes
    from here instead.

    An ended turn (Recover): its close's envelopes after ``after``, or its
    last one when the guest has them all, so a sync is never left silent.

    A Reconnect that races the turn's end (the turn ended between the sync's
    first read and this one) resends only the close: the end deletes the
    kept batches. A done turn's close carries its whole text, but a failed
    turn's partial streamed text, which was never saved, is not resent."""
    ledger = loop.ledger
    if turn.state in _LIVE:
        audience = loop.live_audience(turn.id)
        with audience.lock if audience is not None else contextlib.nullcontext():
            batches = ledger.batches_after(turn.id, -1)
            now = ledger.get(turn.id)
            live = now is not None and now.state in _LIVE
            if live and audience is not None:
                audience.add(peer)
            asking: set = set()
            if live and now.state == "waiting":
                asking = set(ledger.open_prompts(turn.id))
            for n, kind, body in batches:
                if n > after or (kind == guest_protocol.PROMPT and body.get("prompt") in asking):
                    loop.lane.send(peer, kind, guest_protocol.message_id(turn.id, n), body)
        if now is None or live:
            return
        turn = now  # it ended (and its batches went) before this read them: its close carries the rest
    closes = close_bodies(turn)
    for kind, body in [close for close in closes if close[1]["n"] > after] or closes[-1:]:
        loop.lane.send(peer, kind, guest_protocol.message_id(turn.id, body["n"]), body)


def refusal_for(loop: "GuestLoop", guest: guest_records.Guest, turn: guest_ledger.Turn) -> Optional[str]:
    """None when ``turn`` is still the guest's to read or retry: theirs, on
    one of their bots, in a chat they may still see. Otherwise the refusal's
    code. Reads the ledger's chat row, or for an owner's chat Hermes'
    metadata for it, and never anything of the turn itself."""
    if turn.guest_id != guest.id or turn.profile not in guest.bots:
        return "not_yours"
    chat = loop.ledger.chat(turn.chat_id)
    if chat is not None:
        if chat.profile != turn.profile or not guest_chats.can_see(guest, chat, None, loop.ledger):
            return "not_yours"
        return None
    if guest.mode == "private":
        return "not_yours"
    try:
        profile, _ = guest_chats._find_owner_chat(guest, turn.chat_id, loop.ledger, loop.home)
    except (guest_chats.GuestRefused, guest_turns.GuestTurnError) as exc:
        return exc.code
    return None if profile == turn.profile else "not_yours"


def answer_existing(loop: "GuestLoop", peer: "GuestPeer", turn: guest_ledger.Turn) -> None:
    """A send whose turn the ledger already has (a redelivery, a double tap):
    answered as a sync from the start, and nothing runs again."""
    sync_turn(loop, peer, turn, -1)


# --- Handlers ---------------------------------------------------------------------


def on_send(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    ledger = loop.ledger
    turn_id, chat_id = request["turn"], request["chat"]
    existing = ledger.get(turn_id)
    if existing is not None:
        code = refusal_for(loop, guest, existing)
        if code is not None:
            return refused(request, code)
        answer_existing(loop, peer, existing)
        return None
    if request["text"].startswith("/"):
        return refused(request, "slash_refused")
    if guest.cap_per_day is not None and ledger.usage_today(guest.id)["turns"] >= guest.cap_per_day:
        return refused(request, "cap_reached")
    note = None
    if request.get("retry_of") is not None:
        earlier = ledger.get(request["retry_of"])
        if earlier is None:
            return refused(request, "not_yours")
        code = refusal_for(loop, guest, earlier)
        if code is not None:
            return refused(request, code)
        if chat_id == "new":
            # The app can't know the chat a first message made: the retry goes where its attempt ran.
            if request["bot"] != earlier.profile:
                return refused(request, "not_yours")
            chat_id = earlier.chat_id
        elif earlier.chat_id != chat_id:
            return refused(request, "not_yours")
        if earlier.state not in ("failed", "lost"):
            return refused(request, "not_ended")
        note = retry_note(earlier, ledger)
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
    message = framed_message(guest.name, request["text"], note)
    try:
        turn, made = ledger.begin(turn_id, guest.id, chat_id, profile, retry_of=request.get("retry_of"),
                                  prompt_sha=guest_turns.prompt_digest(message))
    except guest_ledger.AlreadyRetried:
        return refused(request, "already_retried")
    if not made:
        code = refusal_for(loop, guest, turn)
        if code is not None:
            return refused(request, code)
        answer_existing(loop, peer, turn)
        return None
    loop.start_turn(guest, peer, turn, endpoint, message)
    return None


def on_sync(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """Reconnect or Recover one of the guest's turns (``sync_turn``); a turn
    the ledger doesn't have is ``unknown``. One that isn't the guest's any
    more (another guest's, on a bot they lost, in a chat they can't see) is
    ``not_yours``, with nothing of it read (``refusal_for``)."""
    turn = loop.ledger.get(request["turn"])
    if turn is None:
        return refused(request, "unknown")
    code = refusal_for(loop, guest, turn)
    if code is not None:
        return refused(request, code)
    sync_turn(loop, peer, turn, request["after"])
    return None


def on_answer(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """A guest's answer to a prompt of their own turn. Hermes hears it once
    (``POST /v1/runs/{run_id}/approval``); a repeat of the same request is
    answered from the reply cache, and another answer to a prompt that's
    answered is ``prompt_closed``. Always allow reaches Hermes as once, and
    the plugin keeps the approval's patterns for this guest on this bot."""
    ledger = loop.ledger
    turn = ledger.get(request["turn"])
    if turn is None:
        return refused(request, "unknown")
    code = refusal_for(loop, guest, turn)
    if code is not None:
        return refused(request, code)
    prompt = ledger.prompt(turn.id, request["prompt"]) if turn.state in _LIVE else None
    if prompt is None or not turn.run_id:
        return refused(request, "prompt_closed")
    choice = request["choice"]
    if prompt["kind"] != "approval" or choice not in prompt["choices"]:
        return refused(request, "bad_choice")
    if not ledger.close_prompt(turn.id, prompt["prompt"]):
        return refused(request, "prompt_closed")
    try:
        endpoint = guest_turns.api_endpoint(loop.profile_home(turn.profile), turn.profile)
        guest_turns.answer_approval(*endpoint, turn.run_id, "deny" if choice == "deny" else "once",
                                    prompt["prompt"])
    except guest_turns.GuestTurnError as exc:
        if exc.code != "prompt_closed":
            ledger.reopen_prompt(turn.id, prompt["prompt"])  # Hermes never heard it: it can be answered again
        elif not ledger.open_prompts(turn.id):
            ledger.resumed(turn.id)
        logger.info("Guest's approval answer not taken (%s)", exc.code)
        return refused(request, exc.code)
    except Exception:
        ledger.reopen_prompt(turn.id, prompt["prompt"])
        raise
    if choice == "always":
        try:
            for pattern in prompt["patterns"]:
                ledger.allow(guest.id, turn.profile, pattern)
        except Exception as exc:  # noqa: BLE001 - Hermes took the answer: the turn goes on, unkept
            # The next such approval asks again (the safe side). Only the error's type is logged.
            logger.warning("Guest's Always allow not kept (%s): the next one asks again", type(exc).__name__)
    if not ledger.open_prompts(turn.id):
        ledger.resumed(turn.id)
    logger.info("Guest answered an approval (%s)", choice)
    return guest_protocol.reply_body(request["req"], {"choice": choice})


def on_stop(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """A guest's Stop of their own turn: its run is stopped (now, or as soon
    as it starts), and the turn closes through its stream failed ``stopped``.
    A turn that already ended is answered with its state, nothing stopped."""
    ledger = loop.ledger
    turn = ledger.get(request["turn"])
    if turn is None:
        return refused(request, "unknown")
    code = refusal_for(loop, guest, turn)
    if code is not None:
        return refused(request, code)
    if turn.state not in _LIVE:
        return guest_protocol.reply_body(request["req"], {"state": turn.state})
    if not loop.stop_turn(turn.id) and turn.run_id:
        # Not a turn this process runs (a restart's orphan, ended lost on the next pass): stop its run anyway.
        try:
            guest_turns.stop_run(*guest_turns.api_endpoint(loop.profile_home(turn.profile), turn.profile),
                                 turn.run_id)
        except guest_turns.GuestTurnError as exc:
            return refused(request, exc.code)
    return guest_protocol.reply_body(request["req"], {"state": "stopping"})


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
    guest_protocol.SYNC: on_sync,
    guest_protocol.ANSWER: on_answer,
    guest_protocol.STOP: on_stop,
}
