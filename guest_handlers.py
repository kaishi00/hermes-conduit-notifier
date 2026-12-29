"""What the guest loop does with each request a guest sends (guest access, stage 2).

``guest_loop.GuestLoop`` opens an envelope, checks the guest's record and the
reply cache, then calls the handler for its kind with the loop, the guest, the
device (``GuestPeer``) and the parsed request. A handler returns the
``guest.reply`` body to answer with, or None when its answer is a turn's own
envelopes. The loop sends the reply and keeps it for ``req``'s redeliveries,
except for codes that may pass (``TRANSIENT_CODES``).

A send (``on_send``) is checked in this order: a bot whose grant can't be used
now (``stale_bot``, ``unavailable``), a Classic call's mark (``not_yours`` once
the grant or the mode changed), a turn id the ledger already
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

A guest joins with a one-time invite (``invite_link``): the join comes from
the invite's own sender, and ``on_join`` checks the invite, admits the device
and records it, using the invite in the same write, so a join that fails
leaves the invite usable and is answered with a code. ``guest.bots`` lists
the guest's bots by id and name. ``revoke`` ends a guest on every device at
once, and Leave (``on_leave``) is the same from the guest's side;
``remove_device`` ends one device. Each stops the guest's running turns first.

Only codes and sizes are logged, never a name, a token or a message.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import sqlite3
from typing import TYPE_CHECKING, Any, Callable, Optional

import json
from pathlib import Path

from . import (guest_chats, guest_desk, guest_files, guest_lane, guest_push, guest_voice, guest_ledger, guest_protocol,
               guest_phone, guest_records, guest_reminders, guest_turns, room_mailbox, room_setup, sealing, session_titles)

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
                             "unknown", "not_ended", "approval_failed", "upload_incomplete", "no_space",
                             "upload_budget", "no_upload"})
_LIVE = ("running", "waiting")
_LOST_STATE = {"done": "done", "failed": "failed", "started": "unknown"}


def refused(request: dict, code: str) -> dict:
    # The code alone (never what was asked): an owner reading the log sees why a guest was turned down.
    logger.info("Guest request refused: %s", code)
    return guest_protocol.reply_body(request["req"], code=code)


def framed_message(name: str, text: str, note: Optional[str] = None) -> str:
    """What a guest's turn sends Hermes: the framing line, a retry's note
    (``retry_note``) when there is one, then their text."""
    name = guest_records.check_guest_name(name)
    text = guest_chats.quote_guest_markers(text)
    if note:
        return f"[{name} is writing.]\n{note}\n{text}"
    return f"[{name} is writing.]\n{text}"


def voice_line(words: Optional[str]) -> str:
    """How a voice message reads to the bot: its words, or that none could be made out."""
    return f"(Voice message) {words}" if words else "(Voice message, no words could be made out)"


def _send_files(loop: "GuestLoop", guest: guest_records.Guest,
                request: dict) -> tuple[list[Path], Optional[tuple[Path, Optional[str]]]]:
    """The kept files a send names, and its voice message's audio and words.
    Raises GuestFileError ``not_yours`` / ``upload_incomplete`` for one that isn't whole and theirs."""
    paths = [loop.files.stored_path(guest.id, entry["upload"], entry["name"]) for entry in request.get("files", ())]
    voice = request.get("voice")
    if voice is None:
        return paths, None
    return paths, (loop.files.stored_path(guest.id, voice["upload"], voice["name"]), voice.get("words"))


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


def failed_tools(turn: guest_ledger.Turn) -> Optional[list[dict]]:
    """A failed turn's tools for its ``guest.failed`` (as ``lost_tools``), or
    None when no call was left started: then every outcome is known and the
    close names none. The live close (GuestLoop's) and Recover's both use it."""
    if any(state == "started" for _, _, state in turn.tools):
        return lost_tools(turn)
    return None


def close_bodies(turn: guest_ledger.Turn) -> list[tuple[str, dict]]:
    """The envelopes that closed an ended turn, with the ids they first went
    with (none for a turn still running). A done turn's parts end at
    ``last_n``; a failed or lost turn's ``guest.failed`` is ``last_n``, a
    failed one's with its tools when one was left started (``failed_tools``)."""
    if turn.state == "done":
        text, usage = turn.text or "", turn.usage or {}
        files, cards = turn.extras.get("files") or (), turn.extras.get("cards")
        count = len(guest_protocol.done_parts(turn.id, 0, text, usage, files, cards))
        first_n = max(0, turn.last_n - count + 1)
        return [(guest_protocol.DONE, body)
                for body in guest_protocol.done_parts(turn.id, first_n, text, usage, files, cards)]
    if turn.state == "failed":
        return [(guest_protocol.FAILED, guest_protocol.failed_body(turn.id, turn.last_n,
                                                                    turn.failure or "turn_failed",
                                                                    tools=failed_tools(turn)))]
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


def _grant_refusal(guest: guest_records.Guest, bot: Optional[str]) -> Optional[str]:
    """Why a grant the guest holds on ``bot`` can't be used now, or None:
    ``stale_bot`` when the bot changed since it was shared (the owner shares
    it again), ``unavailable`` when it can't serve guests at the moment."""
    if bot in guest.stale_bots:
        return "stale_bot"
    if bot in guest.unavailable_bots:
        return "unavailable"
    return None


def refusal_for(loop: "GuestLoop", guest: guest_records.Guest, turn: guest_ledger.Turn) -> Optional[str]:
    """None when ``turn`` is still the guest's to read or retry: theirs, on
    one of their bots, in a chat they may still see. Otherwise the refusal's
    code. Their own turn on a bot whose grant can't be used now says so
    (``_grant_refusal``); a turn still running must also be on the grant it
    was accepted under (``loop.grant_changed``), so one accepted before a
    change of mode or bot is ``not_yours`` though the bot is granted again.
    Reads the ledger's chat row, or for an owner's chat Hermes' metadata for
    it, and never anything of the turn itself."""
    if turn.guest_id == guest.id and (code := _grant_refusal(guest, turn.profile)) is not None:
        return code
    if turn.guest_id != guest.id or turn.profile not in guest.live_bots:
        return "not_yours"
    if turn.state in _LIVE and loop.grant_changed(guest, turn):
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


# A call's grant, and what a phone's switches are bound to.
_classic_marker = guest_records.grant_marker


def _note_zone(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict, *,
               shows: bool = False) -> None:
    """Where the guest is, as their device says: what "at five" means when the bot sets them a reminder."""
    try:
        store, zone = loop.reminders.store, request.get("zone")
        # Only an app that shows reminders says its zone. A Watch shows them only while it's open, so
        # one is never what a reminder counts as having reached (guest_reminders.deliver).
        store.note_device(guest.id, peer.id, zone,
                          shows=(shows or zone is not None) and _parent_of(guest, peer.id) is None,
                          can_ring=request.get("rings") is True)
        if request.get("turn"):
            store.note_turn_zone(request["turn"], guest.id, zone)
    except Exception as exc:  # noqa: BLE001 - the message still goes; a reminder uses the zone kept before
        logger.info("A guest device's time zone not kept (%s)", type(exc).__name__)


