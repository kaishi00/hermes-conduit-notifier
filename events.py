"""Event builders for Hermes lifecycle hooks. Pure, except that push_event
reads the session store for a compressed chat's first session (chat_root)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from typing import Any

try:
    from . import notifications_clear as _notifications_clear
except ImportError:  # loaded as a top-level module by tests
    import notifications_clear as _notifications_clear


def _manifest_version() -> str:
    """The version in plugin.yaml beside this file, the one place a bump
    edits (with dashboard/manifest.json and CHANGELOG.md). Read the way the
    dashboard's /capabilities reads it."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugin.yaml")
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            key, _, value = line.partition(":")
            if key.strip() == "version":
                return value.strip().strip("\"'")
    raise RuntimeError("plugin.yaml declares no version")


# Reported on every event so the relay can expose per-gateway compatibility
# state to the app (Settings > Notifications). Read once at import: after
# `hermes plugins update` this keeps reporting the code that is running until
# the gateway restarts.
PLUGIN_VERSION = _manifest_version()
PLUGIN_CAPABILITIES = [
    "approval-decisions",
    "clarify-loop",
    "batch-clarify-decisions",
    "version-reporting",
    "e2e-v1",
    "hermes-calls",
    "location-locate",
    "maps-v1",
    "live-activities",
    "present-v1",
    # An approval's sealed push carries its command, and its notification's
    # Approve or Deny answers through POST /waiting/approval
    # (hermes-conduit issue 3548).
    "approval-push-answers",
    # notifications.clear: content-free background clear pushes so every
    # device closes a notification the user read or answered elsewhere.
    "notifications-clear",
]

# PROTOCOL/STORE bounds for batch clarify decisions (8 questions x 8
# choices, same text caps), mirrored by the relay. This is the maximum a
# decision may CONTAIN — it is NOT a promise that every valid batch fits an
# answerable card: APNs caps the whole notification at 4 KB, so a wide or
# long-text batch can still exceed the relay's payload guard. That case
# degrades safely (plain banner delivered, decision parked deliverable=false,
# native clarify path continues) instead of losing the notification.
MAX_BATCH_QUESTIONS = 8
MAX_BATCH_CHOICES = 8
RECOMMENDED_LABEL = "(Recommended)"

# Same accepted-qid contract as the relay's sanitizeBatchQuestions: this
# plugin must never emit a batch the relay would silently shrink.
_QID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_QID_RESERVED = {"__proto__", "constructor", "prototype"}


def event_id(prefix: str, *parts: Any) -> str:
    values = [str(part).strip() for part in parts if str(part or "").strip()]
    if values:
        digest = hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()[:32]
        return f"{prefix}:{digest}"
    return f"{prefix}:{uuid.uuid4()}"


# Hermes session keys (gateway ``build_session_key``, custom API ids up to 256
# characters) carry the platform's own ids: Matrix ``!room:server`` and
# ``@user:server``, WhatsApp ``…@g.us``, a ``main`` profile's ``agent:main~``.
# They are opaque routing strings, kept whole: one with a control character or
# over this many UTF-8 bytes is dropped, never cut (a cut key names another
# chat, or none). The relay applies the same rule (server.mjs
# SESSION_KEY_MAX_BYTES), and so do the stores the dashboard loads by path
# (calls_store, present_store, settings_store), which keep their own copy.
SESSION_KEY_MAX_BYTES = 512
_TITLE_LABEL = re.compile(r"^[a-z_]+(\.[a-z_]+){1,2}\Z")
_SESSION_KEY_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def session_key(value: Any) -> str:
    """``value`` unchanged when it is a session key a push can carry, else ""."""
    if not isinstance(value, str) or not value or _SESSION_KEY_CONTROL.search(value):
        return ""
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate
        return ""
    return value if size <= SESSION_KEY_MAX_BYTES else ""


BODY_MAX = 500
REPLY_BODY_MAX = 1000


