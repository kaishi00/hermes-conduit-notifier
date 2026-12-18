"""Connector event rules: which incoming messages (an email from a sender, a
Slack mention in a channel) also reach the bot's Bot Chat, and what happened
to the ones that matched (hermes-conduit FEATURE_MAP "Connector events in a
Bot Chat", notifier issue 1626).

A rule belongs to one bot, so it lives in that bot's profile, in
``conduit-event-routes.json`` beside the cron choices. Hermes' own platform
and webhook config are never touched. The gateway's admission hook
(event_routes.py) reads the rules and writes the log; Conduit's Edit Bot >
Events reads and changes them through dashboard/api/event_routes.py; the
``conduit_event_routes`` tool does the same for the bot.

The log keeps only events a rule matched (an unmatched message is never
written down), at most LOG_MAX of them, and the delivery keys of the last
SEEN_MAX, so a message Hermes hands over twice (a gateway replay, a webhook
retry) reaches the Bot Chat once.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .cron_store import _exclusive

FILE_NAME = "conduit-event-routes.json"
VERSION = 1
MAX_RULES = 50
LOG_MAX = 50
SEEN_MAX = 500
# A key older than this can't come back as a replay.
SEEN_TTL_S = 7 * 24 * 3600.0
# Events one rule hands over in RATE_WINDOW_S; past it the rest are held.
RATE_LIMIT = 20
RATE_WINDOW_S = 3600.0

DELIVERIES = ("notice", "wake")
CONTENTS = ("excerpt", "full")
OUTCOMES = ("delivered", "queued", "held", "blocked", "duplicate", "failed")
# Platforms a rule can't name: Conduit's and Hermes' own chats (a Bot Chat,
# the terminal, the API), which would loop back into the Bot Chat, and
# Microsoft Graph's change notifications, which carry no message. A webhook
# route's deliveries (MCP events included) come as "webhook".
NOT_SOURCES = frozenset({"local", "tui", "cli", "api_server", "relay", "bot-chat", "msgraph_webhook"})
WEBHOOK = "webhook"

MAX_NAME = 80
MAX_FILTER_ITEMS = 20
MAX_FILTER_CHARS = 200
# A full-content note at its longest: 4000 characters of words, the two
# fences around them (each one longer than the words' longest run of
# backticks or tildes) and its frame. Never cut in practice.
MAX_FALLBACK_CHARS = 16000
_SOURCE = re.compile(r"^[a-z][a-z0-9_-]{0,39}\Z")
_RULE_ID = re.compile(r"^er_[0-9a-f]{12}\Z")
_FILTERS = ("senders", "chats", "words", "routes", "events")
# Who sent it and where only a chat platform says; a webhook's sender is
# its route, and its payload names the event.
_CHAT_FILTERS = ("senders", "chats")
_WEBHOOK_FILTERS = ("routes", "events")
_thread_lock = threading.Lock()


class RuleError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class EventRoutesStore:
    def __init__(self, home: Path, clock: Callable[[], float] = time.time) -> None:
        self.home = Path(home)
        self.path = self.home / FILE_NAME
        self.clock = clock

    # --- Rules ---------------------------------------------------------------------------

    def rules(self) -> list[dict[str, Any]]:
        return [dict(rule) for rule in self._load()["rules"]]

    def rule(self, rule_id: Any) -> dict[str, Any]:
        for rule in self._load()["rules"]:
            if rule["id"] == rule_id:
                return dict(rule)
        raise RuleError("not_found", "No rule by that id", 404)

    def add(self, fields: Any) -> dict[str, Any]:
        if not isinstance(fields, dict):
            raise RuleError("malformed", "A rule is a JSON object")
        now = self.clock()
        rule = _clean({"id": "er_" + secrets.token_hex(6), "enabled": True, "delivery": "notice",
                       "content": "excerpt", "bot_chat_only": False, "created": now, "updated": now},
                      fields, require_source=True)
        for key in _FILTERS:
            rule.setdefault(key, [])
        with self._locked() as state:
            if len(state["rules"]) >= MAX_RULES:
                raise RuleError("too_many", f"A bot keeps at most {MAX_RULES} event rules")
            state["rules"].append(rule)
        return dict(rule)

    def update(self, rule_id: Any, fields: Any) -> dict[str, Any]:
        if not isinstance(fields, dict):
            raise RuleError("malformed", "Changes are a JSON object")
        with self._locked() as state:
            for index, rule in enumerate(state["rules"]):
                if rule["id"] == rule_id:
                    changed = _clean(dict(rule), fields, require_source=False)
                    changed["updated"] = self.clock()
                    state["rules"][index] = changed
                    return dict(changed)
        raise RuleError("not_found", "No rule by that id", 404)

    def remove(self, rule_id: Any) -> None:
        with self._locked() as state:
            kept = [rule for rule in state["rules"] if rule["id"] != rule_id]
            if len(kept) == len(state["rules"]):
                raise RuleError("not_found", "No rule by that id", 404)
            state["rules"] = kept
            state["log"] = [entry for entry in state["log"] if entry.get("rule_id") != rule_id]

    # --- What happened -------------------------------------------------------------------

    def log(self, rule_id: Any = None) -> list[dict[str, Any]]:
        """Matched events, newest first, every rule's or one's."""
        entries = self._load()["log"]
        if rule_id is not None:
            entries = [entry for entry in entries if entry.get("rule_id") == rule_id]
        return [{k: v for k, v in entry.items() if k not in ("receipt", "fallback")} for entry in reversed(entries)]

    def admit(self, rule_id: str, key: str, *, past_limit: bool = False) -> str:
        """Whether a matched event goes on: ``new``, ``duplicate`` (its key
        was seen) or ``held`` (the rule handed over RATE_LIMIT events in the
        last RATE_WINDOW_S; ``held_first`` for the first one held in a
        window, which says so in the Bot Chat once). A held event's key is
        kept apart from a handed-over one's, so a retry of it stays held
        (and ``peek`` says held, not duplicate). ``past_limit``: the source
        turn was already skipped, so the event goes on even past the limit,
        and no hold is stamped for it."""
        now = self.clock()
        with self._locked() as state:
            seen = _fresh(state["seen"], now)
            held_keys = _fresh(state["held_keys"], now)
            state["seen"], state["held_keys"] = seen, held_keys
            if key in seen:
                return "duplicate"
            if key in held_keys:
                return "held"
            recent = [at for at in state["rate"].get(rule_id, []) if now - at < RATE_WINDOW_S]
            if len(recent) >= RATE_LIMIT and not past_limit:
                _take(held_keys, key, now)
                held = state["held"].get(rule_id)
                first = not isinstance(held, (int, float)) or now - held >= RATE_WINDOW_S
                if first:
                    state["held"][rule_id] = now
                state["rate"][rule_id] = recent
                return "held_first" if first else "held"
            _take(seen, key, now)
            recent.append(now)
            state["rate"][rule_id] = recent
            return "new"

    def peek(self, rule_id: str, key: str) -> str:
        """What ``admit`` would answer now (``new``, ``duplicate`` or
        ``held``), from a plain read that takes no lock and writes nothing."""
        now = self.clock()
        state = self._load()
        if now - state["seen"].get(key, -SEEN_TTL_S) < SEEN_TTL_S:
            return "duplicate"
        if now - state["held_keys"].get(key, -SEEN_TTL_S) < SEEN_TTL_S:
            return "held"
        recent = [at for at in state["rate"].get(rule_id, []) if now - at < RATE_WINDOW_S]
        return "held" if len(recent) >= RATE_LIMIT else "new"

    def record(self, entry: dict[str, Any]) -> None:
        outcome = entry.get("outcome")
        if outcome not in OUTCOMES:
            raise ValueError("unknown outcome")
        clean = {"at": self.clock(), "outcome": outcome}
        for name in ("rule_id", "rule", "platform", "sender", "chat", "headline", "detail", "delivery", "receipt"):
            value = entry.get(name)
            if isinstance(value, str) and value:
                clean[name] = value[:MAX_FILTER_CHARS]
        fallback = entry.get("fallback")
        if isinstance(fallback, dict) and isinstance(fallback.get("text"), str):
            # A queued wake's notice, should its turn not run: the note (its
            # words already cut to the rule's length) and its push's lines.
            clean["fallback"] = {
                "text": fallback["text"][:MAX_FALLBACK_CHARS],
                "marks": fallback.get("marks") if isinstance(fallback.get("marks"), dict) else {},
                **{name: fallback[name][:MAX_FILTER_CHARS] for name in ("title", "body", "place")
                   if isinstance(fallback.get(name), str)}}
        with self._locked() as state:
            state["log"].append(clean)
            del state["log"][:-LOG_MAX]

    def pending_receipts(self) -> list[str]:
        """The receipt keys of queued wakes still in the log."""
        return [entry["receipt"] for entry in self._load()["log"]
                if entry.get("outcome") == "queued" and isinstance(entry.get("receipt"), str)]

    def settle(self, receipt: str, outcome: str, detail: str) -> None:
        """A queued wake's entry takes what its turn came to. A turn that
        didn't run keeps its notice fallback (and receipt) until ``shown``."""
        if outcome not in OUTCOMES:
            raise ValueError("unknown outcome")
        with self._locked() as state:
            for entry in state["log"]:
                if entry.get("receipt") == receipt and entry.get("outcome") == "queued":
                    entry["outcome"] = outcome
                    entry["detail"] = detail[:MAX_FILTER_CHARS]
                    if outcome == "delivered" or not isinstance(entry.get("fallback"), dict):
                        entry.pop("receipt", None)
                        entry.pop("fallback", None)

    def unshown(self) -> list[tuple[str, dict[str, Any]]]:
        """Settled wakes whose turn didn't run and whose notice isn't written yet."""
        return [(entry["receipt"], entry["fallback"]) for entry in self._load()["log"]
                if entry.get("outcome") != "queued" and isinstance(entry.get("receipt"), str)
                and isinstance(entry.get("fallback"), dict) and isinstance(entry["fallback"].get("text"), str)]

    def shown(self, receipt: str, detail: Callable[[str], str] = lambda detail: detail) -> None:
        """A settled wake's notice is written: its detail says so (``detail``)."""
        with self._locked() as state:
            for entry in state["log"]:
                if entry.get("receipt") == receipt and entry.get("outcome") != "queued":
                    entry["detail"] = detail(entry.get("detail") or "")[:MAX_FILTER_CHARS]
                    entry.pop("receipt", None)
                    entry.pop("fallback", None)

    # --- File --------------------------------------------------------------------------

    def _load(self, *, for_write: bool = False) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            raw = None
        except OSError:
            if for_write:
                raise
            raw = None
        return _normalized(raw)

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _thread_lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            state = self._load(for_write=True)
            before = json.dumps(state, sort_keys=True)
            yield state
            after = json.dumps(state, separators=(",", ":"))
            if json.dumps(state, sort_keys=True) != before or not self.path.exists():
                self._save(after + "\n")

    def _save(self, encoded: str) -> None:
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(encoded)
        temporary.replace(self.path)
        self.path.chmod(0o600)


