"""Who the owner's guests are: guests, their devices and one-time invites (guest access, stage 2).

A guest is a record in ``conduit-guests/guests.json`` (owner only: a 0600
file in a 0700 directory, file-locked and written through a temporary file,
like ``links.json`` and the lane's ``peers.json``). Each device a guest joined
from is a stage 1 ``GuestPeer`` (``Device.id`` is its ``GuestPeer.id``). An
invite is good for one join within ``room_links.INVITE_TTL_S``. Its secret is
made here, handed back once and kept only as a SHA-256 hash, compared in
constant time. A used invite stays until it would have expired, so a second
try says ``invite_used`` rather than ``invite_unknown``. Expired invites are
dropped on every write. Nothing here is logged: no secret, no name.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Optional

from . import guest_lane, room_identity, room_links

FILE_NAME = "guests.json"
VERSION = 1
MAX_INVITES = 10
MAX_GUESTS = 50
MODES = ("shared", "private")
SEEN_EVERY_S = 60
MAX_NAME = 64
_thread_lock = threading.Lock()
_UNSET: Any = object()


class GuestRecordError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    joined_at: int
    last_seen: int
    # The device's push pairing with the owner's relay (guest_push.claim): installation id, gateway
    # id, credential, relay URL and the device's end-to-end key. None until the device asks for pushes.
    push: Optional[dict] = field(default=None, hash=False, repr=False)


@dataclass(frozen=True)
class Guest:
    id: str
    name: str
    mode: Literal["shared", "private"]
    bots: tuple[str, ...]
    cap_per_day: Optional[int]
    created_at: int
    revoked_at: Optional[int]
    devices: tuple[Device, ...]
    # Whether the guest's turns may run commands, code and scheduled jobs on the
    # host (guest_rules.COMMAND_TOOLS). Off unless the owner turns it on.
    commands: bool = False

    @property
    def active(self) -> bool:
        return self.revoked_at is None


@dataclass(frozen=True)
class Invite:
    id: str
    guest_id: Optional[str]
    name: str
    mode: str
    bots: tuple[str, ...]
    secret_hash: str
    expires_at: int
    # Who the guest sees it's from (``guest_handlers.invite_link``'s owner), for the welcome.
    owner: str = ""


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


# The ids this module makes (12 characters); what every route and file name that takes one accepts.
ID = re.compile(r"[A-Za-z0-9_-]{1,32}")


def _new_id() -> str:
    # 12 base64url characters, no dots: the invite's sender id is "gi-{id}".
    # It starts with a letter or digit, so `guests revoke <id>` never parses as a flag.
    while True:
        candidate = secrets.token_urlsafe(9)
        if candidate[0].isalnum():
            return candidate


def _encode_guest(guest: Guest) -> dict[str, Any]:
    return {"name": guest.name, "mode": guest.mode, "bots": list(guest.bots), "cap": guest.cap_per_day,
            "commands": guest.commands, "created": guest.created_at, "revoked": guest.revoked_at,
            "devices": [{"id": d.id, "name": d.name, "joined": d.joined_at, "seen": d.last_seen,
                         **({"push": d.push} if d.push else {})} for d in guest.devices]}


def _decode_guest(guest_id: str, row: dict[str, Any]) -> Guest:
    if row["mode"] not in MODES:
        raise ValueError("mode")
    return Guest(id=guest_id, name=row["name"], mode=row["mode"], bots=tuple(row["bots"]), cap_per_day=row["cap"],
                 created_at=row["created"], revoked_at=row["revoked"],
                 devices=tuple(Device(id=d["id"], name=d["name"], joined_at=d["joined"], last_seen=d["seen"],
                                      push=d["push"] if isinstance(d.get("push"), dict) else None)
                               for d in row["devices"]),
                 commands=row.get("commands") is True)


def _encode_invite(invite: Invite, used: bool) -> dict[str, Any]:
    return {"guest": invite.guest_id, "name": invite.name, "mode": invite.mode, "bots": list(invite.bots),
            "hash": invite.secret_hash, "expires": invite.expires_at, "used": used, "owner": invite.owner}


def _decode_invite(invite_id: str, row: dict[str, Any]) -> tuple[Invite, bool]:
    return (Invite(id=invite_id, guest_id=row["guest"], name=row["name"], mode=row["mode"], bots=tuple(row["bots"]),
                   secret_hash=row["hash"], expires_at=row["expires"], owner=row.get("owner") or ""),
            bool(row["used"]))


class _State:
    """The file's contents while a block holds the lock."""

    def __init__(self, guests: dict[str, Guest], invites: dict[str, tuple[Invite, bool]]) -> None:
        self.guests = guests
        self.invites = invites

    def snapshot(self) -> tuple:
        return (dict(self.guests), dict(self.invites))