def push_event(
    kind: str,
    *,
    identifier: str,
    session_id: str = "",
    stored_session_id: str = "",
    profile: str = "default",
    profile_name: str = "",
    title: str = "",
    body: str = "",
    title_label: str = "",
    session_title: str = "",
    headline: str = "",
    decision: dict[str, Any] | None = None,
    call: dict[str, Any] | None = None,
    mode: str | None = None,
    locate: dict[str, Any] | None = None,
    maps: dict[str, Any] | None = None,
    count: int | None = None,
    room: dict[str, Any] | None = None,
    feed: dict[str, Any] | None = None,
    level: str | None = None,
    private: bool = False,
    pulse_due: int | None = None,
    slot: str = "",
    place: str = "",
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "event_id": identifier,
        "type": kind,
        "plugin_version": PLUGIN_VERSION,
        "plugin_capabilities": list(PLUGIN_CAPABILITIES),
    }
    if session_key(session_id):
        event["session_id"] = session_id
        # The chat's first session, when Hermes' compression has moved it to
        # another: the phone threads and replaces a chat's pushes by it, so a
        # reply after a compression replaces the one before (hermes-conduit
        # issue 3607).
        root = chat_root(session_id)
        if root and root != session_id and session_key(root):
            event["chat"] = root
        # The session its tap opens, when `session_id` is a key Hermes routes
        # by and no session it can resume (an approval's; notifier issue 2076).
        if stored_session_id != session_id and session_key(stored_session_id):
            event["stored_session_id"] = stored_session_id
    if profile:
        event["profile"] = profile[:80]
    # The bot's name as the Bots list shows it (session_titles.bot_name), so
    # a call screen or the relay's plain copy says "Atlas", not "default".
    shown_profile = _clean(profile_name, 64) if isinstance(profile_name, str) else ""
    if shown_profile:
        event["profile_name"] = shown_profile
    # No push shows a host path: a MEDIA tag in a question, an approval, a
    # call, an update or a phone change reads as its attachment too. A reply
    # comes through plain_text, which already did this and kept fenced code.
    if title:
        event["title"] = _shown_clean(title, 120)
    if body:
        # A reply's push says more of it, for the expanded notification
        # (hermes-conduit issue 3607); a sealed one that doesn't fit falls
        # back to BODY_MAX (e2e.seal_event), the relay's plain copy to its own.
        event["body"] = _shown_clean(body, REPLY_BODY_MAX if kind == "response.ready" else BODY_MAX)
    # Conduit writes the title in its own language (#1144): `title_label`
    # names which one (an event type, or `phone.<kind>`), and the chat's
    # title rides on its own instead of glued into `title`. `title` stays for
    # older apps and the relay.
    if isinstance(title_label, str) and _TITLE_LABEL.match(title_label):
        event["title_label"] = title_label
    # How many things a Pulse push brings, for its title ("Pulse noticed 3 things").
    if isinstance(count, int) and not isinstance(count, bool) and 0 < count <= 100 and kind == "response.ready":
        event["count"] = count
    chat_title = _clean(session_title, 120) if isinstance(session_title, str) else ""
    if chat_title:
        event["session_title"] = chat_title
    # Where the chat lives (push_place): its scheduled job, the work a Bot
    # Chat's answer reports on, or its project. Content, like the chat's title.
    where = _clean(place, 60) if isinstance(place, str) and kind in PLACE_KINDS else ""
    if where:
        event["place"] = where
    # The title Hermes wrote for a reply's push (conduit_notify, #1415):
    # its own words, so Conduit shows it only with Full previews.
    written = _shown_clean(headline, 60) if isinstance(headline, str) and kind == "response.ready" else ""
    if written:
        event["headline"] = written
    # `decision` carries the structured card content that lets Conduit render
    # an answerable card from the push payload alone, without the one-shot
    # gateway stream event (which is missed while the app is backgrounded).
    # The decision kind must match the event type: approval.needed -> approval
    # (answered via the gateway's approval.respond), input.needed -> clarify
    # (answered via the relay's decision loop with a plugin-minted id).
    if decision and kind in ("approval.needed", "input.needed"):
        sanitized = sanitize_decision(decision)
        expected_kind = "approval" if kind == "approval.needed" else "clarify"
        if sanitized and sanitized.get("kind") == expected_kind:
            event["decision"] = sanitized
    # `call` (#449) names the job a call request is about, so Conduit can open
    # its chat and tell the user how it ended.
    if call is not None and kind == "call.requested":
        sanitized_call = sanitize_call(call)
        if sanitized_call:
            event["call"] = sanitized_call
    # `locate` asks the phone for a fresh location (conduit_location): the
    # request id the phone answers with, and nothing else.
    if locate is not None and kind == "location.requested":
        locate_id = locate.get("id") if isinstance(locate, dict) else None
        if isinstance(locate_id, str) and _LOCATE_ID.match(locate_id):
            event["locate"] = {"id": locate_id}
    # `maps` asks the phone to answer a maps lookup (conduit_maps) through the
    # same location push: the id it fetches the sealed lookup with, nothing
    # else.
    if maps is not None and kind == "location.requested":
        maps_id = maps.get("id") if isinstance(maps, dict) else None
        if isinstance(maps_id, str) and _MAPS_ID.match(maps_id):
            event["maps"] = {"id": maps_id}
    # `mode` (phone.changes only) tells the relay how to wake the phone for a
    # change Hermes queued: "alert" shows a notification the user taps to
    # review, "background" wakes Conduit silently to apply a change the user
    # lets Hermes make without asking. Routing, not content: it stays visible
    # to the relay when the rest is sealed.
    if kind == "phone.changes":
        event["mode"] = mode if mode in PHONE_CHANGE_MODES else "alert"
    # `room` (room.invite) is the room someone you've linked invited you to:
    # its Link and id take the tap to the invite, and its name and who it's
    # from are content.
    if room is not None and kind == "room.invite":
        sanitized_room = sanitize_room(room)
        if sanitized_room:
            event["room"] = sanitized_room
    # On a turn's reply, failure, background task or approval, `room` is the
    # group room this Hermes hosts that the turn is in (hermes-conduit#2064):
    # its id alone, which takes the tap to the room instead of the bot's
    # hidden chat there. Routing, not content.
    if room is not None and kind in ROOM_KINDS:
        room_id = room_reply_id(room)
        if room_id:
            event["room"] = {"id": room_id}
    # `feed` (feed.report) is the Inbox feed report the push is about: its
    # feed's and report's ids take the tap to the report, and the feed's name
    # and the report's severity are content.
    if feed is not None and kind == "feed.report":
        sanitized_feed = sanitize_feed(feed)
        if sanitized_feed:
            event["feed"] = sanitized_feed
    # `level` (a Pulse reply, pulse_push; a feed report by its feed's
    # setting) is how much the push may interrupt: the relay sets it as the
    # alert's interruption level (relay 0.20+; an older one ignores it).
    # Routing, not content: it stays visible to the relay when the rest is
    # sealed.
    if kind in LEVEL_KINDS and level in PUSH_LEVELS:
        event["level"] = level
    # `private` (a Pulse reply about a gift, a surprise, someone's day, health
    # or money): its body is already the private copy, and the phone reads
    # this to write that copy in its own language. Only ever sealed: the
    # plaintext path drops it (client._sealed).
    if kind == "response.ready" and private is True:
        event["private"] = True
    # `pulse_due` (a Pulse push): how many of Pulse's cards are urgent or due
    # with this one (pulse_due.py), for the app icon's number. Only ever
    # sealed, as `private` is.
    if kind == "response.ready" and isinstance(pulse_due, int) and not isinstance(pulse_due, bool) \
            and 0 <= pulse_due <= 1000:
        event["pulse_due"] = pulse_due
    # `slot` (#1579): which notification on the phone this one replaces,
    # when that isn't the chat's (a scheduled job's runs, a conduit_notify
    # key). Hashed, so the relay sees which pushes share one and nothing of
    # the key; sealing folds it into the envelope's thread token instead.
    if isinstance(slot, str) and slot and kind in SLOT_KINDS:
        event["slot"] = slot_token(slot)
    return event


def clear_event(
    *,
    profile: str = "",
    kind: str = "completion",
    session_ids: list[str] | None = None,
    chat: str = "",
    slot: str = "",
    request_id: str = "",
    room: str = "",
) -> dict[str, Any] | None:
    """A content-free ``notifications.clear`` event, or None when malformed.

    Plaintext even on an E2E pairing: there is no content to seal. The
    per-pairing E2E thread token is added by ``client.build_outgoing``.
    """
    try:
        clear = _notifications_clear.validate({
            "kind": kind,
            "session_ids": list(session_ids or []),
            "chat": chat,
            "slot": slot,
            "request_id": request_id,
            "room": room,
        })
    except (ValueError, TypeError):
        return None
    event: dict[str, Any] = {
        "event_id": f"clear:{uuid.uuid4().hex}",
        "type": "notifications.clear",
        "plugin_version": PLUGIN_VERSION,
        "plugin_capabilities": list(PLUGIN_CAPABILITIES),
    }
    if isinstance(profile, str) and profile.strip():
        event["profile"] = profile[:80]
    event["clear"] = clear
    return event


# The pushes about a chat's turn, which can say where the chat lives (push_place).
PLACE_KINDS = ("response.ready", "turn.failed", "background_task.finished", "approval.needed", "input.needed")

# The pushes that report how a turn or a task ended; the phone keeps one of
# them per chat, or per slot (relay COMPLETION_TYPES).
SLOT_KINDS = ("response.ready", "turn.failed", "background_task.finished")


def chat_root(session_id: str) -> str:
    """The first session of the chat ``session_id`` continues through
    compression; empty when it continues none, or the store can't be read."""
    try:
        from . import _compaction_ancestors
        ancestors = _compaction_ancestors(session_id)
    except Exception:  # noqa: BLE001 — the push goes, threaded by its own session
        return ""
    return ancestors[-1] if ancestors else ""


def slot_token(seed: str) -> str:
    return hashlib.sha256(b"conduit-slot\n" + seed.encode("utf-8")).hexdigest()[:16]


PHONE_CHANGE_MODES = ("alert", "background")
# The pushes that say how much they may interrupt (`level`).
LEVEL_KINDS = ("response.ready", "feed.report")
# A feed report's ids (feed_store.FEED_ID, REPORT_ID) and severities.
_FEED_ID = re.compile(r"^f_[0-9a-f]{12}\Z")
_REPORT_ID = re.compile(r"^r_[0-9a-f]{16}\Z")
FEED_SEVERITIES = ("info", "warning", "critical")
# What the relay may set as a push's interruption level (relay PUSH_LEVELS).
PUSH_LEVELS = ("passive", "active", "time-sensitive")
_LOCATE_ID = re.compile(r"^l_[A-Za-z0-9_-]{16,64}\Z")
_MAPS_ID = re.compile(r"^m_[A-Za-z0-9_-]{16,64}\Z")


# A room invite's Link (room_links' ids) and room (room_bridge.IDENTIFIER),
# as the relay checks them.
_ROOM_LINK = re.compile(r"^[A-Za-z0-9_-]{1,48}\Z")
_ROOM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")


# The pushes from a turn in a group room this Hermes hosts that open the room
# instead of the bot's hidden chat there (hermes-conduit#2064): its reply, a
# failure, a background task it started and an approval (the room's own card
# answers it). Hosted rooms turn clarify off, so no question comes from one.
ROOM_KINDS = ("response.ready", "turn.failed", "background_task.finished", "approval.needed")


