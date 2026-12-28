"""Hermes asks the user to OK something on their phone: the confirm prompts
``conduit_present`` shows and how the user answered them.

Before an action the user should approve (sending a message, buying,
deleting), Hermes keeps a prompt here: a title, a Markdown preview of what
will happen and the label of the button that does it. The relay wakes the
phone (``phone.changes``), Conduit fetches the waiting prompts with an
exchange, shows its confirm panel and reports the answer on its next
exchange: confirmed, declined or edit, by tap or by voice during a call.

The phone is where the user answers, not the gate: nothing here acts on an
answer. The agent reads it with the tool and does (or doesn't do) the action
itself. An answer the agent hasn't seen yet stays unreported until the tool
returns it once.

The same exchange carries the cards ``conduit_show`` puts on the screen of
a voice call (a table, steps, a chart): short-lived, shown once by a phone
that says it can (feature ``show-cards``), never answered. A card can carry
rich cards (maps and places, ``card_schema``) beside its Markdown; a phone
that doesn't draw them shows the Markdown. ``fallback`` marks Markdown that
is only the cards' own text, which a phone that draws them leaves out.

State lives in the profile's ``conduit-present.json`` beside the pairing
state. The tool (agent process) and the dashboard route (dashboard process)
both use this module: the dashboard loads it by path, so it imports nothing
from the plugin package.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]

FILE_NAME = "conduit-present.json"
VERSION = 1

STATES = ("waiting", "confirmed", "declined", "edit", "expired", "cancelled")
# What a phone reports for a prompt the user answered, and how.
OUTCOMES = ("confirmed", "declined", "edit")
# "auto": Conduit opened Apple Maps for a navigate prompt itself, because the
# user was in that chat with Conduit open.
VIAS = ("tap", "voice", "auto")
# How a computer's ask answered in its own dialog reads: not a phone's tap.
PC_VIA = "computer"
# What a navigate prompt (conduit_maps navigate) carries: where to and how.
# Conduit opens Apple Maps with these when the user says go.
MAPS_MODES = ("driving", "walking", "transit", "cycling")
# What a Conduit that opens Apple Maps for a navigate prompt says it can do.
# Only such a Conduit gets one, and only its answer counts: another would show
# it as a plain confirm, and its yes would never open Maps.
NAVIGATE_FEATURE = "maps-navigate"
MAX_MAPS_TO_CHARS = 200
# How many capability names a device's exchange keeps. Each Conduit feature
# that changes what the host sends adds one, so the bound leaves room for
# years of them: iOS build 284 sent 19 and 16 dropped the last three
# (placed-boards, Pulse looks), issue 1147. Names past it are dropped, so keep
# it well above the longest list Conduit sends (tests/test_present.py).
MAX_FEATURES = 64
# A room's ask (room_asks, Ask me first): an agent in a room with other
# people's agents asks its owner before it shares something. Only a Conduit
# that says it shows them gets one, and only its answer counts: another would
# show it as a plain confirm, whose Edit opens the room's hidden session.
ROOM_ASK_FEATURE = "room-asks"
ROOM_ASK_TTL_MINUTES = 24 * 60
# A room's work ask (work_tool, Linked Rooms' Run work): an agent asks its
# owner before it starts work for a room with other people's agents, or sends
# running work more. Only a Conduit that says it shows them gets one (Start,
# Change it, Don't start), and only its answer counts: a room's-asks Conduit
# would offer Share and Say instead.
ROOM_WORK_FEATURE = "room-work"
MAX_ROOM_ASKS_WAITING = 3
ROOM_ASKS_PER_HOUR = 6
ROOM_ASKS_ALL_PER_HOUR = 12
MAX_ROOM_ASKS_SHOWN = 40
MAX_ROOM_BUDGETS = 64
MAX_ROOM_ANSWERS_KEPT = 10
MAX_ROOM_ANSWERS_KEPT_ALL = 60
MAX_ROOM_ID_CHARS = 128
MAX_ROOM_NAME_CHARS = 80
# A Link's ask (link_asks, N9): a linked person's Hermes asks this one, and its
# owner answers. Only a Conduit that says it shows them gets one, and only its
# answer counts. ``link.share`` says whether there's an answer to share (a
# question has none: only Say instead and Don't share). It waits with a room's
# asks, under their caps; link_asks keeps each Link's budget.
LINK_ASK_FEATURE = "link-asks"
MAX_LINK_ID_CHARS = 48
# A computer's ask (pc_control_tool, Control from Hermes): a chat's first
# action on the user's computer asks whether that chat may drive it, on the
# computer and on every Conduit that exchanges here, and the first answer
# counts (settle_pc). Only a Conduit that says it shows them gets one (Allow,
# Don't Allow, no Edit); on the computer it's about, Conduit leaves it to its
# own dialog.
PC_ASK_FEATURE = "pc-asks"
PC_ASK_TTL_MINUTES = 3
# Run on this computer's ask (``pc.kind`` "run", hermes-conduit-notifier#1748): Conduit for desktop asks before a
# bot's first ``device="user"`` action in a chat and keeps a copy here (``POST /pc/asks``), so the phone answers it
# as the computer would: Allow Once (``scope`` "once"), Allow in This Chat or Don't Allow. Its own feature, so a
# Conduit that would offer only Allow never gets one. It waits as long as the computer's dialog does.
RUN_ASK_FEATURE = "run-asks"
RUN_ASK_TTL_MINUTES = 9
MAX_PC_ID_CHARS = 64

MAX_TITLE_CHARS = 80
MAX_PREVIEW_CHARS = 2000
MAX_ACTION_LABEL_CHARS = 24
MAX_SPOKEN_YES = 5
MAX_SPOKEN_YES_CHARS = 40
MAX_EDIT_TEXT_CHARS = 2000
MAX_DEVICE_NAME_CHARS = 60
MAX_DEVICES = 8
MAX_WAITING = 20
MAX_PROMPTS = 50
MAX_RESULTS = 40
# Cards conduit_show puts on a call's screen: how long a phone may still pick
# one up, how many are kept, and how many Hermes may show an hour.
CARD_TTL_S = 10 * 60
MAX_CARDS = 20
CARDS_PER_HOUR = 60
MAX_CARD_TITLE_CHARS = 80
MAX_CARD_MARKDOWN_CHARS = 8000
# What a phone that shows cards says it can do, and how recently it must have
# exchanged for Hermes to count on it (a phone in a voice conversation
# exchanges at least every reply).
SHOW_FEATURE = "show-cards"
SHOW_DEVICE_RECENT_S = 6 * 3600
# What a Conduit that draws cards in chats says. Cards a feature names
# (info-cards…) stay in a chat's history, which any of the user's Conduits may
# open, so they need every Conduit that draws cards and exchanged within this
# long to say it draws them.
CHAT_CARDS_FEATURE = "chat-cards"
CARD_DEVICE_RECENT_S = 30 * 24 * 3600
# A feature every Conduit must say (board-cards, room-boards…) counts only the
# Conduits used this recently, so an old install left on a drawer iPad doesn't
# hold back boards on the phone in use (Eric, 2026-11-04: three days).
FEATURE_DEVICE_RECENT_S = 3 * 24 * 3600
# How often an unchanged phone's last-seen time is refreshed.
SEEN_REFRESH_S = 60
DEFAULT_TTL_MINUTES = 30
MAX_TTL_MINUTES = 24 * 60
# Answered, expired and cancelled prompts are kept a week so the next chat can
# still tell what happened.
FINISHED_TTL_S = 7 * 24 * 3600
# Prompts Hermes may show per hour, as settings changes. Advisory: the
# dashboard's auth and the route's own limiter are the boundary.
PER_HOUR = 20
HOUR_S = 3600
# A device not seen for this long is forgotten.
DEVICE_TTL_S = 60 * 24 * 3600

_INSTALLATION = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
_PROMPT_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
# A Hermes session key, kept whole: one with a control character or over this
# many UTF-8 bytes is dropped, never cut. The same rule as the plugin's
# events.session_key; this module imports nothing from the plugin package.
SESSION_KEY_MAX_BYTES = 512
_SESSION_KEY_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# What the phone needs to show a prompt; the rest stays on this host.
_PUBLIC = ("id", "title", "preview", "action_label", "spoken_yes", "session_id", "created_at", "expires_at")

_thread_lock = threading.Lock()


_BUILD = re.compile(r"\s*(\d+(?:\.\d+){0,3})")


def _build(version: Any) -> tuple[int, ...] | None:
    """A Conduit's app version as numbers to compare ("2.4.0" -> (2, 4, 0)),
    trailing zeros dropped so 2.4 and 2.4.0 match; None when it has none."""
    match = _BUILD.match(version) if isinstance(version, str) else None
    if not match:
        return None
    parts = [int(part) for part in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


class PresentError(ValueError):
    """A prompt this store won't keep; ``code`` is a short machine word."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class PresentStore:
    def __init__(self, home: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    # --- The phone's side ----------------------------------------------------

    def exchange(self, body: Any) -> dict[str, Any]:
        """A phone's exchange: what the user answered, then the prompts still
        waiting. Answers for prompts already answered, expired or unknown are
        ignored: the first answer wins."""
        if not isinstance(body, dict):
            raise PresentError("invalid", "Expected a JSON object")
        installation = body.get("installation_id")
        if not isinstance(installation, str) or not _INSTALLATION.match(installation):
            raise PresentError("invalid", "installation_id must be a plain id")
        results = body.get("results", [])
        if results is None:
            results = []
        if not isinstance(results, list) or len(results) > MAX_RESULTS:
            raise PresentError("invalid", "results must be a short list")
        with self._locked() as state:
            now = self.clock()
            device = {
                "name": _line(body.get("device"), MAX_DEVICE_NAME_CHARS) or "Conduit",
                "app_version": _line(body.get("app_version"), 40),
                "features": _features(body.get("features")),
                "seen_at": now,
            }
            # A phone polls often: an unchanged device is only re-stamped once
            # a minute, so a quiet exchange doesn't rewrite the file.
            known = state["devices"].get(installation)
            if (isinstance(known, dict) and known.get("name") == device["name"]
                    and known.get("app_version") == device["app_version"]
                    and known.get("features", []) == device["features"]
                    and isinstance(known.get("seen_at"), (int, float))
                    and 0 <= now - known["seen_at"] < SEEN_REFRESH_S):
                device["seen_at"] = known["seen_at"]
            state["devices"][installation] = device
            _trim_devices(state)
            for result in results:
                _take_result(state, installation, device["features"], result, now)
            # The newest, within a cap only a hand-edited store can exceed.
            shown = [prompt for prompt in state["prompts"] if prompt["status"] == "waiting"
                     and (not prompt.get("maps") or NAVIGATE_FEATURE in device["features"])
                     and (not prompt.get("room") or ROOM_ASK_FEATURE in device["features"])
                     and (not prompt.get("room", {}).get("work") or ROOM_WORK_FEATURE in device["features"])
                     and (not prompt.get("link") or LINK_ASK_FEATURE in device["features"])
                     and (not prompt.get("pc") or _pc_feature(prompt) in device["features"])]
            # Each the newest within its own cap: a room's or a Link's asks never push the owner's own prompts off
            # the phone.
            kept = {prompt["id"] for prompt in [prompt for prompt in shown if not _elsewhere(prompt)][-MAX_WAITING:]
                    + [prompt for prompt in shown if _elsewhere(prompt)][-MAX_ROOM_ASKS_SHOWN:]}
            waiting = [_public(prompt) for prompt in shown if prompt["id"] in kept]
            # Expired cards leave the file; the rest go only to a phone that
            # shows them.
            state["cards"] = [card for card in state["cards"] if now < card["expires_at"]]
            cards = ([_for_device(card, device["features"]) for card in state["cards"]]
                     if SHOW_FEATURE in device["features"] else [])
        # Only a host with cards to show says so.
        return {"prompts": waiting, **({"cards": cards} if cards else {})}

    # --- Hermes' side --------------------------------------------------------

    def has_device(self) -> bool:
        """Whether a Conduit that shows prompts has exchanged with this
        profile."""
        return bool(self._load()["devices"])

    def used_recently(self) -> bool:
        """Whether any Conduit, the desktop app included, exchanged with this
        profile in the last CARD_DEVICE_RECENT_S: a profile one stopped using
        drops the tools only Conduit acts on (conduit_here.available)."""
        now = self.clock()
        return any(0 <= now - device["seen_at"] < CARD_DEVICE_RECENT_S for device in self._load()["devices"].values())

    def can_show(self) -> bool:
        """Whether a Conduit that shows cards exchanged with this profile
        recently."""
        return _shows_cards(self._load(), self.clock())

    def has_feature(self, feature: str) -> bool:
        """Whether a Conduit that exchanged with this profile recently says
        it can do ``feature`` (like "maps-navigate")."""
        now = self.clock()
        return any(feature in device.get("features", []) and now - device["seen_at"] < CARD_DEVICE_RECENT_S
                   for device in self._load()["devices"].values())

    def has_feature_everywhere(self, feature: str) -> bool:
        """Whether every Conduit that draws cards (on a call or in chats),
        exchanged with this profile in the last FEATURE_DEVICE_RECENT_S and
        runs the newest Conduit among them says it can do ``feature``; False
        when there's none. An older build shows less until it updates, and
        never holds a card back from the one in use (Eric, 2026-11-09: a
        2.3.0 iPad kept review cards off the 2.4.0 phone)."""
        now = self.clock()
        drawing = [device for device in self._load()["devices"].values()
                   if {SHOW_FEATURE, CHAT_CARDS_FEATURE} & set(device["features"])
                   and now - device["seen_at"] < FEATURE_DEVICE_RECENT_S]
        builds = [_build(device.get("app_version")) for device in drawing]
        newest = max((build for build in builds if build is not None), default=None)
        if newest is not None:
            drawing = [device for device, build in zip(drawing, builds) if build == newest]
        return bool(drawing) and all(feature in device["features"] for device in drawing)

    def confirm(self, title: Any, preview: Any, action_label: Any = None, *, spoken_yes: Any = None,
                session_id: Any = None, ttl_minutes: Any = None, maps: Any = None) -> dict[str, Any]:
        """Keeps a confirm prompt for the phone. Raises PresentError when it
        won't."""
        return self._keep(title, preview, action_label, spoken_yes=spoken_yes, session_id=session_id,
                          ttl_minutes=ttl_minutes, maps=maps)[0]

    def _keep(self, title: Any, preview: Any, action_label: Any = None, *, spoken_yes: Any = None,
              session_id: Any = None, ttl_minutes: Any = None, maps: Any = None,
              room: dict[str, str] | None = None, link: dict[str, Any] | None = None,
              pc: dict[str, str] | None = None) -> tuple[dict[str, Any], bool]:
        """A prompt kept for the phone, and whether it's new: a room's ask
        whose question is still waiting in that room is returned instead.
        Everything is checked and kept under one lock."""
        clean_title = _line(title, MAX_TITLE_CHARS + 1)
        if not clean_title:
            raise PresentError("no_title", "Give a short title, like \"Send to Mei?\".")
        if len(clean_title) > MAX_TITLE_CHARS:
            raise PresentError("too_long", f"title is at most {MAX_TITLE_CHARS} characters.")
        clean_preview = _text(preview, MAX_PREVIEW_CHARS + 1)
        if not clean_preview:
            raise PresentError("no_preview", "Give a preview of exactly what will happen (Markdown).")
        if len(clean_preview) > MAX_PREVIEW_CHARS:
            raise PresentError("too_long", f"preview is at most {MAX_PREVIEW_CHARS} characters.")
        label = _line(action_label, MAX_ACTION_LABEL_CHARS + 1) if action_label is not None else "Confirm"
        if not label:
            raise PresentError("invalid", "action_label is a short button label, like \"Send\".")
        if len(label) > MAX_ACTION_LABEL_CHARS:
            raise PresentError("too_long", f"action_label is at most {MAX_ACTION_LABEL_CHARS} characters.")
        phrases = _spoken_yes(spoken_yes)
        if ttl_minutes is None:
            ttl_minutes = DEFAULT_TTL_MINUTES
        if isinstance(ttl_minutes, bool) or not isinstance(ttl_minutes, (int, float)) \
                or not 1 <= ttl_minutes <= MAX_TTL_MINUTES:
            raise PresentError("invalid", f"ttl_minutes is 1 to {MAX_TTL_MINUTES}.")
        session = _session_key(session_id)
        navigate = None
        if maps is not None:
            navigate = _maps(maps)
            if navigate is None:
                raise PresentError("invalid", "maps is {to, mode} with a place and a travel mode.")
        with self._locked() as state:
            now = self.clock()
            if room is not None:
                same = _room_waiting(state, room["id"], clean_title, clean_preview, work=bool(room.get("work")))
                if same is not None:
                    return _shown(same), False
                feature = ROOM_WORK_FEATURE if room.get("work") else ROOM_ASK_FEATURE
                if not any(feature in device.get("features", []) and now - device["seen_at"]
                           < CARD_DEVICE_RECENT_S for device in state["devices"].values()):
                    raise PresentError("no_device", "No Conduit that shows a room's asks has connected to this "
                                                    "Hermes profile recently.")
                if len(_room_waiting(state, room["id"])) >= MAX_ROOM_ASKS_WAITING:
                    raise PresentError("too_many", f"{MAX_ROOM_ASKS_WAITING} asks from this room are still waiting.")
                # No more than the phone shows, so every ask kept is one the owner sees.
                if sum(prompt["status"] == "waiting" and _elsewhere(prompt) for prompt in state["prompts"]) \
                        >= MAX_ROOM_ASKS_SHOWN:
                    raise PresentError("too_many", f"{MAX_ROOM_ASKS_SHOWN} asks from rooms are still waiting.")
                # A room's own budget, apart from the owner's own prompts: its agent is steered by other people.
                recent = [at for at in state["room_asked"].get(room["id"], []) if now - at < HOUR_S]
                if len(recent) >= ROOM_ASKS_PER_HOUR:
                    raise PresentError("rate_limited", f"This room asked {ROOM_ASKS_PER_HOUR} times this hour.")
                if sum(now - at < HOUR_S for times in state["room_asked"].values() for at in times) \
                        >= ROOM_ASKS_ALL_PER_HOUR:
                    raise PresentError("rate_limited", f"Rooms asked {ROOM_ASKS_ALL_PER_HOUR} times this hour.")
            elif link is not None:
                if not any(LINK_ASK_FEATURE in device.get("features", []) and now - device["seen_at"]
                           < CARD_DEVICE_RECENT_S for device in state["devices"].values()):
                    raise PresentError("no_device", "No Conduit that shows a Link's asks has connected to this "
                                                    "Hermes profile recently.")
                if sum(prompt["status"] == "waiting" and _elsewhere(prompt) for prompt in state["prompts"]) \
                        >= MAX_ROOM_ASKS_SHOWN:
                    raise PresentError("too_many", f"{MAX_ROOM_ASKS_SHOWN} asks are still waiting.")
            elif not state["devices"]:
                raise PresentError("no_device", "No Conduit that shows confirm prompts has connected to this "
                                                "Hermes profile yet.")
            elif pc is not None:
                feature = RUN_ASK_FEATURE if pc.get("kind") == "run" else PC_ASK_FEATURE
                if not any(feature in device.get("features", []) and now - device["seen_at"]
                           < CARD_DEVICE_RECENT_S for device in state["devices"].values()):
                    raise PresentError("no_device", "No Conduit that shows a computer's asks has connected to this "
                                                    "Hermes profile recently.")
                # Its own cap, with a room's asks: a chat asks once and waits for the answer.
                if sum(prompt["status"] == "waiting" and _elsewhere(prompt) for prompt in state["prompts"]) \
                        >= MAX_ROOM_ASKS_SHOWN:
                    raise PresentError("too_many", f"{MAX_ROOM_ASKS_SHOWN} asks are still waiting.")
            else:
                recent = [at for at in state["asked"] if now - at < HOUR_S]
                if len(recent) >= PER_HOUR:
                    raise PresentError("rate_limited", "Too many confirm prompts this hour. Ask the user in chat "
                                                       "instead.")
            # A room's asks have their own caps, so they never crowd out the owner's own prompts.
            if room is None and link is None and pc is None and sum(prompt["status"] == "waiting" and not _elsewhere(prompt)
                                                     for prompt in state["prompts"]) >= MAX_WAITING:
                raise PresentError("too_many", "Too many prompts are still waiting. Cancel ones you no longer need.")
            created = int(now)
            prompt = {
                "id": secrets.token_urlsafe(12), "title": clean_title, "preview": clean_preview,
                "action_label": label, "spoken_yes": phrases, "session_id": session,
                "created_at": created, "expires_at": created + int(ttl_minutes * 60),
                "status": "waiting", "reported": False,
            }
            if navigate is not None:
                prompt["maps"] = navigate
            if room is not None:
                prompt["room"] = room
            if link is not None:
                prompt["link"] = link
            if pc is not None:
                prompt["pc"] = pc
            state["prompts"].append(prompt)
            _trim_prompts(state)
            if room is not None:
                state["room_asked"][room["id"]] = (recent + [now])[-ROOM_ASKS_PER_HOUR:]
            elif link is None and pc is None:
                state["asked"] = (recent + [now])[-PER_HOUR:]
            return _shown(prompt), True

    def ask_room(self, question: Any, share: Any, *, room_id: Any, room_name: Any, session_id: Any
                 ) -> tuple[dict[str, Any], bool]:
        """Keeps a room's ask (room_asks) for a Conduit that shows them: the
        question as its title, what would be shared as its preview. Asks are
        the room's (one profile has one agent in a room), so the same
        question still waiting in the room, whichever of its sessions asked,
        is returned instead of a new one; the bool says whether it's new.
        Raises PresentError when it won't."""
        room = _room({"id": room_id, "name": room_name})
        if room is None or not _session_key(session_id):
            # A room's ask without a session it can keep would be dropped on the next read.
            raise PresentError("invalid", "A room's ask needs the room and its session.")
        return self._keep(question, share, "Share", spoken_yes=["share it"], session_id=session_id,
                          ttl_minutes=ROOM_ASK_TTL_MINUTES, room=room)

    def ask_room_work(self, title: Any, instructions: Any, *, room_id: Any, room_name: Any, session_id: Any,
                      send: bool = False) -> tuple[dict[str, Any], bool]:
        """Keeps a room's work ask (work_tool) for a Conduit that shows them:
        what would start (or, with send, what running work is sent) as its
        title, the instructions as its preview. The same one still waiting in
        the room is returned instead; the bool says whether it's new. Raises
        PresentError when it won't."""
        room = _room({"id": room_id, "name": room_name, "work": True})
        if room is None or not _session_key(session_id):
            raise PresentError("invalid", "A room's work ask needs the room and its session.")
        label, spoken = ("Send", ["send it"]) if send else ("Start", ["start it"])
        return self._keep(title, instructions, label, spoken_yes=spoken, session_id=session_id,
                          ttl_minutes=ROOM_ASK_TTL_MINUTES, room=room)

    def withdraw_room_work(self, prompt_id: Any) -> None:
        """Takes back a room's work ask still waiting (work_tool couldn't keep
        what a yes would do), so the phone never offers it."""
        with self._locked() as state:
            prompt = _find(state, prompt_id)
            if prompt is not None and prompt.get("room", {}).get("work") and prompt["status"] == "waiting":
                prompt.update(status="cancelled", finished_at=int(self.clock()), reported=True)

    def ask_link(self, title: Any, preview: Any, *, link: Any, ttl_minutes: Any = ROOM_ASK_TTL_MINUTES
                 ) -> dict[str, Any]:
        """Keeps a Link's ask (link_asks) for a Conduit that shows them: what's asked as its title, what would be
        shared (or the question) as its preview. Raises PresentError when it won't. Its Share answers only when
        ``link.share``: Conduit shows it only then, and a question's is refused (_take_result)."""
        kept = _link(link)
        if kept is None:
            raise PresentError("invalid", "A Link's ask needs the Link.")
        spoken = ["share it"] if kept["share"] else None
        return self._keep(title, preview, "Share", spoken_yes=spoken, ttl_minutes=ttl_minutes, link=kept)[0]

    def link_ask(self, prompt_id: Any) -> dict[str, Any] | None:
        """One of the Links' asks as it stands, with what the owner wrote (``edit_text``)."""
        with self._locked() as state:
            prompt = _find(state, prompt_id)
            if prompt is None or not prompt.get("link"):
                return None
            return {**_shown(prompt), "preview": prompt["preview"], "link": prompt["link"]}

    def settle_link(self, prompt_id: Any, outcome: str, edit_text: str = "") -> bool:
        """The owner answered a Link's ask elsewhere (the CLI): its prompt leaves the phone, answered that way.
        False only when it was answered already (on the phone)."""
        if outcome not in OUTCOMES:
            raise PresentError("invalid", "outcome is confirmed, declined or edit")
        with self._locked() as state:
            prompt = _find(state, prompt_id)
            if prompt is None or not prompt.get("link"):
                return True
            if prompt["status"] != "waiting":
                return False
            prompt.update(status=outcome, via="tap", finished_at=int(self.clock()), reported=True)
            if outcome == "edit" and edit_text:
                prompt["edit_text"] = _text(edit_text, MAX_EDIT_TEXT_CHARS)
            return True

    def ask_pc(self, title: Any, preview: Any, *, pc: Any) -> dict[str, Any]:
        """Keeps a computer's ask (pc_control_tool) for a Conduit that shows them: whether the chat may control the
        computer as its title, which chat and what it can do as its preview. Raises PresentError when it won't (no
        such Conduit connected recently)."""
        kept = _pc(pc)
        if kept is None:
            raise PresentError("invalid", "A computer's ask needs the computer and the request.")
        return self._keep(title, preview, "Allow", spoken_yes=["allow it"], ttl_minutes=PC_ASK_TTL_MINUTES,
                          pc=kept)[0]

    def ask_run(self, title: Any, preview: Any, *, pc: Any, session_id: Any) -> dict[str, Any]:
        """Keeps Run on this computer's ask (``POST /pc/asks``) for a Conduit that shows them: whether the bot may
        work on the computer as its title, what it asks to run as its preview. Raises PresentError when it won't."""
        kept = _pc({**pc, "kind": "run"} if isinstance(pc, dict) else pc)
        if kept is None:
            raise PresentError("invalid", "A computer's ask needs the computer and the request.")
        return self._keep(title, preview, "Allow", spoken_yes=["allow it"], session_id=session_id,
                          ttl_minutes=RUN_ASK_TTL_MINUTES, pc=kept)[0]

    def pc_ask(self, prompt_id: Any, computer: str = "") -> dict[str, Any] | None:
        """A computer's ask as it stands, with its computer and request (``pc``). With ``computer``, only that
        computer's (``_find_pc``). Only reads, and one that can't be read raises rather than reading as no ask
        (as room_ask), so the computer's dialog keeps following it."""
        prompt = _find_pc(self._load(for_write=True), prompt_id, computer)
        if prompt is None:
            return None
        return {**_shown(prompt), "pc": prompt["pc"], **({"scope": prompt["scope"]} if prompt.get("scope") else {})}

    def settle_pc(self, prompt_id: Any, allowed: bool, computer: str = "", once: bool = False) -> str:
        """The computer answered its own ask (its dialog): the first answer counts. The status after:
        ``confirmed`` or ``declined`` (whoever answered first), ``expired`` or ``cancelled``, or ``gone``. With
        ``computer``, only that computer's ask (``_find_pc``). ``once``: Run on this computer's Allow Once."""
        with self._locked() as state:
            prompt = _find_pc(state, prompt_id, computer)
            if prompt is None:
                return "gone"
            if prompt["status"] == "waiting":
                # Answered on the computer, not tapped on a phone (hermes-conduit#3424).
                prompt.update(status="confirmed" if allowed else "declined", via=PC_VIA,
                              finished_at=int(self.clock()), reported=True)
                if allowed and once and prompt["pc"].get("kind") == "run":
                    prompt["scope"] = "once"
            return _pc_status(prompt)

    def run_ask_for(self, call: Any, session_id: Any = None) -> bool:
        """Whether Conduit for desktop kept a copy of its ask for this tool call (device_asks): the phone got an
        ask it can answer, so the plain notice stays quiet."""
        if not isinstance(call, str) or not call:
            return False
        # Only a copy still waiting: an old one for a reused id never quiets a new ask's notice.
        return any(prompt.get("pc", {}).get("call") == call and prompt["status"] == "waiting"
                   and (not session_id or prompt.get("session_id") == session_id)
                   for prompt in self._load()["prompts"])

    def withdraw_pc(self, prompt_id: Any, computer: str = "") -> str:
        """The chat's action was answered or given up on: its ask leaves every Conduit. With ``computer``, only
        that computer's ask (``_find_pc``). The status after."""
        with self._locked() as state:
            prompt = _find_pc(state, prompt_id, computer)
            if prompt is None:
                return "gone"
            if prompt["status"] == "waiting":
                prompt.update(status="cancelled", finished_at=int(self.clock()))
            prompt["reported"] = True
            return _pc_status(prompt)

    def room_answers(self, room_id: Any, work: bool = False) -> list[dict[str, Any]]:
        """The answered (or expired) asks of a room its agent hasn't heard
        yet (``mark_heard``), oldest first, each with its question (``title``)
        and what it would share (``preview``). By room, not session: a
        compacted room session's continuation hears them too."""
        if not isinstance(room_id, str) or not room_id:
            return []
        with self._locked() as state:
            found = [prompt for prompt in state["prompts"] if prompt.get("room", {}).get("id") == room_id
                     and bool(prompt["room"].get("work")) == work
                     and prompt["status"] != "waiting" and not prompt["reported"]]
            return [{**_shown(prompt), "preview": prompt["preview"]} for prompt in found]

    def mark_heard(self, prompt_ids: Any) -> None:
        """Marks a room's answered asks heard (its turn read them), or a Link's sent back."""
        ids = {prompt_id for prompt_id in prompt_ids if isinstance(prompt_id, str)} if isinstance(
            prompt_ids, (list, tuple, set)) else set()
        if not ids:
            return
        with self._locked() as state:
            for prompt in state["prompts"]:
                if prompt["id"] in ids and _elsewhere(prompt) and prompt["status"] != "waiting":
                    prompt["reported"] = True

    def room_ask(self, prompt_id: Any) -> dict[str, Any] | None:
        """One of a room's asks as it stands. An answer stays unheard until
        the turn the tool gave it to replies (``mark_heard``). Only reads:
        no lock, since a save replaces the file whole (issue 608), and one
        that can't be read raises rather than reading as no ask."""
        prompt = _find(self._load(for_write=True), prompt_id)
        if prompt is None or not prompt.get("room"):
            return None
        return {**_shown(prompt), "preview": prompt["preview"]}

    def show(self, title: Any, markdown: Any, *, session_id: Any = None, cards: Any = None,
             markdown_is_fallback: bool = False, layout: str | None = None) -> dict[str, Any]:
        """Keeps a card for the screen of the user's voice call. ``cards``
        are rich cards, already normalized; ``markdown`` is what shows where
        they can't be drawn (``markdown_is_fallback``: only there, it's the
        cards' own text). ``layout`` "tabs" shows the cards one at a time.
        Raises PresentError when it won't."""
        clean_title = _line(title, MAX_CARD_TITLE_CHARS + 1)
        if not clean_title:
            raise PresentError("no_title", "Give a short title, a few words.")
        if len(clean_title) > MAX_CARD_TITLE_CHARS:
            raise PresentError("too_long", f"title is at most {MAX_CARD_TITLE_CHARS} characters.")
        body = _text(markdown, MAX_CARD_MARKDOWN_CHARS + 1)
        if not body:
            raise PresentError("no_markdown", "Give what to show, as Markdown.")
        if len(body) > MAX_CARD_MARKDOWN_CHARS:
            raise PresentError("too_long", f"markdown is at most {MAX_CARD_MARKDOWN_CHARS} characters.")
        schema = _card_schema()
        rich = schema.normalize_cards(cards) if schema else []
        with self._locked() as state:
            now = self.clock()
            if not _shows_cards(state, now):
                raise PresentError("no_device", "No Conduit that shows cards has connected to this Hermes profile "
                                                "yet.")
            recent = [at for at in state["shown"] if now - at < HOUR_S]
            if len(recent) >= CARDS_PER_HOUR:
                raise PresentError("rate_limited", "Too many cards this hour. Say it instead.")
            created = int(now)
            card = {"id": secrets.token_urlsafe(12), "title": clean_title, "markdown": body,
                    "session_id": _session_key(session_id), "created_at": created, "expires_at": created + CARD_TTL_S}
            if rich:
                card["cards"] = rich
                if markdown_is_fallback:
                    card["fallback"] = True
                if layout == "tabs" and len(rich) > 1:
                    card["layout"] = "tabs"
            # A card with a live name replaces the conversation's earlier
            # card of that name; the cards shown beside it stay.
            live = {item["live"] for item in rich if "live" in item}
            if live:
                state["cards"] = [kept for kept in (_without_live(old, live, card["session_id"], schema)
                                                    for old in state["cards"]) if kept is not None]
            state["cards"] = (state["cards"] + [card])[-MAX_CARDS:]
            state["shown"] = (recent + [now])[-CARDS_PER_HOUR:]
            return dict(card)

    def get(self, prompt_id: Any) -> dict[str, Any] | None:
        """One prompt as it stands, without marking it reported (for polling)."""
        prompt = _find(self._load(), prompt_id)
        return _shown(prompt) if prompt else None

    def pushed(self, prompt_id: Any) -> dict[str, str] | None:
        """What a waiting prompt's notification shows so it can be answered there (client.enqueue): its title and
        preview. None for one its notification can't answer: a Go (Conduit opens Maps), and a room's, a Link's or a
        computer's ask, whose panels offer more than yes and no."""
        prompt = _find(self._load(), prompt_id)
        if prompt is None or prompt["status"] != "waiting" or prompt.get("maps") or _elsewhere(prompt):
            return None
        return {"title": prompt["title"], "preview": prompt["preview"]}

    def answer_pushed(self, body: Any) -> str:
        """Approve or Reject on a prompt's notification (hermes-conduit issue 5409): "answered", or "not_waiting"
        when it was answered otherwise, ran out or was taken back. A prompt never changes under its id, so the id
        the sealed push carried names exactly what it showed. The same answer again (its reply was lost) counts."""
        if not isinstance(body, dict):
            raise PresentError("invalid", "Expected a JSON object")
        installation, prompt_id, outcome = (body.get(key) for key in ("installation_id", "id", "outcome"))
        if not isinstance(installation, str) or not _INSTALLATION.match(installation):
            raise PresentError("invalid", "installation_id must be a plain id")
        if not isinstance(prompt_id, str) or not _PROMPT_ID.match(prompt_id):
            raise PresentError("invalid", "id must be a prompt's id")
        if outcome not in ("confirmed", "declined"):
            raise PresentError("invalid", "outcome is confirmed or declined")
        with self._locked() as state:
            prompt = _find(state, prompt_id)
            if prompt is None or prompt.get("maps") or _elsewhere(prompt):
                return "not_waiting"
            if prompt["status"] == "waiting":
                _take_result(state, installation, [], {"id": prompt_id, "outcome": outcome, "via": "tap"}, self.clock())
            same = prompt["status"] == outcome and prompt.get("device") == installation
            return "answered" if same else "not_waiting"

    def status(self, prompt_id: Any = None) -> list[dict[str, Any]]:
        """One prompt (any state) or, without an id, the waiting prompts and
        every outcome the agent hasn't seen. Outcomes returned are marked
        reported."""
        with self._locked() as state:
            # A room's asks are its agent's (room_asks), a Link's its owner's (link_asks), never a private chat's.
            if prompt_id is not None:
                prompt = _find(state, prompt_id)
                found = [prompt] if prompt and not _elsewhere(prompt) else []
            else:
                found = [prompt for prompt in state["prompts"] if not _elsewhere(prompt)
                         and (prompt["status"] == "waiting" or not prompt["reported"])]
            shown = [_shown(prompt) for prompt in found]
            for prompt in found:
                if prompt["status"] != "waiting":
                    prompt["reported"] = True
            return shown

    def unreported_outcomes(self) -> list[dict[str, Any]]:
        """Outcomes the agent hasn't seen yet, oldest first, marked seen."""
        with self._locked() as state:
            found = [prompt for prompt in state["prompts"] if prompt["status"] != "waiting" and not prompt["reported"]
                     and not _elsewhere(prompt)]
            for prompt in found:
                prompt["reported"] = True
            return [_shown(prompt) for prompt in found]

    def cancel(self, prompt_id: Any) -> dict[str, Any] | None:
        """Takes back a waiting prompt; the prompt as it stands after (an
        answered one keeps its answer), or None when there's no such prompt."""
        with self._locked() as state:
            prompt = _find(state, prompt_id)
            if prompt is None or _elsewhere(prompt):
                return None
            if prompt["status"] == "waiting":
                prompt.update(status="cancelled", finished_at=int(self.clock()))
            prompt["reported"] = True
            return _shown(prompt)

    # --- Storage -------------------------------------------------------------

    def _load(self, *, for_write: bool = False) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            raw = None
        except OSError:
            # Unreadable for now (not missing, not corrupt): a write would
            # replace the prompts it couldn't read, so it fails instead.
            if for_write:
                raise
            raw = None
        return _normalized(raw, self.clock())

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        """Load, let the caller change, then save: all under the file lock."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _thread_lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            state = self._load(for_write=True)
            before = _encoded(state)
            yield state
            after = _encoded(state)
            if after != before or not self.path.exists():
                self._save(after)

    def _save(self, encoded: str) -> None:
        # A fresh, unguessable file (mkstemp opens it O_EXCL, mode 0600).
        descriptor, name = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent)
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
        if os.name == "posix":
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)


# --- Helpers ---------------------------------------------------------------------


def _encoded(state: dict[str, Any]) -> str:
    return json.dumps(state, separators=(",", ":"), ensure_ascii=False) + "\n"


def _session_key(value: Any) -> str:
    """``value`` unchanged when it is a session key, else "" (events.session_key)."""
    if not isinstance(value, str) or not value or _SESSION_KEY_CONTROL.search(value):
        return ""
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate
        return ""
    return value if size <= SESSION_KEY_MAX_BYTES else ""


def _line(value: Any, limit: int) -> str:
    """One line of printable text, trimmed; empty when ``value`` isn't text."""
    if not isinstance(value, str):
        return ""
    # Line breaks, tabs and other controls become spaces, not glue.
    text = " ".join("".join(char if char.isprintable() else " " for char in value).split())
    return text[:limit]


def _text(value: Any, limit: int) -> str:
    """Multi-line printable text (Markdown keeps its line breaks), trimmed."""
    if not isinstance(value, str):
        return ""
    lines = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept = ["".join(char if char.isprintable() else " " for char in line).rstrip() for line in lines]
    return "\n".join(kept).strip("\n").strip()[:limit]


def first_line(preview: str) -> str:
    """The preview's first non-empty line, trimmed: the wake's body."""
    return next((line.strip() for line in preview.split("\n") if line.strip()), "")


def _spoken_yes(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_SPOKEN_YES:
        raise PresentError("invalid", f"spoken_yes is a list of up to {MAX_SPOKEN_YES} short phrases.")
    phrases: list[str] = []
    for item in value:
        phrase = _line(item, MAX_SPOKEN_YES_CHARS + 1)
        if not phrase or len(phrase) > MAX_SPOKEN_YES_CHARS:
            raise PresentError("invalid", f"Each spoken_yes phrase is short text (up to {MAX_SPOKEN_YES_CHARS} "
                                          "characters), like \"send it\".")
        if phrase.casefold() not in (kept.casefold() for kept in phrases):
            phrases.append(phrase)
    return phrases


def _find(state: dict[str, Any], prompt_id: Any) -> dict[str, Any] | None:
    if not isinstance(prompt_id, str):
        return None
    return next((prompt for prompt in state["prompts"] if prompt["id"] == prompt_id), None)


def _find_pc(state: dict[str, Any], ask: Any, computer: str = "") -> dict[str, Any] | None:
    """A computer's ask by its id; with ``computer``, only that computer's. Run on this computer's ask is also
    known to its computer by the request it sent: one that never heard the id (the reply was lost) still follows,
    answers and takes back the phone's copy (hermes-conduit-desktop#2522)."""
    asks = [prompt for prompt in state["prompts"]
            if prompt.get("pc") and (not computer or prompt["pc"]["computer"] == computer)]
    found = next((prompt for prompt in asks if prompt["id"] == ask), None)
    if found is None and computer:
        found = next((prompt for prompt in reversed(asks)
                      if prompt["pc"].get("kind") == "run" and prompt["pc"]["request"] == ask), None)
    return found


def _public(prompt: dict[str, Any]) -> dict[str, Any]:
    """A waiting prompt as the phone shows it."""
    public = {key: prompt[key] for key in _PUBLIC}
    if prompt.get("maps"):
        public["maps"] = prompt["maps"]
    if prompt.get("room"):
        public["room"] = prompt["room"]
    if prompt.get("link"):
        public["link"] = prompt["link"]
    if prompt.get("pc"):
        public["pc"] = {key: prompt["pc"][key] for key in ("computer", "name", "bot", "kind") if key in prompt["pc"]}
    return public


def _room_waiting(state: dict[str, Any], room_id: str, title: str | None = None, preview: str | None = None,
                  work: bool = False) -> Any:
    """A room's waiting asks, or the one asking ``title`` (case-folded) to share exactly ``preview`` (to start
    exactly ``preview``, for a ``work`` ask), or None: a yes covers only what the owner saw."""
    waiting = [prompt for prompt in state["prompts"] if prompt.get("room", {}).get("id") == room_id
               and prompt["status"] == "waiting"]
    if title is None:
        return waiting
    return next((prompt for prompt in waiting if prompt["title"].casefold() == title.casefold()
                 and prompt["preview"] == preview and bool(prompt["room"].get("work")) == work), None)


def _room(value: Any) -> dict[str, str] | None:
    """A room's ask's room: its id and name, on one line each."""
    if not isinstance(value, dict) or not isinstance(value.get("id"), str):
        return None
    room_id = value["id"].strip()
    if not room_id or len(room_id) > MAX_ROOM_ID_CHARS or _SESSION_KEY_CONTROL.search(room_id):
        return None
    room = {"id": room_id, "name": _line(value.get("name"), MAX_ROOM_NAME_CHARS) or "a room"}
    if value.get("work") is True:
        room["work"] = True  # a work ask (ask_room_work), never a share
    return room


def _link(value: Any) -> dict[str, Any] | None:
    """A Link's ask's Link: its id, name and whether there's an answer to share."""
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not isinstance(value.get("share"), bool):
        return None
    link_id = value["id"].strip()
    if not link_id or len(link_id) > MAX_LINK_ID_CHARS or _SESSION_KEY_CONTROL.search(link_id):
        return None
    return {"id": link_id, "name": _line(value.get("name"), MAX_ROOM_NAME_CHARS) or "Someone",
            "share": value["share"]}


def _elsewhere(prompt: dict[str, Any]) -> bool:
    """Whether a prompt is a room's, a Link's or a computer's ask, which never reaches a private chat."""
    return bool(prompt.get("room") or prompt.get("link") or prompt.get("pc"))


def _pc(value: Any) -> dict[str, str] | None:
    """A computer's ask's computer (its id and name), the bot asking and the request it holds up."""
    if not isinstance(value, dict):
        return None
    ids = []
    for key in ("computer", "request"):
        item = value.get(key)
        if not isinstance(item, str) or not item.strip() or len(item) > MAX_PC_ID_CHARS \
                or _SESSION_KEY_CONTROL.search(item):
            return None
        ids.append(item.strip())
    pc = {"computer": ids[0], "request": ids[1], "name": _line(value.get("name"), MAX_ROOM_NAME_CHARS) or "Computer",
          "bot": _line(value.get("bot"), MAX_ROOM_NAME_CHARS)}
    if value.get("kind") == "run":
        # Run on this computer's ask, and the tool call it holds up (device_asks reads it, so the plain notice
        # doesn't push beside it).
        pc["kind"] = "run"
        call = value.get("call")
        if isinstance(call, str) and call.strip() and len(call) <= MAX_PC_ID_CHARS * 2 \
                and not _SESSION_KEY_CONTROL.search(call):
            pc["call"] = call.strip()
    return pc


def _pc_feature(prompt: dict[str, Any]) -> str:
    """What a Conduit says it shows for this computer's ask: Run on this computer's or Control from Hermes'."""
    return RUN_ASK_FEATURE if prompt["pc"].get("kind") == "run" else PC_ASK_FEATURE


def _pc_status(prompt: dict[str, Any]) -> str:
    return prompt["status"] if prompt["status"] in ("waiting", "confirmed", "declined", "expired") else "cancelled"


def _maps(value: Any) -> dict[str, str] | None:
    """Where a navigate prompt goes, cleaned, or None when it's malformed."""
    if not isinstance(value, dict):
        return None
    to = _line(value.get("to"), MAX_MAPS_TO_CHARS + 1)
    mode = value.get("mode", "driving")
    if not to or len(to) > MAX_MAPS_TO_CHARS or mode not in MAPS_MODES:
        return None
    return {"to": to, "mode": mode}


def _features(value: Any) -> list[str]:
    """What a phone says it can do: short plain names, sorted."""
    if not isinstance(value, list):
        return []
    names = {_line(item, 40) for item in value[:MAX_FEATURES] if isinstance(item, str)}
    return sorted(name for name in names if name)


def _shown(prompt: dict[str, Any]) -> dict[str, Any]:
    """A prompt as the agent reads it."""
    shown = {key: prompt[key] for key in ("id", "title", "action_label", "status", "created_at", "expires_at")}
    for key in ("via", "edit_text", "device", "finished_at"):
        if prompt.get(key) not in (None, ""):
            shown[key] = prompt[key]
    return shown


def _take_result(state: dict[str, Any], installation: str, features: list[str], result: Any, now: float) -> None:
    """A phone's answer to a waiting prompt; anything else is ignored."""
    if not isinstance(result, dict):
        return
    prompt_id = result.get("id")
    outcome = result.get("outcome")
    via = result.get("via", "tap")
    if not isinstance(prompt_id, str) or not _PROMPT_ID.match(prompt_id) or outcome not in OUTCOMES \
            or via not in VIAS:
        return
    prompt = _find(state, prompt_id)
    if prompt is None or prompt["status"] != "waiting":
        return
    # A Go prompt is answered only by a Conduit that opens Maps (it's the only
    # one that gets it).
    if prompt.get("maps") and NAVIGATE_FEATURE not in features:
        return
    if prompt.get("room") and ROOM_ASK_FEATURE not in features:
        return
    if prompt.get("room", {}).get("work") and ROOM_WORK_FEATURE not in features:
        return
    if prompt.get("link") and LINK_ASK_FEATURE not in features:
        return
    if prompt.get("pc") and _pc_feature(prompt) not in features:
        return
    # Nothing to share on a question: only Say instead or Don't share.
    if prompt.get("link") and outcome == "confirmed" and not prompt["link"]["share"]:
        return
    # Conduit opens Maps by itself, and only as a yes to a Go prompt.
    if via == "auto" and (outcome != "confirmed" or not prompt.get("maps")):
        return
    if prompt.get("pc"):
        # Only Allow lets the chat in; anything else is a no. Nobody reads it as an outcome.
        prompt.update(status="confirmed" if outcome == "confirmed" else "declined", via=via, device=installation,
                      finished_at=int(now), reported=True)
        # Run on this computer's Allow Once lets in this one action; a plain Allow, the chat.
        if outcome == "confirmed" and prompt["pc"].get("kind") == "run" and result.get("scope") == "once":
            prompt["scope"] = "once"
        return
    prompt.update(status=outcome, via=via, device=installation, finished_at=int(now), reported=False)
    if outcome == "edit":
        edit_text = _text(result.get("edit_text"), MAX_EDIT_TEXT_CHARS)
        if edit_text:
            prompt["edit_text"] = edit_text


def _trim_devices(state: dict[str, Any]) -> None:
    devices = state["devices"]
    if len(devices) <= MAX_DEVICES:
        return
    for installation in sorted(devices, key=lambda item: devices[item]["seen_at"])[:len(devices) - MAX_DEVICES]:
        del devices[installation]


def _trim_prompts(state: dict[str, Any]) -> None:
    """Keeps the newest prompts; finished ones go first, those already reported before the rest, never a waiting
    one or a room's answer its agent hasn't heard (it lasts its week, as one of the newest unheard: _trim_unheard)."""
    _trim_unheard(state)
    prompts = state["prompts"]
    extra = len(prompts) - MAX_PROMPTS
    if extra <= 0:
        return
    done = [prompt for prompt in prompts if prompt["status"] != "waiting"
            and not (_elsewhere(prompt) and not prompt["reported"])]
    finished = [prompt["id"] for prompt in sorted(done, key=lambda prompt: not prompt["reported"])][:extra]
    state["prompts"] = [prompt for prompt in prompts if prompt["id"] not in finished]


def _trim_unheard(state: dict[str, Any]) -> None:
    """Keeps the newest MAX_ROOM_ANSWERS_KEPT answers a room's agent hasn't heard, and the newest
    MAX_ROOM_ANSWERS_KEPT_ALL across rooms."""
    # A computer's ask is read by its tool, never heard.
    unheard = sorted((prompt for prompt in state["prompts"] if _elsewhere(prompt) and not prompt.get("pc")
                      and prompt["status"] != "waiting" and not prompt["reported"]),
                     key=lambda prompt: prompt.get("finished_at", prompt["created_at"]), reverse=True)
    kept: dict[str, int] = {}
    dropped = set()
    for prompt in unheard:
        room_id = prompt["room"]["id"] if prompt.get("room") else f"link:{prompt['link']['id']}"
        if kept.get(room_id, 0) >= MAX_ROOM_ANSWERS_KEPT or sum(kept.values()) >= MAX_ROOM_ANSWERS_KEPT_ALL:
            dropped.add(prompt["id"])
        else:
            kept[room_id] = kept.get(room_id, 0) + 1
    if dropped:
        state["prompts"] = [prompt for prompt in state["prompts"] if prompt["id"] not in dropped]


def _prompt(raw: Any, now: float) -> dict[str, Any] | None:
    """A well-formed prompt from disk, expired when its time ran out, or None
    when it's malformed or too old to keep."""
    if not isinstance(raw, dict):
        return None
    prompt_id, status = raw.get("id"), raw.get("status")
    created, expires = raw.get("created_at"), raw.get("expires_at")
    if (not isinstance(prompt_id, str) or not _PROMPT_ID.match(prompt_id) or status not in STATES
            or not isinstance(raw.get("title"), str) or not isinstance(raw.get("preview"), str)
            or not isinstance(raw.get("action_label"), str)
            or not all(isinstance(value, int) and not isinstance(value, bool) for value in (created, expires))):
        return None
    spoken = raw.get("spoken_yes")
    prompt: dict[str, Any] = {
        # Cleaned again on the way out, as on the way in: the file is text
        # anyone with the account could edit.
        "id": prompt_id, "title": _line(raw["title"], MAX_TITLE_CHARS),
        "preview": _text(raw["preview"], MAX_PREVIEW_CHARS),
        "action_label": _line(raw["action_label"], MAX_ACTION_LABEL_CHARS) or "Confirm",
        "spoken_yes": [phrase for phrase in (_line(item, MAX_SPOKEN_YES_CHARS) for item in spoken) if phrase][
            :MAX_SPOKEN_YES] if isinstance(spoken, list) else [],
        "session_id": _session_key(raw.get("session_id")),
        "created_at": created, "expires_at": expires, "status": status, "reported": raw.get("reported") is True,
    }
    if raw.get("maps") is not None:
        navigate = _maps(raw.get("maps"))
        if navigate is not None:
            prompt["maps"] = navigate
    if raw.get("room") is not None:
        # One whose room can't be read is dropped, not kept as a plain prompt a private chat would hear.
        room = _room(raw["room"])
        if room is None or not prompt["session_id"]:
            return None
        prompt["room"] = room
    if raw.get("link") is not None:
        link = _link(raw["link"])
        if link is None:
            return None
        prompt["link"] = link
    if raw.get("pc") is not None:
        pc = _pc(raw["pc"])
        if pc is None:
            return None
        prompt["pc"] = pc
        if pc.get("kind") == "run" and raw.get("scope") == "once" and status == "confirmed":
            prompt["scope"] = "once"
    # A computer's own ask may be answered on the computer itself.
    if raw.get("via") in VIAS or (raw.get("via") == PC_VIA and "pc" in prompt):
        prompt["via"] = raw["via"]
    edit_text = _text(raw.get("edit_text"), MAX_EDIT_TEXT_CHARS)
    if edit_text:
        prompt["edit_text"] = edit_text
    device = raw.get("device")
    if isinstance(device, str) and _INSTALLATION.match(device):
        prompt["device"] = device
    finished = raw.get("finished_at")
    if isinstance(finished, int) and not isinstance(finished, bool):
        prompt["finished_at"] = finished
    if status == "waiting" and now >= expires:
        # Nobody answered in time: the agent learns it as a no.
        # A computer's ask is read by its tool, never heard as an outcome.
        prompt.update(status="expired", finished_at=expires, reported="pc" in prompt)
    if prompt["status"] != "waiting" and now - prompt.get("finished_at", expires) > FINISHED_TTL_S:
        return None
    return prompt


def _normalized(raw: Any, now: float) -> dict[str, Any]:
    """A well-formed state from whatever is on disk, with waiting prompts past
    their time expired and old entries dropped."""
    state: dict[str, Any] = {"version": VERSION, "devices": {}, "prompts": [], "asked": [], "room_asked": {},
                             "cards": [], "shown": []}
    if not isinstance(raw, dict):
        return state
    devices = raw.get("devices")
    for installation, device in devices.items() if isinstance(devices, dict) else ():
        if not isinstance(installation, str) or not _INSTALLATION.match(installation) or not isinstance(device, dict):
            continue
        seen = device.get("seen_at")
        if not isinstance(seen, (int, float)) or isinstance(seen, bool) or now - seen > DEVICE_TTL_S:
            continue
        state["devices"][installation] = {"name": _line(device.get("name"), MAX_DEVICE_NAME_CHARS) or "Conduit",
                                          "app_version": _line(device.get("app_version"), 40),
                                          "features": _features(device.get("features")),
                                          "seen_at": float(seen)}
    prompts = raw.get("prompts")
    seen_ids: set[str] = set()
    for item in prompts if isinstance(prompts, list) else []:
        prompt = _prompt(item, now)
        if prompt is not None and prompt["id"] not in seen_ids:
            seen_ids.add(prompt["id"])
            state["prompts"].append(prompt)
    _trim_prompts(state)
    asked = raw.get("asked")
    if isinstance(asked, list):
        state["asked"] = [at for at in asked if isinstance(at, (int, float)) and not isinstance(at, bool)
                          and now - at < HOUR_S][-PER_HOUR:]
    room_asked = raw.get("room_asked")
    budgets = {}
    for room_id, times in room_asked.items() if isinstance(room_asked, dict) else ():
        kept = sorted(at for at in times if isinstance(at, (int, float)) and not isinstance(at, bool)
                      and now - at < HOUR_S)[-ROOM_ASKS_PER_HOUR:] if isinstance(times, list) else []
        if isinstance(room_id, str) and _room({"id": room_id}) is not None and kept:
            budgets[room_id] = kept
    # The rooms that asked most recently.
    for room_id in sorted(budgets, key=lambda room: budgets[room][-1])[-MAX_ROOM_BUDGETS:]:
        state["room_asked"][room_id] = budgets[room_id]
    cards = raw.get("cards")
    card_ids: set[str] = set()
    for item in cards if isinstance(cards, list) else []:
        card = _card(item, now)
        if card is not None and card["id"] not in card_ids:
            card_ids.add(card["id"])
            state["cards"].append(card)
    state["cards"] = state["cards"][-MAX_CARDS:]
    shown = raw.get("shown")
    if isinstance(shown, list):
        state["shown"] = [at for at in shown if isinstance(at, (int, float)) and not isinstance(at, bool)
                          and now - at < HOUR_S][-CARDS_PER_HOUR:]
    return state


def _for_device(card: dict[str, Any], features: list[str]) -> dict[str, Any]:
    """A copy of the card for one phone: one that doesn't draw some kinds of
    card (it doesn't name their feature) gets the rest, with the Markdown
    shown (it covers what was left out), or just the Markdown when nothing
    else is left."""
    card = dict(card)
    schema = _card_schema()
    if not card.get("cards") or schema is None:
        return card
    hidden = {kind for feature, kinds in schema.FEATURE_TYPES.items() if feature not in features for kind in kinds}
    kept = [rich for rich in card["cards"] if rich.get("type") not in hidden]
    if schema.BOARD_FEATURE not in features:
        # A phone from before boards draws a stack of four at most.
        card.pop("layout", None)
        kept = kept[:schema.LEGACY_MAX_CARDS]
    if len(kept) == len(card["cards"]):
        return card
    if kept:
        card["cards"] = kept
    else:
        card.pop("cards")
    card.pop("fallback", None)
    return card


def _open_fence(text: str) -> str | None:
    """The fence a Markdown text leaves open at its end, if any; a composed
    card's mono element (inline code fenced on its own line, opened and
    closed there) is no fence. card_schema.open_fence reads the same (this
    module can't count on card_schema loading); a test holds them together."""
    fence = None
    for line in text.split("\n"):
        run = re.match(r"`{3,}", line)
        if not run:
            continue
        rest = line[len(run.group()):]
        if fence is None:
            if not (rest.strip() and rest.rstrip().endswith(run.group())):
                fence = run.group()
        elif run.group() == fence and not rest.strip():
            fence = None
    return fence


def clip_markdown(text: str) -> str:
    """Markdown cut at a line to fit a card, closing a code block the cut
    lands in."""
    def at_line(limit: int) -> str:
        cut = text[:limit]
        return cut[:cut.rfind("\n")] if "\n" in cut else cut

    if len(text) <= MAX_CARD_MARKDOWN_CHARS:
        return text
    cut = at_line(MAX_CARD_MARKDOWN_CHARS)
    if _open_fence(cut) is None:
        return cut
    # Room for the longest fence the text could leave open.
    longest = max((len(run) for run in re.findall(r"`{3,}", text)), default=3)
    cut = at_line(MAX_CARD_MARKDOWN_CHARS - 1 - longest)
    fence = _open_fence(cut)
    return cut if fence is None else f"{cut}\n{fence}"


def _without_live(old: dict[str, Any], live: set[str], session: str, schema: Any) -> dict[str, Any] | None:
    """``old`` without its rich cards of a name in ``live`` when it's from
    ``session``, or None when it held only those. Markdown that was just
    the cards' text is redone from the ones left; Markdown the agent gave
    stays."""
    cards = old.get("cards", [])
    kept = [item for item in cards if item.get("live") not in live]
    if old.get("session_id") != session or len(kept) == len(cards):
        return old
    if not kept:
        return None
    if not old.get("fallback"):
        return {**old, "cards": kept}
    markdown = clip_markdown(schema.fallback_markdown(kept))
    return {**old, "cards": kept, "markdown": markdown} if markdown else None


def _shows_cards(state: dict[str, Any], now: float) -> bool:
    return any(SHOW_FEATURE in device["features"] and now - device["seen_at"] < SHOW_DEVICE_RECENT_S
               for device in state["devices"].values())


def _card(raw: Any, now: float) -> dict[str, Any] | None:
    """A well-formed card from disk, cleaned again, or None when it's
    malformed or past its time."""
    if not isinstance(raw, dict):
        return None
    card_id, created, expires = raw.get("id"), raw.get("created_at"), raw.get("expires_at")
    if (not isinstance(card_id, str) or not _PROMPT_ID.match(card_id)
            or not all(isinstance(value, int) and not isinstance(value, bool) for value in (created, expires))
            # No longer-lived card than the tool makes, even hand-edited.
            or not 0 < expires - created <= CARD_TTL_S or now >= expires):
        return None
    title = _line(raw.get("title"), MAX_CARD_TITLE_CHARS)
    markdown = _text(raw.get("markdown"), MAX_CARD_MARKDOWN_CHARS)
    if not title or not markdown:
        return None
    card = {"id": card_id, "title": title, "markdown": markdown, "session_id": _session_key(raw.get("session_id")),
            "created_at": created, "expires_at": expires}
    schema = _card_schema()
    rich = schema.normalize_cards(raw.get("cards")) if schema else []
    if rich:
        card["cards"] = rich
        if raw.get("fallback") is True:
            card["fallback"] = True
        if raw.get("layout") == "tabs" and len(rich) > 1:
            card["layout"] = "tabs"
    return card


_card_schema_module: Any = None
_card_schema_lock = threading.Lock()


_CARD_SCHEMA_MISSING = object()


def _card_schema() -> Any:
    """card_schema.py beside this file, loaded by path once: the dashboard
    loads this module by path too, so it can't import the package. None in
    an install that lost it or its schema, where cards are left out and
    everything else here still works."""
    global _card_schema_module
    with _card_schema_lock:
        if _card_schema_module is None:
            path = Path(__file__).resolve().parent / "card_schema.py"
            spec = importlib.util.spec_from_file_location("conduit_push_present_card_schema", path)
            try:
                if spec is None or spec.loader is None:
                    raise ImportError("card_schema.py is missing")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception:  # noqa: BLE001 — a broken install draws no cards
                module = _CARD_SCHEMA_MISSING
            _card_schema_module = module
        return None if _card_schema_module is _CARD_SCHEMA_MISSING else _card_schema_module


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    # The same locking as calls_store: flock where there is one, a
    # first-byte lock on Windows.
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        for attempt in range(6):  # about a minute
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:
                if attempt == 5:
                    raise
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        yield
