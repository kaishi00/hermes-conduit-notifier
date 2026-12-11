"""The bot directory: who has what, for one Hermes installation (Bot directory, stage 1).

Each entry is one bot's claim about a resource: it **has** a copy, **maintains** the source of truth, or **can
get** it on demand. An entry describes the resource, never its contents: a title, a short summary, a category,
aliases the registering bot wrote, and where it lives by name. Bots find entries with no model call (an FTS5
search over title, summary, aliases and category), then ask the owner through the asks they already have.

The directory is a discovery mechanism, never an authorization mechanism (Eric, 2026-11-30): discovering that
a bot maintains something gives no other bot any right to it. Contents only move through an ask, decided by the
bot asked, as asks are today.

Who may discover an entry is decided before ranking, by the profile asking (taken from the session, never from
the model): ``private`` (the owner bot and the user), ``selected`` (bots the user named) or ``my_bots`` (every
bot on this installation). Each category has a policy the user sets once; normal categories start at
``my_bots``, sensitive ones (identity documents, health, finance, accounts and access) at ``private``. A bot can
only narrow an entry; only the user widens. An entry a bot can't discover is absent from its results.

Two signals of different confidence are kept apart from demand: the owner's confirmation (registered,
reaffirmed, or ``provided`` in answer to an ask), which alone clears "needs confirmation", and the automated
existence check of a local file or folder, which only says it's still there. Demand (``found``, ``asked``)
ranks entries and never counts as freshness. An entry is never retired for age: past its check interval it's
marked as needing confirmation and stays findable.

Every entry carries what a later sync between the user's own installations needs from day one: a UUIDv7 id,
the installation it came from (``origin``, minted once and kept in the file), a revision that goes up on every
change (a visibility or policy change included) and a tombstone when it's removed. Only the owning
installation writes an entry.

The file is ``conduit-directory/directory.db`` in the root Hermes home, shared by every profile there.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import sqlite_journal

FOLDER = "conduit-directory"
FILE = "directory.db"

CATEGORIES = ("documents", "identity", "health", "finance", "access", "inventories", "knowledge", "duties")
CATEGORY_NAMES = {"documents": "documents", "identity": "identity documents", "health": "health",
                  "finance": "finance", "access": "accounts and access", "inventories": "inventories",
                  "knowledge": "knowledge", "duties": "duties"}
SENSITIVE_CATEGORIES = frozenset({"identity", "health", "finance", "access"})
RELATIONS = ("has", "maintains", "can_get")
RELATION_WORDS = {"has": "has", "maintains": "maintains", "can_get": "can get"}
LEVELS = ("private", "selected", "my_bots")
LEVEL_NAMES = {"private": "Private", "selected": "Selected bots", "my_bots": "My bots"}
ENTRY_STATES = ("provided", "no_longer_held", "moved")

TITLE_CHARS = 80
SUMMARY_CHARS = 240
ALIASES = 8
ALIAS_CHARS = 40
VIA_CHARS = 160
MAX_LIVE = 60  # live entries per bot, stale ones included; nothing is dropped automatically
DEFAULT_CHECK_DAYS = 180
CHECK_WORDS = {"default": DEFAULT_CHECK_DAYS, "yearly": 365, "rare": 3 * 365}
MAX_CHECK_DAYS = 10 * 365
FIND_LIMIT = 5
PHRASINGS = 3
TOMBSTONE_KEEP_S = 365 * 86400.0
SWEEP_EVERY_S = 86400.0
OVERLAP = 0.5  # share of words two "maintains" entries have in common to count as the same thing

_WORD = re.compile(r"[^\W_]+", re.UNICODE)


class DirectoryError(ValueError):
    """A request the directory refuses, with the words to say why."""


def root_of(home: Any) -> Path:
    """The root Hermes home of a profile's home: profiles/<name> taken off."""
    home = Path(home)
    return home.parent.parent if home.parent.name == "profiles" and home.name else home


def uuid7(now: Optional[float] = None) -> str:
    """A UUIDv7: 48 bits of Unix milliseconds, then random bits, so ids sort by when they were made."""
    ms = int((time.time() if now is None else now) * 1000) & ((1 << 48) - 1)
    rand = int.from_bytes(secrets.token_bytes(10), "big")
    value = (ms << 80) | (0x7 << 76) | ((rand >> 68) & 0xFFF) << 64 | (0b10 << 62) | (rand & ((1 << 62) - 1))
    text = f"{value:032x}"
    return f"{text[:8]}-{text[8:12]}-{text[12:16]}-{text[16:20]}-{text[20:]}"