def room_reply_id(value: Any) -> str:
    """The id of the room a ROOM_KINDS push opens, or "" when malformed."""
    room_id = value.get("id") if isinstance(value, dict) else None
    return room_id if isinstance(room_id, str) and _ROOM_ID.match(room_id) else ""


def sanitize_room(value: Any) -> dict[str, Any] | None:
    """A room invite's room, bounded: its Link and id, the room's name and
    who it's from, as this Hermes shows that person. None when malformed."""
    if not isinstance(value, dict):
        return None
    link, room_id = value.get("link"), value.get("id")
    if not (isinstance(link, str) and _ROOM_LINK.match(link) and isinstance(room_id, str) and _ROOM_ID.match(room_id)):
        return None
    room: dict[str, Any] = {"link": link, "id": room_id}
    name = _clean(value.get("name"), 120)
    if name:
        room["name"] = name
    sender = _clean(value.get("from"), 64)
    if sender:
        room["from"] = sender
    return room


def sanitize_feed(value: Any) -> dict[str, Any] | None:
    """A feed report's feed, bounded: the feed's and report's ids, the
    feed's name and the report's severity. None when an id is malformed."""
    if not isinstance(value, dict):
        return None
    feed_id, report_id = value.get("id"), value.get("report")
    if not (isinstance(feed_id, str) and _FEED_ID.match(feed_id)
            and isinstance(report_id, str) and _REPORT_ID.match(report_id)):
        return None
    feed: dict[str, Any] = {"id": feed_id, "report": report_id}
    name = _clean(value.get("name"), 60)
    if name:
        feed["name"] = name
    if value.get("severity") in FEED_SEVERITIES:
        feed["severity"] = value["severity"]
    return feed


# How a watched job ended, or (an alert call) what Hermes waits on.
CALL_KINDS = ("done", "failed", "stopped", "approval", "question")
_CALL_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")


def sanitize_call(value: Any) -> dict[str, Any] | None:
    """A call request's job, bounded: the watch id, how the job ended (or
    what Hermes waits on), its title, why Hermes calls and its session ids
    (runtime and stored). None when malformed."""
    if not isinstance(value, dict):
        return None
    call_id = value.get("id")
    kind = value.get("kind")
    raw_ids = value.get("session_ids")
    if not isinstance(call_id, str) or not _CALL_ID.match(call_id) or kind not in CALL_KINDS:
        return None
    if not isinstance(raw_ids, list):
        return None
    session_ids: list[str] = []
    for item in raw_ids:
        if not session_key(item):
            return None
        if item not in session_ids:
            session_ids.append(item)
    if not session_ids:
        return None
    call: dict[str, Any] = {"id": call_id, "kind": kind, "session_ids": session_ids[:4]}
    if value.get("origin") == "alert":
        # Hermes called on its own about a failed turn (alert calls).
        call["origin"] = "alert"
    title = _shown_clean(value.get("title") if isinstance(value.get("title"), str) else "", 120)
    if title:
        call["title"] = title
    reason = _shown_clean(value.get("reason") if isinstance(value.get("reason"), str) else "", 200)
    if reason:
        call["reason"] = reason
    if value.get("scheduled") is True:
        # A scheduled job's run placed it: its chat takes no messages, so the
        # call's requests run in a new chat (hermes-conduit issue 4376).
        call["scheduled"] = True
    return call


REDACTED_APPROVAL_TEXT = "Hermes needs your approval. Open Conduit for details."
REDACTED_QUESTION_TEXT = "Hermes needs your answer. Open Conduit for details."


def redact_event(event: dict[str, Any]) -> dict[str, Any]:
    """Strip chat content from an outgoing event, keeping answer routing.

    For profiles that opt into `hermes conduit-push redact on` (#192): no
    title/body text leaves the gateway, and a decision keeps only the
    structural routing fields needed to recover it (kind, session_key or
    request_id, qids), with its display text replaced by generic copy. Clarify
    choices and multi_select are omitted so LLM-generated option text never
    leaks (and never corrupts choice matching on reply; opening Conduit shows
    the full unredacted card locally); an approval's choices are filtered to
    the gateway's once/session/always/deny vocabulary. Returns a new dict; the
    input is not mutated.
    """
    if event.get("type") == "notifications.clear":
        # Content-free and never sealed or redacted; keep routing plus the
        # sanitized clear (including the per-pairing E2E token when present).
        redacted = {key: event[key] for key in _REDACTED_EVENT_KEYS if key in event}
        clear = event.get("clear")
        if isinstance(clear, dict):
            try:
                redacted["clear"] = _notifications_clear.validate(clear, allow_token=True)
            except ValueError:
                pass
        return redacted
    # Fail closed: both the event and its decision are rebuilt from explicit
    # allowlists, so an unknown or text-bearing key (a raw `command`, say)
    # can never ride along with a redacted event.
    # The decision is first run through the same sanitizer push_event uses
    # (qid charset/reserved names, bounds), so a raw send_now caller gets the
    # same guarantees as the in-repo builders.
    redacted = {key: event[key] for key in _REDACTED_EVENT_KEYS if key in event}
    if event.get("type") == "phone.changes" and event.get("mode") in PHONE_CHANGE_MODES:
        # How the relay wakes the phone: routing, not content.
        redacted["mode"] = event["mode"]
    if event.get("type") in LEVEL_KINDS and event.get("level") in PUSH_LEVELS:
        # How much a Pulse push or a feed report may interrupt: routing, not content.
        redacted["level"] = event["level"]
    if event.get("type") == "call.requested" and event.get("ring_watch") is False:
        # A call that mustn't ring the Watch (a test call): routing, not content.
        redacted["ring_watch"] = False
    label = event.get("title_label")
    if isinstance(label, str) and _TITLE_LABEL.match(label):
        # Which title the phone writes: not content, so it stays.
        redacted["title_label"] = label
    count = event.get("count")
    if isinstance(count, int) and not isinstance(count, bool) and 0 < count <= 100:
        # How many things a Pulse report noticed, for that title: a number, not content.
        redacted["count"] = count
    confirm = event.get("confirm") if event.get("type") == "phone.changes" else None
    if isinstance(confirm, dict) and isinstance(confirm.get("id"), str):
        # Which prompt Reject answers, sealed: routing. What it asks is content.
        redacted["confirm"] = {"id": confirm["id"]}
    decision = sanitize_decision(event.get("decision")) if event.get("decision") is not None else {}
    if decision.get("kind") == "approval":
        # Unknown labels never transit; fall back to the always-valid subset
        # (see approval_decision) so the card stays answerable.
        choices = [choice for choice in decision.get("choices", []) if choice in _APPROVAL_CHOICES]
        redacted["decision"] = {
            "kind": "approval",
            "description": REDACTED_APPROVAL_TEXT,
            "session_key": decision["session_key"],
            "choices": choices or ["once", "deny"],
            # Deny from the notification: routing, not content (issue 3548).
            **({"push_answers": True} if decision.get("push_answers") is True else {}),
        }
    elif decision.get("kind") == "clarify":
        clarify: dict[str, Any] = {
            "kind": "clarify",
            "question": REDACTED_QUESTION_TEXT,
            **({"request_id": decision["request_id"]} if "request_id" in decision else {}),
        }
        questions = decision.get("questions")
        if isinstance(questions, list):
            entries = [entry for entry in questions if isinstance(entry, dict)]
            clarify["questions"] = [
                {
                    "question": f"Question {index + 1}",
                    **({"qid": entry["qid"]} if "qid" in entry else {}),
                }
                for index, entry in enumerate(entries)
            ]
        redacted["decision"] = clarify
    call = sanitize_call(event.get("call")) if event.get("type") == "call.requested" else None
    if call:
        # The job's title and the reason are chat content; its id, outcome
        # and sessions route.
        redacted["call"] = {key: call[key] for key in ("id", "kind", "session_ids", "origin", "scheduled") if key in call}
    locate = event.get("locate") if event.get("type") == "location.requested" else None
    locate_id = locate.get("id") if isinstance(locate, dict) else None
    if isinstance(locate_id, str) and _LOCATE_ID.match(locate_id):
        # Only the request id the phone answers with: routing, not content.
        redacted["locate"] = {"id": locate_id}
    maps = event.get("maps") if event.get("type") == "location.requested" else None
    maps_id = maps.get("id") if isinstance(maps, dict) else None
    if isinstance(maps_id, str) and _MAPS_ID.match(maps_id):
        redacted["maps"] = {"id": maps_id}
    room = sanitize_room(event.get("room")) if event.get("type") == "room.invite" else None
    if room:
        # The room's name and who it's from are content; its Link and id route.
        redacted["room"] = {"link": room["link"], "id": room["id"]}
    room_id = room_reply_id(event.get("room")) if event.get("type") in ROOM_KINDS else ""
    if room_id:
        # The room the push opens: an id, which routes.
        redacted["room"] = {"id": room_id}
    feed = sanitize_feed(event.get("feed")) if event.get("type") == "feed.report" else None
    if feed:
        # The feed's name and the report's severity are content; the ids route.
        redacted["feed"] = {"id": feed["id"], "report": feed["report"]}
    return redacted


