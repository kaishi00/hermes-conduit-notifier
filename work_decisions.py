"""Optional, short-lived evidence that a Bot Chat decision was acted on.

Never grants permission, changes a proposal or sends anything. An explicitly
linked dispatch must reach each worker in a new turn. Require a recorded
successful step, an explicit worker confirmation with evidence, a successful
report, AND the coordinator's independent verification. Only then may the
replay layer abbreviate a *repeat*. No receipt is reconstructed after restart.
"""
from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
import json
import sqlite3
import threading
from typing import Any, NamedTuple, TypeGuard

from . import work_coord, work_replay, work_store


class Action(NamedTuple):
    revision: str
    session: str
    item: str
    prompt: str
    evidence: str = ""
    turn: float = 0
    succeeded: tuple[str, str] | None = None


_lock = threading.Lock()
Key = tuple[Path, str, str]  # registry, coordinator session, proposal
_actions: OrderedDict[tuple[Key, str], Action] = OrderedDict()
_verified: OrderedDict[Key, str] = OrderedDict()


def clear() -> None:
    with _lock:
        _actions.clear()
        _verified.clear()


def forget(home: Path, chat: str) -> None:
    # A new user message may narrow or reverse the scope in arbitrary words.
    with _lock:
        for key in list(_verified):
            if key[:2] == (home, chat):
                del _verified[key]
        for key in list(_actions):
            if key[0][:2] == (home, chat):
                del _actions[key]


def _key(store: work_store.Store, chat: str, row: dict) -> Key:
    return store.home, chat, row["id"]


def eligible(row: dict | None) -> TypeGuard[dict]:
    # No inferred decisions: never a refusal, dismissal, free-form correction,
    # annotation, speculative default or a question belonging to another chat.
    if not row or row.get("chat") or row.get("source") or row.get("going_ahead") or row.get("new"):
        return False
    refs = work_store.proposal_refs(row)
    choices = work_store.proposal_choices(row)
    # The choices as asked, not their JSON, which writes an ellipsis as an escape.
    if len(row["text"]) > work_coord.PROPOSAL_CHARS or any(
            token in text for text in (row["text"], *choices) for token in ("://", "@session:", "MEDIA:", "…")):
        return False
    if not refs or not row.get("answered_at") or not all(ref.startswith("W") for ref in refs):
        return False
    if row["status"] == "approved":
        return not choices and not row["answer"]
    return row["status"] == "answered" and bool(row["answer"]) and row["answer"] in choices


def dispatched(store: work_store.Store, chat: str, row: dict, ref: str, session: str, item: str, words: str) -> None:
    key = _key(store, chat, row)
    with _lock:
        _verified.pop(key, None)
        _actions[key, ref] = Action(work_replay.fingerprint(row), session, item, work_replay.fingerprint(words))
        _actions.move_to_end((key, ref))
        while len(_actions) > 256:
            _actions.popitem(last=False)


def observed(home: Path, work: work_store.Work, tool: str, call: str, ok: bool, result: Any) -> None:
    """A successful hook alone isn't enough: terminal can return a nonzero exit."""
    if tool not in ("terminal", "execute_code", "write_file", "patch"):
        return
    with _lock:
        matches = [(key, action) for key, action in _actions.items()
                   if key[0][:2] == (home, work.coordinator) and key[1] == work.ref and action.session == work.session_id]
    if not matches:
        return
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            result = None
    valid = ok and isinstance(result, dict) and not result.get("error")
    if valid and tool in ("terminal", "execute_code"):
        valid = type(result.get("exit_code")) is int and result["exit_code"] == 0
    elif valid:
        valid = result.get("verified") is True and result.get("success") is not False
    with _lock:
        for key, action in matches:
            if _actions.get(key) != action:
                continue
            if not valid:
                _actions.pop(key)
                _verified.pop(key[0], None)
            elif not action.evidence:
                _actions[key] = action._replace(succeeded=(tool, call))


def _proof(store: work_store.Store, work: work_store.Work, row: dict, action: Action) -> bool:
    if (work.session_id != action.session or action.revision != work_replay.fingerprint(row)
            or work.error or work.left_alone_at or work.closed_at or work.pinned_at):
        return False
    sends = store.outbox_rows(work.ref, "send")
    if not sends or sends[-1]["id"] != action.item:
        return False
    send = sends[-1]
    if send['outcome']=='queued':
        from . import work_runtime
        if not work_runtime.enabled(store.home) or not send['accepted_at'] or send['accepted_at']>work.turn_at:return False
        if _latest_prompts(store.home,[action.session]).get(action.session)!=action.prompt:return False
    elif send['outcome']!='accepted':return False
    if (send["target"] != action.session or not send["delivered_at"]
            or not row["answered_at"] < send["created_at"] <= work.turn_at):
        return False
    if not action.evidence:
        prompts = work_coord._turn_prompts(store.home, action.session)
        if not prompts or len(prompts) != 1 or prompts[0][0] != send["text"]:
            return False  # not this exact dispatch's turn, or a correction arrived
    steps = store.steps(work.ref, limit=101)
    if len(steps) == 101 and steps[0]["started_at"] >= work.turn_at:
        return False  # cannot bound the proof to a complete journal
    # Don't count a checklist, a read of the board, an open/failed step or
    # work in an older turn. Tool success corroborates execution; it does
    # not verify the external outcome. The coordinator checks that separately.
    steps = [s for s in steps if s["started_at"] >= work.turn_at and s["session_id"] == action.session]
    return (bool(steps) and all(s["ended_at"] and s["outcome"] == "ok" for s in steps)
            and any((s["tool"], s["tool_call_id"]) == action.succeeded for s in steps))


