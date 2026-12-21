"""Call-scoped Watch memory. A grant may lose access, never gain it back.

The phone authorizes a random scope on a new call. A Watch can switch it
OFF using its existing sealed grant; the phone can do so independently,
even before the grant arrives. Neither operation ends the grant itself.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

from fastapi import HTTPException, Request, Response

from . import core, memory, watch_jobs

router = core.router
TOOL = "watch_memory"
_OFF, _CONTEXT, _RECALL = range(3)
_SCOPE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _valid(scope: Any) -> bool:
    return isinstance(scope, str) and _SCOPE.fullmatch(scope) is not None


def _database() -> Path:
    # Called inside the dashboard's resolved profile scope. The same home,
    # even under an alias, shares the tombstone across gateway restarts.
    return core._pairing_state_path().parent.resolve() / "conduit-watch-memory.sqlite3"


def _level(path: Path, scope: str, ceiling: Optional[int] = None) -> int:
    """One small digest + ceiling per call; never persist grants or facts.

    The UUID has no authenticated creation time. Don't age out denials: an
    arbitrarily late renewal must not be mistaken for a new call. A single
    SQL statement merges simultaneous writes from separate processes.
    """
    key = hashlib.sha256(scope.encode("ascii")).digest()
    with closing(sqlite3.connect(path, timeout=1.0)) as db, db:
        if ceiling is not None:
            db.execute("CREATE TABLE IF NOT EXISTS scopes (id BLOB PRIMARY KEY, "
                       "level INTEGER NOT NULL CHECK(level IN (0,1,2))) WITHOUT ROWID")
            db.execute("INSERT INTO scopes(id, level) VALUES (?, ?) ON CONFLICT(id) "
                       "DO UPDATE SET level = min(scopes.level, excluded.level)", (key, ceiling))
        row = db.execute("SELECT level FROM scopes WHERE id = ?", (key,)).fetchone()
        return row[0] if row and row[0] in (_CONTEXT, _RECALL) else _OFF


class Permission:
    def __init__(self, path: Path, scope: str, recall: bool) -> None:
        self.path = path
        self.scope = scope
        self.ceiling = _RECALL if recall else _CONTEXT

    def permits(self, grant: Any, op: str) -> bool:
        try:
            needed = _RECALL if op == "recall" else _CONTEXT
            return (grant.permission is self and TOOL in grant.tools and self.ceiling >= needed
                    and _level(self.path, self.scope) >= needed
                    and not grant.closed.is_set() and time.monotonic() < grant.expires_at)
        except (OSError, sqlite3.Error):
            return False


def admit(body: dict, previous: Any) -> Optional[Permission]:
    scope, recall = body.get("memory_scope"), body.get("memory_recall")
    if not isinstance(scope, str) or not _valid(scope) or type(recall) is not bool:
        return None
    try:
        path = _database()
        if previous is not None:
            prior = previous.permission
            if (prior is None or prior.path != path or prior.scope != scope
                    or previous.closed.is_set() or time.monotonic() >= previous.expires_at):
                return None
        permission = Permission(path, scope, recall)
        level = _level(path, scope, permission.ceiling)
        if level:
            permission.ceiling = level
            return permission
    except (OSError, sqlite3.Error, RuntimeError, ImportError):
        # Permission storage is optional for a call, mandatory for memory.
        core.logger.warning("Watch memory consent unavailable; continuing without memory")
    return None


def denied() -> dict:
    return {"ok": False, "status": 403, "detail": "Watch memory is unavailable for this call"}


def _revoke(path: Path, scope: str) -> dict:
    _level(path, scope, _OFF)
    return {"ok": True, "memory_scope": scope, "revoked": True}


def _fetch(grant: Any, permission: Permission, op: str, query: Optional[str]) -> dict:
    def read(key: str, limiter: str) -> dict:
        if _database() != permission.path or not permission.permits(grant, op):
            return denied()
        if op == "context":
            result = memory.memory_context(key, limiter_key=limiter)
            context = result.get("context") or ""
            # The legacy builtin path clips at a character boundary. Drop
            # its possible fragment, and omit an oversized relay body rather
            # than cut a qualification off a fact. Allow for JSON escaping.
            if context.endswith("…"):
                context = context.rpartition("\n")[0]
            if len(json.dumps(context, ensure_ascii=False).encode("utf-8")) > 17_000:
                context = ""
            return {"context": context, "recall": result.get("recall") is True and permission.permits(grant, "recall")}
        result = memory.run_memory_recall(query, key, limiter_key=limiter)
        return {"results": result.get("results") or ""}

    with core._profile_scope(grant.profile):
        token = memory._watch_read_allowed.set(lambda: permission.permits(grant, op))
        try:
            return memory._memory_job(grant.profile, read)()
        finally:
            memory._watch_read_allowed.reset(token)


def run(grant: Any, request: dict) -> dict:
    args = request.get("args")
    permission = grant.permission
    if (permission is None or TOOL not in grant.tools or set(request) != {"tool", "args"}
            or not isinstance(args, dict) or args.get("memory_scope") != permission.scope
            or grant.closed.is_set() or time.monotonic() >= grant.expires_at):
        return denied()
    op, query = args.get("op"), args.get("query")
    expected = {"op", "memory_scope"}
    if op == "recall":
        expected.add("query")
        if not isinstance(query, str) or not query.strip():
            return denied()
    if op not in ("check", "revoke", "context", "recall") or set(args) != expected:
        return denied()
    try:
        if op == "revoke":
            return {**_revoke(permission.path, permission.scope), "op": op}
        if not permission.permits(grant, op):
            return denied()
        answer = {"ok": True, "op": op, "memory_scope": permission.scope}
        if op == "check":
            return {**answer, "allowed": True}
        future = memory._memory_executor.submit(_fetch, grant, permission, op, query)
        try:
            result = future.result(timeout=memory.MEMORY_TIMEOUT_S + 2.0)
        except FutureTimeoutError:
            future.cancel()
            return {"ok": False, "status": 504, "detail": "Watch memory timed out"}
        if not permission.permits(grant, op) or result.get("ok") is False:
            return denied()
        return {**answer, **result}
    except core.TokenError as exc:
        if exc.status == 403:
            return denied()
        return {"ok": False, "status": exc.status, "detail": "Watch memory unavailable"}
    except Exception as exc:  # noqa: BLE001 — don't echo a query or provider error
        core.logger.warning("Watch memory unavailable (%s)", type(exc).__name__)
        return {"ok": False, "status": 503, "detail": "Watch memory unavailable"}


@router.post("/watch-tools/memory-off")
@core.follows_chats
async def post_watch_memory_off(request: Request, response: Response, profile: Optional[str] = None) -> dict:
    no_store = {"Cache-Control": "no-store"}
    response.headers.update(no_store)
    profile = await core._conduit_route_profile_no_store(request, profile)
    body = await core._read_json_body(request, 512)
    if not isinstance(body, dict) or set(body) != {"memory_scope"} or not _valid(body["memory_scope"]):
        raise HTTPException(status_code=400, detail="Expected a call memory scope", headers=no_store)

    def revoke() -> dict:
        ticket_home = core._native_ticket_home(request)
        if ticket_home is not None:
            watch_jobs._check_ticket_home(ticket_home, profile, "memory-off")
        return _revoke(_database(), body["memory_scope"])

    try:
        return await core._run_scoped(profile, revoke)
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=no_store)
    except (OSError, sqlite3.Error, RuntimeError, ImportError):
        raise HTTPException(status_code=503, detail="Watch memory change not saved", headers=no_store)