# The gateway's approval vocabulary (the relay whitelists the same set).
_APPROVAL_CHOICES = ("once", "session", "always", "deny")
_REDACTED_EVENT_KEYS = ("event_id", "type", "plugin_version", "plugin_capabilities", "session_id", "stored_session_id", "profile",
                        "gateway", "slot", "chat")


def approval_decision(*, session_key: str, description: str, command: str = "") -> dict[str, Any]:
    """Build the structured payload for an approval notification.

    The `pre_approval_request` hook exposes `description` and `session_key` but
    not the allow_session/allow_permanent flags, so the exact server-side choice
    set is unknown here. ``once`` and ``deny`` are always valid choices (Hermes
    builds every `ApprovalRequest` with at least those two), so the push card
    offers that always-safe subset; the live foreground card still shows the
    full set.

    ``command`` rides with its sha256 so the notification can show what
    Approve runs, and its Approve answers only that command (POST
    /waiting/approval; hermes-conduit issue 3548, Eric 2026-11-30: never
    approve what wasn't shown). It leaves the gateway only sealed end to end:
    a pairing without a key, and `redact on`, drop it (client._sealed,
    redact_event), and one too long to show whole is never sent.
    """
    decision: dict[str, Any] = {
        "kind": "approval",
        "session_key": session_key,
        "description": description,
        "choices": ["once", "deny"],
        # Its notification may answer it (POST /waiting/approval): Deny
        # always, Approve only with the command beside it. Routing, not
        # content, so it stays in plaintext and with `redact on`.
        "push_answers": True,
    }
    if isinstance(command, str) and command.strip() and len(command) <= MAX_PUSH_COMMAND_CHARS:
        decision["command"] = command
        decision["command_sha"] = command_sha(command)
    return decision


# The longest command an approval's push shows whole: a call's limit
# (calls_store.MAX_WAITING_COMMAND_CHARS), past which it can only be denied
# from outside its chat.
MAX_PUSH_COMMAND_CHARS = 600


def command_sha(command: str) -> str:
    """How a command is named when it is answered from outside its chat (a
    call, a notification): the sha256 of it exactly as Hermes asked."""
    return hashlib.sha256(command.encode("utf-8")).hexdigest()