def on_send(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    ledger = loop.ledger
    turn_id, chat_id = request["turn"], request["chat"]
    _note_zone(loop, guest, peer, request)
    code = _grant_refusal(guest, request.get("bot"))
    if code is not None:
        return refused(request, code)
    if "classic" in request and (request["bot"] not in guest.live_bots or
                                 request["classic"] != _classic_marker(guest, peer.id, request["bot"])):
        return refused(request, "not_yours")
    existing = ledger.get(turn_id)
    if existing is not None:
        code = refusal_for(loop, guest, existing)
        if code is not None:
            return refused(request, code)
        accept(loop, peer, request, existing)
        answer_existing(loop, peer, existing)
        return None
    if "call" in request and not loop.calls.takes_turn(guest, peer, request):
        return refused(request, "call_ended")  # what a call handed over runs only while that call is on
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
        guest_records.check_guest_name(guest.name)
        attached, voice = _send_files(loop, guest, request)  # before anything starts: a refusal makes nothing
    except guest_records.GuestRecordError:  # Pre-validation records need an owner rename.
        return refused(request, "unavailable")
    except guest_files.GuestFileError as exc:
        return refused(request, exc.code)
    try:
        if chat_id == "new":
            profile = request["bot"]
            if profile not in guest.live_bots:
                return refused(request, "not_yours")
            endpoint = guest_turns.api_endpoint(loop.profile_home(profile), profile)
        else:
            chat = ledger.chat(chat_id)
            if chat is not None:
                if chat.profile in guest.stale_bots:
                    return refused(request, "stale_bot")
                if chat.profile in guest.unavailable_bots:
                    return refused(request, "unavailable")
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
            # Resolving the endpoint and reading attachments can outlive the grant.
            # Do not create an empty session on a replacement from a previous send.
            current = loop.records.get(guest.id)
            if current is None or not current.still_grants(guest, profile):
                return refused(request, (current and _grant_refusal(current, profile)) or "not_yours")
            chat_id = guest_turns.create_chat(*endpoint, guest_id=guest.id)
            try:
                ledger.add_chat(guest_ledger.Chat(chat_id, profile, guest.id, guest.mode, int(loop.clock()),
                                                  profile_identity=dict(guest.identities).get(profile)))
            except Exception:
                guest_turns.delete_chat(*endpoint, chat_id)
                raise
    except guest_chats.GuestRefused as exc:
        return refused(request, exc.code)
    except guest_turns.GuestTurnError as exc:
        return refused(request, exc.code)
    def message_with(heard: Optional[str]) -> Any:
        words = request["text"]
        if voice is not None:
            words = "\n".join(part for part in (voice_line(heard), words) if part)
        return guest_files.turn_message(framed_message(guest.name, words, note), attached,
                                        voice[0] if voice is not None else None)

    if voice is not None and not voice[1]:
        # The words come from transcribing it, on the turn's worker: never on the thread that reads every
        # guest's envelopes. The turn's digest is kept once its message is known (GuestLoop._serve).
        message: Any = lambda: message_with(guest_voice.words_for(voice[0]))  # noqa: E731
        prompt_sha = None
    else:
        message = message_with(voice[1] if voice is not None else None)
        prompt_sha = guest_turns.prompt_digest(message)
    try:
        turn, made = ledger.begin(turn_id, guest.id, chat_id, profile, retry_of=request.get("retry_of"),
                                  prompt_sha=prompt_sha)
    except guest_ledger.AlreadyRetried:
        return refused(request, "already_retried")
    if not made:
        code = refusal_for(loop, guest, turn)
        if code is not None:
            return refused(request, code)
        accept(loop, peer, request, turn)
        answer_existing(loop, peer, turn)
        return None
    # The record is read again after the begin, not before: a revoke marks the guest before it
    # looks for their turns, so either it finds this row (and stops it) or this read sees it.
    try:
        current = loop.records.get(guest.id)
    except Exception:
        _drop_begun(loop, turn, "unavailable", forgotten=False)
        raise
    # The device too: a removal records it gone before it looks for the guest's turns, so either
    # it finds this row or this read sees the device gone.
    if current is None or not current.active or all(d.id != peer.id for d in current.devices):
        _drop_begun(loop, turn, "revoked", forgotten=current is None)
        loop.lane.send(peer, guest_protocol.REVOKED, guest_protocol.revoked_reply_id(request["req"]), guest_protocol.revoked_body())
        return None
    if not current.still_grants(guest, profile) or (
            "classic" in request and request["classic"] != _classic_marker(current, peer.id, profile)):
        code = _grant_refusal(current, profile) or "not_yours"
        _drop_begun(loop, turn, code, forgotten=False)
        return refused(request, code)
    for entry in [*request.get("files", ()), *([request["voice"]] if voice is not None else [])]:
        try:
            ledger.set_upload_chat(entry["upload"], turn.chat_id)  # who else may be shown it (a Shared chat's guests)
        except Exception as exc:  # noqa: BLE001 - the turn runs; the upload just isn't offered to others
            logger.info("A guest upload's chat not noted (%s)", type(exc).__name__)
    if "call" in request and not loop.calls.bind(request, turn.id, turn.chat_id):
        _drop_begun(loop, turn, "call_ended", forgotten=False)
        return refused(request, "call_ended")
    if "phone" in request:
        try:
            loop.phone.note_turn(guest, peer.id, turn, request["phone"])
        except Exception as exc:  # noqa: BLE001 - the message still goes; its bot just can't ask this phone
            logger.info("A guest message's device not kept (%s)", type(exc).__name__)
    accept(loop, peer, request, turn)
    loop.start_turn(guest, peer, turn, endpoint, message)
    return None


# The most files a turn's close offers: what fits beside its text in a done part.
CLOSE_FILES = 20


def close_of(loop: "GuestLoop", guest: guest_records.Guest, turn: guest_ledger.Turn,
             result: guest_turns.TurnResult) -> tuple[str, dict]:
    """A done turn's close as the guest gets it: the reply's text without its
    file tags or inlined pictures (from the raw reply Hermes saved, which still
    names its files), an offer for each file it names that the guest may fetch,
    and the cards conduit_show put up in the turn."""
    rows = result.messages or []
    raw = next((guest_turns._content_text(row.get("content")) for row in reversed(rows)
                if row.get("role") == "assistant" and guest_turns._content_text(row.get("content"))), None)
    raw = result.text if raw is None else raw
    extras: dict = {}
    offered: list[dict] = []
    paths = guest_files.references_in(raw)
    if paths:
        try:
            chat = loop.ledger.chat(turn.chat_id)
        except Exception as exc:  # noqa: BLE001 - offers in the guest's chat only, then
            logger.info("A guest turn's chat unreadable for its files (%s)", type(exc).__name__)
            chat = None
        for path in paths:
            try:
                entry = loop.files.offer(guest, path, chat=chat, chat_id=turn.chat_id, bot=turn.profile)
            except Exception as exc:  # noqa: BLE001 - a file that can't be offered shows as its name
                logger.info("A guest turn's file not offered (%s)", type(exc).__name__)
                entry = None
            if entry is not None and all(entry["file"] != seen["file"] for seen in offered):
                offered.append(entry)
            if len(offered) >= CLOSE_FILES:
                break
    if offered:
        extras["files"] = offered
    cards = guest_files.cards_of(guest_turns.show_answers(rows))
    if cards is not None:
        extras["cards"] = cards
    return guest_files.shown_text(raw), extras


def accept(loop: "GuestLoop", peer: "GuestPeer", request: dict, turn: guest_ledger.Turn) -> None:
    """Tells the device its send is in the ledger: ``{turn, chat}``, which
    for a ``new`` chat is the guest's first word of the chat's id. Sent
    before the turn's envelopes and never kept in the reply cache, so a
    redelivered send is answered again, with its sync. Its envelope id is its
    own (``a.{req}``): a refusal of an earlier try of the same send may still
    hold ``r.{req}`` in the device's inbox, and the mailbox keeps one envelope
    per id while it waits. A send that didn't
    go is logged and nothing more: the turn runs, and the guest's sync, or
    its list of chats, finds it."""
    try:
        loop.lane.send(peer, guest_protocol.REPLY, guest_protocol.accept_id(request["req"]),
                       guest_protocol.reply_body(request["req"], {"turn": turn.id, "chat": turn.chat_id}))
    except Exception as exc:  # noqa: BLE001 - the turn is begun: it runs whatever this send does
        logger.info("A guest send's accept not sent (%s)", getattr(exc, "code", type(exc).__name__))


def _drop_begun(loop: "GuestLoop", turn: guest_ledger.Turn, code: str, *, forgotten: bool) -> None:
    """Ends a turn the ledger has just begun and nothing will run, so no row
    is left running. A guest already forgotten (their revoke has finished)
    has the row deleted too, as the revoke would have."""
    try:
        loop.ledger.end(turn.id, "failed", failure=code, last_n=turn.last_n)
        if forgotten:
            loop.ledger.forget_guest(turn.guest_id, chats=False)
    except Exception as exc:  # noqa: BLE001 - the next holder's recovery ends a row left running
        logger.warning("A guest turn that won't run not ended (%s)", type(exc).__name__)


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
    original = loop.approval_origin(turn)
    if original is None or not loop.holding():
        return refused(request, "prompt_closed")

    def valid_grant() -> bool:
        current = loop.records.get(original.id)
        return (current is not None and current.still_grants(original, turn.profile)
                and any(device.id == peer.id for device in current.devices))

    if not ledger.close_prompt(turn.id, prompt["prompt"], run_id=turn.run_id):
        return refused(request, "prompt_closed")
    try:
        home = loop.profile_home(turn.profile)
        endpoint = guest_turns.api_endpoint(home, turn.profile)
        if not valid_grant() or not loop.holding() or loop.approval_origin(turn) is not original:
            ledger.reopen_prompt(turn.id, prompt["prompt"])
            return refused(request, "not_yours")
        guest_desk.send_answer(turn.id, home, endpoint, turn.run_id, "deny" if choice == "deny" else "once",
                               prompt["prompt"], loop.approval_generation(turn.id, prompt["prompt"]))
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
            # Hermes took a one-shot answer. A grant change while the POST was
            # in flight must not persist Always or report the action as refused.
            if valid_grant():
                for pattern in prompt["patterns"]:
                    ledger.allow(guest.id, turn.profile, pattern)
            else:
                choice = "once"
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
    try:
        loop.phone.end_turn(turn.id)
    except Exception as exc:  # noqa: BLE001 - the turn is stopped anyway
        logger.warning("A stopped turn's ask of the guest's phone not ended yet (%s)", type(exc).__name__)
    if not loop.stop_turn(turn.id) and turn.run_id:
        # Not a turn this process runs (a restart's orphan, ended lost on the next pass): stop its run anyway.
        try:
            home = loop.profile_home(turn.profile)
            stopped = guest_desk.stop_run(turn.id, home, turn.profile,
                                          lambda: guest_turns.api_endpoint(home, turn.profile), turn.run_id)
        except guest_turns.GuestTurnError as exc:
            return refused(request, exc.code)
        if not stopped:
            return refused(request, "unavailable")  # Hermes didn't say it stopped: the Stop can be sent again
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
                                    names=names(loop), files=loop.files)
    except (guest_chats.GuestRefused, guest_turns.GuestTurnError) as exc:
        return refused(request, exc.code)
    return _fitted(request["req"], page)


