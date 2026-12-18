"""Asks and notes between bots on your own Hermes over Links (notifier issue 1617; Eric 2026-12-17).

A Bot Chat asks or tells another of the user's bots with ``work_ask`` and ``work_tell`` (work_tool.py). On one
Hermes the ask is written straight into the other bot's work registry. A bot on the user's other Hermes is reached
over a Link both sides marked as their owner's own (room_links.own_links): the same ask goes as an envelope, and
the other Hermes writes it into that bot's registry and wakes its Bot Chat with the line a local ask gets. That
Bot Chat does the work its own way, under its own Work setting, approvals and tool limits; the asking side gets a
receipt and, later, the answer, and nothing else crosses. The own mark is the approval (Eric 2026-12-17, decision
card "Any bot over an own Link"): any bot may ask any bot there, as on one Hermes, under the same loop guard and
hourly cap. Asks between different people's Hermes stay ``conduit_ask_linked`` (link_asks.py), which no agent
answers.

The far bots are the ones each own Link's other side says it has (room.bots, room_own_bots.py), named for the
model as "Nahida on Linux", the Link's name after "on". A far bot's id in the work registry is
``@<link id>/<profile>`` (``far_id``), so the hourly cap and the chain count it as any bot.

The envelopes, each listed in the Link's hello, so a side whose plugin doesn't take them is never sent one:

- ``work.ask``: an ask, for one profile there; answered with a ``work.receipt`` (it reached that Bot Chat, or why
  not), then a ``work.answer`` once that bot answers with ``work_reply``.
- ``work.close``: an ask closed on either side without an answer (withdrawn, declined, or its wake refused).
- ``work.tell``: a note; a ``work.receipt`` comes back only when it didn't reach the bot.

What's still to go waits in ``conduit-rooms/work_links.json`` in the root Hermes home, owner only: the tools write
it in whatever process runs the Bot Chat, and the loop where the Links' loop runs sends it (``start``), as
link_asks does. Each handler is safe to run twice: an envelope can come again after a crash.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import room_identity, room_links

logger = logging.getLogger(__name__)

VERSION = 1
ASK, RECEIPT, ANSWER, CLOSE, TELL = "work.ask", "work.receipt", "work.answer", "work.close", "work.tell"
KINDS = (ASK, RECEIPT, ANSWER, CLOSE, TELL)
FILE_NAME = "work_links.json"
# What a far bot's id looks like in the work registry.
_FAR = re.compile(r"^@([A-Za-z0-9_-]{1,48})/([a-z0-9][a-z0-9_-]{0,63})\Z")
_PROFILE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
_REF = re.compile(r"^A[0-9]{1,9}\Z")
MAX_TEXT_CHARS = 4000
MAX_NAME_CHARS = 64
MAX_WHY_CHARS = 300
MAX_CHAIN = 8
# An envelope still to go is dropped once the mailbox would have dropped it, and an ask whose receipt never came
# fails then: the other Hermes was off all that time.
LASTS_S = room_links.HOLD_S
UNDELIVERED_S = LASTS_S + 3600
# Why an envelope that ran out before the mailbox took it never went (flush).
RAN_OUT = "it couldn't be sent to that Hermes"
IDLE_S = 2
MAX_BACKOFF_S = 300
_thread_lock = threading.Lock()


@dataclass(frozen=True)
class FarBot:
    """A bot on the user's other Hermes, as an own Link's other side lists it."""

    link_id: str
    profile: str
    name: str
    hermes: str
    takes: bool

    @property
    def id(self) -> str:
        return far_id(self.link_id, self.profile)

    @property
    def label(self) -> str:
        return f"{self.name} on {self.hermes}"


def far_id(link_id: str, profile: str) -> str:
    return f"@{link_id}/{profile}"


def parse_far(value: Any) -> Optional[tuple[str, str]]:
    """(link id, profile) of a far bot's id, or None for anything else (a profile here)."""
    match = _FAR.match(value) if isinstance(value, str) else None
    return (match.group(1), match.group(2)) if match else None