def clarify_decision(
    *,
    request_id: str,
    question: str,
    choices: list[str] | None = None,
    questions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the structured payload for a clarify notification.

    The gateway's own clarify request id is minted inside its blocking prompt
    and unreachable to plugins, so the middleware mints this id and answers
    return through the relay's /v1/decisions endpoints while the original
    clarify callback keeps serving desktop/CLI clients.

    `questions` carries the FULL batch (current Hermes `questions[]`
    protocol): each entry keeps the gateway qid as identity plus its
    choices and multi_select flag, so background Conduit devices see and
    answer every question instead of only the first. The collapsed
    `question`/`choices` summary stays in the payload for older Conduit
    builds, which render an answerable first-question card from it.

    Legacy scalar invocations pass no `questions`, keeping the decision —
    and therefore the relay's parked decision and answer shape — scalar
    end to end. Protocol provenance lives in the original invocation shape,
    never in the normalized question count.
    """
    decision: dict[str, Any] = {"kind": "clarify", "request_id": request_id, "question": question}
    if choices:
        decision["choices"] = choices
    if questions:
        decision["questions"] = questions
    return decision


def mark_recommended_locally(labels: list[str]) -> list[str]:
    """Local mark_recommended for payload building when the Hermes tool's own
    helper is unavailable. Mirrors tools.clarify_tool.mark_recommended: the
    first choice (schema says best-first) is suffixed with "(Recommended)"
    when there is something to prefer it over; idempotent, and decoration is
    skipped when the label already carries the suffix."""
    first = str(labels[0]).strip() if labels else ""
    if len(labels) < 2 or first.casefold().endswith(RECOMMENDED_LABEL.casefold()):
        return list(labels)
    return [f"{first} {RECOMMENDED_LABEL}"] + list(labels[1:])


def payload_choice_labels(labels: list[str]) -> list[str]:
    """Decorated display labels for a card payload. Uses Hermes' own
    mark_recommended when importable so the card matches the native prompt
    exactly; falls back to the local mirror otherwise."""
    try:
        from tools.clarify_tool import mark_recommended

        return list(mark_recommended(list(labels)))
    except Exception:
        return mark_recommended_locally(list(labels))


def normalize_clarify_questions(args: Any) -> list[dict[str, Any]]:
    """Normalize every clarify arg shape into one batch-capable list.

    Accepts the current `questions[]` protocol AND the legacy scalar
    `question`/`prompt`/`message` shape (which becomes a one-question
    batch). Nothing is discarded: each entry keeps a stable qid
    (gateway-style `q<index>` — the same minting the gateway's own bridge
    uses), the question text, its flattened choice labels, and the
    multi_select flag. Entries are NEVER reduced to the first question.

    Upstream's own normalizer is used when importable so qid minting and
    choice flattening match the tool exactly; a local mirror keeps this
    working against older Hermes installs.
    """
    if not isinstance(args, dict):
        return []
    raw_questions = args.get("questions")
    if isinstance(raw_questions, list) and raw_questions:
        try:
            from tools.clarify_tool import _normalize_questions

            normalized, error = _normalize_questions(raw_questions)
            if error is None and normalized:
                return [
                    {
                        "qid": entry["qid"],
                        "id": entry.get("id"),
                        "question": entry["question"],
                        # Decorated `choices`, not the raw `choices_offered`:
                        # the card must show the same "(Recommended)" hint the
                        # native prompt shows. strip_recommended/_full_choice
                        # strip the suffix on the way back, so answers stay
                        # clean.
                        "choices": list(entry["choices"] or []),
                        "multi_select": bool(entry["multi_select"]),
                    }
                    for entry in normalized[:MAX_BATCH_QUESTIONS]
                ]
        except Exception:
            pass
        return _normalize_questions_locally(raw_questions)
    text = scalar_question_text(args)
    if not text:
        return []
    labels = payload_choice_labels(flatten_choice_labels(args.get("choices")))
    return [
        {
            "qid": "q0",
            "id": None,
            "question": text,
            "choices": labels,
            # multi_select without choices degrades exactly like the gateway.
            "multi_select": bool(args.get("multi_select")) and bool(labels),
        }
    ]


def scalar_question_text(args: Any) -> str:
    """The legacy scalar question text, without clarification_text's canned
    fallback — an unparseable shape must normalize to NO question, never to
    a synthetic prompt the user would be asked to answer."""
    if not isinstance(args, dict):
        return ""
    for key in ("question", "prompt", "message"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _normalize_questions_locally(raw_questions: list[Any]) -> list[dict[str, Any]]:
    """Local mirror of the upstream batch normalizer (older Hermes installs).

    Matches tools.clarify_tool._normalize_questions precisely: qids are
    minted from the RAW position (`q{enumerate index}`), bare-string entries
    are tolerated, a non-dict entry or an entry without question text
    rejects the WHOLE batch (upstream returns an error, it never skips), and
    multi_select is honored only when choices exist.
    """
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(raw_questions[:MAX_BATCH_QUESTIONS]):
        if isinstance(item, str):
            item = {"question": item}
        if not isinstance(item, dict):
            return []
        text = str(item.get("question") or "").strip()
        if not text:
            return []
        labels = payload_choice_labels(flatten_choice_labels(item.get("choices")))
        normalized.append(
            {
                "qid": f"q{index}",
                "id": str(item.get("id") or "").strip() or None,
                "question": text,
                "choices": labels,
                # Upstream honors multi_select only when choices exist.
                "multi_select": bool(item.get("multi_select")) and bool(labels),
            }
        )
    return normalized


def flatten_choice_labels(choices: Any) -> list[str]:
    """Flatten clarify tool choices to display labels.

    Mirrors tools.clarify_tool._flatten_choice: bare strings pass through and
    LLM-emitted dict shapes unwrap via their canonical user-facing keys.
    """
    if not isinstance(choices, list):
        return []
    labels: list[str] = []
    for choice in choices:
        label = ""
        if isinstance(choice, str):
            label = choice.strip()
        elif isinstance(choice, dict):
            for key in ("label", "description", "text", "title"):
                value = choice.get(key)
                if isinstance(value, str) and value.strip():
                    label = value.strip()
                    break
        if label:
            labels.append(label)
    return labels[:8]


def sanitize_decision(decision: dict[str, Any]) -> dict[str, Any]:
    """Bound and whitelist a decision payload before it leaves the gateway.

    Defense in depth: the relay re-validates, but keep this side bounded too
    so a malformed hook payload can never push an oversized or unknown-shaped
    object through to the relay/APNs. Mirrors the relay's contract:
    approval requires the session key that routes the answer, the description
    that renders the card, and non-empty whitelisted choices; clarify
    requires the plugin-minted request id and the question.
    """
    if not isinstance(decision, dict):
        return {}
    kind = _clean(decision.get("kind", ""), 40)
    if kind == "approval":
        sanitized: dict[str, Any] = {"kind": "approval"}
        # The session key routes the answer back (approval.respond): kept
        # whole, never whitespace-collapsed or cut.
        key = session_key(decision.get("session_key"))
        if key:
            sanitized["session_key"] = key
        description = _shown_clean(decision.get("description", ""), 500)
        if description:
            sanitized["description"] = description
        choices = decision.get("choices")
        if isinstance(choices, list):
            # Clean first, then drop empties: filtering on the raw value would
            # coerce None to the truthy "None" and forward it as a choice.
            cleaned = [value for value in (_clean(choice, 80) for choice in choices) if value]
            if cleaned:
                sanitized["choices"] = cleaned[:8]
        if not sanitized.get("description") or not sanitized.get("session_key"):
            return {}
        if not sanitized.get("choices"):
            return {}
        # The command only as approval_decision built it, with its own sha:
        # what the notification shows is what its Approve names (issue 3548).
        # Shown as written, never cleaned: a cut or collapsed command would
        # show something else than what runs.
        command = decision.get("command")
        sha = decision.get("command_sha")
        if decision.get("push_answers") is True:
            sanitized["push_answers"] = True
        if (isinstance(command, str) and command.strip() and len(command) <= MAX_PUSH_COMMAND_CHARS
                and "\x00" not in command and isinstance(sha, str) and sha == command_sha(command)):
            sanitized["command"] = command
            sanitized["command_sha"] = sha
        return sanitized
    if kind == "clarify":
        sanitized: dict[str, Any] = {"kind": "clarify"}
        request_id = _clean(decision.get("request_id", ""), 500)
        if request_id:
            sanitized["request_id"] = request_id
        question_text = _shown_clean(decision.get("question", ""), 500)
        if question_text:
            sanitized["question"] = question_text
        choices = decision.get("choices")
        if isinstance(choices, list):
            # Shown as card_choice_labels reads them, so a tapped label maps back.
            cleaned = [value for value in (_shown_clean(choice, 80) for choice in choices) if value]
            if cleaned:
                sanitized["choices"] = cleaned[:MAX_BATCH_CHOICES]
        # Batch form: the full question set rides alongside the collapsed
        # summary. Each entry keeps its qid (per-question answer identity),
        # text, labels, and multi_select flag; one malformed entry is dropped
        # rather than failing the whole decision.
        raw_questions = decision.get("questions")
        if isinstance(raw_questions, list):
            questions: list[dict[str, Any]] = []
            seen_qids: set[str] = set()
            for entry in raw_questions[:MAX_BATCH_QUESTIONS]:
                if not isinstance(entry, dict):
                    continue
                qid = _clean(entry.get("qid", ""), 40)
                # Mirror of the relay's sanitizeBatchQuestions: same accepted
                # charset, same reserved-name rejection, same first-qid-wins
                # dedup and choice dedup — the relay must never silently
                # shrink a batch this plugin emits.
                if not _QID_PATTERN.fullmatch(qid) or qid in _QID_RESERVED or qid in seen_qids:
                    continue
                text = _shown_clean(entry.get("question", ""), 500)
                if not text:
                    continue
                question: dict[str, Any] = {"qid": qid, "question": text}
                labels = entry.get("choices")
                if isinstance(labels, list):
                    cleaned_labels: list[str] = []
                    for label in labels[:MAX_BATCH_CHOICES]:
                        cleaned = _shown_clean(label, 80)
                        if cleaned and cleaned not in cleaned_labels:
                            cleaned_labels.append(cleaned)
                    if cleaned_labels:
                        question["choices"] = cleaned_labels
                if entry.get("multi_select") is True:
                    # Strict boolean: a truthy string must not coerce into a
                    # selected-state flag (mirrors the relay's === true check).
                    question["multi_select"] = True
                questions.append(question)
                seen_qids.add(qid)
            if questions:
                sanitized["questions"] = questions
        if not sanitized.get("request_id") or not sanitized.get("question"):
            return {}
        return sanitized
    return {}


def plugin_hello() -> dict[str, Any]:
    """A control event, sent right after pairing, that reports this plugin's
    version and capabilities without producing a notification. The relay
    records it so the app can show plugin compatibility immediately instead of
    waiting for the first real event."""
    return push_event(
        "plugin.hello",
        identifier=event_id("hello", PLUGIN_VERSION),
        profile="default",
        body="",
    )


def clarification_text(args: Any) -> str:
    if not isinstance(args, dict):
        return "Hermes needs your response before it can continue."
    for key in ("question", "prompt", "message"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    questions = args.get("questions")
    if isinstance(questions, list) and questions:
        first = questions[0]
        if isinstance(first, str):
            return first.strip()
        if isinstance(first, dict):
            return str(first.get("question") or first.get("prompt") or "").strip()
    return "Hermes needs your response before it can continue."


def is_silent_response(value: Any) -> bool:
    """Whether a reply is only one of Hermes' silence markers ([SILENT],
    NO_REPLY, ...), by Hermes' own rule when it has one: case, inner spaces
    and stray edge punctuation ("*[SILENT]*") don't matter, and prose that
    mentions a marker is a reply (issue 2700)."""
    if not isinstance(value, str):
        return False
    try:
        from gateway.response_filters import is_intentional_silence_response

        return bool(is_intentional_silence_response(value))
    except Exception:  # noqa: BLE001 — an older Hermes (its exact sentinel), or a Hermes change that must not cost the push
        return " ".join(value.split()).casefold() == "[silent]"


def without_closing_silence_marker(value: Any) -> Any:
    """A reply without a silence marker that closes it on its own line
    ("Done.\n\n[SILENT]" is "Done."), as Hermes delivers it, so a push never
    shows the marker. Unchanged on a Hermes without the rule."""
    if not isinstance(value, str):
        return value
    try:
        from gateway.response_filters import strip_trailing_silence_marker

        stripped = strip_trailing_silence_marker(value)
    except Exception:  # noqa: BLE001 — an older Hermes, or a Hermes change that must not cost the push
        return value
    return stripped if isinstance(stripped, str) else value


_FENCE = re.compile(r"^\s{0,3}(```|~~~)")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+")
_QUOTE = re.compile(r"^\s{0,3}>\s?")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(?:\[[ xX]\]\s+)?")
_RULE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*\Z")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*\Z")
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
# Hermes Desktop's session reference the work tools put right after a work
# link ("[Open W3](conduit://session/…) @session:<profile>/<id>"): Desktop's
# chip, not words for a notification (work_tool._link).
_WORK_LINK_DESKTOP_REF = re.compile(r"(\]\(conduit://session/[^)\s]*\))[ \t]*@session:[A-Za-z0-9_.:/-]*[A-Za-z0-9_]")
_STRONG = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_EMPHASIS = re.compile(r"(?<![\w*])\*(?=\S)([^*]+?)(?<=\S)\*(?![\w*])")
_UNDERSCORE_EMPHASIS = re.compile(r"(?<![\w_])_(?=\S)([^_]+?)(?<=\S)_(?![\w_])")
_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")


# Hermes' MEDIA tag as its gateway reads it (extract_media): a quoted path,
# a path with spaces up to a file extension artifacts_index knows, or a path
# without spaces. Only uppercase MEDIA: followed by a path counts, so "social
# media: report" stays prose.
# artifacts_index's file extensions and trailing punctuation, repeated so
# events stays import-free (tests/test_turn_end_pushes.py keeps them equal).
_WRITTEN = frozenset(
    "png jpg jpeg gif webp heic heif bmp svg tif tiff mp4 mov m4v webm mkv avi mp3 m4a wav ogg opus flac aac "
    "caf html htm xhtml pdf txt md markdown csv tsv json xml yaml yml rtf doc docx xls xlsx ppt pptx key "
    "numbers pages odt ods odp epub ics vcf gpx kml kmz zip tar gz tgz 7z".split())
_TRAILING = ".,;:!?)]}*_"
_PATH_START = r"(?:~/|/|[A-Za-z]:[/\\])"
_PATH_WORD = r"[^\s`\"'<>]"
_PATH_EXTENSION = (r"\.(?i:" + "|".join(sorted(_WRITTEN, key=len, reverse=True))
                   + r")(?=[\s`\"',;:!?)\]}*_~]|$)")
_MEDIA_TAG = re.compile(
    r"""[`"']?MEDIA:[^\S\n]*(?P<path>`[^`\n]+`|"[^"\n]+"|'[^'\n]+'"""
    # A path without spaces up to its extension, then one with spaces, then
    # one without an extension: its words, and any next words that are
    # still folders (they hold a slash).
    + "|" + _PATH_START + _PATH_WORD + "*?" + _PATH_EXTENSION
    + "|" + _PATH_START + r"\S+(?:[^\S\n]+\S+)*?" + _PATH_EXTENSION
    + "|" + _PATH_START + _PATH_WORD + r"+(?:[^\S\n]+" + _PATH_WORD + "*/" + _PATH_WORD + "*)*"
    + r""")[`"']?""")
