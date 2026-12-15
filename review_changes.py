"""What a self-improvement review changed (hermes-conduit-desktop#1757).

Hermes' "💾 Self-improvement review" line says only "Memory updated" unless
the profile shows verbose updates, and it names no file. While Hermes sums up
a review (``summarize_background_review_actions``, wrapped in
review_notices), the plugin reads the same tool calls and keeps what each
review added, changed or removed in memory, the user profile and skills, with
the file each change landed in, so Conduit can list them under the review's
card and open the file. ``GET /review-changes`` (dashboard/api/review_changes)
reads them back for a chat.

Only applied writes count, as in Hermes' summary: a failed or staged call
(one waiting for approval) and a tool result the chat already had before the
review are left out.

Kept in the profile's ``conduit-review-changes.json``: the newest
``MAX_REVIEWS`` reviews of the last ``KEEP_S`` seconds. The dashboard loads
this module by path, so it imports nothing from the plugin package.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

FILE_NAME = "conduit-review-changes.json"
MAX_REVIEWS = 300
KEEP_S = 30 * 24 * 3600
MAX_CHANGES = 40
MAX_TEXT = 300
MAX_ID_CHARS = 200
# Memory targets and the file in Hermes' memory folder each one is.
MEMORY_FILES = {"memory": "MEMORY.md", "user": "USER.md"}
AREAS = ("memory", "user", "skill")
ACTIONS = ("added", "changed", "removed")

_MEMORY_ACTIONS = {"add": "added", "replace": "changed", "patch": "changed", "remove": "removed"}
_SKILL_ACTIONS = {
    "create": "added", "patch": "changed", "edit": "changed", "write_file": "changed",
    "remove_file": "removed", "delete": "removed",
}

_lock = threading.Lock()


def _text(value: Any) -> str:
    text = value if isinstance(value, str) else ""
    text = " ".join(text.split())
    return text[:MAX_TEXT] + ("…" if len(text) > MAX_TEXT else "")


def _json(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value) if isinstance(value, str) else None
    except (TypeError, ValueError):
        return None


def _memory_changes(args: dict) -> list[dict]:
    target = args.get("target") if args.get("target") in MEMORY_FILES else "memory"
    ops = args.get("operations")
    ops = [op for op in ops if isinstance(op, dict)] if isinstance(ops, list) and ops else [args]
    changes = []
    for op in ops:
        action = _MEMORY_ACTIONS.get(op.get("action"))
        if not action:
            continue
        change = {"area": target, "action": action}
        new = _text(op.get("content") or op.get("new_text"))
        old = _text(op.get("old_text"))
        if action == "removed":
            new, old = old, ""
        if new:
            change["text"] = new
        if old:
            change["before"] = old
        changes.append(change)
    return changes


def _skill_change(action: Any, name: Any, file_path: Any = None, old: Any = None, new: Any = None) -> Optional[dict]:
    kind = _SKILL_ACTIONS.get(action)
    if not kind or not isinstance(name, str) or not name.strip():
        return None
    change = {"area": "skill", "action": kind, "name": name.strip()[:MAX_ID_CHARS]}
    if isinstance(file_path, str) and file_path.strip():
        change["file"] = file_path.strip()[:MAX_ID_CHARS]
    if _text(new):
        change["text"] = _text(new)
    if _text(old):
        change["before"] = _text(old)
    return change


def _skill_changes(args: dict, result: dict) -> list[dict]:
    if isinstance(result.get("results"), list):
        # The batch shape: only the operations Hermes says it applied.
        if not result.get("operations_applied"):
            return []
        found = (_skill_change(r.get("action"), r.get("name"), r.get("file_path"))
                 for r in result["results"] if isinstance(r, dict) and r.get("success") is True)
        return [change for change in found if change]
    change = _skill_change(args.get("action"), args.get("name"), args.get("file_path"),
                           args.get("old_string"), args.get("new_string"))
    return [change] if change else []


def changes_from(review_messages: Iterable[Any], prior_snapshot: Iterable[Any] = ()) -> list[dict]:
    """The memory and skill writes a review applied, in order, read from its
    agent's messages the way Hermes' summary reads them."""
    prior = {m.get("tool_call_id") for m in prior_snapshot or ()
             if isinstance(m, dict) and m.get("role") == "tool" and m.get("tool_call_id")}
    calls: dict[str, tuple[str, dict]] = {}
    messages = [m for m in review_messages or () if isinstance(m, dict)]
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or ():
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict) or function.get("name") not in ("memory", "skill_manage"):
                continue
            args = _json(function.get("arguments"))
            if call.get("id"):
                calls[call["id"]] = (function["name"], args if isinstance(args, dict) else {})
    changes: list[dict] = []
    for message in messages:
        call_id = message.get("tool_call_id")
        if message.get("role") != "tool" or call_id in prior or call_id not in calls:
            continue
        result = _json(message.get("content"))
        if not isinstance(result, dict) or not result.get("success") or result.get("staged"):
            continue
        tool, args = calls[call_id]
        changes.extend(_memory_changes(args) if tool == "memory" else _skill_changes(args, result))
    return changes[:MAX_CHANGES]


def with_paths(changes: list[dict], memory_dir: Any, find_skill: Optional[Callable[[str], Any]] = None) -> list[dict]:
    """Each change with ``path``, the file on the host it landed in, where
    there still is one: MEMORY.md or USER.md, or the skill's file
    (``find_skill`` is Hermes' ``_find_skill``, which gives the skill's folder)."""
    out = []
    for change in changes:
        change = dict(change)
        if change["area"] in MEMORY_FILES:
            change["path"] = str(Path(memory_dir) / MEMORY_FILES[change["area"]])
        elif find_skill is not None and not (change["action"] == "removed" and "file" not in change):
            try:
                found = find_skill(change["name"])
            except Exception:  # noqa: BLE001 - a path is a convenience; the change still shows
                found = None
            folder = found.get("path") if isinstance(found, dict) else None
            if folder is not None:
                path = Path(folder) / (change.get("file") or "SKILL.md")
                if change["action"] == "removed":
                    path = Path(folder) / "SKILL.md"
                change["path"] = str(path)
                change["folder"] = str(folder)
        out.append(change)
    return out


def summary_of(actions: Iterable[Any]) -> str:
    """Hermes' summary of a review's actions (``_publish_review_summary``)."""
    return " · ".join(dict.fromkeys(a for a in actions or () if isinstance(a, str)))


def clean_change(raw: Any) -> Optional[dict]:
    """A kept change as the route sends it, or None for a damaged one."""
    if not isinstance(raw, dict) or raw.get("area") not in AREAS or raw.get("action") not in ACTIONS:
        return None
    change = {"area": raw["area"], "action": raw["action"]}
    for key in ("name", "file", "text", "before", "path", "folder"):
        if isinstance(raw.get(key), str) and raw[key]:
            change[key] = raw[key][:4096]
    if change["area"] == "skill" and "name" not in change:
        return None
    return change


class ReviewChanges:
    """The profile's kept reviews."""

    def __init__(self, home: Any, now: Callable[[], float] = time.time):
        self.path = Path(home) / FILE_NAME
        self._now = now

    def _read(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        reviews = data.get("reviews") if isinstance(data, dict) else None
        return [r for r in reviews if isinstance(r, dict)] if isinstance(reviews, list) else []

    def _write(self, reviews: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".conduit-review-changes-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"reviews": reviews}, handle, ensure_ascii=False)
            os.replace(temp, self.path)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise

    def record(self, session_id: Any, actions: list[str], changes: list[dict]) -> Optional[dict]:
        """Keeps one review's changes for its chat; nothing for a review that
        changed nothing Conduit can list."""
        if not changes:
            return None
        review = {
            "id": uuid.uuid4().hex[:16],
            "session_id": str(session_id or "")[:MAX_ID_CHARS],
            "at": self._now(),
            # Hermes' summary as its review line shows it, after "💾 Self-improvement review: ".
            "summary": summary_of(actions),
            "changes": changes[:MAX_CHANGES],
        }
        with _lock:
            cutoff = self._now() - KEEP_S
            reviews = [r for r in self._read() if isinstance(r.get("at"), (int, float)) and r["at"] >= cutoff]
            reviews.append(review)
            self._write(reviews[-MAX_REVIEWS:])
        return review

    def for_sessions(self, session_ids: Iterable[str], limit: int = 50) -> list[dict]:
        """The kept reviews of the chat that goes by ``session_ids``, newest first."""
        ids = {s for s in session_ids if isinstance(s, str) and s}
        if not ids:
            return []
        out = []
        cutoff = self._now() - KEEP_S
        for review in reversed(self._read()):
            if review.get("session_id") not in ids or not isinstance(review.get("at"), (int, float)):
                continue
            # A profile that stopped reviewing still lets its month go.
            if review["at"] < cutoff:
                continue
            changes = [c for c in map(clean_change, review.get("changes") or []) if c]
            if not changes:
                continue
            summary = review.get("summary") if isinstance(review.get("summary"), str) else ""
            out.append({"id": str(review.get("id") or ""), "at": review["at"], "summary": summary, "changes": changes})
            if len(out) >= limit:
                break
        return out