def check_guest_name(name: Any) -> str:
    """Trim a guest name and keep it valid both in frames and for stable ownership."""
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME:
        raise GuestRecordError("invalid", f"A guest's name is 1 to {MAX_NAME} characters")
    if "[" in name or "]" in name or len(name.strip().splitlines()) != 1:
        raise GuestRecordError("invalid", "A guest's name must be one line without square brackets")
    return name.strip()


class GuestRecords:
    def __init__(self, root: Path, *, profile_names: Callable[[], set[str]], clock: Callable[[], float] = time.time,
                 on_pruned: Optional[Callable[[list[str]], None]] = None) -> None:
        self.directory = Path(root) / guest_lane.DIRECTORY
        self.path = self.directory / FILE_NAME
        self._profile_names = profile_names
        self._clock = clock
        # Told the ids of the invites a write dropped as expired, once the write is saved
        # (the guest loop deletes their senders from the mailbox).
        self._on_pruned = on_pruned

    # -- storage ----------------------------------------------------------

    def _read(self) -> _State:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return _State({}, {})
        except OSError as exc:
            raise GuestRecordError("unreadable", f"Couldn't read {self.path} ({exc.strerror or exc})") from None
        try:
            stored = json.loads(raw)
            if stored.get("v") != VERSION:
                raise ValueError
            return _State({gid: _decode_guest(gid, row) for gid, row in stored["guests"].items()},
                          {iid: _decode_invite(iid, row) for iid, row in stored["invites"].items()})
        except (ValueError, TypeError, LookupError, AttributeError, RecursionError):
            raise GuestRecordError("unreadable", f"{self.path} isn't a guest list this plugin wrote") from None

    @contextmanager
    def _update(self) -> Iterator[_State]:
        """The records to change, saved when the block ends without raising."""
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        lock_path = self.directory / f".{FILE_NAME}.lock"
        with _thread_lock, open(lock_path, "a+b") as handle, room_identity._exclusive(handle):
            state = self._read()
            before = state.snapshot()
            yield state
            now = int(self._clock())
            state.invites = {iid: pair for iid, pair in state.invites.items() if pair[0].expires_at > now}
            pruned = [iid for iid, (invite, _) in before[1].items()
                      if iid not in state.invites and invite.expires_at <= now]
            if state.snapshot() != before:
                self._save(state)
        if pruned and self._on_pruned is not None:
            try:
                self._on_pruned(pruned)
            except Exception:  # noqa: BLE001 - the write is saved; the loop's sweep gets the senders later
                pass

    def _save(self, state: _State) -> None:
        encoded = json.dumps({"v": VERSION, "guests": {gid: _encode_guest(g) for gid, g in state.guests.items()},
                              "invites": {iid: _encode_invite(*pair) for iid, pair in state.invites.items()}},
                             separators=(",", ":"), sort_keys=True) + "\n"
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

    # -- checks -----------------------------------------------------------

    def _check_bots(self, bots: Any, *, retained: tuple[str, ...] = ()) -> tuple[str, ...]:
        if not isinstance(bots, (tuple, list)) or not bots or not all(isinstance(b, str) for b in bots):
            raise GuestRecordError("invalid", "A guest needs at least one bot")
        added = set(bots).difference(retained)
        if added and not added.issubset(self._profile_names()):
            raise GuestRecordError("unknown_bot", "That bot isn't one of this host's profiles")
        return tuple(dict.fromkeys(bots))

    @staticmethod
    def _check_mode(mode: Any) -> str:
        if mode not in MODES:
            raise GuestRecordError("invalid", "A guest's mode is shared or private")
        return mode

    @staticmethod
    def _check_name(name: Any) -> str:
        return check_guest_name(name)

    @staticmethod
    def _check_cap(cap: Any) -> Optional[int]:
        if cap is None:
            return None
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
            raise GuestRecordError("invalid", "The daily cap is a whole number of turns, or none")
        return cap

    # -- invites ----------------------------------------------------------

    def invite(self, name: str, mode: str, bots: tuple[str, ...], *, guest_id: Optional[str] = None,
               owner: str = "", vet_bots: Optional[Callable[[tuple[str, ...]], None]] = None) -> tuple[Invite, str]:
        name = self._check_name(name)
        mode = self._check_mode(mode)
        bots = self._check_bots(bots)
        secret = secrets.token_urlsafe(32)
        with self._update() as state:
            if guest_id is not None:
                guest = state.guests.get(guest_id)
                if guest is None or not guest.active:
                    raise GuestRecordError("unknown_guest", "That guest isn't here")
                # A device gets the guest's current grant, not a stale client snapshot.
                name, mode, bots = guest.name, guest.mode, guest.bots
            if vet_bots is not None:
                vet_bots(bots)
            now = int(self._clock())
            state.invites = {iid: pair for iid, pair in state.invites.items() if pair[0].expires_at > now}
            if sum(1 for _, used in state.invites.values() if not used) >= MAX_INVITES:
                raise GuestRecordError("too_many_invites", f"At most {MAX_INVITES} invites can wait at once")
            invite_id = _new_id()
            while invite_id in state.invites:
                invite_id = _new_id()
            invite = Invite(id=invite_id, guest_id=guest_id, name=name, mode=mode, bots=bots,
                            secret_hash=_hash(secret), expires_at=now + room_links.INVITE_TTL_S,
                            owner=owner if isinstance(owner, str) else "")
            state.invites[invite_id] = (invite, False)
        return invite, secret

    def _checked(self, state: _State, invite_id: Any, secret: Any) -> Invite:
        """The invite ``secret`` opens, unused and in time; GuestRecordError otherwise."""
        pair = state.invites.get(invite_id) if isinstance(invite_id, str) else None
        if pair is None:
            # Compare anyway, so a missing id costs what a wrong secret does.
            hmac.compare_digest(_hash(str(secret)), _hash(""))
            raise GuestRecordError("invite_unknown", "That invite isn't one this host made")
        invite, used = pair
        if not isinstance(secret, str) or not hmac.compare_digest(_hash(secret), invite.secret_hash):
            raise GuestRecordError("invite_unknown", "That invite isn't one this host made")
        if used:
            raise GuestRecordError("invite_used", "That invite has already been used")
        if invite.expires_at <= int(self._clock()):
            raise GuestRecordError("invite_expired", "That invite has run out")
        return invite

    def check_invite(self, invite_id: str, secret: str) -> Invite:
        """``take_invite``'s checks without using it up: a join checks first,
        and uses it in the same write that records the device (``join``)."""
        return self._checked(self._read(), invite_id, secret)

    def used_invite(self, invite_id: Any, secret: Any) -> Optional[Invite]:
        """The used invite ``secret`` opens, or None: a join whose device was
        recorded but whose welcome never went out finishes through it
        (``guest_handlers.finish_join``)."""
        pair = self._read().invites.get(invite_id) if isinstance(invite_id, str) else None
        if pair is None or not isinstance(secret, str):
            hmac.compare_digest(_hash(str(secret)), _hash(""))  # as _checked: a missing id costs a compare
            return None
        invite, used = pair
        if not used or not hmac.compare_digest(_hash(secret), invite.secret_hash):
            return None
        return invite

    def take_invite(self, invite_id: str, secret: str) -> Invite:
        with self._update() as state:
            invite = self._checked(state, invite_id, secret)
            state.invites[invite_id] = (invite, True)
            return invite

    def cancel_invite(self, invite_id: str) -> None:
        with self._update() as state:
            state.invites.pop(invite_id, None)

    def join(self, invite_id: str, secret: str, device: Device, *,
             vet_bots: Optional[Callable[[tuple[str, ...]], None]] = None) -> Guest:
        """Uses the invite and adds the device, in one write: when the device
        can't be added (too many guests, the invite's guest gone), the invite
        stays unused, so the guest can join with it again."""
        with self._update() as state:
            invite = self._checked(state, invite_id, secret)
            guest = self._add(state, invite, device)
            if vet_bots is not None:
                # Check the actual grant after admission, not the invite's snapshot.
                # Raising rolls back both writes, leaving the invite retryable.
                vet_bots(guest.bots)
                self._checked(state, invite_id, secret)  # may have expired during setup reads
            state.invites[invite_id] = (invite, True)
            return guest

    def add_device(self, invite: Invite, device: Device) -> Guest:
        with self._update() as state:
            return self._add(state, invite, device)

    def _add(self, state: _State, invite: Invite, device: Device) -> Guest:
        if any(d.id == device.id for g in state.guests.values() for d in g.devices):
            raise GuestRecordError("invalid", "That device already belongs to a guest")
        now = int(self._clock())
        device = replace(device, joined_at=device.joined_at or now, last_seen=device.last_seen or now)
        if invite.guest_id is not None:
            guest = state.guests.get(invite.guest_id)
            if guest is None or not guest.active:
                raise GuestRecordError("unknown_guest", "That guest isn't here")
            guest = replace(guest, devices=guest.devices + (device,))
        else:
            if len(state.guests) >= MAX_GUESTS:
                raise GuestRecordError("too_many_guests", f"At most {MAX_GUESTS} guests can be kept")
            guest_id = _new_id()
            while guest_id in state.guests:
                guest_id = _new_id()
            guest = Guest(id=guest_id, name=invite.name, mode=invite.mode, bots=invite.bots, cap_per_day=None,
                          created_at=now, revoked_at=None, devices=(device,))
        state.guests[guest.id] = guest
        return guest

    def invite_ids(self) -> set[str]:
        """The invites still kept (waiting or used, not yet expired): the
        ones whose senders may stay on the mailbox."""
        now = int(self._clock())
        return {iid for iid, (invite, _) in self._read().invites.items() if invite.expires_at > now}

    def has_any(self) -> bool:
        """Whether there's a guest or an invite here at all: without one the
        guest loop has nothing to read."""
        state = self._read()
        return bool(state.guests or state.invites)

    # -- guests -----------------------------------------------------------

    def get(self, guest_id: str) -> Optional[Guest]:
        return self._read().guests.get(guest_id)

    def by_device(self, device_id: str) -> Optional[Guest]:
        for guest in self._read().guests.values():
            if any(d.id == device_id for d in guest.devices):
                return guest
        return None

    def all(self) -> list[Guest]:
        return sorted(self._read().guests.values(), key=lambda g: (g.created_at, g.id))

    def _guest(self, state: _State, guest_id: str) -> Guest:
        guest = state.guests.get(guest_id)
        if guest is None:
            raise GuestRecordError("unknown_guest", "That guest isn't here")
        return guest

    def update(self, guest_id: str, *, name: Optional[str] = None, mode: Optional[str] = None,
               bots: Optional[tuple[str, ...]] = None, cap_per_day: Any = _UNSET,
               commands: Optional[bool] = None,
               vet_bots: Optional[Callable[[tuple[str, ...], tuple[str, ...]], None]] = None) -> Guest:
        """``vet_bots(had, given)`` runs under the records lock when ``bots``
        changes, so a refusal it raises sees the bots it replaces."""
        changes: dict[str, Any] = {}
        if name is not None:
            changes["name"] = self._check_name(name)
        if mode is not None:
            changes["mode"] = self._check_mode(mode)
        if cap_per_day is not _UNSET:
            changes["cap_per_day"] = self._check_cap(cap_per_day)
        if commands is not None:
            if not isinstance(commands, bool):
                raise GuestRecordError("invalid", "commands is true or false")
            changes["commands"] = commands
        with self._update() as state:
            current = self._guest(state, guest_id)
            if not current.active:
                raise GuestRecordError("revoked", "That guest is being revoked")
            if bots is not None:
                changes["bots"] = self._check_bots(bots, retained=current.bots)
                if vet_bots is not None:
                    vet_bots(current.bots, changes["bots"])
            guest = replace(current, **changes)
            state.guests[guest_id] = guest
            return guest

    def seen(self, device_id: str) -> None:
        """Note a device was heard from. Writes at most once a minute per device."""
        now = int(self._clock())
        guest = self.by_device(device_id)
        if guest is None or any(d.id == device_id and now - d.last_seen < SEEN_EVERY_S for d in guest.devices):
            return
        with self._update() as state:
            current = state.guests.get(guest.id)
            if current is None:
                return
            devices = tuple(replace(d, last_seen=now) if d.id == device_id and now - d.last_seen >= SEEN_EVERY_S else d
                            for d in current.devices)
            state.guests[guest.id] = replace(current, devices=devices)

    def set_push(self, guest_id: str, device_id: str, push: Optional[dict]) -> Optional[Device]:
        """Keeps (or, with None, drops) a device's push pairing. Returns the
        device as it was, None for one this guest doesn't have."""
        with self._update() as state:
            current = state.guests.get(guest_id)
            if current is None:
                return None
            before = next((d for d in current.devices if d.id == device_id), None)
            if before is None:
                return None
            state.guests[guest_id] = replace(current, devices=tuple(
                replace(d, push=dict(push) if push else None) if d.id == device_id else d for d in current.devices))
            return before

    def drop_push(self, guest_id: str, device_id: str, credential: str) -> bool:
        """Drops a device's push pairing only when its stored credential is
        still ``credential`` (a late refusal of an old pairing must not clear
        a newer one), in the same update."""
        with self._update() as state:
            current = state.guests.get(guest_id)
            if current is None:
                return False
            before = next((d for d in current.devices if d.id == device_id), None)
            if before is None or not isinstance(before.push, dict) \
                    or before.push.get("credential") != credential:
                return False
            state.guests[guest_id] = replace(current, devices=tuple(
                replace(d, push=None) if d.id == device_id else d for d in current.devices))
            return True

    def revoke(self, guest_id: str) -> Guest:
        with self._update() as state:
            guest = self._guest(state, guest_id)
            if guest.revoked_at is None:
                guest = replace(guest, revoked_at=int(self._clock()))
                state.guests[guest_id] = guest
            return guest

    def remove_device(self, guest_id: str, device_id: str) -> Guest:
        with self._update() as state:
            current = self._guest(state, guest_id)
            guest = replace(current, devices=tuple(d for d in current.devices if d.id != device_id))
            state.guests[guest_id] = guest
            return guest

    def forget(self, guest_id: str) -> None:
        with self._update() as state:
            state.guests.pop(guest_id, None)