_MEDIA_DIRECTIVE = re.compile(r"\[\[(?:audio_as_voice|as_document)\]\]")
# Hermes' caches name a file img_<12 hex>.png (images, audio) or
# doc_<12 hex>_<original name> (documents).
_CACHE_NAME = re.compile(r"^(?:img|audio|video|doc)_[0-9a-f]{12}(?:_(?P<name>.+))?$", re.IGNORECASE)
_HASH_NAME = re.compile(r"^[0-9a-f-]{16,}$", re.IGNORECASE)


def _attachment(match: re.Match) -> str:
    """A MEDIA tag as a push shows it: a paperclip and the file's name, or
    its type when the name is only a hash, never the host's path."""
    quoted = match.group("path").strip()
    path = quoted.strip("`\"'").rstrip(_TRAILING + "~")
    # Punctuation or emphasis after a bare path is the sentence's, not the file's.
    tail = "" if quoted[0] in "`\"'" else quoted[len(path):]
    name = re.split(r"[/\\]", path.rstrip("/\\"))[-1]
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    cached = _CACHE_NAME.match(name) or _CACHE_NAME.match(stem)
    if cached:
        name = cached.group("name") or ""
    if not name or (not cached and _HASH_NAME.match(stem)):
        name = ext.upper()
    return f"📎 {name}".rstrip() + tail


# Hermes Desktop's transcript directives, as Conduit reads them
# (TranscriptDirectives.swift): ::preview{file="..."} shows a host file, and
# any other ::name{key="value"} is a Desktop plugin's card, such as
# hermes-rich-ui's ::richui{id="..."} (Conduit #1522). One in a code span is
# an example.
_DESKTOP_DIRECTIVE = re.compile(r"(?:^|(?<=\s))::(?P<name>[A-Za-z][\w-]{0,63})\{(?P<body>[^{}\n]{0,1024})\}")
_DIRECTIVE_ATTRIBUTE = re.compile(r"""(?P<key>[A-Za-z][\w-]{0,63})=(?:"(?P<double>[^"]*)"|'(?P<single>[^']*)')""")
_DIRECTIVE_BODY = re.compile(r"\s*(?:" + _DIRECTIVE_ATTRIBUTE.pattern + r"\s*)+")
_CODE_SPAN = re.compile(r"`[^`\n]*`")


def _desktop_directive(match: re.Match) -> str:
    """A Desktop directive as a push shows it: a preview as its file, read
    as a MEDIA tag is, a plugin's card as the card it is. One that isn't a
    well-formed preview or card stays as written."""
    name, body = match.group("name"), match.group("body")
    if not _DIRECTIVE_BODY.fullmatch(body):
        return match.group(0)
    attributes = {found.group("key").lower(): found.group("double") if found.group("double") is not None
                  else found.group("single") for found in _DIRECTIVE_ATTRIBUTE.finditer(body)}
    if name == "preview":
        path = (attributes.get("file") or "").strip()
        return f'MEDIA:"{path}"' if path and '"' not in path else match.group(0)
    if name == "conduit-pulse":
        # The line saying what a turn added to Pulse (pulse_tag), one of ours.
        return "Not added to Pulse" if "error" in attributes else "Added to Pulse"
    if name == "conduit-board":
        # conduit_show's board in a Desktop chat (show_tool), one of ours.
        return "🗂 Board"
    if name == "page":
        # A page conduit_page_publish keeps (page_tool), one of ours.
        return "📄 Page"
    plugin = "hermes-rich-ui" if name == "richui" else name
    return f"🗂 {plugin} card"


