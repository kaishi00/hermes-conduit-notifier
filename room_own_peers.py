"""Your own Hermes among a room's peers (notifier#1644): the other installations
in a group room that came through Hermes' own peering (a member whose target
is ``kind: "peer"``), which the owner marks as their own.

A Link both sides mark as their own lifts the owner's room rules
(room_links.own_links). Hermes' peering has no such exchange, so each Hermes
keeps its own marks (Eric, 2026-12-17): a room this Hermes hosts runs without
the room rules here once every peer in it is marked on this Hermes, and
everyone else in it came over own Links. Marking one Hermes changes nothing on
the others. The marks are the installation's, in its root home's
``conduit-rooms/own-peers.json``, read by every profile.

Anything that can't be read marks no one: the owner's rules hold rather than
lapse.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from . import room_identity, room_links, room_rules

logger = logging.getLogger("hermes.plugins.conduit_push")

DIRECTORY = room_identity.DIRECTORY
FILE_NAME = "own-peers.json"
VERSION = 1
# A peer id as Hermes writes one (gateway/hosted_rooms: ``install:<id>``, or a
# Link's ``l<hex>``), at most this long.
PEER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/-]{0,255}")
MAX_PEERS = 200
MAX_ROOMS_LISTED = 20

_thread_lock = threading.Lock()


class OwnPeersError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def path(root: Any) -> Path:
    return Path(root) / DIRECTORY / FILE_NAME


def marked(root: Any) -> frozenset[str]:
    """The peer ids marked as the owner's own on this Hermes; none when the
    file can't be read."""
    links = room_links.link_peers(root)
    if links is None:
        return frozenset()
    try:
        # A Link's agents are its own: only both sides' mark on the Link lifts the rules for them.
        return frozenset(_read(Path(root))["peers"]) - links
    except Exception:  # noqa: BLE001 - the owner's rules hold
        logger.debug("conduit_push: couldn't read %s", FILE_NAME, exc_info=True)
        return frozenset()


def set_own(root: Any, peer_id: Any, own: Any, *, clock: Any = time.time) -> dict[str, Any]:
    """Marks a peer as the owner's own Hermes, or not: ``{"peer_id", "own"}``."""
    if not isinstance(peer_id, str) or not PEER_ID.fullmatch(peer_id):
        raise OwnPeersError("bad_peer", "Expected a peer id as Hermes writes one")
    if type(own) is not bool:
        raise OwnPeersError("bad_own", "Expected own: true or false")
    links = room_links.link_peers(root)
    if own and links is None:
        raise OwnPeersError("links_unreadable", "Couldn't read this Hermes' Links, so no Hermes can be marked now",
                            500)
    if own and peer_id in links:
        raise OwnPeersError("link_peer", "That's a Link's agents: mark the Link as your own on both Hermes instead",
                            409)
    with _update(Path(root)) as state:
        peers = state["peers"]
        if own:
            if peer_id not in peers and len(peers) >= MAX_PEERS:
                raise OwnPeersError("too_many", f"At most {MAX_PEERS} Hermes can be marked as yours")
            peers.setdefault(peer_id, {"at": int(clock())})
        else:
            peers.pop(peer_id, None)
    return {"peer_id": peer_id, "own": own}


def listed(home: Any) -> dict[str, Any]:
    """The peers in the rooms this Hermes hosts, each with the handles it goes
    by there, the rooms (newest names first, at most MAX_ROOMS_LISTED) and
    whether it's marked; and the marked ones no room names now, so they can
    be unmarked."""
    home = Path(home)
    root = room_identity.root_home(home)
    own = marked(root)
    links = room_links.link_peers(root)
    if links is None:
        raise OwnPeersError("links_unreadable", "Couldn't read this Hermes' Links, so its Hermes peers can't be told "
                            "from a Link's agents now", 500)
    seen: dict[str, dict[str, Any]] = {}
    for room_id, name, members in room_rules.hosted_rooms(home):
        for member in members:
            target = member.get("target") if isinstance(member, dict) else None
            if not isinstance(target, dict) or target.get("kind") != "peer":
                continue
            peer_id = str(target.get("peer_id") or "")
            if not PEER_ID.fullmatch(peer_id) or peer_id in links:
                continue
            entry = seen.setdefault(peer_id, {"peer_id": peer_id, "handles": [], "rooms": [],
                                              "own": peer_id in own})
            # Another host's text: only a handle shaped as Hermes writes them is shown.
            handle = str(member.get("handle") or member.get("member_id") or "").strip().lstrip("@")
            if room_rules.handle_shaped(handle) and handle.lower() not in {h.lower() for h in entry["handles"]}:
                entry["handles"].append(handle)
            if len(entry["rooms"]) < MAX_ROOMS_LISTED and all(r["room_id"] != room_id for r in entry["rooms"]):
                entry["rooms"].append({"room_id": room_id, "name": name})
    for peer_id in sorted(own - set(seen)):
        seen[peer_id] = {"peer_id": peer_id, "handles": [], "rooms": [], "own": True}
    return {"peers": sorted(seen.values(), key=lambda entry: (not entry["rooms"], (entry["handles"] or [""])[0].lower(),
                                                          entry["peer_id"]))}


def _empty() -> dict[str, Any]:
    return {"version": VERSION, "peers": {}}


def _read(root: Path) -> dict[str, Any]:
    file = path(root)
    try:
        raw = file.read_bytes()
    except FileNotFoundError:
        return _empty()
    except OSError as exc:
        raise OwnPeersError("unreadable", f"Couldn't read {file} ({exc.strerror or exc})", 500) from None
    try:
        state = json.loads(raw)
    except (ValueError, RecursionError):
        state = None
    if not (isinstance(state, dict) and state.get("version") == VERSION and isinstance(state.get("peers"), dict)
            and all(isinstance(key, str) and PEER_ID.fullmatch(key) and isinstance(value, dict)
                    for key, value in state["peers"].items())):
        raise OwnPeersError("unreadable", f"{file} isn't a file this plugin wrote; move it aside to mark again", 500)
    return state


@contextmanager
def _update(root: Path) -> Iterator[dict[str, Any]]:
    directory = root / DIRECTORY
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = directory / f".{FILE_NAME}.lock"
    with _thread_lock, open(lock_path, "a+b") as handle, room_identity._exclusive(handle):
        state = _read(root)
        before = json.dumps(state, sort_keys=True)
        yield state
        if json.dumps(state, sort_keys=True) != before:
            _save(directory, state)


def _save(directory: Path, state: dict[str, Any]) -> None:
    encoded = json.dumps(state, separators=(",", ":"), sort_keys=True) + "\n"
    descriptor, name = tempfile.mkstemp(prefix=f".{FILE_NAME}.", suffix=".tmp", dir=directory)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(directory / FILE_NAME)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    (directory / FILE_NAME).chmod(0o600)
    room_identity._sync_directory(directory)