def valid_source(value: Any) -> bool:
    return isinstance(value, str) and bool(_SOURCE.match(value)) and value not in NOT_SOURCES


def preview_fields(fields: Any) -> dict[str, Any]:
    """Validate a complete unsaved form with the same defaults as add()."""
    if not isinstance(fields, dict):
        raise RuleError("malformed", "A rule is a JSON object")
    return _clean({"enabled": True, "delivery": "notice", "content": "excerpt",
                   "bot_chat_only": False}, fields, require_source=True)


def _clean(rule: dict[str, Any], fields: dict[str, Any], *, require_source: bool) -> dict[str, Any]:
    """``rule`` with ``fields`` applied, every field checked; refuses
    unknown fields so a typo never reads as a rule that matches all."""
    known = {"name", "enabled", "source", "delivery", "content", "bot_chat_only", *_FILTERS}
    unknown = sorted(set(fields) - known)
    if unknown:
        raise RuleError("malformed", f"Unknown rule fields: {', '.join(unknown)}")
    if "source" in fields or require_source:
        source = fields.get("source")
        source = source.strip().lower() if isinstance(source, str) else source
        if not valid_source(source):
            raise RuleError("malformed", "source is the platform the event comes from, such as email, slack "
                                         "or webhook (not a Bot Chat, the terminal or the API)")
        rule["source"] = source
    if "name" in fields:
        name = fields["name"]
        if name is not None and not isinstance(name, str):
            raise RuleError("malformed", "name is text")
        name = " ".join((name or "").split())[:MAX_NAME]
        if name:
            rule["name"] = name
        else:
            rule.pop("name", None)
    for flag in ("enabled", "bot_chat_only"):
        if flag in fields:
            if not isinstance(fields[flag], bool):
                raise RuleError("malformed", f"{flag} is true or false")
            rule[flag] = fields[flag]
    if "delivery" in fields:
        if fields["delivery"] not in DELIVERIES:
            raise RuleError("malformed", "delivery is notice or wake")
        rule["delivery"] = fields["delivery"]
    if "content" in fields:
        if fields["content"] not in CONTENTS:
            raise RuleError("malformed", "content is excerpt or full")
        rule["content"] = fields["content"]
    for name in _FILTERS:
        if name in fields:
            rule[name] = _filter(name, fields[name])
    # A rule moved to another kind of source drops the other kind's filters;
    # naming them for it is refused, so they never read as matching all.
    unused = _WEBHOOK_FILTERS if rule.get("source") != WEBHOOK else _CHAT_FILTERS
    for name in unused:
        if rule.get(name):
            if name in fields:
                raise RuleError("malformed", "routes and events are for a webhook rule; senders and chats for a "
                                             "chat platform's")
            rule[name] = []
    return rule