def _desktop_free(value: str) -> str:
    """``value`` with each Desktop directive outside a code span read."""
    if "::" not in value:
        return value
    spans = [span.span() for span in _CODE_SPAN.finditer(value)]

    def read(match: re.Match) -> str:
        if any(start <= match.start() < end for start, end in spans):
            return match.group(0)
        return _desktop_directive(match)
    return _DESKTOP_DIRECTIVE.sub(read, value)


def media_free(value: str) -> str:
    """One line with each MEDIA tag shown as its attachment, a Desktop
    directive as its file or card, and Hermes' delivery directives gone."""
    return _MEDIA_TAG.sub(_attachment, _MEDIA_DIRECTIVE.sub("", _desktop_free(value)))


# HTML a reply writes, as Conduit reads it (the app's ReplyHTML, the desktop's
# htmlInReplies): a line that starts with a page's tag (<div, <table, <svg,
# <style, <!doctype html…) outside a code fence starts a page, which runs to
# where its elements close and takes in the page tags after it; Conduit draws
# it in a sandboxed page card. A few tags draw as text (<b>, <mark>, <kbd>,
# <details>…). A notification says a page is there and shows the words
# without tags (Eric, 2026-11-26).
_PAGE_TAGS = frozenset((
    "html head body style script div table svg canvas section article figure header footer main nav aside form "
    "img picture video audio iframe center h1 h2 h3 h4 h5 h6 p ul ol dl blockquote pre button input select textarea "
    "link meta template").split())
_VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
_RAW_TEXT = frozenset(("script", "style", "textarea", "title"))

_PAGE_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_PAGE_START = re.compile(r"^ {0,3}(?:<!doctype\s+html\b|<([a-zA-Z][a-zA-Z0-9]*)(?=[\s/>]|$))", re.IGNORECASE)
_TOKEN = re.compile(
    r"<!--[\s\S]*?(?:-->|$)|<![^>]*>?|</([a-zA-Z][a-zA-Z0-9-]*)\s*>"
    r"|<([a-zA-Z][a-zA-Z0-9-]*)((?:\s+[^\s\"'>/=]+(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))?)*)\s*(/?)>")
# The tags Conduit draws; any other stays text there, so it stays in a push too.
_HTML_TAG = re.compile(r"""</?(b|strong|i|em|u|ins|s|del|strike|mark|kbd|sub|sup|span|font|details|summary)"""
                       r"""(?:\s+[\w-]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'<>]+))?)*\s*/?>""", re.IGNORECASE)
_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)

_PAGE_SAID = "🗂 Page"


def starts_page(line: str) -> bool:
    """Whether ``line`` starts a page."""
    match = _PAGE_START.match(line)
    return bool(match) and (match.group(1) is None or match.group(1).lower() in _PAGE_TAGS)


def _closes_at(text: str, at: int = 0) -> int:
    """The index just past the tag that leaves no element open, from ``at``,
    or -1 while one is still open. A closing tag closes its element and any
    left open inside it, as a browser does. Tags after it on its line are
    read too, so an element opened there keeps the page going."""
    opened: list[str] = []
    lower = ""
    emptied = -1
    while True:
        match = _TOKEN.search(text, at)
        if emptied >= 0:
            line_end = text.find("\n", emptied)
            if not match or (line_end >= 0 and match.start() > line_end):
                return emptied
            # Only another page element right after it carries the page on; prose with a tag in it stays prose.
            if (
                not match.group(2)
                or match.group(2).lower() not in _PAGE_TAGS
                or text[emptied : match.start()].strip()
            ):
                return emptied
        if not match:
            return -1
        token = match.group(0)
        at = match.end()
        if token.startswith("<!--"):
            if not token.endswith("-->"):
                return -1
        elif match.group(1):
            name = match.group(1).lower()
            if name in opened:
                del opened[len(opened) - 1 - opened[::-1].index(name):]
        elif match.group(2):
            name = match.group(2).lower()
            if name not in _VOID and not match.group(4):
                if name in _RAW_TEXT:
                    lower = lower or text.lower()
                    end = lower.find(f"</{name}", at)
                    close = -1 if end < 0 else text.find(">", end)
                    if close < 0:
                        return -1
                    at = close + 1
                else:
                    opened.append(name)
        if token.startswith("<!"):
            continue
        emptied = at if not opened else -1


_TABLE_SEPARATOR = re.compile(r"^ {0,3}\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?\s*$")


def _starts_page_at(lines: list[str], index: int) -> bool:
    """Whether line ``index`` starts a page: a table row or header that
    starts with a tag is the table's."""
    line = lines[index]
    if not starts_page(line):
        return False
    if "|" not in line:
        return True
    if index and "|" in lines[index - 1]:
        return False
    return not (index + 1 < len(lines) and _TABLE_SEPARATOR.match(lines[index + 1]))


def page_end(lines: list[str], start: int) -> int:
    """The line after the page starting at ``start``."""
    text = "\n".join(lines[start:])
    offset = 0
    line = start
    while True:
        at = _closes_at(text, offset)
        if at < 0:
            return len(lines)
        end = line + text.count("\n", offset, at) + 1
        following = end
        while following < len(lines) and not lines[following].strip():
            following += 1
        if following < len(lines) and _starts_page_at(lines, following):
            offset += sum(len(lines[index]) + 1 for index in range(line, following))
            line = following
            continue
        return end


# A reply's ``ui`` block (card_markup) is a card Conduit draws there.
_UI_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*ui[ \t]*$", re.IGNORECASE)
_UI_CARD = re.compile(r"<Card\b", re.IGNORECASE)
_UI_TITLE = re.compile(r"""<Card\b[^>]*?\btitle=(?:"([^"\n]{1,120})"|'([^'\n]{1,120})')""", re.IGNORECASE)


def ui_cards_said(text: str) -> str:
    """``text`` with each ``ui`` block as the card it draws, by its title."""
    if "ui" not in text.lower():
        return text
    lines = text.split("\n")
    out: list[str] = []
    index = 0
    fence: str | None = None
    while index < len(lines):
        line = lines[index]
        index += 1
        found = _PAGE_FENCE.match(line)
        if fence:
            if found and found.group(1)[0] == fence[0] and len(found.group(1)) >= len(fence):
                fence = None
        elif found and _UI_FENCE.match(line.rstrip("\r")):
            markup = []
            while index < len(lines):
                closing = _PAGE_FENCE.match(lines[index])
                index += 1
                if closing and closing.group(1)[0] == found.group(1)[0] and len(closing.group(1)) >= len(found.group(1)):
                    break
                markup.append(lines[index - 1])
            written = "\n".join(markup)
            # Only the first Card tag, so a long broken block is read once.
            card = _UI_CARD.search(written)
            title = _UI_TITLE.match(written, card.start()) if card else None
            out.append(f"🗂 {title.group(1) or title.group(2)}" if title else "🗂 Card")
            continue
        elif found:
            fence = found.group(1)
        out.append(line)
    return "\n".join(out)


def pages_said(text: str, said: str = _PAGE_SAID) -> str:
    """``text`` with each page outside a code fence as ``said``."""
    if "<" not in text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    fence: str | None = None
    index = 0
    while index < len(lines):
        line = lines[index]
        found = _PAGE_FENCE.match(line)
        if fence:
            if found and found.group(1)[0] == fence[0] and len(found.group(1)) >= len(fence):
                fence = None
        elif found:
            fence = found.group(1)
        elif _starts_page_at(lines, index):
            index = page_end(lines, index)
            out.append(said)
            continue
        out.append(line)
        index += 1
    return "\n".join(out)


