"""Shorten workstream rows only against this coordinator's actual replay.

The cache is a receipt, not a guess that a turn got through. It holds no
prompt text. Every digest back to the last full one must still be present,
in order, in the injected part of consecutive user rows. A restart, gap,
compaction, unrelated chat or older Hermes therefore just costs a full note.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
from pathlib import Path
import threading
from typing import Any, Callable, NamedTuple

from . import standing_notes


class Receipt(NamedTuple):
    policy: str
    versions: dict[str, str]
    chain: tuple[tuple[int, str], ...]


_lock = threading.Lock()
_recent: OrderedDict[tuple[Path, str], Receipt] = OrderedDict()
CHATS = 64
REFRESH = 12
HEAD = "Bot workstreams.\n"
REMINDER = ("Same: details unchanged from above. If missing, use work_read before acting. "
            "For the current roster use work_list.")


def clear() -> None:
    with _lock:
        _recent.clear()


def fingerprint(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _matches(history: Any, chain: tuple[tuple[int, str], ...]) -> bool:
    if not isinstance(history, list) or not history or len(chain) >= REFRESH:
        return False
    # Upstream passes list(messages), including the unstamped current user
    # turn. Never count its words, a tool return, or a summary as proof.
    rows = history[-standing_notes.SCAN_MESSAGES:]
    last = rows[-1]
    if not isinstance(last, dict) or last.get("role") != "user" or last.get("api_content") or last.get("_compressed_summary"):
        return False
    rows.pop()
    needed = iter(reversed(chain))
    length, expected = next(needed)
    for row in reversed(rows):
        if not isinstance(row, dict) or row.get("_compressed_summary"):
            return False
        if row.get("role") != "user":
            continue
        clean, sent = row.get("content"), row.get("api_content")
        if not isinstance(clean, str) or not isinstance(sent, str) or not sent.startswith(clean + "\n\n"):
            return False
        # Exact bounded block, not a substring in the user's message, a
        # cut-off digest, or a lookalike pasted before the real one.
        extra = sent[len(clean):]
        marker = "\n\n" + HEAD
        start = extra.find(marker)
        if start < 0 or start != extra.rfind(marker):
            return False
        start += 2
        end = start + length
        if end != len(extra) and not extra.startswith("\n\n", end):
            return False
        if fingerprint(extra[start:end]) != expected:
            return False
        pair = next(needed, None)
        if pair is None:
            return True
        length, expected = pair
    return False


def render(home: Path, session_id: str, history: Any, policy: str, versions: dict[str, str],
           full: str, shortened: Callable[[set[str]], str]) -> str:
    """The caller already built the normal, budgeted digest; never edit history."""
    key = (home, session_id)
    with _lock:
        prior = _recent.get(key)
    note, chain = full, ()
    if prior and prior.policy == policy and _matches(history, prior.chain):
        same = {ref for ref, value in versions.items() if prior.versions.get(ref) == value}
        if same:
            candidate = shortened(same)
            if len(candidate) < len(full):
                note, chain = candidate, prior.chain
    with _lock:
        _recent[key] = Receipt(policy, versions, chain + ((len(note), fingerprint(note)),))
        _recent.move_to_end(key)
        while len(_recent) > CHATS:
            _recent.popitem(last=False)
    return note