def _fitted(req: str, page: dict) -> dict:
    """A page reply that fits one envelope: the oldest messages go first, and
    ``more`` then says they're there. A message too big for an envelope on
    its own goes alone with its text cut to fit (``truncated: true``; its id,
    role and time kept), so the guest can still page past it."""
    messages = list(page.get("messages") or [])
    more = bool(page.get("more"))
    while True:
        body = guest_protocol.reply_body(req, {**page, "messages": messages, "more": more})
        if guest_protocol.encoded_len(body) <= guest_protocol.DONE_PART_BYTES:
            return body
        if len(messages) > 1:
            messages, more = messages[1:], True
            continue
        if messages and messages[0].get("cards") and set(messages[0]["cards"]) != {"markdown"}:
            # Alone and too big: its cards go as their Markdown before its text is cut.
            first = {key: value for key, value in messages[0].items() if key != "cards"}
            markdown = guest_files.markdown_only(messages[0]["cards"])
            messages = [{**first, **({"cards": markdown} if markdown else {})}]
            continue
        cut = _cut_to_fit(req, page, messages[0], more) if messages else None
        return cut if cut is not None else guest_protocol.reply_body(req, code="too_large")


def _cut_to_fit(req: str, page: dict, message: dict, more: bool) -> Optional[dict]:
    """The page with ``message`` alone, its text cut to the longest start that
    fits; None when not even an empty text does."""
    text = str(message.get("text") or "")

    def body_of(length: int) -> dict:
        kept = {**message, "text": text[:length], "truncated": True}
        return guest_protocol.reply_body(req, {**page, "messages": [kept], "more": more})

    if guest_protocol.encoded_len(body_of(0)) > guest_protocol.DONE_PART_BYTES:
        return None
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if guest_protocol.encoded_len(body_of(middle)) <= guest_protocol.DONE_PART_BYTES:
            low = middle
        else:
            high = middle - 1
    logger.info("Guest page message cut to fit an envelope (%d of %d chars)", low, len(text))
    return body_of(low)


# --- Join, Leave, Revoke ---------------------------------------------------------

URL_PREFIX = "conduit://guest#"
# The same invite as a link any app makes tappable: hermesconduit.app/join opens Conduit, or says how
# to get it. The invite rides after ``#``, which a browser never sends to the site. ``url`` stays the
# conduit:// form for apps that read only that.
LINK_PREFIX = "https://hermesconduit.app/join#"
URL_VERSION = 1
# Who an invite says it's from when the owner gave no name.
OWNER_FALLBACK = "Your host"
# The id revoke's guest.revoked goes with (the loop's own answers to a request go as ``v.{req}``).
REVOKED_ID = guest_protocol.REVOKED_ID


def join_key(req: str) -> str:
    """Where the ledger's reply cache keeps a join's welcome (apart from guest.reply bodies)."""
    return f"join.{req}"


welcome_id = guest_protocol.welcome_id


def bot_list(home: Any, bots: tuple[str, ...], *, guest: Optional[guest_records.Guest] = None,
             files: Any = None, live: Any = None) -> list[dict]:
    """The guest's bots on the wire: each profile id and the name Conduit
    shows for it (``session_titles``), and, for a guest with ``files`` (their
    GuestFiles), the bot's picture as an offer and its revision. An invite's
    link carries no pictures: nobody can fetch one before they've joined."""
    listed = []
    for bot in bots:
        try:
            profile_home = guest_chats._profile_home(home, bot)
            avatar = None
            if guest is not None and files is not None:
                entry = files.offer_picture(guest, bot, profile_home)
                revision = guest_files.picture_revision(profile_home)
                if entry is not None and revision is not None:
                    avatar = {"file": entry["file"], "revision": revision}
            listed.append(guest_protocol.bot_body(bot, session_titles._bot_name(profile_home), avatar,
                                                  live=live is not None and live(bot)))
        except Exception as exc:  # noqa: BLE001 - one bot's unreadable profile never hides the rest
            logger.info("A guest's bot left out of their list (%s)", type(exc).__name__)
    return listed


def _loop_for(root: Any, loop: Optional["GuestLoop"]) -> "GuestLoop":
    """The given loop, else this process's for ``root`` (it runs the turns), else one that only does the work."""
    if loop is not None:
        return loop
    from . import guest_loop  # the loop imports this module

    with guest_loop._loops_lock:
        found = guest_loop._loops.get(str(Path(root)))
    return found if found is not None else guest_loop.GuestLoop(root, home=root)