_TAG_CODE_SPAN = re.compile(r"(`[^`\n]*`)")


def without_tags(line: str) -> str:
    """A line's words without the tags Conduit draws, ``<br>`` a space; a
    code span keeps its tags, they are what it shows."""
    if "<" not in line:
        return line
    parts = _TAG_CODE_SPAN.split(line)
    spaced = "".join(part if index % 2 else _BREAK.sub(" ", part) for index, part in enumerate(parts))
    # Paired over the whole line, a code span's own tags left out: <b>`make`</b> pairs.
    code = [span.span() for span in _TAG_CODE_SPAN.finditer(spaced)]
    return _paired_tags_out(spaced, code)


def _paired_tags_out(text: str, code: list[tuple[int, int]] | None = None) -> str:
    """``text`` without the drawn tags that pair up, as the chat draws only
    those; an unclosed ``<b>`` stays, as it does there. A fold's
    ``<details>`` and ``<summary>`` always go. Tags inside ``code`` spans
    are what the code shows, and stay."""
    found = [
        match
        for match in _HTML_TAG.finditer(text)
        if not any(start <= match.start() < end for start, end in code or ())
    ]
    if not found:
        return text
    dropped: set[int] = set()
    opened: list[tuple[str, int]] = []
    for index, match in enumerate(found):
        name = match.group(1).lower()
        if name in ("details", "summary"):
            dropped.add(index)
        elif not match.group(0).startswith("</"):
            opened.append((name, index))
        else:
            at = next((place for place in range(len(opened) - 1, -1, -1) if opened[place][0] == name), None)
            if at is not None:
                dropped.update((opened[at][1], index))
                del opened[at:]
    out, at = [], 0
    for index, match in enumerate(found):
        if index in dropped:
            out.append(text[at:match.start()])
            at = match.end()
    out.append(text[at:])
    return "".join(out)


class _Plain(str):
    """Text plain_text made: its MEDIA tags are read, fenced code kept."""


def _shown(value: Any) -> Any:
    """``value`` with its MEDIA tags read, unless plain_text already did."""
    if not isinstance(value, str) or isinstance(value, _Plain):
        return value
    lines, fenced = [], False
    for line in value.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        lines.append(line if fenced or _FENCE.match(line) else media_free(line))
    return "\n".join(lines)


def plain_text(value: Any) -> str:
    """A Markdown reply as a notification shows it: the words without the
    markup (fences, emphasis, headings, link targets, table rules), and a
    file Hermes attached as its name, not its path, and a page the reply
    wrote in HTML as "🗂 Page", its other tags gone. A card it wrote in a
    ``ui`` block is its title; any other code inside a fence stays, it is the
    content."""
    if not isinstance(value, str):
        return ""
    lines: list[str] = []
    fenced = False
    # A page the reply wrote is said to be one, and its tags go (pages_said).
    for line in pages_said(ui_cards_said(value)).splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if fenced:
            lines.append(line)
            continue
        line = media_free(_QUOTE.sub("", line))
        if _RULE.match(line) or _TABLE_RULE.match(line):
            continue
        line = _HEADING.sub("", line)
        line = _BULLET.sub(r"\1• ", line)
        if line.lstrip().startswith("|"):
            line = " · ".join(cell.strip() for cell in line.strip().strip("|").split("|") if cell.strip())
        line = _LINK.sub(r"\1", _IMAGE.sub(r"\1", _WORK_LINK_DESKTOP_REF.sub(r"\1", line)))
        line = _STRONG.sub(r"\2", line)
        line = _STRIKE.sub(r"\1", _UNDERSCORE_EMPHASIS.sub(r"\1", _EMPHASIS.sub(r"\1", line)))
        lines.append(without_tags(line).replace("`", ""))
    return _Plain("\n".join(lines).strip())


# The longest confirm prompt a push shows whole: an approval's command's limit.
MAX_PUSH_CONFIRM_CHARS = 600
_CONFIRM_STRONG = re.compile(r"(?<!\S)\*\*(?=\S)([^*`]+?)(?<=\S)\*\*(?=[\s.,:;!?]|$)")
# Any picture or tag outside a block of code: a false match only sends the user to the panel.
_CONFIRM_UNSHOWN = re.compile(r"!\[|</?[a-zA-Z][^<>]*>|<!--")


def _confirm_shows(line: str, code: bool = False) -> bool:
    if media_free(line) != line or _UI_FENCE.match(line):
        return False
    return code or not (_CONFIRM_UNSHOWN.search(line) or _PAGE_START.match(line))


def _confirm_line(line: str) -> str:
    """A line without its heading's mark and its bold's, code spans kept as they are."""
    parts = re.split(r"(`[^`]*`)", _HEADING.sub("", line))
    return "".join(part if part.startswith("`") else _CONFIRM_STRONG.sub(r"\1", part) for part in parts)


def confirm_text(preview: Any) -> str:
    """A confirm prompt's preview as its notification shows it, so Approve
    there covers only what was shown (hermes-conduit issue 5409, and Eric's
    ruling on issue 3548). Unlike ``plain_text`` it drops nothing that means
    something: only headings' marks and bold's go, and a link keeps its
    address. One with a block of code in it is shown exactly as written.
    Empty when a notification can't show it all: too long, or with a
    picture, a file, a card or HTML in it."""
    if not isinstance(preview, str):
        return ""
    lines = preview.strip().splitlines()
    fence = ""
    for line in lines:
        if not _confirm_shows(line, code=bool(fence)):
            return ""
        mark = _FENCE.match(line)
        if mark and not fence:
            # A line with its own closing ticks is a span, not a fence.
            fence = mark[1] if "`" not in line.strip().lstrip("`") else ""
        elif fence and line.strip().startswith(fence) and not line.strip().strip(fence[0]):
            fence = ""
    text = "\n".join(lines)
    # Code: a fence or a span of several backticks, an indented line, or a span over several lines.
    if not ("``" in text or "~~~" in text or any(re.match(r" {4}| {0,3}\t", line) or line.count("`") % 2 for line in lines)):
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(_confirm_line(line).rstrip() for line in lines)).strip()
    return text if len(text) <= MAX_PUSH_CONFIRM_CHARS else ""


def push_confirm(prompt_id: str, title: str, preview: str) -> dict[str, str]:
    """What a confirm prompt's push carries, only ever sealed, so its
    notification can answer it (POST /present/answer): the prompt's id, for
    Reject, and for Approve its title and whole preview."""
    text = confirm_text(preview) if _confirm_shows(title) else ""
    return {"id": prompt_id, **({"title": title, "text": text} if title and text else {})}


def card_choice_labels(choice: Any) -> set[str]:
    """The labels a clarify card can show for ``choice``: this plugin's cut
    (``sanitize_decision``: whitespace collapsed, 80 code points) and the
    relay's on a plaintext pairing (``cleanText``: 80 UTF-16 units), so an
    answer made from a cut label can be mapped back to the full choice."""
    label = _shown_clean(choice, 80)
    if not label:
        return set()
    units = label.encode("utf-16-le", "surrogatepass")[:160]
    return {label, units.decode("utf-16-le", "surrogatepass").strip()}


def _shown_clean(value: Any, maximum: int) -> str:
    """``_clean`` for text a card or the call screen shows: MEDIA tags read
    as their attachments first."""
    return _clean(_shown(value), maximum)


def _clean(value: str, maximum: int) -> str:
    # Non-strings (None, numbers, nested objects) must not be coerced —
    # str(None) would produce a truthy "None" that slips past emptiness
    # checks and gets forwarded to the relay. Drop them instead, matching
    # the relay's cleanText semantics.
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:maximum]
