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

A bot grant is tied to the profile it was granted on. Each profile has a
random marker in ``sessions/.conduit-profile-identity`` inside the profile's own folder
(``profile_identity``); deleting or replacing the profile leaves a missing or
different marker, so a replacement with the same name is never silently kept
or regranted. Guests from before markers existed bind their marker the first
time they are observed; a profile seen missing stays stale. A removed stale
profile key leaves a tombstone on the guest, so a legacy PATCH cannot quietly
re-add it without the current ``grant_revision``.
"""

from __future__ import annotations

import stat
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
# A guest's Apple Watch joins from an invite its iPhone asked for (``Device.parent``): good for this
# long, one waiting per iPhone, and this many Watches each, the one heard from longest ago going first.
WATCH_INVITE_TTL_S = 600
WATCHES_PER_DEVICE = 3
# Hermes profile create --clone-all excludes sessions for every profile
# (_CLONE_ALL_HISTORY_EXCLUDE_ROOT), even if the old directory's inode is reused.
PROFILE_IDENTITY_FILE = "sessions/.conduit-profile-identity"
_MARKER = re.compile(r"^[A-Za-z0-9_-]{8,128}\Z")
_thread_lock = threading.Lock()
_UNSET: Any = object()


class GuestRecordError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _new_revision() -> str:
    return secrets.token_urlsafe(18)


def _legacy_revision(guest_id: str, bots: tuple[str, ...], created_at: int) -> str:
    """A stable nonempty revision for a grant written before revisions existed."""
    digest = hashlib.sha256(
        ("conduit-guest-grant-v1\0" + str(guest_id) + "\0" + str(created_at) + "\0" + ",".join(bots)).encode("utf-8")
    ).hexdigest()
    return "legacy-" + digest[:24]


def _profile_home(root: Path, profile: str) -> Path:
    return root if profile == "default" else root / "profiles" / profile


def bot_marked(root: Path, profile: str, identity: str, *, restored: bool = False) -> bool:
    """Whether ``profile`` is the one marked ``identity``. Only reads: unlike
    ``profile_identity`` it never marks a profile that has no marker yet.
    ``restored`` takes the marker alone: a folder put back from a backup has it,
    with another inode."""
    try:
        home = _profile_home(root, profile)
        inode, marker = home.stat().st_ino, (home / PROFILE_IDENTITY_FILE).read_text("ascii").strip()
    except (OSError, ValueError):
        return False
    return identity == f"{inode}:{marker}" or (restored and identity.partition(":")[2] == marker)


def profile_identity(root: Path, profile: str) -> Optional[str]:
    """Name reuse isn't continuity. Publish a nonsecret marker only in an existing
    profile directory. A failed read isn't evidence that the profile is gone.
    """
    if not profile or profile in (".", "..") or "/" in profile or "\\" in profile:
        raise OSError("Invalid profile name")
    home = _profile_home(root, profile)
    try:
        directory = home.stat()
        if not stat.S_ISDIR(directory.st_mode):
            return None
    except (FileNotFoundError, NotADirectoryError):
        return None
    marker = home / PROFILE_IDENTITY_FILE
    try:
        value = marker.read_bytes()
    except FileNotFoundError:
        # Unlike replace(), a hard link never overwrites a concurrent winner.
        # The winner's contents are complete before the name becomes visible.
        marker.parent.mkdir(mode=0o700, exist_ok=True)  # never create the profile itself
        fd, path = tempfile.mkstemp(dir=marker.parent, prefix=marker.name + ".")
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(secrets.token_urlsafe(24).encode("ascii"))
            try:
                os.link(path, marker)
            except FileExistsError:
                pass
        finally:
            Path(path).unlink(missing_ok=True)
        value = marker.read_bytes()
    if not value.isascii() or not _MARKER.fullmatch(value.decode("ascii").strip()):
        raise OSError("Unreadable profile identity")
    # Also distinguish a plain directory copy which did include session files.
    return f"{directory.st_ino}:{value.decode('ascii').strip()}"


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    joined_at: int
    last_seen: int
    # The device's push pairing with the owner's relay (guest_push.claim): installation id, gateway
    # id, credential, relay URL and the device's end-to-end key. None until the device asks for pushes.
    push: Optional[dict] = field(default=None, hash=False, repr=False)
    # The guest's device that let this one in (a Watch's iPhone). It goes when that one does.
    parent: Optional[str] = None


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
    # Per-bot markers: a marker string while live, None once observed stale/missing;
    # a bot absent here is a legacy grant not yet bound. Kept private to the record.
    identities: tuple[tuple[str, Optional[str]], ...] = field(default=(), repr=False)
    grant_revision: str = ""
    # Profile keys removed after they were confirmed stale. A later add of one of
    # these keys needs the current grant_revision (explicit owner review).
    tombstones: tuple[str, ...] = field(default=(), repr=False)
    # Access can end and be granted again without a change of profile identity.
    # Rotate only the bot being added, not other bots with work in progress.
    grant_epochs: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    # Kept only for optional private-chat deletion on revoke, never for access.
    removed_identities: tuple[tuple[str, Optional[str]], ...] = field(default=(), repr=False)
    unavailable_bots: tuple[str, ...] = field(default=(), repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.grant_revision:
            object.__setattr__(self, "grant_revision", _legacy_revision(self.id, self.bots, self.created_at))

    @property
    def active(self) -> bool:
        return self.revoked_at is None

    @property
    def stale_bots(self) -> tuple[str, ...]:
        return tuple(bot for bot, marker in self.identities if marker is None)

    def still_grants(self, original: Guest, profile: str) -> bool:
        """A queued request belongs to the bot it was accepted for, not its replacement."""
        return (self.active and self.id == original.id and profile in self.live_bots
                and dict(self.identities).get(profile) == dict(original.identities).get(profile)
                and dict(self.grant_epochs).get(profile) == dict(original.grant_epochs).get(profile))

    @property
    def live_bots(self) -> tuple[str, ...]:
        blocked = set(self.stale_bots + self.unavailable_bots)
        return tuple(bot for bot in self.bots if bot not in blocked)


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
    # The grant's profile markers when the invite was made (for a held new-guest
    # invite); empty for an invite written before markers existed.
    identities: tuple[tuple[str, Optional[str]], ...] = field(default=(), repr=False)
    # The guest's device that asked for this invite, for its Watch.
    parent: Optional[str] = None


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


# The ids this module makes (12 characters); what every route and file name that takes one accepts.
ID = re.compile(r"[A-Za-z0-9_-]{1,32}")


def grant_marker(guest: "Guest", device: str, bot: str) -> str:
    """This device's grant of one bot, as it stands: another after the bot is taken back and shared again,
    replaced, or the guest's chats change between Shared and Private. A precondition, not a credential. Do
    not disclose a profile marker or an editable owner revision. Re-adding this bot rotates its epoch, not others'."""
    binding = [guest.id, device, bot, guest.mode, dict(guest.identities).get(bot), dict(guest.grant_epochs).get(bot)]
    return hashlib.sha256(json.dumps(binding, separators=(",", ":")).encode()).hexdigest()