def applied(store: work_store.Store, work: work_store.Work, row: dict, evidence: str) -> bool:
    key = _key(store, work.coordinator, row), work.ref
    with _lock:
        action = _actions.get(key)
    if not action or action.evidence or work.status != "running" or not _proof(store, work, row, action):
        return False
    with _lock:
        if _actions.get(key) != action:
            return False
        _actions[key] = action._replace(evidence=work_replay.fingerprint(evidence), turn=work.turn_at)
    return True


def _latest_prompts(home: Path, sessions: list[str]) -> dict[str, str]:
    """A correction can already be saved but not yet imported into the ledger.

    Read each target's newest user row in one snapshot. Even a queued steer,
    compaction, an unreadable transcript or an ambiguous row must fail full.
    Only digests of prompt text leave this function.

    This runs before the coordinator's turn, so it waits 200 ms for a busy
    database, not the second other readers do: missing it only shows the
    decision in full. So does an older messages table with no active or
    display_kind column, where a steer can't be told from a prompt.
    """
    try:
        db = sqlite3.connect((home / "state.db").as_uri() + "?mode=ro", uri=True, timeout=0.2)
        try:
            db.execute("BEGIN")
            stamps = {}
            for session in sessions:
                row = db.execute("SELECT content, active, display_kind FROM messages WHERE session_id = ? "
                                 "AND role = 'user' ORDER BY id DESC LIMIT 1", (session,)).fetchone()
                if not row or row[1] != 1 or row[2] == "steer" or not isinstance(row[0], str):
                    return {}
                stamps[session] = work_replay.fingerprint(row[0])
            return stamps
        finally:
            db.close()
    except (sqlite3.Error, ValueError):
        return {}


def _state(home: Path, row: dict, works: dict, events: dict, policy: str,
           expected: dict[str, str] | None = None) -> str:
    parts = []
    sessions = []
    for ref in work_store.proposal_refs(row):
        work = works.get(ref)
        if (not work or ref not in events or work.status != "done" or not work.last_result
                or (work.progress or {}).get("screen") or work.reopened_at > work.turn_at):
            return ""
        parts.append((vars(work) | {"seen_at": 0}, events[ref]))
        sessions.append(work.session_id)
    prompts = _latest_prompts(home, sessions)
    if len(prompts) != len(sessions) or (expected is not None and prompts != expected):
        return ""
    return work_replay.fingerprint(row, policy, parts, prompts)


def verify(store: work_store.Store, chat: str, row: dict, evidence: Any, policy: str, since: float) -> bool:
    refs = work_store.proposal_refs(row)
    if not isinstance(evidence, dict) or set(evidence) != set(refs):
        return False
    key = _key(store, chat, row)
    works, events = {}, {}
    with _lock:
        actions = {ref: _actions.get((key, ref)) for ref in refs}
    for ref, action in actions.items():
        work = store.get(ref)
        proof = evidence[ref]
        if (not action or not action.evidence or not work or work.coordinator != chat
                or work.turn_at != action.turn or not isinstance(proof, str)
                or work_replay.fingerprint(proof) != action.evidence or not _proof(store, work, row, action)):
            return False
        works[ref] = work
        events[ref] = store.events(ref, since=since, kinds=work_coord.BOARD_KINDS, limit=40)
        if len(events[ref]) == 40 and events[ref][0]["at"] >= row["answered_at"]:
            return False
        if not any(e["kind"] == "changed" and e["who"] == "worker" and e["text"] == proof
                   and e["source"] == f"session:{work.session_id}" and e["at"] >= action.turn for e in events[ref]):
            return False
        if any((e["kind"] == "user" and e["at"] >= row["answered_at"]) or
               (e["kind"] == "sent" and e["at"] > action.turn and e["source"].split(":")[1:2] != [action.item])
               for e in events[ref]):
            return False
    expected = {action.session: action.prompt for action in actions.values() if action}
    version = _state(store.home, row, works, events, policy, expected)
    with _lock:
        if not version or any(_actions.get((key, ref)) != action for ref, action in actions.items()):
            return False
        # One verification only: a later correction cannot be cleared by
        # resubmitting the original worker evidence against a different state.
        for ref in refs:
            _actions.pop((key, ref))
        _verified[key] = version
        _verified.move_to_end(key)
        while len(_verified) > 128:
            _verified.popitem(last=False)
    return True


def verified(store: work_store.Store, chat: str, row: dict, works: dict, events: dict, policy: str) -> str:
    key = _key(store, chat, row)
    with _lock:
        expected = _verified.get(key)
    if expected and expected == _state(store.home, row, works, events, policy):
        return expected
    with _lock:
        if _verified.get(key) == expected:
            _verified.pop(key, None)
    return ""