def words(text: Any) -> list[str]:
    return [word.casefold() for word in _WORD.findall(str(text or ""))]


def clean_line(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit].strip()


def truthy(value: Any) -> bool:
    """A yes from a model or a client: true, 1 or yes; "false" or "no" is no, not a non-empty string."""
    if isinstance(value, str):
        return value.strip().casefold() in {"true", "1", "yes", "y"}
    return bool(value)


def check_days(value: Any) -> int:
    """A check interval in days from a word (default, yearly, rare) or a number of days."""
    if value is None or value == "":
        return DEFAULT_CHECK_DAYS
    if isinstance(value, str) and value.strip().casefold() in CHECK_WORDS:
        return CHECK_WORDS[value.strip().casefold()]
    try:
        days = int(float(value))
    except (TypeError, ValueError, OverflowError):
        raise DirectoryError("check_every is default, yearly, rare or a number of days.") from None
    if days < 7 or days > MAX_CHECK_DAYS:
        raise DirectoryError(f"check_every is between 7 and {MAX_CHECK_DAYS} days.")
    return days


def narrower(first: tuple[str, frozenset], second: tuple[str, frozenset]) -> tuple[str, frozenset]:
    """The narrower of two visibilities (level, bots): private < selected < my_bots; two selected lists meet."""
    (level_a, bots_a), (level_b, bots_b) = first, second
    if "private" in (level_a, level_b):
        return "private", frozenset()
    if level_a == "selected" and level_b == "selected":
        both = bots_a & bots_b
        return ("selected", both) if both else ("private", frozenset())
    if level_a == "selected":
        return level_a, bots_a
    if level_b == "selected":
        return level_b, bots_b
    return "my_bots", frozenset()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS entries (
    id TEXT PRIMARY KEY,
    origin TEXT NOT NULL,
    owner TEXT NOT NULL,
    rev INTEGER NOT NULL DEFAULT 1,
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    relation TEXT NOT NULL DEFAULT 'has',
    category TEXT NOT NULL DEFAULT 'documents',
    sensitive INTEGER NOT NULL DEFAULT 0,
    visibility TEXT NOT NULL DEFAULT 'category',
    bots TEXT NOT NULL DEFAULT '[]',
    visibility_by TEXT NOT NULL DEFAULT 'bot',
    aliases TEXT NOT NULL DEFAULT '[]',
    via TEXT NOT NULL DEFAULT '',
    check_days INTEGER NOT NULL DEFAULT 180,
    source TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    confirmed_at REAL NOT NULL DEFAULT 0,
    confirmed_how TEXT NOT NULL DEFAULT '',
    checked_at REAL NOT NULL DEFAULT 0,
    check_ok INTEGER,
    flag TEXT NOT NULL DEFAULT '',
    flag_detail TEXT NOT NULL DEFAULT '',
    found INTEGER NOT NULL DEFAULT 0,
    asked INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    deleted_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS entries_owner ON entries (owner, deleted);
CREATE TABLE IF NOT EXISTS policy (category TEXT PRIMARY KEY, level TEXT NOT NULL, bots TEXT NOT NULL DEFAULT '[]',
                                   updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS metrics (name TEXT PRIMARY KEY, count INTEGER NOT NULL DEFAULT 0);
"""

_FTS = ("CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(id UNINDEXED, title, summary, aliases, "
        "category, tokenize='porter unicode61')")

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
# Per-(realpath, st_dev, st_ino) schema init cache -> (PRAGMA schema_version, FTS5 available).
_schema_ready: dict[tuple[str, int, int], tuple[int, bool]] = {}
_schema_lock = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(str(path), threading.Lock())


def _file_identity(path: Path) -> Optional[tuple[str, int, int]]:
    try:
        real = os.path.realpath(path)
        st = os.stat(real)
        if st.st_ino == 0:
            return None
        return (real, st.st_dev, st.st_ino)
    except OSError:
        return None


class Directory:
    """The directory of the installation whose root home is ``root``."""

    def __init__(self, root: Any, *, clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self.path = self.root / FOLDER / FILE
        self.clock = clock
        self._fts: Optional[bool] = None

    # --- the file -------------------------------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        ident = _file_identity(self.path)
        con = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=10000")
            try:
                sqlite_journal.apply(con, self.path)
            except sqlite3.DatabaseError:
                pass
            ver = con.execute("PRAGMA schema_version").fetchone()[0]
            with _schema_lock:
                cached = _schema_ready.get(ident) if ident is not None else None
            if cached is not None and cached[0] == ver:
                if self._fts is None:
                    self._fts = cached[1]
            else:
                con.executescript(_SCHEMA)
                if self._fts is None:
                    try:
                        con.execute(_FTS)
                        self._fts = True
                    except sqlite3.OperationalError as exc:
                        msg = str(exc).lower()
                        if "no such module" in msg or "fts5" in msg:
                            # a SQLite built without FTS5: words are matched by hand
                            self._fts = False
                        else:
                            raise
                elif self._fts:
                    con.execute(_FTS)
                ident = _file_identity(self.path)
                if ident is not None:
                    ver = con.execute("PRAGMA schema_version").fetchone()[0]
                    with _schema_lock:
                        if len(_schema_ready) >= 256:
                            _schema_ready.clear()
                        _schema_ready[ident] = (ver, bool(self._fts))
        except BaseException:
            con.close()
            raise
        return con

    def _run(self, work: Callable[[sqlite3.Connection], Any]) -> Any:
        with _lock_for(self.path):
            con = self._connect()
            try:
                con.execute("BEGIN IMMEDIATE")
                try:
                    out = work(con)
                except BaseException:
                    con.execute("ROLLBACK")
                    raise
                con.execute("COMMIT")
                return out
            finally:
                con.close()

    def _read(self, work: Callable[[sqlite3.Connection], Any]) -> Any:
        ident = _file_identity(self.path)
        with _schema_lock:
            cached = _schema_ready.get(ident) if ident is not None else None
        if cached is not None:
            con: Optional[sqlite3.Connection] = None
            verified = False
            try:
                con = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=10,
                                      isolation_level=None)
                con.row_factory = sqlite3.Row
                con.execute("PRAGMA busy_timeout=10000")
                con.execute("PRAGMA query_only=1")
                if con.execute("PRAGMA schema_version").fetchone()[0] == cached[0]:
                    if self._fts is None:
                        self._fts = cached[1]
                    verified = True
                    return work(con)
            except sqlite3.OperationalError:
                # A WAL database missing its -shm file cannot open read-only;
                # fall through to _connect() so read-write open can recover it.
                if verified:
                    raise
            finally:
                if con is not None:
                    con.close()
        con = self._connect()
        try:
            return work(con)
        finally:
            con.close()

    def origin(self) -> str:
        """This installation's id in the directory, minted once and kept."""
        def mint(con: sqlite3.Connection) -> str:
            row = con.execute("SELECT value FROM meta WHERE key = 'origin'").fetchone()
            if row:
                return str(row["value"])
            value = uuid7(self.clock())
            con.execute("INSERT INTO meta (key, value) VALUES ('origin', ?)", (value,))
            return value
        return self._run(mint)

    def count(self, name: str, by: int = 1) -> None:
        """Adds to a metric (finds, hits, asks from a find, entry states, removals by the user...)."""
        try:
            self._run(lambda con: con.execute(
                "INSERT INTO metrics (name, count) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET count = count + ?",
                (name, by, by)))
        except sqlite3.Error:
            pass

    def metrics(self) -> dict[str, int]:
        return self._read(lambda con: {row["name"]: row["count"] for row in con.execute("SELECT * FROM metrics")})

    # --- entries ------------------------------------------------------------------------------------------

    @staticmethod
    def _entry(row: sqlite3.Row) -> dict[str, Any]:
        entry = dict(row)
        for key in ("bots", "aliases"):
            try:
                entry[key] = [str(item) for item in json.loads(entry.get(key) or "[]")]
            except (TypeError, ValueError):
                entry[key] = []
        entry["sensitive"] = bool(entry.get("sensitive"))
        entry["deleted"] = bool(entry.get("deleted"))
        entry["check_ok"] = None if entry.get("check_ok") is None else bool(entry["check_ok"])
        return entry

    def get(self, entry_id: Any) -> Optional[dict[str, Any]]:
        if not isinstance(entry_id, str) or not entry_id.strip():
            return None
        row = self._read(lambda con: con.execute("SELECT * FROM entries WHERE id = ?", (entry_id.strip(),)).fetchone())
        return self._entry(row) if row else None

    def owned(self, owner: str, *, deleted: bool = False) -> list[dict[str, Any]]:
        rows = self._read(lambda con: con.execute(
            "SELECT * FROM entries WHERE owner = ? AND deleted = ? ORDER BY updated_at DESC",
            (owner, 1 if deleted else 0)).fetchall())
        return [self._entry(row) for row in rows]

    def live(self) -> list[dict[str, Any]]:
        rows = self._read(lambda con: con.execute("SELECT * FROM entries WHERE deleted = 0").fetchall())
        return [self._entry(row) for row in rows]

    def _index(self, con: sqlite3.Connection, entry: dict[str, Any]) -> None:
        if not self._fts:
            return
        con.execute("DELETE FROM entries_fts WHERE id = ?", (entry["id"],))
        if not entry.get("deleted"):
            con.execute("INSERT INTO entries_fts (id, title, summary, aliases, category) VALUES (?, ?, ?, ?, ?)",
                        (entry["id"], entry["title"], entry["summary"], " ".join(entry["aliases"]),
                         f"{entry['category']} {CATEGORY_NAMES.get(entry['category'], '')}"))

    def _fields(self, fields: dict[str, Any], *, adding: bool) -> dict[str, Any]:
        """The fields a bot or the user may set, cleaned. Raises DirectoryError on one that doesn't fit."""
        out: dict[str, Any] = {}
        if "title" in fields or adding:
            title = clean_line(fields.get("title"), TITLE_CHARS + 1)
            if not title:
                raise DirectoryError("Give the entry a title: what the resource is, in a few words.")
            if len(title) > TITLE_CHARS:
                raise DirectoryError(f"A title holds up to {TITLE_CHARS} characters.")
            out["title"] = title
        if "summary" in fields or adding:
            summary = clean_line(fields.get("summary"), SUMMARY_CHARS + 1)
            if len(summary) > SUMMARY_CHARS:
                raise DirectoryError(f"A summary holds up to {SUMMARY_CHARS} characters: what it is, never what's "
                                     "in it.")
            out["summary"] = summary
        if "relation" in fields or adding:
            relation = str(fields.get("relation") or "has").strip().casefold().replace(" ", "_")
            if relation not in RELATIONS:
                raise DirectoryError("relation is has (you hold a copy), maintains (you keep the source of truth "
                                     "current) or can_get (you can fetch it on demand).")
            out["relation"] = relation
        if "category" in fields or adding:
            category = str(fields.get("category") or "").strip().casefold()
            category = {"identity documents": "identity", "accounts": "access", "accounts and access": "access",
                        "credentials": "access", "inventory": "inventories", "duty": "duties",
                        "document": "documents"}.get(category, category)
            if category not in CATEGORIES:
                raise DirectoryError("category is one of: " + ", ".join(CATEGORIES) + ".")
            out["category"] = category
        if "aliases" in fields or adding:
            raw = fields.get("aliases") or []
            if isinstance(raw, str):
                raw = [part for part in re.split(r"[,;\n]", raw)]
            if not isinstance(raw, list):
                raise DirectoryError("aliases is a list of words or short phrases.")
            aliases: list[str] = []
            for alias in raw:
                alias = clean_line(alias, ALIAS_CHARS)
                if alias and alias.casefold() not in {a.casefold() for a in aliases}:
                    aliases.append(alias)
            if len(aliases) > ALIASES:
                raise DirectoryError(f"Up to {ALIASES} aliases: the words another bot would search for.")
            out["aliases"] = aliases
        if "via" in fields:
            via = clean_line(fields.get("via"), VIA_CHARS + 1)
            if len(via) > VIA_CHARS:
                raise DirectoryError(f"via holds up to {VIA_CHARS} characters: the system or folder, by name.")
            out["via"] = via
        if "check_every" in fields or adding:
            out["check_days"] = check_days(fields.get("check_every"))
        if "sensitive" in fields:
            out["sensitive"] = truthy(fields.get("sensitive"))
        return out

    def add(self, owner: str, fields: dict[str, Any], *, source: str = "", how: str = "registered") -> dict[str, Any]:
        cleaned = self._fields(fields, adding=True)
        visibility, bots = self._narrowing(fields)
        origin = self.origin()

        def write(con: sqlite3.Connection) -> dict[str, Any]:
            live = con.execute("SELECT COUNT(*) FROM entries WHERE owner = ? AND deleted = 0", (owner,)).fetchone()[0]
            if live >= MAX_LIVE:
                raise DirectoryFull(owner)
            now = self.clock()
            entry = {"id": uuid7(now), "origin": origin, "owner": owner, "rev": 1, "via": "",
                     "sensitive": False, "visibility": visibility, "bots": bots, "visibility_by": "bot",
                     "source": clean_line(source, 80), "created_at": now, "updated_at": now, "confirmed_at": now,
                     "confirmed_how": how, "checked_at": 0.0, "check_ok": None, "flag": "", "flag_detail": "",
                     "found": 0, "asked": 0, "deleted": False, "deleted_at": 0.0, **cleaned}
            if entry["category"] in SENSITIVE_CATEGORIES:
                entry["sensitive"] = True
            if cleaned.get("sensitive"):
                # A bot marking something sensitive narrows it to Private, as the tool says: only it and the user.
                entry["visibility"], entry["bots"] = "private", []
            con.execute(
                "INSERT INTO entries (id, origin, owner, rev, title, summary, relation, category, sensitive, visibility, "
                "bots, visibility_by, aliases, via, check_days, source, created_at, updated_at, confirmed_at, "
                "confirmed_how) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, 'bot', ?, ?, ?, ?, ?, ?, ?, ?)",
                (entry["id"], origin, owner, entry["title"], entry["summary"], entry["relation"], entry["category"],
                 int(entry["sensitive"]), entry["visibility"], json.dumps(entry["bots"]), json.dumps(entry["aliases"]),
                 entry["via"], entry["check_days"], entry["source"], now, now, now, how))
            self._index(con, entry)
            return entry
        return self._run(write)

    @staticmethod
    def _narrowing(fields: dict[str, Any], *, user: bool = False) -> tuple[str, list[str]]:
        """An entry's own visibility: category (follow the policy), private or selected; the user may also
        set my_bots, which a bot can't (it could only widen)."""
        visibility = str(fields.get("visibility") or "category").strip().casefold().replace(" ", "_")
        visibility = {"selected_bots": "selected", "policy": "category"}.get(visibility, visibility)
        if visibility == "my_bots" and not user:
            visibility = "category"
        if visibility not in ("category", "private", "selected") + (("my_bots",) if user else ()):
            raise DirectoryError("visibility is private or selected (with bots), or left out to follow the user's "
                                 "policy for the category. A bot can only narrow who discovers an entry.")
        bots = fields.get("bots") or []
        if isinstance(bots, str):
            bots = [part for part in re.split(r"[,\s]+", bots) if part]
        bots = sorted({str(bot).strip() for bot in bots if str(bot).strip()}) if isinstance(bots, list) else []
        if visibility == "selected" and not bots:
            raise DirectoryError("selected needs bots: the profiles that may discover it.")
        return visibility, bots if visibility == "selected" else []

    def update(self, owner: Optional[str], entry_id: str, fields: dict[str, Any], *, by: str = "bot",
               confirm: bool = False) -> dict[str, Any]:
        """Changes an entry. ``owner`` None is the user, who may change any; a bot only its own. A bot's
        visibility can only narrow what the category allows; the user's stands as set."""
        cleaned = self._fields(fields, adding=False)
        wants_visibility = "visibility" in fields or "bots" in fields

        def write(con: sqlite3.Connection) -> dict[str, Any]:
            row = con.execute("SELECT * FROM entries WHERE id = ? AND deleted = 0", (entry_id,)).fetchone()
            if row is None or (owner is not None and row["owner"] != owner):
                raise DirectoryError("No entry of yours has that id. work_directory list shows yours.")
            entry = self._entry(row)
            entry.update(cleaned)
            if wants_visibility:
                visibility, bots = self._narrowing({"visibility": fields.get("visibility") or "category",
                                                    "bots": fields.get("bots")}, user=by == "user")
                if by == "user":
                    entry["visibility"], entry["bots"], entry["visibility_by"] = visibility, bots, "user"
                else:
                    # A bot narrows from where the entry stands: never past what it had.
                    current = (entry["visibility"], frozenset(entry["bots"]))
                    asked = (visibility, frozenset(bots))
                    if entry["visibility"] == "category":
                        entry["visibility"], entry["bots"] = visibility, bots
                    elif visibility != "category":
                        level, kept = narrower(current, asked)
                        entry["visibility"], entry["bots"] = level, sorted(kept)
            if entry["category"] in SENSITIVE_CATEGORIES:
                entry["sensitive"] = True
            moved_out = (row["category"] in SENSITIVE_CATEGORIES and entry["category"] not in SENSITIVE_CATEGORIES
                         and entry["sensitive"] and entry["visibility"] == "category")
            if by != "user" and (cleaned.get("sensitive") or moved_out):
                # Marked sensitive by its bot, or a sensitive entry its bot moved to an open category: Private, as
                # on add. The user's own setting stands until they change it.
                entry["visibility"], entry["bots"] = "private", []
            now = self.clock()
            entry["rev"] += 1
            entry["updated_at"] = now
            if confirm:
                entry["confirmed_at"], entry["confirmed_how"] = now, "reaffirmed"
                entry["flag"], entry["flag_detail"] = "", ""
            con.execute(
                "UPDATE entries SET rev = ?, title = ?, summary = ?, relation = ?, category = ?, sensitive = ?, "
                "visibility = ?, bots = ?, visibility_by = ?, aliases = ?, via = ?, check_days = ?, updated_at = ?, "
                "confirmed_at = ?, confirmed_how = ?, flag = ?, flag_detail = ? WHERE id = ?",
                (entry["rev"], entry["title"], entry["summary"], entry["relation"], entry["category"],
                 int(entry["sensitive"]), entry["visibility"], json.dumps(entry["bots"]), entry["visibility_by"],
                 json.dumps(entry["aliases"]), entry["via"], entry["check_days"], now, entry["confirmed_at"],
                 entry["confirmed_how"], entry["flag"], entry["flag_detail"], entry_id))
            self._index(con, entry)
            return entry
        return self._run(write)

    def remove(self, owner: Optional[str], entry_id: str) -> dict[str, Any]:
        """Removes an entry, leaving a tombstone (id, origin, owner, rev, when; no text)."""
        def write(con: sqlite3.Connection) -> dict[str, Any]:
            row = con.execute("SELECT * FROM entries WHERE id = ? AND deleted = 0", (entry_id,)).fetchone()
            if row is None or (owner is not None and row["owner"] != owner):
                raise DirectoryError("No entry of yours has that id. work_directory list shows yours.")
            now = self.clock()
            con.execute("UPDATE entries SET deleted = 1, deleted_at = ?, rev = rev + 1, updated_at = ?, title = '', "
                        "summary = '', aliases = '[]', via = '', bots = '[]', flag = '', flag_detail = '' "
                        "WHERE id = ?", (now, now, entry_id))
            con.execute("DELETE FROM entries WHERE deleted = 1 AND deleted_at < ?", (now - TOMBSTONE_KEEP_S,))
            entry = self._entry(row)
            entry.update(deleted=True, deleted_at=now, rev=entry["rev"] + 1)
            self._index(con, entry)
            return entry
        return self._run(write)

    def remove_owner(self, owner: str) -> int:
        """Tombstones every entry of a profile that's gone."""
        removed = 0
        for entry in self.owned(owner):
            try:
                self.remove(owner, entry["id"])
                removed += 1
            except DirectoryError:
                pass
        return removed

    def mark(self, entry_id: str, *, state: str, detail: str = "") -> Optional[dict[str, Any]]:
        """What the owner said of an entry in answer to an ask: provided confirms it; no_longer_held and moved
        flag it, so asks stop going to it and the owner is offered remove or hand over."""
        if state not in ENTRY_STATES:
            return None

        def write(con: sqlite3.Connection) -> Optional[dict[str, Any]]:
            row = con.execute("SELECT * FROM entries WHERE id = ? AND deleted = 0", (entry_id,)).fetchone()
            if row is None:
                return None
            now = self.clock()
            if state == "provided":
                con.execute("UPDATE entries SET confirmed_at = ?, confirmed_how = 'provided', flag = '', "
                            "flag_detail = '' WHERE id = ?", (now, entry_id))
            else:
                con.execute("UPDATE entries SET flag = ?, flag_detail = ?, rev = rev + 1, updated_at = ? WHERE id = ?",
                            (state, clean_line(detail, 80), now, entry_id))
            return self._entry(con.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone())
        return self._run(write)

    def bump(self, ids: Iterable[str], column: str) -> None:
        """Demand: an entry came up in a search (found) or an ask named it (asked). Never freshness."""
        if column not in ("found", "asked"):
            return
        ids = [entry_id for entry_id in ids if entry_id]
        if not ids:
            return
        try:
            self._run(lambda con: con.executemany(f"UPDATE entries SET {column} = {column} + 1 WHERE id = ?",
                                                  [(entry_id,) for entry_id in ids]))
        except sqlite3.Error:
            pass

    # --- the existence check ------------------------------------------------------------------------------

    def sweep_files(self, owner: str, home: Any, *, force: bool = False) -> int:
        """Checks, at most once a day per bot, that the local files and folders its entries name still exist.
        A present one is recorded as an existence check, never a confirmation; a missing one flags the entry."""
        key = f"swept:{owner}"
        now = self.clock()
        last = self._read(lambda con: con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone())
        if not force and last and now - float(last["value"]) < SWEEP_EVERY_S:
            return 0
        checked = 0
        results: list[tuple[str, bool]] = []
        for entry in self.owned(owner):
            path = local_path(entry.get("via"), home)
            if path is None:
                continue
            try:
                results.append((entry["id"], path.exists()))
            except OSError:
                continue
            checked += 1

        def write(con: sqlite3.Connection) -> None:
            for entry_id, ok in results:
                if ok:
                    con.execute("UPDATE entries SET checked_at = ?, check_ok = 1, flag = CASE WHEN flag = "
                                "'check_failed' THEN '' ELSE flag END WHERE id = ?", (now, entry_id))
                else:
                    con.execute("UPDATE entries SET checked_at = ?, check_ok = 0, flag = CASE WHEN flag = '' THEN "
                                "'check_failed' ELSE flag END WHERE id = ?", (now, entry_id))
            con.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                        (key, str(now), str(now)))
        self._run(write)
        if any(not ok for _, ok in results):
            self.count("existence_check_failed", sum(1 for _, ok in results if not ok))
        return checked

    # --- the policy ---------------------------------------------------------------------------------------

    def policy(self) -> dict[str, dict[str, Any]]:
        """Each category's discovery level as the user set it, or its default."""
        rows = self._read(lambda con: {row["category"]: row for row in con.execute("SELECT * FROM policy")})
        out: dict[str, dict[str, Any]] = {}
        for category in CATEGORIES:
            sensitive = category in SENSITIVE_CATEGORIES
            default = "private" if sensitive else "my_bots"
            row = rows.get(category)
            bots: list[str] = []
            if row is not None:
                try:
                    bots = [str(bot) for bot in json.loads(row["bots"] or "[]")]
                except (TypeError, ValueError):
                    bots = []
            out[category] = {"category": category, "name": CATEGORY_NAMES[category], "sensitive": sensitive,
                             "default": default, "level": row["level"] if row is not None else default,
                             "bots": bots if row is not None and row["level"] == "selected" else []}
        return out

    def set_policy(self, category: str, level: str, bots: Optional[list[str]] = None) -> dict[str, Any]:
        """The user's discovery level for a category. Every entry in it gets a new revision, so a later sync
        carries the change (and a revocation where a copy is no longer visible)."""
        if category not in CATEGORIES:
            raise DirectoryError("Unknown category.")
        if level not in LEVELS:
            raise DirectoryError("level is private, selected or my_bots.")
        bots = sorted({str(bot).strip() for bot in (bots or []) if str(bot).strip()})
        if level == "selected" and not bots:
            raise DirectoryError("Selected bots needs at least one bot.")
        now = self.clock()

        def write(con: sqlite3.Connection) -> None:
            con.execute("INSERT INTO policy (category, level, bots, updated_at) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(category) DO UPDATE SET level = excluded.level, bots = excluded.bots, "
                        "updated_at = excluded.updated_at",
                        (category, level, json.dumps(bots if level == "selected" else []), now))
            con.execute("UPDATE entries SET rev = rev + 1, updated_at = ? WHERE category = ? AND deleted = 0",
                        (now, category))
        self._run(write)
        return self.policy()[category]

    def visibility(self, entry: dict[str, Any], policy: Optional[dict[str, dict[str, Any]]] = None
                   ) -> tuple[str, frozenset]:
        """Who may discover an entry besides its owner and the user: (level, bots)."""
        policy = policy if policy is not None else self.policy()
        rule = policy.get(entry["category"]) or {"level": "private", "bots": []}
        category = (rule["level"], frozenset(rule.get("bots") or []))
        if entry["visibility"] == "category":
            return category
        own = (entry["visibility"], frozenset(entry.get("bots") or []))
        if entry.get("visibility_by") == "user":
            return own
        return narrower(category, own)

    def can_discover(self, entry: dict[str, Any], finder: str, policy: Optional[dict[str, dict[str, Any]]] = None
                     ) -> bool:
        if entry.get("deleted"):
            return False
        if entry["owner"] == finder:
            return True
        level, bots = self.visibility(entry, policy)
        return level == "my_bots" or (level == "selected" and finder in bots)

    # --- finding ------------------------------------------------------------------------------------------

    def search(self, phrasings: list[str], finder: str, roster: Iterable[str], *, limit: int = FIND_LIMIT
               ) -> tuple[list[dict[str, Any]], int]:
        """The entries ``finder`` may discover that match any phrasing, best first, and how many matches its
        rules withheld (a count only, for the metrics). No model is called."""
        roster = set(roster)
        phrasings = [phrase for phrase in phrasings if words(phrase)][:PHRASINGS]
        if not phrasings:
            return [], 0
        scores: dict[str, float] = {}
        if self._fts is None:
            self._read(lambda con: None)
        if self._fts:
            query = " OR ".join("(" + " AND ".join(f'"{word}"*' for word in words(phrase)[:8]) + ")"
                                for phrase in phrasings)
            try:
                rows = self._read(lambda con: con.execute(
                    "SELECT id, bm25(entries_fts, 0.0, 4.0, 1.0, 3.0, 1.0) AS rank FROM entries_fts "
                    "WHERE entries_fts MATCH ? ORDER BY rank LIMIT 200", (query,)).fetchall())
                scores = {row["id"]: -float(row["rank"]) for row in rows}
            except sqlite3.OperationalError:
                scores = {}
        live = {entry["id"]: entry for entry in self.live()}
        if not self._fts or not scores:
            wanted = [set(words(phrase)) for phrase in phrasings]
            for entry in live.values():
                text = set(words(" ".join([entry["title"], entry["summary"], " ".join(entry["aliases"]),
                                            entry["category"], CATEGORY_NAMES.get(entry["category"], "")])))
                best = 0.0
                for want in wanted:
                    hit = sum(1 for word in want if word in text or any(have.startswith(word) for have in text))
                    if hit == len(want):
                        best = max(best, float(hit))
                if best:
                    scores[entry["id"]] = best
        policy = self.policy()
        now = self.clock()
        found: list[tuple[float, dict[str, Any]]] = []
        withheld = 0
        for entry_id, score in scores.items():
            entry = live.get(entry_id)
            if entry is None or entry["owner"] not in roster:
                continue
            if not self.can_discover(entry, finder, policy):
                withheld += 1
                continue
            if entry["flag"] in ("no_longer_held", "moved"):
                score -= 2.0
            score += {"maintains": 0.6, "has": 0.4, "can_get": 0.2}.get(entry["relation"], 0.0)
            score += 0.5 if not needs_confirmation(entry, now) else (0.2 if entry.get("check_ok") else 0.0)
            score += min(int(entry.get("asked") or 0), 20) * 0.01
            found.append((score, entry))
        found.sort(key=lambda pair: pair[0], reverse=True)
        return [entry for _, entry in found[:limit]], withheld

    def conflicts(self, entry: dict[str, Any], live: Optional[list[dict[str, Any]]] = None, *,
                  viewer: Optional[str] = None, roster: Optional[Iterable[str]] = None) -> list[dict[str, Any]]:
        """Other bots' live "maintains" entries for what looks like the same thing: only those ``viewer`` may
        discover, so a conflict never tells a bot of an entry it couldn't find (None is the user, who sees all),
        and, given a ``roster``, only of bots still on it, as ``search`` finds them (notifier#1226)."""
        if entry.get("relation") != "maintains":
            return []
        mine = set(words(" ".join([entry["title"], " ".join(entry.get("aliases") or [])])))
        if not mine:
            return []
        out = []
        policy = self.policy() if viewer is not None else None
        on_roster = set(roster) if roster is not None else None
        for other in live if live is not None else self.live():
            if other["owner"] == entry["owner"] or other["relation"] != "maintains" or other["id"] == entry["id"]:
                continue
            if on_roster is not None and other["owner"] not in on_roster:
                continue
            if viewer is not None and other["owner"] != viewer and not self.can_discover(other, viewer, policy):
                continue
            theirs = set(words(" ".join([other["title"], " ".join(other.get("aliases") or [])])))
            if theirs and len(mine & theirs) / max(1, min(len(mine), len(theirs))) >= OVERLAP:
                out.append(other)
        return out


class DirectoryFull(DirectoryError):
    def __init__(self, owner: str) -> None:
        super().__init__(f"This bot already has {MAX_LIVE} entries, the most it can keep.")
        self.owner = owner


def needs_confirmation(entry: dict[str, Any], now: Optional[float] = None) -> bool:
    now = time.time() if now is None else now
    days = int(entry.get("check_days") or DEFAULT_CHECK_DAYS)
    return now - float(entry.get("confirmed_at") or 0.0) > days * 86400.0


def local_path(via: Any, home: Any) -> Optional[Path]:
    """The local file or folder an entry's via names, when it's a path (absolute or ~), else None."""
    text = str(via or "").strip()
    if not text or "://" in text:
        return None
    if text.startswith("~"):
        try:
            return Path(os.path.expanduser(text))
        except (RuntimeError, OSError):
            return None
    if text.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", text):
        return Path(text)
    return None