def _new_id() -> str:
    # 12 base64url characters, no dots: the invite's sender id is "gi-{id}".
    # It starts with a letter or digit, so `guests revoke <id>` never parses as a flag.
    while True:
        candidate = secrets.token_urlsafe(9)
        if candidate[0].isalnum():
            return candidate


def _encode_identities(identities: tuple[tuple[str, Optional[str]], ...]) -> dict[str, Optional[str]]:
    return {bot: marker for bot, marker in identities}


def _decode_identities(raw: Any, bots: tuple[str, ...]) -> tuple[tuple[str, Optional[str]], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ValueError("identities")
    found: dict[str, Optional[str]] = {}
    for bot, marker in raw.items():
        if not isinstance(bot, str) or not bot:
            raise ValueError("identities")
        if marker is not None and (not isinstance(marker, str) or not marker):
            raise ValueError("identities")
        found[bot] = marker
    return tuple((bot, found[bot]) for bot in bots if bot in found)


def _encode_guest(guest: Guest) -> dict[str, Any]:
    return {"name": guest.name, "mode": guest.mode, "bots": list(guest.bots), "cap": guest.cap_per_day,
            "commands": guest.commands, "created": guest.created_at, "revoked": guest.revoked_at,
            "identities": _encode_identities(guest.identities), "grant_revision": guest.grant_revision,
            "tombstones": list(guest.tombstones), "removed_identities": dict(guest.removed_identities),
            "grant_epochs": dict(guest.grant_epochs),
            "devices": [{"id": d.id, "name": d.name, "joined": d.joined_at, "seen": d.last_seen,
                         **({"push": d.push} if d.push else {}),
                         **({"parent": d.parent} if d.parent else {})} for d in guest.devices]}


def _decode_guest(guest_id: str, row: dict[str, Any]) -> Guest:
    if row["mode"] not in MODES:
        raise ValueError("mode")
    bots = tuple(row["bots"])
    raw_revision = row.get("grant_revision")
    if raw_revision is None:
        revision = _legacy_revision(guest_id, bots, row["created"])
    elif not isinstance(raw_revision, str) or not raw_revision.strip():
        raise ValueError("grant_revision")
    else:
        revision = raw_revision
    epochs = row.get("grant_epochs", {})
    if not isinstance(epochs, dict) or not all(isinstance(v, str) and v for v in epochs.values()):
        raise ValueError("grant_epochs")
    raw_tombstones = row.get("tombstones", ())
    if raw_tombstones is None:
        raw_tombstones = ()
    if not isinstance(raw_tombstones, (list, tuple)) or not all(isinstance(bot, str) and bot for bot in raw_tombstones):
        raise ValueError("tombstones")
    # A Watch's own pairing, kept before one was refused, is no longer used: its iPhone's notifications reach it.
    return Guest(id=guest_id, name=row["name"], mode=row["mode"], bots=bots, cap_per_day=row["cap"],
                 created_at=row["created"], revoked_at=row["revoked"],
                 devices=tuple(Device(id=d["id"], name=d["name"], joined_at=d["joined"], last_seen=d["seen"],
                                      push=d["push"] if isinstance(d.get("push"), dict) and not d.get("parent") else None,
                                      parent=d["parent"] if isinstance(d.get("parent"), str) else None)
                               for d in row["devices"]),
                 commands=row.get("commands") is True,
                 identities=_decode_identities(row.get("identities"), bots),
                 removed_identities=_decode_identities(row.get("removed_identities"), tuple(row.get("removed_identities", {}))),
                 grant_epochs=tuple((bot, epochs[bot]) for bot in bots if bot in epochs),
                 grant_revision=revision,
                 tombstones=tuple(dict.fromkeys(raw_tombstones)))


def _encode_invite(invite: Invite, used: bool) -> dict[str, Any]:
    return {"guest": invite.guest_id, "name": invite.name, "mode": invite.mode, "bots": list(invite.bots),
            "hash": invite.secret_hash, "expires": invite.expires_at, "used": used, "owner": invite.owner,
            "identities": _encode_identities(invite.identities),
            **({"parent": invite.parent} if invite.parent else {})}


def _decode_invite(invite_id: str, row: dict[str, Any]) -> tuple[Invite, bool]:
    bots = tuple(row["bots"])
    return (Invite(id=invite_id, guest_id=row["guest"], name=row["name"], mode=row["mode"], bots=bots,
                   secret_hash=row["hash"], expires_at=row["expires"], owner=row.get("owner") or "",
                   identities=_decode_identities(row.get("identities"), bots), parent=row.get("parent")),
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
                 on_pruned: Optional[Callable[[list[str]], None]] = None,
                 profile_identity: Optional[Callable[[str], Optional[str]]] = None) -> None:
        self.root = Path(root)
        self.directory = self.root / guest_lane.DIRECTORY
        self.path = self.directory / FILE_NAME
        self._profile_names = profile_names
        self._profile_identity = profile_identity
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
    def _lock(self) -> Iterator[None]:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        lock_path = self.directory / f".{FILE_NAME}.lock"
        with _thread_lock, open(lock_path, "a+b") as handle, room_identity._exclusive(handle):
            yield

    @contextmanager
    def _edit(self) -> Iterator[_State]:
        """The state to observe/persist, saved when the block ends without raising."""
        with self._lock():
            state = self._read()
            before = state.snapshot()
            yield state
            if state.snapshot() != before:
                self._save(state)

    @contextmanager
    def _update(self) -> Iterator[_State]:
        """The records to change, saved when the block ends without raising."""
        with self._lock():
            state = self._read()
            before_invites = dict(state.invites)
            before = state.snapshot()
            yield state
            now = int(self._clock())
            state.invites = {iid: pair for iid, pair in state.invites.items() if pair[0].expires_at > now}
            pruned = [iid for iid, (invite, _) in before_invites.items()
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

    # -- profile identity -------------------------------------------------

    def _observe(self, bots: tuple[str, ...], identities: tuple = ()) -> tuple[tuple, tuple]:
        """Missing entry = legacy/new grant; None = permanently stale. Never
        replace a previously bound marker with a new profile's marker.
        """
        known = dict(identities)
        unavailable = []
        if self._profile_identity is not None:
            for bot in bots:
                if known.get(bot, _UNSET) is None:
                    continue
                try:
                    marker = self._profile_identity(bot)
                except OSError:
                    unavailable.append(bot)
                    continue
                known[bot] = marker if known.get(bot, marker) == marker else None
        return tuple((bot, known[bot]) for bot in bots if bot in known), tuple(unavailable)

    @staticmethod
    def _require_live(identities: tuple, unavailable: tuple) -> None:
        stale = [bot for bot, marker in identities if marker is None]
        if stale:
            raise GuestRecordError("stale_bot", "Remove missing bots in Multiplayer > Guests or make a fresh invite: "
                                   + ", ".join(stale))
        if unavailable:
            raise GuestRecordError("unavailable", "Couldn't check these bots right now; try again")

    def _observe_guest(self, guest: Guest) -> Guest:
        identities, unavailable = self._observe(guest.bots, guest.identities)
        observed = replace(guest, identities=identities, unavailable_bots=unavailable)
        if guest.stale_bots != observed.stale_bots:
            observed = replace(observed, grant_revision=_new_revision())
        return observed

    def _observe_in_state(self, state: _State, guest_id: str) -> Guest:
        guest = self._observe_guest(self._guest(state, guest_id))
        state.guests[guest_id] = guest
        return guest

    def _existing(self, state: _State, guest_id: str, revision: Optional[str], *, device: bool) -> Guest:
        guest = self._guest(state, guest_id)
        if not guest.active:
            if device:
                raise GuestRecordError("unknown_guest", "That guest isn't here")
            raise GuestRecordError("revoked", "That guest is being revoked")
        current = self._observe_in_state(state, guest_id)
        # Save only the observation even if later validation refuses the operation.
        if current != guest:
            self._save(state)
        if revision is not None and revision != current.grant_revision:
            raise GuestRecordError("grant_changed", "This guest's bots changed; reload before continuing")
        if device:
            self._require_live(current.identities, current.unavailable_bots)
        return current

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
               owner: str = "", vet_bots: Optional[Callable[[tuple[str, ...]], None]] = None,
               grant_revision: Optional[str] = None, parent: Optional[str] = None) -> tuple[Invite, str]:
        """``parent`` is the guest's device asking for its Watch's invite: it takes the place of
        one still waiting for that device, and never one of the owner's MAX_INVITES."""
        name = self._check_name(name)
        mode = self._check_mode(mode)
        if guest_id is None:
            bots = self._check_bots(bots)
        elif not isinstance(bots, (tuple, list)) or not bots or not all(isinstance(b, str) for b in bots):
            raise GuestRecordError("invalid", "A guest needs at least one bot")
        secret = secrets.token_urlsafe(32)
        with self._update() as state:
            if guest_id is not None:
                guest = self._existing(state, guest_id, grant_revision, device=True)
                name, mode, bots, identities = guest.name, guest.mode, guest.bots, guest.identities
                if parent is not None and not any(d.id == parent and d.parent is None for d in guest.devices):
                    raise GuestRecordError("unknown_device", "That device isn't this guest's")
            else:
                identities, unavailable = self._observe(bots)
                self._require_live(identities, unavailable)
            if vet_bots is not None:
                vet_bots(bots)
            now = int(self._clock())
            state.invites = {iid: pair for iid, pair in state.invites.items() if pair[0].expires_at > now}
            if parent is not None:
                self._drop_watch_invites(state, {parent})
            elif sum(1 for i, used in state.invites.values() if not used and i.parent is None) >= MAX_INVITES:
                raise GuestRecordError("too_many_invites", f"At most {MAX_INVITES} invites can wait at once")
            invite_id = _new_id()
            while invite_id in state.invites:
                invite_id = _new_id()
            invite = Invite(id=invite_id, guest_id=guest_id, name=name, mode=mode, bots=bots,
                            secret_hash=_hash(secret),
                            expires_at=now + (room_links.INVITE_TTL_S if parent is None else WATCH_INVITE_TTL_S),
                            owner=owner if isinstance(owner, str) else "", identities=identities, parent=parent)
            state.invites[invite_id] = (invite, False)
        return invite, secret

    @staticmethod
    def _drop_watch_invites(state: _State, parents: set[str]) -> None:
        state.invites = {iid: (invite, used) for iid, (invite, used) in state.invites.items()
                         if used or invite.parent not in parents}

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
        can't be added (too many guests, the invite's guest gone, a stale or
        unavailable bot), the invite stays unused, so the guest can join with it
        again once the owner repairs an existing guest's grant."""
        with self._update() as state:
            invite = self._checked(state, invite_id, secret)
            guest = self._add(state, invite, device, vet_bots)
            invite = self._checked(state, invite_id, secret)  # may have expired during setup reads
            state.invites[invite_id] = (invite, True)
            return guest

    def add_device(self, invite: Invite, device: Device) -> Guest:
        with self._update() as state:
            return self._add(state, invite, device, None)

    def _add(self, state: _State, invite: Invite, device: Device,
             vet_bots: Optional[Callable[[tuple[str, ...]], None]]) -> Guest:
        if any(d.id == device.id for g in state.guests.values() for d in g.devices):
            raise GuestRecordError("invalid", "That device already belongs to a guest")
        now = int(self._clock())
        device = replace(device, joined_at=device.joined_at or now, last_seen=device.last_seen or now)
        if invite.guest_id is not None:
            guest = self._existing(state, invite.guest_id, None, device=True)
            if invite.parent is not None and all(d.id != invite.parent for d in guest.devices):
                raise GuestRecordError("invite_unknown", "The device that asked for that invite is gone")
            guest = replace(guest, devices=guest.devices + (replace(device, parent=invite.parent),))
        else:
            identities, unavailable = self._observe(invite.bots, invite.identities)
            if identities != invite.identities and invite.id in state.invites:
                # A held link stays unused on refusal, but cannot later follow a reused name.
                state.invites[invite.id] = (replace(invite, identities=identities), state.invites[invite.id][1])
                self._save(state)
            self._require_live(identities, unavailable)
            if len(state.guests) >= MAX_GUESTS:
                raise GuestRecordError("too_many_guests", f"At most {MAX_GUESTS} guests can be kept")
            guest_id = _new_id()
            while guest_id in state.guests:
                guest_id = _new_id()
            guest = Guest(id=guest_id, name=invite.name, mode=invite.mode, bots=invite.bots, cap_per_day=None,
                          created_at=now, revoked_at=None, devices=(device,), identities=identities,
                          grant_revision=_new_revision())
        if vet_bots is not None:
            vet_bots(guest.bots)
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
        state = self._read()
        guest = state.guests.get(guest_id)
        if guest is None:
            return None
        # The first observation of a legacy name must be made under the lock.
        # Otherwise a missing name can return between lookup and persistence.
        if self._profile_identity is None or len(guest.identities) == len(guest.bots):
            observed = self._observe_guest(guest)
            if observed == guest:
                return observed
        with self._edit() as state:
            return self._observe_in_state(state, guest_id) if guest_id in state.guests else None

    def by_device(self, device_id: str) -> Optional[Guest]:
        for guest in self._read().guests.values():
            if any(d.id == device_id for d in guest.devices):
                current = self.get(guest.id)
                if current and any(d.id == device_id for d in current.devices):
                    return current
        return None

    def bot_now(self, profile: str, identity: Optional[str]) -> Optional[str]:
        """The name a bot goes by now: a renamed profile keeps its marker. The
        name it had for a chat from before markers and for a restored folder.
        None when it's gone: another profile may have its name."""
        if not identity or bot_marked(self.root, profile, identity):
            return profile
        try:
            names = sorted(self._profile_names())
        except GuestRecordError:
            names = []
        renamed = next((name for name in names if name != profile and bot_marked(self.root, name, identity)), None)
        return renamed or (profile if bot_marked(self.root, profile, identity, restored=True) else None)

    def all(self) -> list[Guest]:
        state = self._read()
        unbound = self._profile_identity is not None and any(
            len(g.identities) != len(g.bots) for g in state.guests.values())
        observed = [] if unbound else [self._observe_guest(g) for g in state.guests.values()]
        if unbound or observed != list(state.guests.values()):
            with self._edit() as state:
                observed = [self._observe_in_state(state, gid) for gid in state.guests]
        return sorted(observed, key=lambda g: (g.created_at, g.id))

    def _guest(self, state: _State, guest_id: str) -> Guest:
        guest = state.guests.get(guest_id)
        if guest is None:
            raise GuestRecordError("unknown_guest", "That guest isn't here")
        return guest

    def update(self, guest_id: str, *, name: Optional[str] = None, mode: Optional[str] = None,
               bots: Optional[tuple[str, ...]] = None, cap_per_day: Any = _UNSET,
               commands: Optional[bool] = None, grant_revision: Optional[str] = None,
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
            current = self._existing(state, guest_id, grant_revision, device=False)
            if bots is not None:
                given = self._check_bots(bots, retained=current.bots)
                added = tuple(bot for bot in given if bot not in current.bots)
                if grant_revision is None and set(added).intersection(current.tombstones):
                    raise GuestRecordError("grant_changed", "Review removed bots before granting them again")
                identities, unavailable = self._observe(added)
                self._require_live(identities, unavailable)
                if vet_bots is not None:
                    vet_bots(current.bots, given)
                if given != current.bots:
                    known = dict(current.identities + identities)
                    removed = set(current.tombstones + current.stale_bots) - set(given)
                    previous = dict(current.removed_identities)
                    for bot in set(current.bots) - set(given):
                        previous.setdefault(bot, known.get(bot))
                    epochs = dict(current.grant_epochs)
                    epochs.update((bot, _new_revision()) for bot in added)
                    changes.update(removed_identities=tuple(previous.items()), bots=given,
                                   grant_revision=_new_revision(), tombstones=tuple(sorted(removed)),
                                   grant_epochs=tuple((b, epochs[b]) for b in given if b in epochs),
                                   identities=tuple((b, known[b]) for b in given if b in known),
                                   unavailable_bots=tuple(b for b in given if b in current.unavailable_bots))
            guest = replace(current, **changes)
            state.guests[guest_id] = guest
            return guest

    def seen(self, device_id: str) -> None:
        """Note a device was heard from. Writes at most once a minute per device."""
        now = int(self._clock())
        guest = next((g for g in self._read().guests.values() if any(d.id == device_id for d in g.devices)), None)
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

    def can_delete_chat(self, guest: Guest, profile: str, identity: Optional[str]) -> bool:
        """Never target a replacement bot, including after explicit regrant."""
        if self._profile_identity is None:
            return True
        # Only old ledger rows lack identity. Prefer the first removed
        # binding for those; newer rows have their own identity per chat.
        expected = identity or dict(guest.identities + guest.removed_identities).get(profile)
        if not expected:
            return False
        try:
            return self._profile_identity(profile) == expected
        except OSError:
            return False

    def revoke(self, guest_id: str) -> Guest:
        with self._update() as state:
            observed = self._observe_in_state(state, guest_id)
            self._drop_watch_invites(state, {d.id for d in observed.devices})
            if observed.revoked_at is None:
                guest = replace(observed, revoked_at=int(self._clock()))
                state.guests[guest_id] = guest
                return guest
            return observed

    def remove_device(self, guest_id: str, device_id: str) -> Guest:
        """The device, the Watches it let in, and an invite waiting for one."""
        with self._update() as state:
            observed = self._observe_in_state(state, guest_id)
            self._drop_watch_invites(state, {device_id})
            guest = replace(observed, devices=tuple(d for d in observed.devices if device_id not in (d.id, d.parent)))
            state.guests[guest_id] = guest
            return guest

    def cancel_watch_invite(self, device_id: str) -> None:
        """The device's Watch switch went off: an invite still waiting lets nothing in."""
        with self._update() as state:
            self._drop_watch_invites(state, {device_id})

    def forget(self, guest_id: str) -> None:
        with self._update() as state:
            state.guests.pop(guest_id, None)