def _filter(name: str, value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise RuleError("malformed", f"{name} is a list of text")
    items: list[str] = []
    for item in value:
        clean = " ".join(item.split())
        if clean and clean.casefold() not in (seen.casefold() for seen in items):
            if len(clean) > MAX_FILTER_CHARS:
                raise RuleError("malformed", f"each of {name} is at most {MAX_FILTER_CHARS} characters")
            items.append(clean)
    if len(items) > MAX_FILTER_ITEMS:
        raise RuleError("malformed", f"{name} holds at most {MAX_FILTER_ITEMS}")
    return items


def _normalized(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    rules = []
    for rule in raw.get("rules") or []:
        if isinstance(rule, dict) and isinstance(rule.get("id"), str) and _RULE_ID.match(rule["id"]):
            try:
                base = {key: rule[key] for key in ("id", "created", "updated") if key in rule}
                base.setdefault("enabled", True)
                base.setdefault("delivery", "notice")
                base.setdefault("content", "excerpt")
                base.setdefault("bot_chat_only", False)
                fields = {key: rule[key] for key in ("name", "enabled", "source", "delivery", "content",
                                                     "bot_chat_only", *_FILTERS) if key in rule}
                cleaned = _clean(base, fields, require_source=True)
            except RuleError:
                continue
            for key in _FILTERS:
                cleaned.setdefault(key, [])
            rules.append(cleaned)
    log = [entry for entry in raw.get("log") or [] if isinstance(entry, dict) and entry.get("outcome") in OUTCOMES]
    seen, held_keys = (
        {key: at for key, at in (raw.get(name) or {}).items()
         if isinstance(key, str) and isinstance(at, (int, float)) and not isinstance(at, bool)}
        if isinstance(raw.get(name), dict) else {}
        for name in ("seen", "held_keys"))
    rate = {key: [at for at in value if isinstance(at, (int, float))]
            for key, value in (raw.get("rate") or {}).items() if isinstance(value, list)} \
        if isinstance(raw.get("rate"), dict) else {}
    held = {key: at for key, at in (raw.get("held") or {}).items() if isinstance(at, (int, float))} \
        if isinstance(raw.get("held"), dict) else {}
    return {"version": VERSION, "rules": rules[:MAX_RULES], "log": log[-LOG_MAX:], "seen": seen,
            "held_keys": held_keys, "rate": rate, "held": held}


def _fresh(keys: dict[str, float], now: float) -> dict[str, float]:
    return {key: at for key, at in keys.items() if now - at < SEEN_TTL_S}


def _take(keys: dict[str, float], key: str, now: float) -> None:
    keys[key] = now
    while len(keys) > SEEN_MAX:
        keys.pop(next(iter(keys)))