class WorkLinks:
    """The asks and notes over the own Links of the installation at ``root``. ``send``, ``link``, ``own`` and
    ``theirs`` are room_links' and room_own_bots' by default; the tests give fakes."""

    def __init__(self, root: Any, *, send: Optional[Callable[..., str]] = None,
                 link: Optional[Callable[[str], Optional[dict]]] = None,
                 own: Optional[Callable[[], frozenset]] = None,
                 theirs: Optional[Callable[[], dict]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self.clock = clock
        self.store = Store(self.root)
        self._send = send
        self._link = link
        self._own = own
        self._theirs = theirs

    # --- The Links ---------------------------------------------------------------------------------

    def send(self, link_id: str, kind: str, body: dict, message_id: Optional[str] = None) -> str:
        if self._send is not None:
            return self._send(link_id, kind, body, message_id=message_id)
        return room_links.Links(self.root).send(link_id, kind, body, message_id=message_id)

    def link(self, link_id: str) -> Optional[dict]:
        if self._link is not None:
            return self._link(link_id)
        return room_links.Links(self.root).get(link_id)

    def own(self) -> frozenset:
        """The own Links; raises when links.json can't be read, so nothing is dropped or failed for a Link that
        only looked unmarked."""
        return self._own() if self._own is not None else room_links.own_links(self.root, strict=True)

    def theirs(self) -> dict:
        if self._theirs is not None:
            return self._theirs()
        from . import room_own_bots  # noqa: PLC0415 — room_own_bots imports room_invites' world

        return room_own_bots.Store(self.root).read().get("theirs") or {}

    def hermes(self, link_id: str) -> str:
        """The other Hermes' name, as this side named the Link."""
        link = self.link(link_id) or {}
        return _clean(link.get("name"), MAX_NAME_CHARS) or "your other Hermes"

    # --- The far bots --------------------------------------------------------------------------------

    def far_bots(self) -> list[FarBot]:
        """Every bot of each own Link's other side, by Link then as it listed them. ``takes``: its plugin takes
        asks (its hello lists work.ask)."""
        try:
            own, theirs = self.own(), self.theirs()
        except Exception:  # noqa: BLE001 — no far bots rather than a failed tool
            logger.debug("conduit_push: couldn't read the own Links' bots", exc_info=True)
            return []
        found = []
        for link_id in sorted(own):
            link = self.link(link_id)
            if link is None:
                continue
            kinds = link.get("kinds") or ()
            hermes = _clean(link.get("name"), MAX_NAME_CHARS) or "your other Hermes"
            for bot in (theirs.get(link_id) or {}).get("bots") or []:
                if not isinstance(bot, dict) or not _PROFILE.match(str(bot.get("profile") or "")):
                    continue
                name = _clean(bot.get("display_name") or bot.get("handle") or bot["profile"], MAX_NAME_CHARS)
                found.append(FarBot(link_id=link_id, profile=bot["profile"], name=name, hermes=hermes,
                                    takes=ASK in kinds))
        return found

    def find(self, wanted: Any) -> tuple[Optional[FarBot], list[FarBot]]:
        """The far bot ``wanted`` names: "Nahida on Linux", its profile on that Hermes, or a bare name or
        profile only one far bot has. (None, the bots it could be) when a name fits several: two own Links
        may share a name, and two bots a display name, so even a whole name picks one only when it's alone."""
        key = " ".join(str(wanted or "").split()).casefold().lstrip("@")
        if not key:
            return None, []
        bots = self.far_bots()
        whole = [bot for bot in bots if key in (f"{bot.name} on {bot.hermes}".casefold(),
                                                f"{bot.profile} on {bot.hermes}".casefold(),
                                                bot.id.casefold().lstrip("@"))]
        if len(whole) == 1:
            return whole[0], []
        if whole:
            return None, whole
        bare = [bot for bot in bots if key in (bot.name.casefold(), bot.profile.casefold())]
        if len(bare) == 1:
            return bare[0], []
        return None, bare

    # --- What's still to go ----------------------------------------------------------------------------

    def queue(self, link_id: str, kind: str, body: dict, message_id: str = "", lost_answer: bool = False) -> str:
        """Keeps an envelope to go over ``link_id``; the loop sends it. Its message id. ``lost_answer`` marks a
        close that says an answer was lost, which a fresh answer for that ask takes back."""
        message_id = message_id or f"{kind}.{uuid.uuid4().hex}"
        now = int(self.clock())
        with self.store.update() as state:
            if kind == ANSWER:
                # A fresh answer, queued after the one before was given up as lost: the close that said so
                # would go first and fail the ask this one is for. Only that close: one a decline or an unreached
                # Bot Chat queued still goes.
                stale = close_id("asked", str(body.get("ask_id") or ""))
                state["outbox"] = [item for item in state["outbox"]
                                   if not (item["id"] == stale and _is_lost_answer_close(item))]
            if all(item["id"] != message_id for item in state["outbox"]):
                item = {"id": message_id, "link": link_id, "kind": kind, "body": body,
                        "until": now + LASTS_S, "tries": 0, "next_at": 0}
                if lost_answer:
                    item["lost_answer"] = True
                state["outbox"].append(item)
        return message_id

    def rewrite(self, message_id: str, body: dict) -> bool:
        """Changes the body of an envelope that hasn't gone yet, and gives it a fresh hold and an early try:
        it's being sent anew. Whether it was still to go."""
        if not self.store.path.exists():
            return False
        now = int(self.clock())
        with self.store.update() as state:
            items = [item for item in state["outbox"] if item["id"] == message_id]
            for item in items:
                item.update(body=body, until=now + LASTS_S, tries=0, next_at=0)
        return bool(items)

    def unqueue(self, message_id: str) -> bool:
        """Takes back an envelope that hasn't gone yet. Whether it was still to go."""
        if not self.store.path.exists():
            return False
        with self.store.update() as state:
            kept = [item for item in state["outbox"] if item["id"] != message_id]
            taken = len(kept) != len(state["outbox"])
            state["outbox"] = kept
        return taken

    def pass_once(self) -> None:
        """Sends what's still to go, and now and then fails the asks that never got a receipt."""
        from . import work_tool  # noqa: PLC0415

        work_tool.far_sweep(self.root, self.clock(), links=self)
        if self.store.path.exists():
            self.flush()

    def flush(self) -> None:
        """Sends what's still to go, over a Link that's still the user's own. One the mailbox didn't take is
        tried again later, less and less often; one that ran out, or whose Link ended or is no longer marked
        own, goes, and the side that sent it hears it never arrived."""
        now = int(self.clock())
        try:
            own = self.own()
        except Exception:  # noqa: BLE001 — tried again next pass
            logger.debug("conduit_push: couldn't read the own Links", exc_info=True)
            return
        outbox = self.store.read()["outbox"]
        stale = False
        for listed in list(outbox):
            # Read again just before it goes, once a send or a tell took time: one taken back (a withdrawn ask, a
            # declined ask's answer) or rewritten meanwhile is skipped, or goes as it now is.
            if stale:
                outbox, stale = self.store.read()["outbox"], False
            item = next((now_item for now_item in outbox if now_item["id"] == listed["id"]), None)
            if item is None:
                continue
            why = (RAN_OUT if item["until"] <= now else
                   "the Link to that Hermes is no longer marked as your own" if item["link"] not in own else "")
            if item.get("next_at", 0) > now:  # tried again later, less and less often, whatever it's waiting on
                continue
            if not why:
                stale = True
                try:
                    self.send(item["link"], item["kind"], item["body"], message_id=item["id"])
                except room_links.LinkError as exc:
                    if exc.code != "not_linked":
                        logger.info("conduit_push: a %s over Link %s goes later (%s)", item["kind"], item["link"],
                                    exc.code)
                        self._later(item, now)
                        continue
                    why = "the Link to that Hermes ended"
            # Its sender hears before it leaves the outbox, so a stop between the two tells it again rather than
            # losing what it queued in its place (the close for a lost answer). One that has to go again (a close
            # that is all the other side will hear) stays, with a fresh hold.
            if why:
                stale = True
                again = _undelivered(self, item["link"], item["kind"], item["body"], why)
                with self.store.update() as state:
                    _take_back_stale_close(state, item)
                if again is None:  # its sender wasn't told: kept, and told on a later pass
                    self._later(item, now)
                    continue
                if again:
                    self.rewrite(item["id"], item["body"])
                    continue
            # Only as it was sent or told: one rewritten meanwhile (a retried work_reply's fresh answer) stays
            # to go as it now is (notifier issue 1713).
            with self.store.update() as state:
                state["outbox"] = [other for other in state["outbox"] if not _same_item(other, item)]
                _take_back_stale_close(state, item)

    def _later(self, item: dict, now: int) -> None:
        """Backs ``item`` off, unless it was rewritten meanwhile: a fresh body goes on its own early try."""
        with self.store.update() as state:
            _take_back_stale_close(state, item)
            for other in state["outbox"]:
                if _same_item(other, item):
                    tries = int(other.get("tries", 0))
                    other.update(tries=tries + 1, next_at=now + min(MAX_BACKOFF_S, IDLE_S * 2 ** tries))

    # --- What comes in ---------------------------------------------------------------------------------

    def handle(self, received: room_links.Received) -> None:
        """An envelope from a Link: only an own Link's is taken, as room.bots is."""
        try:
            own = self.own()
        except Exception as exc:  # noqa: BLE001 — links.json unreadable just now: an answer or close isn't lost
            raise room_links.HandlerWaits(str(exc)) from exc
        if received.link_id not in own:
            logger.info("conduit_push: dropped a %s from Link %s, which isn't your own Hermes", received.kind,
                        received.link_id)
            return
        body = _checked(received.kind, received.body)
        if body is None:
            logger.info("conduit_push: dropped a %s from Link %s that isn't one", received.kind, received.link_id)
            return
        from . import work_tool  # noqa: PLC0415 — work_tool imports this module

        handler = {ASK: work_tool.far_ask_in, RECEIPT: work_tool.far_receipt, ANSWER: work_tool.far_answer,
                   CLOSE: work_tool.far_close, TELL: work_tool.far_tell}[received.kind]
        handler(self, received.link_id, body)


def close_id(by: str, ask_id: str) -> str:
    """The message id of the work.close ``by`` one side for ``ask_id``: one per ask and side."""
    return f"close.{by}.{ask_id}"


# The end of the why a lost answer's close carries (work_tool._answer_unsent).
LOST_ANSWER_WHY = "but the answer couldn't be sent from that Hermes"


def _is_lost_answer_close(item: dict) -> bool:
    """A queued close that says an answer was lost: marked so, or one queued before the mark, known by its why."""
    return bool(item.get("lost_answer")) or (
        item.get("kind") == CLOSE and str((item.get("body") or {}).get("why") or "").endswith(LOST_ANSWER_WHY))


def _take_back_stale_close(state: dict, item: dict) -> None:
    """In the same locked update as ``item``'s removal or backoff: an answer a retried work_reply rewrote
    meanwhile goes instead of the one read, so the close queued to say that one was lost is taken back, or it
    could go first and fail the ask the fresh answer is for."""
    if item["kind"] != ANSWER:
        return
    if any(other["id"] == item["id"] and not _same_item(other, item) for other in state["outbox"]):
        stale = close_id("asked", str(item["body"].get("ask_id") or ""))
        state["outbox"] = [other for other in state["outbox"] if not (other["id"] == stale and _is_lost_answer_close(other))]


def _same_item(other: dict, item: dict) -> bool:
    """``other`` is ``item`` as it was read: the same id, hold and body."""
    return (other["id"] == item["id"] and other.get("until") == item.get("until")
            and other.get("body") == item.get("body"))


def _undelivered(links: WorkLinks, link_id: str, kind: str, body: dict, why: str) -> Optional[bool]:
    """An envelope that never went: its sender here hears it, as a failed receipt would tell it. Whether it
    goes again instead; None when the sender couldn't be told, so it stays until it can."""
    from . import work_tool  # noqa: PLC0415

    try:
        return work_tool.far_unsent(links, link_id, kind, body, why)
    except Exception:  # noqa: BLE001 — the rest of the outbox still goes
        logger.warning("conduit_push: couldn't tell a bot its %s never went; it's told later", kind, exc_info=True)
        return None


# --- The envelopes' bodies --------------------------------------------------------------------------------

_FIELDS = {
    ASK: {"v", "ask_id", "from", "from_name", "to", "text", "words", "words_cut", "chain", "about", "ref"},
    RECEIPT: {"v", "of", "id", "to", "ok", "code", "why", "ref", "text"},
    ANSWER: {"v", "ask_id", "to", "text"},
    CLOSE: {"v", "ask_id", "to", "by", "why"},
    TELL: {"v", "id", "from", "from_name", "to", "text"},
}


def _checked(kind: str, body: Any) -> Optional[dict]:
    """``body`` when it's a well-formed envelope of ``kind``, else None."""
    fields = _FIELDS.get(kind)
    if fields is None or not isinstance(body, dict) or set(body) != fields or body.get("v") != VERSION:
        return None
    strings = [name for name in fields if name not in ("v", "words_cut", "chain", "ok")]
    if not all(isinstance(body[name], str) and len(body[name]) <= MAX_TEXT_CHARS for name in strings):
        return None
    if kind in (ASK, ANSWER, CLOSE) and not _ID.match(body["ask_id"]):
        return None
    if kind in (ASK, TELL) and (not _PROFILE.match(body["from"]) or not body["text"].strip()
                                or len(body["from_name"]) > MAX_NAME_CHARS):
        return None
    if not _PROFILE.match(body["to"]):
        return None
    if kind == ASK:
        if type(body["words_cut"]) is not bool or not isinstance(body["chain"], list) \
                or len(body["chain"]) > MAX_CHAIN or not all(_chain_entry(entry) for entry in body["chain"]):
            return None
        if body["about"] and not _REF.match(body["about"]):
            return None
        if not _REF.match(body["ref"]):
            return None
    if kind == RECEIPT and (body["of"] not in ("ask", "tell") or type(body["ok"]) is not bool
                            or (body["ref"] and not _REF.match(body["ref"]))):
        return None
    if kind == CLOSE and body["by"] not in ("asker", "asked"):
        return None
    if kind == TELL and not _ID.match(body["id"]):
        return None
    return body


def _chain_entry(entry: Any) -> bool:
    return isinstance(entry, dict) and len(entry) == 1 and next(iter(entry)) in ("mine", "yours", "other") \
        and isinstance(next(iter(entry.values())), str) and 0 < len(next(iter(entry.values()))) <= 120


def chain_out(chain: list[str], link_id: str) -> list[dict]:
    """The asking side's chain as the other side reads it: this side's bots ("mine"), that side's ("yours"),
    and any other Hermes' as they are."""
    out = []
    for bot in chain[:MAX_CHAIN]:
        parsed = parse_far(bot)
        if parsed is None:
            out.append({"mine": bot})
        elif parsed[0] == link_id:
            out.append({"yours": parsed[1]})
        else:
            out.append({"other": bot})
    return out


def chain_in(chain: list[dict], link_id: str) -> list[str]:
    """A chain from over ``link_id``, as this side's work registry keeps one."""
    kept = []
    for entry in chain:
        (side, bot), = entry.items()
        if side == "mine" and _PROFILE.match(bot):
            kept.append(far_id(link_id, bot))
        elif side == "yours" and _PROFILE.match(bot):
            kept.append(bot)
        elif side == "other":
            kept.append(f"~{bot}")
    return kept


def _clean(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return "".join(char for char in text if char.isprintable())[:limit]


# --- Where it runs -------------------------------------------------------------------------------------

_running: dict[str, WorkLinks] = {}
_running_lock = threading.Lock()


def for_root(root: Any) -> WorkLinks:
    """The installation's asks over Links: the running one where its loop runs, else one that only queues."""
    key = str(Path(root))
    return _running.get(key) or WorkLinks(root)


def start(root: Any) -> WorkLinks:
    """Starts the handlers for these envelopes on this copy of room_links, where its loop reads the inbox, and
    the loop that sends what the tools queued. Again, the one already started."""
    key = str(Path(root))
    with _running_lock:
        links = _running.get(key)
        if links is not None:
            return links
        links = _running[key] = WorkLinks(root)
        for kind in KINDS:
            room_links.handles(kind)(_on_envelope)
    threading.Thread(target=_loop, args=(links,), name="conduit-work-links", daemon=True).start()
    return links


def _on_envelope(received: room_links.Received) -> None:
    links = _running.get(str(received.root)) if received.root is not None else None
    if links is None:
        logger.info("conduit_push: dropped a %s for an installation whose work links aren't running here",
                    received.kind)
        return
    links.handle(received)


def _loop(links: WorkLinks, sleep: Callable[[float], None] = time.sleep) -> None:
    backoff = 0
    while True:
        try:
            links.pass_once()
            backoff = 0
            sleep(IDLE_S)
        except Exception as exc:  # noqa: BLE001 — the loop outlives any one pass
            backoff = min(MAX_BACKOFF_S, max(5, backoff * 2))
            logger.warning("conduit_push: couldn't send the asks over Links (%s); trying again in %d s",
                           getattr(exc, "code", type(exc).__name__), backoff)
            sleep(backoff)


# --- The store -------------------------------------------------------------------------------------------


class Store:
    """``<root>/conduit-rooms/work_links.json``: the envelopes still to go."""

    def __init__(self, root: Any) -> None:
        self.directory = Path(root) / room_identity.DIRECTORY
        self.path = self.directory / FILE_NAME

    def read(self) -> dict[str, Any]:
        try:
            state = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            return _empty()
        except (OSError, ValueError, RecursionError):
            logger.info("conduit_push: couldn't read %s; starting it again", self.path)
            return _empty()
        if not isinstance(state, dict) or state.get("version") != VERSION or not isinstance(state.get("outbox"), list):
            return _empty()
        state["outbox"] = [item for item in state["outbox"] if isinstance(item, dict) and {
            "id", "link", "kind", "body", "until"} <= set(item)]
        return state

    @contextmanager
    def update(self) -> Iterator[dict[str, Any]]:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        lock_path = self.directory / f".{FILE_NAME}.lock"
        with _thread_lock, open(lock_path, "a+b") as handle, room_identity._exclusive(handle):
            state = self.read()
            before = json.dumps(state, sort_keys=True)
            yield state
            if json.dumps(state, sort_keys=True) != before:
                self._save(state)

    def _save(self, state: dict[str, Any]) -> None:
        encoded = json.dumps(state, separators=(",", ":"), sort_keys=True, ensure_ascii=False) + "\n"
        descriptor, name = tempfile.mkstemp(prefix=f".{FILE_NAME}.", suffix=".tmp", dir=self.directory)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self.path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        self.path.chmod(0o600)
        room_identity._sync_directory(self.directory)


def _empty() -> dict[str, Any]:
    return {"version": VERSION, "outbox": []}