def serves_guests(home: Any, profile: str, *, hermes: Any = None, choices: Any = None,
                  reasons: Optional[list[str]] = None, cache: Optional[dict] = None) -> bool:
    """Read this profile's live room setup and the endpoint guest turns use.
    Even a running default server may have a service-only key we can't read.
    ``cache`` shares the Hermes adapter and toolset choices across the bots of
    one multi-bot check; ``reasons`` receives the first safe blocker message
    for an owner-facing refusal (never sent to a guest)."""
    try:
        profile_home = guest_chats._profile_home(home, profile)
        with room_setup.profile_scope(profile):
            if hermes is None and cache is not None:
                hermes = cache.get("hermes")
            if hermes is None:
                hermes = room_setup.Hermes.load()
                if cache is not None:
                    cache["hermes"] = hermes
            if choices is None and cache is not None:
                choices = cache.get("choices")
            if choices is None:
                choices = room_setup.guest_toolset_choices(hermes)
                if cache is not None:
                    cache["choices"] = choices
            ready, blocker = room_setup.guest_readiness(hermes, profile_home, profile, choices=choices)
            if reasons is not None and blocker:
                reasons.append(blocker)  # keep it even when the endpoint check below fails
            guest_turns._check_target(*guest_turns.api_endpoint(profile_home, profile, hermes=hermes))
        return ready
    except Exception as exc:  # noqa: BLE001 - any unreadable setup fails closed, without logging secrets
        logger.info("Guest bot setup unavailable (%s)", type(exc).__name__)
        return False


def refuse_unready(home: Any, bots: Any) -> None:
    """GuestRecordError ``bot_not_ready`` naming the ``bots`` that don't
    pass the same setup checks as rooms. The message is owner-facing (the
    routes' detail/CLI); guest joins answer only the code. That message also
    names the first safe blocker reason when one blocks setup, so an owner
    isn't sent only to Set up for something Set up can't clear."""
    if not bots:
        raise guest_records.GuestRecordError("bot_not_ready", "No bots to share")
    cache: dict[str, Any] = {}
    not_ready: list[str] = []
    blockers: dict[str, str] = {}
    for bot in bots:
        why: list[str] = []
        if not serves_guests(home, bot, reasons=why, cache=cache):
            not_ready.append(bot)
            if why:
                blockers[bot] = why[0]
    if not_ready:
        message = ("These bots aren't set up for rooms yet (Settings > Multiplayer > Set up): "
                   + ", ".join(not_ready))
        blocker = next((blockers[bot] for bot in not_ready if bot in blockers), None)
        if blocker:
            message += f". {blocker}"
        raise guest_records.GuestRecordError("bot_not_ready", message)


