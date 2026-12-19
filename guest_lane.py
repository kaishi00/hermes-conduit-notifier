"""The owner's guest lane: its own identity and inbox for guests (guest access, stage 1).

Links (room_links.py) are between installations and use the identity in
``conduit-rooms/``. Guests get a lane of their own: a second identity in
``conduit-guests/identity.json``, so a guest never learns the inbox Links use,
and its own inbox at the same rooms mailbox. A guest is a ``GuestPeer``: the
keys and inbox to seal to, and the send token it gave this lane. ``admit``
stores one in ``conduit-guests/peers.json`` (owner only, file-locked like
``links.json``) and returns the token the guest sends to this inbox with.

``read_once`` reads the inbox once and opens only what a guest this lane
admitted signed. Whatever else is there (an unknown link, a forged sender,
a kind a guest may not send) is dropped, never read further or answered, and
acked with the rest so it can't come again. The one exception is a join: an
invite puts a one-time sender ``gi-{invite id}`` on the inbox
(``put_invite_sender``), and what that sender leaves is opened with the key
inside it and handed out as a ``Joining`` peer, only when it's a join the
lane could answer. Nothing else comes from an invite's sender, and no join
from anyone else. The lane starts no threads: the loop that serves
turns is stage 2's, and the probe drives ``read_once`` itself. ``read_once``
keeps no record of what it handed out, so a mailbox replaying a signed
``guest.send`` inside the envelope's freshness window hands it out again: the
turn loop keeps the turn ids it has served and drops a repeat. Only sizes and
codes are logged, never a token or a message.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import guest_protocol, room_envelope, room_identity, room_links, room_mailbox, sealing

logger = logging.getLogger(__name__)

DIRECTORY = "conduit-guests"
PEERS_NAME = "peers.json"
VERSION = 1
# What an admitted guest may send the owner; JOIN is the invite sender's alone, and the rest go the other way.
KINDS = guest_protocol.KINDS_FROM_GUEST - {guest_protocol.JOIN}
# An invite's one-time sender is "gi-{invite id}": the guest leaves its join as that sender, and nothing else.
INVITE_SENDER_PREFIX = "gi-"
# Envelopes a read takes; whatever is left comes on the next.
READ_LIMIT = 50
# The statuses of an answer worth waiting out: a busy mailbox, or a proxy's gateway errors. A read that
# meets any other answer it can't read stops, and so does one with no status at all.
RETRYABLE_STATUSES = frozenset({429, 502, 503, 504, 507})

_thread_lock = threading.Lock()


class GuestLaneError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class GuestPeer:
    """How the lane reaches one guest. ``id`` is the link in the guest's
    envelopes and the sender the guest sends as."""

    id: str
    inbox: str
    sign_public: bytes
    seal_public: bytes
    mailbox_url: str
    send_token: str = field(repr=False)


@dataclass(frozen=True)
class Joining(GuestPeer):
    """A device that left a join as invite ``invite``'s one-time sender: how
    to answer it, built from its envelope (``id`` is the link it chose, the
    device's id from then on). Not admitted: ``peer`` is what ``admit`` takes."""

    invite: str = ""

    def peer(self) -> GuestPeer:
        return GuestPeer(id=self.id, inbox=self.inbox, sign_public=self.sign_public, seal_public=self.seal_public,
                         mailbox_url=self.mailbox_url, send_token=self.send_token)


def invite_sender(invite_id: str) -> str:
    return INVITE_SENDER_PREFIX + invite_id


class GuestLane:
    def __init__(self, root: Any, *, clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self.clock = clock
        self._store = _PeerStore(self.root)
        self._mailbox: Optional[room_mailbox.Mailbox] = None
        self._mailbox_lock = threading.Lock()
        self._identity: Optional[room_identity.Identity] = None
        self._identity_lock = threading.Lock()

    def identity(self) -> room_identity.Identity:
        """The lane's identity, read (or made) the first time and kept by this object."""
        with self._identity_lock:
            if self._identity is None:
                self._identity = room_identity.load_or_create(self.root, self.clock, directory=DIRECTORY)
            return self._identity

    def mailbox(self) -> room_mailbox.Mailbox:
        """The lane's inbox at the rooms mailbox, made the first time and
        confirmed no more than once by this object."""
        with self._mailbox_lock:
            if self._mailbox is None:
                mailbox = room_mailbox.Mailbox(
                    room_links.configured_mailbox_url(), self.identity(),
                    registration_token=(os.environ.get(room_links.ENV_REGISTRATION) or "").strip() or None)
                mailbox.register()
                self._mailbox = mailbox
            return self._mailbox

    def admit(self, peer: GuestPeer) -> str:
        """Stores ``peer`` and lets it leave envelopes in this lane's inbox as
        ``peer.id``. Returns the token it does that with. Admitting a guest
        again replaces it and its token."""
        _check_peer(peer)
        mailbox = self.mailbox()
        token = room_mailbox.new_token()
        # Recorded first: a crash before the sender exists leaves a guest
        # that can't send yet, never a sender nobody knows.
        with self._store.update() as peers:
            peers[peer.id] = peer
        mailbox.put_sender(peer.id, token)
        return token

    def put_invite_sender(self, invite_id: str, token: str) -> None:
        """Lets whoever holds ``token`` leave a join in this lane's inbox as the invite's sender."""
        self.mailbox().put_sender(invite_sender(invite_id), token)

    def forget_invite_sender(self, invite_id: str) -> bool:
        """Deletes the invite's sender, with what it left. False when there was none."""
        return self.mailbox().delete_sender(invite_sender(invite_id))

    def invite_senders(self) -> set[str]:
        """The invite ids whose senders the lane's inbox has (``gi-{id}``)."""
        return {row["sender"][len(INVITE_SENDER_PREFIX):] for row in self.mailbox().senders()
                if isinstance(row.get("sender"), str) and row["sender"].startswith(INVITE_SENDER_PREFIX)}

    def peer(self, peer_id: str) -> Optional[GuestPeer]:
        """The admitted guest device ``peer_id``, or None."""
        return self._store.read().get(peer_id)

    def forget(self, guest_id: str) -> None:
        """Deletes the guest's sender, with what it left, and the guest.
        An unknown id is nothing to do."""
        if guest_id not in self._store.read():
            return
        self.mailbox().delete_sender(guest_id)
        with self._store.update() as peers:
            peers.pop(guest_id, None)

    def send(self, peer: GuestPeer, kind: str, message_id: str, body: dict) -> None:
        """Seals ``body`` to ``peer`` and leaves it in the guest's inbox. The
        message id is also the Idempotency-Key, so sending again is harmless."""
        data = room_envelope.seal(self.identity(), link=peer.id, recipient_sign=peer.sign_public,
                                  recipient_seal=peer.seal_public, message_id=message_id, kind=kind, body=body,
                                  clock=self.clock)
        room_mailbox.send(peer.mailbox_url, peer.inbox, peer.send_token, data, idempotency_key=message_id,
                          own=self.mailbox().url)

    def read_once(self, wait: int) -> list[tuple[GuestPeer, room_envelope.Opened]]:
        """What a guest this lane admitted left in its inbox, opened and in
        order. Every envelope read is acked, the ones dropped too."""
        mailbox = self.mailbox()
        identity = self.identity()
        with _naming_bad_answers():
            delivered, _ = mailbox.fetch(after=0, limit=READ_LIMIT, wait=wait)
        if not delivered:
            return []
        peers = self._store.read()
        opened = []
        for item in delivered:
            found = self._open(identity, peers, item)
            if found is not None:
                opened.append(found)
        with _naming_bad_answers():
            mailbox.ack(through=delivered[-1].seq)
        return opened

    def _open(self, identity: room_identity.Identity, peers: dict[str, GuestPeer],
              delivered: room_mailbox.Delivered) -> Optional[tuple[GuestPeer, room_envelope.Opened]]:
        try:
            header = room_envelope.peek(delivered.body)
        except room_envelope.EnvelopeError as exc:
            logger.info("The guest lane dropped something in its inbox that isn't an envelope (%s)", exc.code)
            return None
        if delivered.sender.startswith(INVITE_SENDER_PREFIX):
            return self._open_join(identity, peers, delivered, header)
        peer = peers.get(header.link)
        if peer is None or delivered.sender != peer.id or header.sender != peer.inbox or header.kind not in KINDS:
            logger.info("The guest lane dropped an envelope that isn't from a guest it admitted")
            return None
        try:
            opened = room_envelope.open_envelope(identity, delivered.body, peer.sign_public,
                                                 now=int(self.clock()))
        except room_envelope.EnvelopeError as exc:
            logger.info("The guest lane dropped an envelope that didn't check (%s)", exc.code)
            return None
        return peer, opened

    def _open_join(self, identity: room_identity.Identity, peers: dict[str, GuestPeer],
                   delivered: room_mailbox.Delivered, header: room_envelope.Header
                   ) -> Optional[tuple[GuestPeer, room_envelope.Opened]]:
        """A join left by an invite's sender: opened with the key inside it,
        and answerable (the device's keys, an inbox named after its key, a
        mailbox this lane may call, a send token). Whether the invite is good
        is the loop's to say; whatever can't be answered is dropped here, with
        no invite used. A link that is an admitted device's opens only with
        that device's own key, so nobody's join takes another's device id."""
        invite_id = delivered.sender[len(INVITE_SENDER_PREFIX):]
        if header.kind != guest_protocol.JOIN or header.link.startswith(INVITE_SENDER_PREFIX):
            logger.info("The guest lane dropped something an invite's sender left that isn't a join")
            return None
        try:
            opened = room_envelope.open_envelope(identity, delivered.body, None, now=int(self.clock()))
            request = guest_protocol.parse_request(guest_protocol.JOIN, opened.body)
        except room_envelope.EnvelopeError as exc:
            logger.info("The guest lane dropped a join that didn't check (%s)", exc.code)
            return None
        known = peers.get(header.link)
        if request["invite"] != invite_id or request["inbox"] != header.sender \
                or (known is not None and known.sign_public != opened.sender_sign):
            logger.info("The guest lane dropped a join that isn't its sender's or names another's device")
            return None
        mailbox_url = room_links._peer_mailbox(request["mailbox"], self.mailbox().url)
        try:
            seal_public = sealing.unb64u(request["seal"], GuestLaneError)
        except GuestLaneError:
            seal_public = b""
        if mailbox_url is None or len(seal_public) != room_identity.KEY_BYTES:
            logger.info("The guest lane dropped a join it couldn't answer")
            return None
        joining = Joining(id=header.link, inbox=header.sender, sign_public=opened.sender_sign,
                          seal_public=seal_public, mailbox_url=mailbox_url, send_token=request["token"],
                          invite=invite_id)
        return joining, opened


@contextmanager
def _naming_bad_answers() -> Iterator[None]:
    """An answer that isn't a mailbox's, with a status that won't pass by waiting, is named, not waited out."""
    try:
        yield
    except room_mailbox.MailboxError as exc:
        if exc.code == "bad_answer" and exc.status not in RETRYABLE_STATUSES:
            raise GuestLaneError("mailbox_bad_answer", str(exc)) from None
        raise


# --- Peers -----------------------------------------------------------------------


def _check_peer(peer: GuestPeer) -> None:
    if not isinstance(peer, GuestPeer) or not isinstance(peer.id, str) or not room_envelope.LINK_ID.match(peer.id):
        raise GuestLaneError("bad_guest", "a guest's id is 1 to 48 letters, digits, _ or -")
    if len(peer.sign_public) != room_identity.KEY_BYTES or len(peer.seal_public) != room_identity.KEY_BYTES \
            or peer.inbox != room_identity.inbox_id(peer.sign_public):
        raise GuestLaneError("bad_guest", "a guest's inbox is named after its signing key")
    if not isinstance(peer.mailbox_url, str) or not isinstance(peer.send_token, str):
        raise GuestLaneError("bad_guest", "a guest has a mailbox and a send token")


def _encode(peer: GuestPeer) -> dict[str, str]:
    return {"inbox": peer.inbox, "sign": sealing.b64u(peer.sign_public), "seal": sealing.b64u(peer.seal_public),
            "mailbox": peer.mailbox_url, "token": peer.send_token}


def _decode(peer_id: str, stored: Any) -> GuestPeer:
    return GuestPeer(id=peer_id, inbox=stored["inbox"], sign_public=sealing.unb64u(stored["sign"], GuestLaneError),
                     seal_public=sealing.unb64u(stored["seal"], GuestLaneError), mailbox_url=stored["mailbox"],
                     send_token=stored["token"])


class _PeerStore:
    def __init__(self, root: Path) -> None:
        self.directory = root / DIRECTORY
        self.path = self.directory / PEERS_NAME

    def read(self) -> dict[str, GuestPeer]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise GuestLaneError("unreadable", f"Couldn't read {self.path} ({exc.strerror or exc})") from None
        try:
            stored = json.loads(raw)
            if stored.get("version") != VERSION:
                raise ValueError
            return {peer_id: _decode(peer_id, row) for peer_id, row in stored["peers"].items()}
        except (ValueError, TypeError, LookupError, AttributeError, RecursionError, GuestLaneError):
            raise GuestLaneError("unreadable", f"{self.path} isn't a guest list this plugin wrote") from None

    @contextmanager
    def update(self) -> Iterator[dict[str, GuestPeer]]:
        """The guests to change, saved when the block ends without raising."""
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        lock_path = self.directory / f".{PEERS_NAME}.lock"
        with _thread_lock, open(lock_path, "a+b") as handle, room_identity._exclusive(handle):
            peers = self.read()
            before = dict(peers)
            yield peers
            if peers != before:
                self._save(peers)

    def _save(self, peers: dict[str, GuestPeer]) -> None:
        encoded = json.dumps({"version": VERSION, "peers": {peer_id: _encode(peer) for peer_id, peer in peers.items()}},
                             separators=(",", ":"), sort_keys=True) + "\n"
        descriptor, name = tempfile.mkstemp(prefix=f".{PEERS_NAME}.", suffix=".tmp", dir=self.directory)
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