def invite_link(root: Any, name: str, mode: str, bots: tuple[str, ...], *, guest_id: Optional[str] = None,
                owner: Optional[str] = None, grant_revision: Optional[str] = None,
                loop: Optional["GuestLoop"] = None, parent: Optional[str] = None) -> dict:
    """A one-time invite for a guest (or another device of ``guest_id``'s):
    ``{url, link, invite: {id, name, bots, mode, expires_at}}``. ``url`` is the
    ``conduit://guest#`` form older apps read; ``link`` is the same invite as
    ``https://hermesconduit.app/join#…``, tappable anywhere. The lane's inbox
    gets the invite's sender (``gi-{id}``) with a fresh token, which the URL
    carries with the secret; only the secret's hash is kept. ``owner`` is who
    the guest sees it's from. GuestRecordError ``bot_not_ready`` names the
    bots whose room setup is not ready, before anything is made. ``parent``
    is the guest's own device asking for its Watch (``on_watch``)."""
    loop = _loop_for(root, loop)
    owner = " ".join(owner.split())[:guest_records.MAX_NAME] if isinstance(owner, str) else ""
    owner = owner or OWNER_FALLBACK
    invite, secret = loop.records.invite(name, mode, bots, guest_id=guest_id, owner=owner,
                                         grant_revision=grant_revision, vet_bots=lambda given: refuse_unready(loop.home, given),
                                         parent=parent)
    token = room_mailbox.new_token()
    lane = loop.lane
    try:
        identity = lane.identity()
        lane.put_invite_sender(invite.id, token)
        mailbox_url = lane.mailbox().url
    except BaseException:
        loop.records.cancel_invite(invite.id)
        with contextlib.suppress(Exception):
            lane.forget_invite_sender(invite.id)  # it may have been put without an answer
        raise
    payload = {"v": URL_VERSION, "owner": owner, "mailbox": mailbox_url, "inbox": identity.inbox,
               "sign": sealing.b64u(identity.signing_public), "seal": sealing.b64u(identity.sealing_public),
               "invite": invite.id, "token": token, "secret": secret, "exp": invite.expires_at,
               "bots": bot_list(loop.home, invite.bots)}
    encoded = sealing.b64u(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    return {"url": URL_PREFIX + encoded, "link": LINK_PREFIX + encoded,
            "invite": {"id": invite.id, "name": invite.name, "bots": list(invite.bots), "mode": invite.mode,
                       "expires_at": invite.expires_at}}


def on_join(loop: "GuestLoop", peer: "guest_lane.Joining", request: dict) -> None:
    """A device's join (``GuestLoop._handle_join`` has found no guest has
    it). The invite is checked, the device admitted, then the invite used
    and the device recorded in one write (``GuestRecords.join``): a join
    that fails anywhere leaves the invite unused and is answered with a
    code (``unavailable`` when it may pass), never left silent. The welcome
    is kept for the join's redeliveries before it goes, and the invite's
    sender is deleted only after it went, so a guest whose welcome didn't
    arrive can ask again."""
    records, lane = loop.records, loop.lane

    def refuse(code: str) -> None:
        logger.info("A guest's join refused (%s)", code)
        lane.send(peer, guest_protocol.REPLY, guest_protocol.reply_id(request["req"]), refused(request, code))

    try:
        invite = records.check_invite(request["invite"], request["secret"])
    except guest_records.GuestRecordError as exc:
        return refuse(exc.code if exc.code.startswith("invite_") else "unavailable")
    try:
        token = lane.admit(peer.peer())
    except Exception as exc:  # noqa: BLE001 - a mailbox that didn't answer: the join can be sent again
        logger.info("A guest's device not admitted (%s)", getattr(exc, "code", type(exc).__name__))
        return refuse("unavailable")
    device = guest_records.Device(id=peer.id, name=request["device"]["name"], joined_at=0, last_seen=0)
    try:
        guest = records.join(invite.id, request["secret"], device,
                             vet_bots=lambda given: refuse_unready(loop.home, given))
    except Exception as exc:  # noqa: BLE001 - undo the admit, whatever stopped the record
        try:
            lane.forget(peer.id)
        except Exception as undo:  # noqa: BLE001 - its sender can only send what the lane drops as no guest's
            logger.warning("A refused join's device not forgotten (%s)", getattr(undo, "code", type(undo).__name__))
        code = exc.code if isinstance(exc, guest_records.GuestRecordError) else "unavailable"
        return refuse("unavailable" if code in ("unreadable", "invalid") else code)
    _welcome(loop, peer, request, guest, invite, token)
    logger.info("A guest joined")
    if invite.parent is not None:
        _trim_watches(loop, guest, invite.parent, joined=device.id)


def finish_join(loop: "GuestLoop", peer: "guest_lane.Joining", request: dict, guest: guest_records.Guest) -> None:
    """A join again from a device an active guest already has, under the key
    the lane keeps for it, with no welcome kept for it: the join was
    recorded but its welcome was never kept or sent (a crash between the
    two, or both failing). The same device finishes it through the invite it
    used (its secret checked again): it's admitted again, with a new token,
    and welcomed. Anything else is refused ``already_joined``."""
    try:
        invite = loop.records.used_invite(request["invite"], request["secret"])
    except Exception as exc:  # noqa: BLE001 - unreadable is never "this device's invite"
        logger.warning("Guest records unreadable (%s): a join refused", getattr(exc, "code", type(exc).__name__))
        invite = None
        code = "unavailable"
    else:
        code = "already_joined"
    if invite is None:
        loop.lane.send(peer, guest_protocol.REPLY, guest_protocol.reply_id(request["req"]), refused(request, code))
        return
    try:
        token = loop.lane.admit(peer.peer())
    except Exception as exc:  # noqa: BLE001 - a mailbox that didn't answer: the join can be sent again
        logger.info("A guest's device not admitted again (%s)", getattr(exc, "code", type(exc).__name__))
        loop.lane.send(peer, guest_protocol.REPLY, guest_protocol.reply_id(request["req"]),
                       refused(request, "unavailable"))
        return
    _welcome(loop, peer, request, guest, invite, token)
    logger.info("A guest's interrupted join finished")
    if invite.parent is not None:
        _trim_watches(loop, guest, invite.parent, joined=peer.id)


def _welcome(loop: "GuestLoop", peer: "guest_lane.Joining", request: dict, guest: guest_records.Guest,
             invite: guest_records.Invite, token: str) -> None:
    """Keeps the join's welcome for its redeliveries, sends it, then deletes
    the invite's sender."""
    welcome = guest_protocol.welcome_body(request["req"], guest.id, invite.owner or OWNER_FALLBACK, token,
                                          bot_list(loop.home, guest.live_bots, guest=guest, files=loop.files))
    try:
        loop.ledger.remember_reply(guest.id, join_key(request["req"]), welcome)
    except Exception as exc:  # noqa: BLE001 - the guest still gets its welcome
        logger.warning("A guest's welcome not kept (%s)", type(exc).__name__)
    loop.lane.send(peer, guest_protocol.WELCOME, welcome_id(request["req"]), welcome)
    try:
        loop.lane.forget_invite_sender(invite.id)
    except Exception as exc:  # noqa: BLE001 - the invite is used: a join through it is refused invite_used
        logger.info("A used invite's sender not deleted (%s)", getattr(exc, "code", type(exc).__name__))


def on_bots(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """The guest's bots: each id and name, in one envelope."""
    if guest.unavailable_bots:
        return refused(request, "unavailable")
    extra = {}
    if bot := request.get("classic_bot"):
        if bot not in guest.live_bots:
            return refused(request, "stale_bot" if bot in guest.stale_bots else "not_yours")
        extra["classic"] = _classic_marker(guest, peer.id, bot)
    body = guest_protocol.reply_body(request["req"], {"bots": bot_list(loop.home, guest.live_bots, guest=guest, files=loop.files,
                                                                                          live=loop.calls.ready),
                                                      "features": [*guest_protocol.FEATURES, *([guest_protocol.WATCH_LIVE] if any(
                                                          map(loop.calls.carries, guest.live_bots)) else [])], **extra})
    if guest_protocol.encoded_len(body) > guest_protocol.DONE_PART_BYTES:
        return refused(request, "too_large")
    return body


def on_leave(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """The guest's Leave: ``revoke`` from their side, Private chats kept.
    From a Watch it ends only the Watch: the guest's access is their iPhone's to give up.
    Its answer is the ``guest.revoked`` each device gets. The guest is marked
    revoked here, so whatever they sent after it is answered revoked; the
    rest of the revoke, which waits for their turns to close, runs off the
    reading thread (``GuestLoop.run_chore``), so other guests' requests
    aren't held up."""
    if _parent_of(guest, peer.id) is not None:
        _remove_watches(loop, guest, [peer.id])
        return None
    loop.records.revoke(guest.id)

    def leave() -> None:
        try:
            revoke(loop.root, guest.id, loop=loop)
        except Exception as exc:  # noqa: BLE001 - the record stays revoked: the owner's Revoke finishes it
            logger.warning("A guest's Leave didn't finish (%s)", getattr(exc, "code", type(exc).__name__))

    loop.run_chore(f"leave-{guest.id}", leave)
    return None


# --- A guest's Apple Watch -------------------------------------------------------


def _parent_of(guest: guest_records.Guest, device_id: str) -> Optional[str]:
    return next((d.parent for d in guest.devices if d.id == device_id), None)


def _watches_of(guest: guest_records.Guest, device_id: str) -> list[guest_records.Device]:
    return [d for d in guest.devices if d.parent == device_id]


def _remove_watches(loop: "GuestLoop", guest: guest_records.Guest, device_ids: list[str],
                    done: Optional[Callable[[bool], None]] = None) -> None:
    """Removes these Watches off the reading thread, as an owner removing a device does."""
    def remove() -> None:
        gone = True
        for device_id in device_ids:
            try:
                remove_device(loop.root, guest.id, device_id, loop=loop)
            except Exception as exc:  # noqa: BLE001 - the others still go
                gone = gone and getattr(exc, "code", "") in ("unknown_device", "unknown_guest")
                logger.warning("A guest's Watch wasn't removed (%s)", getattr(exc, "code", type(exc).__name__))
        if done is not None:
            done(gone)

    loop.run_chore(f"watch-{guest.id}-{device_ids[0] if device_ids else 'none'}", remove)


def _forget_watch_asks(loop: "GuestLoop", device_ids: list[str]) -> None:
    """These devices are gone, and any invite waiting for one's Watch with them."""
    for device_id in device_ids:
        loop.watch_asked.pop(device_id, None)
        loop.watch_invites.pop(device_id, None)
    loop.sweep_invites_soon()  # an invite another process made, or one from before a restart, isn't in these


def _trim_watches(loop: "GuestLoop", guest: guest_records.Guest, parent: str, *, joined: str) -> None:
    """A Watch set up again joins as a new device: the ones heard from longest ago make room."""
    older = sorted((d for d in _watches_of(guest, parent) if d.id != joined), key=lambda d: (d.last_seen, d.joined_at))
    extra = [d.id for d in older[:max(0, len(older) + 1 - guest_records.WATCHES_PER_DEVICE)]]
    if extra:
        _remove_watches(loop, guest, extra)


def on_watch(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """The guest's iPhone lets its Watch in (``invite``: a one-time invite for this same guest, as
    the owner makes for another device, good for a few minutes) or takes it out again (``remove``).
    A Watch may only take itself out (``leave``); it lets nothing else in. What the Watch may do is
    read from the guest's record as for any of their devices, so it's never more than the iPhone may."""
    child = _parent_of(guest, peer.id) is not None
    if child != (request["do"] == "leave"):
        return refused(request, "not_yours")
    if child:
        _remove_watches(loop, guest, [peer.id])
        return None  # answered by the guest.revoked its removal sends
    if (kept := loop.ledger.reply(guest.id, request["req"])) is not None:
        return kept  # answered, or passed over for a newer one, before
    # What this device asked last. A switch turned off while an invite is being made ends that invite.
    before = loop.watch_asked.get(peer.id)
    if before not in (None, request["req"]) and loop.ledger.reply(guest.id, before) is None:
        # Kept, so the earlier one arriving again is answered and never acted on: it would undo this one.
        loop.ledger.remember_reply(guest.id, before, guest_protocol.reply_body(before, code="unavailable"))
    loop.watch_asked[peer.id] = request["req"]
    if request["do"] == "remove":
        loop.records.cancel_watch_invite(peer.id)
        loop.watch_invites.pop(peer.id, None)
        loop.sweep_invites_soon()

        def answer(gone: bool) -> None:
            loop._send_reply(guest, peer, guest_protocol.reply_body(request["req"], {"watch": False}) if gone
                             else refused(request, "unavailable"))

        # Read again: one may have joined since this request's guest was read.
        current = loop.records.get(guest.id) or guest
        _remove_watches(loop, guest, [d.id for d in _watches_of(current, peer.id)], answer)
        return None

    key = f"watch:{peer.id}:{request['req']}"
    if not loop.push_claim_begin(key):
        return None  # this request's invite is being made; its one reply will go out

    def invite() -> None:
        try:
            # The same request again gets the same invite: a new one would end the one on its way.
            known = loop.watch_invites.get(peer.id)
            if known is not None and known[0] == request["req"] and known[1]["data"]["expires_at"] > loop.clock():
                body = known[1]
            else:
                made = invite_link(loop.root, guest.name, guest.mode, guest.bots, guest_id=guest.id,
                                   owner=request.get("owner"), loop=loop, parent=peer.id)
                loop.sweep_invites_soon()  # it took the place of any before it, one from before a restart included
                if loop.watch_asked.get(peer.id) != request["req"]:
                    loop.records.cancel_invite(made["invite"]["id"])
                    loop.sweep_invites_soon()
                    body = refused(request, "unavailable")  # a newer switch took its place
                else:
                    body = guest_protocol.reply_body(request["req"], {"url": made["url"],
                                                                     "expires_at": made["invite"]["expires_at"]})
                    loop.watch_invites[peer.id] = (request["req"], body)
        except Exception as exc:  # noqa: BLE001 - the guest hears something, never silence
            code = getattr(exc, "code", None)
            logger.info("A guest's Watch invite wasn't made (%s)", code or type(exc).__name__)
            body = refused(request, code if code in ("bot_not_ready", "stale_bot") else "unavailable")
        finally:
            loop.push_claim_end(key)
        loop._send_reply(None, peer, body)  # never kept in the ledger: it carries the invite's secret

    # Off the reading thread: it waits on the mailbox.
    loop.run_chore(f"watch-invite-{peer.id}-{request['req']}", invite)
    return None


def _tell_revoked(loop: "GuestLoop", device_id: str) -> None:
    try:
        peer = loop.lane.peer(device_id)
        if peer is not None:
            loop.lane.send(peer, guest_protocol.REVOKED, REVOKED_ID, guest_protocol.revoked_body())
    except Exception as exc:  # noqa: BLE001 - best effort: its sender goes next either way
        logger.info("A guest's device not told it was revoked (%s)", getattr(exc, "code", type(exc).__name__))


def revoke(root: Any, guest_id: str, *, delete_chats: bool = False, loop: Optional["GuestLoop"] = None) -> None:
    """Ends a guest, every device at once, in this order, so a crash midway
    leaves a guest who is revoked and can't send: the record is marked
    revoked (every envelope after is answered ``guest.revoked``), their
    reminders are deleted, their turns are stopped and closed, each device is told, each device's sender
    is deleted with what it left, the ledger forgets them (turns, replies,
    Always allows; with ``delete_chats`` their Private chats too, each
    deleted in Hermes first; a Shared chat they started stays in Hermes, and
    its row stays with it), and the record goes. A Private chat Hermes didn't delete (or whose delete
    raised) keeps its row, so it stays Private. A device whose sender
    couldn't be deleted raises after the rest were tried, the record kept
    revoked, so revoking again finishes it.

    A send racing the revoke never leaves a run going: the send reads the
    record after its turn's begin, and the worker reads the row and the
    record again right before the run is made and once it's made
    (``GuestLoop.still_theirs``)."""
    loop = _loop_for(root, loop)
    guest = loop.records.revoke(guest_id)
    # Before anything that can fail: none goes to someone who has gone (a due one checks the record too).
    try:
        loop.reminders.store.forget_guest(guest_id)
    except sqlite3.Error as exc:
        logger.warning("A revoked guest's reminders not deleted yet (%s)", type(exc).__name__)
    try:
        loop.phone.forget(guest_id)  # what their phone answered and no bot has yet
    except sqlite3.Error as exc:
        logger.warning("What a revoked guest's phone answered not deleted yet (%s)", type(exc).__name__)
    calls = loop.calls.end_for(guest_id, "revoked")
    try:
        loop.end_guest_turns(guest_id)  # before the wait: a running turn is stopped at once
    finally:
        loop.calls.wait_closed(calls)
    _forget_pushes(guest)  # the record goes below, and every pairing with it
    _forget_watch_asks(loop, [d.id for d in guest.devices])
    for device in guest.devices:
        _tell_revoked(loop, device.id)
    failed: Optional[Exception] = None
    for device in guest.devices:
        try:
            loop.lane.forget(device.id)
        except Exception as exc:  # noqa: BLE001 - the others still go
            failed = exc
            logger.warning("A revoked guest's device sender not deleted (%s)", getattr(exc, "code", type(exc).__name__))
    if failed is not None:
        raise failed
    kept: list[str] = []
    if delete_chats:
        for chat in loop.ledger.chats_of(guest_id):
            if chat.mode != "private":
                continue
            if not loop.records.can_delete_chat(guest, chat.profile, chat.profile_identity):
                # Never send a deletion to a replacement sharing the old name.
                kept.append(chat.id)
                continue
            try:
                deleted = guest_turns.delete_chat(*guest_turns.api_endpoint(loop.profile_home(chat.profile),
                                                                            chat.profile), chat.id)
            except guest_turns.API_ERRORS as exc:
                logger.info("A revoked guest's Private chat not deleted (%s)", getattr(exc, "code", type(exc).__name__))
                deleted = False
            if not deleted:
                kept.append(chat.id)  # still in Hermes: it stays Private
    if delete_chats:
        # Their files go with their chats; those sent in a chat that stays (a Shared one, one Hermes kept) stay.
        gone = frozenset(c.id for c in loop.ledger.chats_of(guest_id) if c.mode == "private" and c.id not in kept)
        loop.files.drop_uploads(guest_id, gone_chats=gone)
    loop.ledger.forget_guest(guest_id, chats=delete_chats and not kept)
    if delete_chats and kept:
        for chat in loop.ledger.chats_of(guest_id):
            if chat.mode == "private" and chat.id not in kept:
                loop.ledger.forget_chat(chat.id)
    # Again now their turns are over (one may have set another), and it must work before the record goes.
    loop.reminders.store.forget_guest(guest_id)
    loop.phone.forget(guest_id)
    loop.records.forget(guest_id)
    # A send that began its turn after the ledger forgot the guest, and read the record (revoked)
    # before it went, ended that turn without running it: its row goes too.
    loop.ledger.forget_guest(guest_id, chats=False)
    logger.info("A guest was revoked")


def remove_device(root: Any, guest_id: str, device_id: str, *, loop: Optional["GuestLoop"] = None) -> None:
    """Ends one of a guest's devices; the guest and their others stay, but for
    the Watches it let in, which go with it. The
    device leaves the record first (its envelopes are answered
    ``guest.revoked`` from then), its running turns are stopped and closed (one
    another of the guest's devices sent goes on, when this process runs it: the
    ledger doesn't say which device sent a turn, so any other stops too), the device is told, and
    its sender goes with what it left. A removal whose sender delete failed
    or whose run stops didn't all go through (``run_still_going``) is
    finished by asking again: for a device no guest has that the lane still
    keeps, the guest's turns are stopped again and its sender deleted."""
    loop = _loop_for(root, loop)
    guest = loop.records.get(guest_id)
    if guest is None or all(d.id != device_id for d in guest.devices):
        if guest is not None and loop.records.by_device(device_id) is None and loop.lane.peer(device_id) is not None:
            loop.end_guest_turns(guest_id, devices={device_id})  # its stops didn't all go through: tried again
            _tell_revoked(loop, device_id)
            loop.lane.forget(device_id)
            logger.info("A removed guest device's sender was deleted")
            return
        raise guest_records.GuestRecordError("unknown_device", "That device isn't this guest's")
    gone = [device_id, *(d.id for d in _watches_of(guest, device_id))]
    loop.records.remove_device(guest_id, device_id)
    try:
        for each in gone:  # its Watches too: an ask of any of them ends with it
            loop.phone.forget(guest_id, each)
    except sqlite3.Error as exc:
        logger.warning("What a removed device answered not deleted yet (%s)", type(exc).__name__)
    calls = [call for each in gone for call in loop.calls.end_for(guest_id, "revoked", each)]
    for each in gone:
        _forget_pushes(guest, each)
    _forget_watch_asks(loop, gone)
    try:
        loop.end_guest_turns(guest_id, devices=set(gone))
    finally:
        loop.calls.wait_closed(calls)
    for each in reversed(gone):
        _tell_revoked(loop, each)
        loop.lane.forget(each)
    logger.info("A guest's device was removed")


# --- The owner's view ------------------------------------------------------------


def guest_row(guest: guest_records.Guest, ledger: guest_ledger.Ledger) -> dict:
    """One guest as the owner's routes and the CLI show them: no secret, no
    token, no message, only what the owner set and counts."""
    return {"id": guest.id, "name": guest.name, "mode": guest.mode, "bots": list(guest.bots),
            "stale_bots": list(guest.stale_bots), "grant_revision": guest.grant_revision,
            "cap_per_day": guest.cap_per_day, "commands": guest.commands,
            "devices": [{"id": d.id, "name": d.name, "last_seen": d.last_seen, "notifications": bool(d.push),
                         **({"watch_of": d.parent} if d.parent else {})}
                        for d in guest.devices],
            "usage": {"today": ledger.usage_today(guest.id), "month": ledger.usage_month(guest.id)},
            "allowed": [{"bot": bot, **row} for bot in guest.bots for row in ledger.allowed(guest.id, bot)],
            "revoked": not guest.active}


def owner_view(records: guest_records.GuestRecords, ledger: guest_ledger.Ledger) -> dict:
    """The owner's guests, the Private guest chats the owner's apps leave out
    of their chat lists (``private_sessions``), and who started each Shared
    chat a guest did (``shared_sessions``: ``{id, bot, guest, name}``, for the
    label in those lists). ``name`` is None once the guest's record is gone:
    the chat is still a guest's, and nobody's name is kept for it. One whose
    bot is gone and its name another's now is left out, so it never labels the
    new bot's chat. A chat in neither list was started by the owner, or by
    nobody the ledger knows."""
    guests = records.all()
    names = {guest.id: guest.name for guest in guests}
    bots: dict = {}
    shared = []
    for chat in ledger.shared_chats():
        made = (chat.profile, chat.profile_identity)
        if made not in bots:
            bots[made] = records.bot_now(*made)
        if bots[made] is not None:
            shared.append({"id": chat.id, "bot": bots[made], "guest": chat.started_by,
                           "name": names.get(chat.started_by)})
    return {"guests": [guest_row(guest, ledger) for guest in guests],
            "private_sessions": sorted(ledger.private_chat_ids()), "shared_sessions": shared}


def chat_authors(records: guest_records.GuestRecords, ledger: guest_ledger.Ledger, chat_ids: list[str]) -> dict:
    """Which of ``chat_ids`` are Shared chats a guest started, and who: ``{id:
    {guest, name}}``. Owner chats, Private chats and chats of a guest no
    longer here are left out."""
    known = {guest.id: guest for guest in records.all()}
    authors = {}
    rows = ledger.chats(list(dict.fromkeys(chat_ids)))
    for chat_id in dict.fromkeys(chat_ids):
        chat = rows.get(chat_id)
        if chat is None or chat.mode != "shared" or chat.started_by not in known:
            continue
        authors[chat_id] = {"guest": chat.started_by, "name": known[chat.started_by].name}
    return authors


def find_guests(records: guest_records.GuestRecords, target: str) -> list[guest_records.Guest]:
    """The guest whose id is ``target``, else every guest named it (case aside)."""
    guests = records.all()
    by_id = [guest for guest in guests if guest.id == target]
    if by_id:
        return by_id
    wanted = " ".join(target.split()).casefold()
    return [guest for guest in guests if guest.name.casefold() == wanted]


# --- Files (stage 3) ---------------------------------------------------------------


def on_upload(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """One chunk of an upload: nothing comes back when it's kept (the guest asks
    ``guest.attach`` once it has sent them all), a refusal when it isn't."""
    try:
        loop.files.take_chunk(guest.id, request)
    except guest_files.GuestFileError as exc:
        return refused(request, exc.code)
    return None


def on_attach(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """Whether an upload is whole: ``stored``, or the chunks still ``missing``."""
    try:
        return guest_protocol.reply_body(request["req"], loop.files.status(guest.id, request["upload"]))
    except guest_files.GuestFileError as exc:
        return refused(request, exc.code)


def on_file(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """A window of an offer: the reply with the file's size and sha256, then its
    chunks as ``guest.chunk`` envelopes, sent from a worker so the mailbox calls
    (and an owner chat's session check) don't hold up every guest's requests.
    Neither is kept as the request's reply, so the guest asking again gets the
    chunks again, under the same ids."""
    try:
        if not loop.files.still_shown(guest, request["file"], owner_chat=False):
            return refused(request, "not_yours")
    except Exception as exc:  # noqa: BLE001 - what can't be checked isn't sent
        logger.info("A guest offer's chat unreadable (%s): refused", type(exc).__name__)
        return refused(request, "unavailable")
    if not loop.file_window_slot():
        return refused(request, "busy")
    req = request["req"]
    try:
        head, chunks = loop.files.read_window(guest.id, request["file"], request["from"])
    except guest_files.GuestFileError as exc:
        loop.file_window_done()
        return refused(request, exc.code)
    except BaseException:
        loop.file_window_done()
        raise

    def send_refusal(code: str) -> None:
        body = refused(request, code)
        reply = getattr(loop, "_send_reply", None)
        if reply is not None:
            reply(guest, peer, body)
        else:
            loop.lane.send(peer, guest_protocol.REPLY, guest_protocol.reply_id(req), body)

    def send_window() -> None:
        try:
            # The request waited in the queue: check access again before sending anything.
            try:
                current = loop.records.get(guest.id)
            except Exception as exc:  # noqa: BLE001 - unreadable is never "still theirs"
                logger.info("Guest records unreadable (%s): a file window not sent",
                            getattr(exc, "code", type(exc).__name__))
                send_refusal("unavailable")
                return
            if current is None or not current.active or all(d.id != peer.id for d in current.devices):
                return
            try:
                shown = loop.files.still_shown(current, request["file"])
            except Exception as exc:  # noqa: BLE001 - what can't be checked isn't sent
                logger.info("A guest offer's chat unreadable (%s): refused", type(exc).__name__)
                send_refusal("unavailable")
                return
            if not shown:
                send_refusal("not_yours")
                return
            loop.lane.send(peer, guest_protocol.REPLY, guest_protocol.reply_id(req),
                           guest_protocol.reply_body(req, head))
            for i, data in enumerate(chunks, start=head["from"]):
                loop.lane.send(peer, guest_protocol.CHUNK, guest_protocol.chunk_id(req, i),
                               guest_protocol.chunk_body(req, i, data))
        except Exception as exc:  # noqa: BLE001 - the guest asks again for the same window
            logger.info("A guest file window not sent (%s)", getattr(exc, "code", type(exc).__name__))
        finally:
            loop.file_window_done()

    try:
        loop.run_io(f"file-{guest.id}-{req}", send_window)
    except BaseException:
        loop.file_window_done()
        raise
    return None


def on_push(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """The device's notifications: its pairing code claimed at its relay (off
    the reading thread, as a slow relay would hold up every guest's requests)
    and kept on the device's record (``{"push": true, "gateway_id"}``: the
    relay's id for the pairing, which the device's key is bound to). A pairing
    it had before is deleted at the relay once the new one is kept. The device
    is checked again before the pairing is saved, and a new pairing is dropped
    if it went meanwhile. A Watch has none of its own: its iPhone's notifications reach it, and a pairing here would
    count as a second device that was told."""
    if _parent_of(guest, peer.id) is not None:
        return refused(request, "not_yours")
    key = f"{guest.id}:{request['req']}"
    if not loop.push_claim_begin(key):
        return None  # a claim for this request is already running; its reply will go out

    def claim_and_save() -> None:
        try:
            try:
                push = guest_push.claim(request, owner="")
            except guest_push.GuestPushError as exc:
                loop._send_reply(guest, peer, refused(request, exc.code))
                return
            except Exception as exc:  # noqa: BLE001 - the guest hears something, never silence
                logger.info("A guest's push claim slipped (%s)", type(exc).__name__)
                loop._send_reply(guest, peer, refused(request, "unavailable"))
                return
            try:
                current = loop.records.get(guest.id)
            except Exception as exc:  # noqa: BLE001 - unreadable is never "still theirs"
                guest_push.forget(guest_records.Device(peer.id, "", 0, 0, push=push))
                logger.info("Guest records unreadable (%s): a push pairing not kept",
                            getattr(exc, "code", type(exc).__name__))
                loop._send_reply(guest, peer, refused(request, "unavailable"))
                return
            if current is None or not current.active or all(d.id != peer.id for d in current.devices):
                guest_push.forget(guest_records.Device(peer.id, "", 0, 0, push=push))
                loop._send_reply(guest, peer, refused(request, "revoked"))
                return
            try:
                before = loop.records.set_push(guest.id, peer.id, push)
            except Exception as exc:  # noqa: BLE001 - unreadable or unwritable: the guest hears unavailable
                guest_push.forget(guest_records.Device(peer.id, "", 0, 0, push=push))
                logger.info("A guest's push pairing not kept (%s)", getattr(exc, "code", type(exc).__name__))
                loop._send_reply(guest, peer, refused(request, "unavailable"))
                return
            if before is None:
                guest_push.forget(guest_records.Device(peer.id, "", 0, 0, push=push))  # the device went meanwhile
                loop._send_reply(guest, peer, refused(request, "revoked"))
                return
            if before.push and before.push.get("credential") != push["credential"]:
                guest_push.forget(before)
            loop._send_reply(guest, peer, guest_protocol.reply_body(
                request["req"], {"push": True, "gateway_id": push["gateway_id"]}))
        finally:
            loop.push_claim_end(key)

    try:
        loop.run_io(f"push-{guest.id}-{request['req']}", claim_and_save)
    except BaseException:
        loop.push_claim_end(key)
        raise
    return None


# --- Reminders (stage 5) -----------------------------------------------------------


def on_reminders(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """The guest's Reminders screen: their own reminders, and for a Shared
    guest the names and times of the bot's scheduled jobs. Pause, resume and
    delete reach only one of their own (``gone`` for anything else, another
    guest's and the owner's included)."""
    _note_zone(loop, guest, peer, request, shows=True)
    store = loop.reminders.store
    try:
        if request["do"] == "pause":
            store.pause(guest, request["id"], req=request["req"])
        elif request["do"] == "resume":
            store.resume(guest, request["id"], req=request["req"])
        elif request["do"] == "delete":
            store.delete(guest, request["id"], req=request["req"])
    except guest_reminders.ReminderError as exc:
        return refused(request, exc.code)
    data = {"reminders": [guest_reminders.row(r) for r in store.of(guest)],
            "others": guest_reminders.owner_jobs(loop.home, guest)}
    body = guest_protocol.reply_body(request["req"], data)
    if guest_protocol.encoded_len(body) > guest_protocol.DONE_PART_BYTES:
        # The change is made by now: the guest's own go without the bot's jobs rather than a refusal.
        body = guest_protocol.reply_body(request["req"], {**data, "others": []})
    return body if guest_protocol.encoded_len(body) <= guest_protocol.DONE_PART_BYTES else refused(request, "too_large")


def on_ring(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """A reminder's call answered or declined on this device. Only an answer's ok lets it speak the words, which
    come with it; the others are told right away."""
    code, call = loop.reminders.calls.settle(guest, peer.id, request["id"], request["did"])
    if call is None:
        return refused(request, code)
    loop.reminders.tell_ended()
    words = {"text": call.text} if request["did"] == "answer" else {}
    return guest_protocol.reply_body(request["req"], {**words, "bot": call.profile, "due": call.due})


def on_phone_answer(loop: "GuestLoop", guest: guest_records.Guest, peer: "GuestPeer", request: dict) -> Optional[dict]:
    """What a guest's phone answers a bot's ask with. Kept for the tool that waits for it only while
    the ask, its turn and the grant it was made under all stand, and only from the device that was asked."""
    asked = loop.phone.asked(request["ask"], guest.id, peer.id)
    if asked is None:
        return refused(request, "over")
    turn_id, kind = asked
    if not guest_phone.live(loop.records.get(guest.id), loop.ledger.get(turn_id), loop.phone.sender(turn_id)):
        return refused(request, "over")
    if "data" in request and {"calendar": "events"}.get(kind, kind) not in request["data"]:
        return refused(request, "malformed")  # not what was asked for
    answer = {key: request[key] for key in ("data", "code") if key in request}
    if not loop.phone.answer(request["ask"], guest.id, peer.id, answer):
        return refused(request, "over")
    return guest_protocol.reply_body(request["req"], {})


def push_close(loop: "GuestLoop", guest_id: str, turn: guest_ledger.Turn, kind: str, text: str) -> None:
    """A guest's notification for their turn's close (``response.ready`` with
    the reply's first words, ``turn.failed``) or prompt (``approval.needed``),
    to each of their devices that asked for them. Never raises."""
    try:
        guest = loop.records.get(guest_id)
        if guest is None or not guest.active or turn.profile not in guest.live_bots:
            return
        profile_home = guest_chats._profile_home(loop.home, turn.profile)
        bot_name = session_titles._bot_name(profile_home)
        titles = {"response.ready": bot_name, "turn.failed": f"{bot_name} couldn't finish",
                  "approval.needed": f"{bot_name} needs your OK"}
        event = guest_push.event_for(kind, turn_id=turn.id, chat_id=turn.chat_id, bot=turn.profile,
                                     bot_name=bot_name, title=titles.get(kind, bot_name), body=text,
                                     inbox=loop.lane.identity().inbox)
        guest_push.send(loop, guest, event)
    except Exception as exc:  # noqa: BLE001 - a notification never fails a turn
        logger.info("A guest's notification didn't go (%s)", type(exc).__name__)


def _forget_pushes(guest: Optional[guest_records.Guest], device_id: Optional[str] = None) -> None:
    for device in guest.devices if guest is not None else ():
        if device_id is None or device.id == device_id:
            guest_push.forget(device)


HANDLERS: dict[str, Any] = {
    guest_protocol.BOTS: on_bots,
    guest_protocol.LEAVE: on_leave,
    guest_protocol.SEND: on_send,
    guest_protocol.CLASSIC: on_send,
    guest_protocol.CHATS: on_chats,
    guest_protocol.PAGE: on_page,
    guest_protocol.SYNC: on_sync,
    guest_protocol.ANSWER: on_answer,
    guest_protocol.STOP: on_stop,
    guest_protocol.UPLOAD: on_upload,
    guest_protocol.ATTACH: on_attach,
    guest_protocol.FILE: on_file,
    guest_protocol.PUSH: on_push,
    guest_protocol.REMINDERS: on_reminders,
    guest_protocol.RING: on_ring,
    guest_protocol.PHONE_ANSWER: on_phone_answer,
    guest_protocol.WATCH: on_watch,
}
