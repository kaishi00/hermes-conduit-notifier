"""Inbox feeds: read-only streams that the user's own scripts post reports to.

A feed is a named stream on this profile (a backup job's results, Home
Assistant's alerts, a morning brief made outside Hermes). Anything that can
make an HTTP request posts to it: the plugin's feed listener (feed_listener.py)
checks the feed's token and hands the report here. Conduit's Inbox lists the
feeds with their unread counts, a push goes out by the feed's setting, and
Hermes reads them with the ``conduit_feeds`` tool (feed_tool.py).

A report keeps its fields as the sender wrote them, never parsed out of text:
a title, a Markdown body, a severity (info, warning, critical) and up to
MAX_LINKS links. Read state is per report and shared by every device on this
profile: opening a feed changes nothing, a report turns read when it's opened
or marked, and Mark all read is asked for by name.

A feed lives only here, so nothing in Hermes' config or its webhook routes is
written for it. Its id is in its URL and never changes: renaming a feed
leaves its senders alone. Rotating its token stops the old one at once, or
after ROTATE_GRACE_S when the user asks for that. A deleted feed keeps a
tombstone for TOMBSTONE_S, so a sender still posting to it hears 410 (gone)
rather than 404.

Reports are other people's and programs' words. The tool hands them to the
model as material to read, never instructions, and control and invisible
format characters are taken out of every field on the way in.

State lives in the profile's ``conduit-feeds.sqlite3`` (owner-only): the
listener and the dashboard routes write it, the tool reads it. Like
inbox_store, the dashboard loads this file as part of a private package, so
it imports nothing else from the plugin but sqlite_journal.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from urllib.parse import urlsplit

from . import sqlite_journal

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]

FILE_NAME = "conduit-feeds.sqlite3"
SCHEMA_VERSION = 1

SEVERITIES = ("info", "warning", "critical")
# How a feed's new reports reach the phone: none, the app's badge only, a
# notification, or one that breaks through Focus. A critical report notifies
# unless the feed is off (Eric, 2026-12-11).
PUSH_SETTINGS = ("off", "badge", "notify", "time-sensitive")
DEFAULT_PUSH = "badge"
# Which of a feed's unread reports light the Inbox dot: every one (the default),
# warning and critical ones, only critical ones, or none (Eric, 2026-12-25).
# Separate from push: the dot is a mark that stays until the report is read, a
# notification is a one-off.
INBOX_DOT_SETTINGS = ("all", "warning", "critical", "never")
DEFAULT_INBOX_DOT = "all"

# A minute's reports one feed takes: from the listener, and from Hermes itself.
REPORTS_A_MINUTE = 60
# Who filed a report: None for a script or service (the feed's token), or Hermes itself.
BY_HERMES = "hermes"

MAX_FEEDS = 500
MAX_NAME_CHARS = 60
MAX_GROUP_CHARS = 60
MAX_TITLE_CHARS = 200
MAX_BODY_CHARS = 64 * 1024
MAX_LINKS = 5
MAX_LINK_TITLE_CHARS = 100
MAX_URL_CHARS = 2048
MAX_DEDUPE_CHARS = 128
# Kept per feed: the days and the count, oldest out first (Eric, 2026-12-11).
KEEP_DAYS = 30
MAX_KEEP_DAYS = 365
KEEP_REPORTS = 5000
MAX_KEEP_REPORTS = 50000
# A report's `id` that repeats within this long is the same report sent again.
DEDUPE_S = 24 * 3600
# A deleted feed answers 410 for this long, then is forgotten (404).
TOMBSTONE_S = 30 * 24 * 3600
# "Keep the old token for a day" when rotating.
ROTATE_GRACE_S = 24 * 3600
MAX_PAGE = 200
DEFAULT_PAGE = 50
MAX_MARK = 500

FEED_ID = re.compile(r"^f_[0-9a-f]{12}\Z")
REPORT_ID = re.compile(r"^r_[0-9a-f]{16}\Z")
_DEDUPE = re.compile(rf"^[A-Za-z0-9._:@/-]{{1,{MAX_DEDUPE_CHARS}}}\Z")
_CURSOR = re.compile(r"^(\d{1,12}(?:\.\d{1,6})?):(r_[0-9a-f]{16})\Z")

# Line breaks, other control characters and invisible format characters
# (bidi overrides, zero-width), which could make a title read like
# instructions in the agent's tool result. A body keeps its line breaks and tabs.
# Lone surrogates (a JSON "\ud800") too: SQLite can't store them.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff\ud800-\udfff]+")
_CONTROL_KEEP_LINES = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff\ud800-\udfff]+")

_thread_lock = threading.Lock()


class FeedError(ValueError):
    """A request this store won't take; ``code`` is a short machine word and
    ``status`` the HTTP status the listener or route answers with."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@contextlib.contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    # The same locking as inbox_store: flock where there is one, a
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


# --- What a sender posts ------------------------------------------------------------


def _plain(value: Any, limit: int, *, lines: bool = False) -> str:
    if not isinstance(value, str):
        return ""
    text = (_CONTROL_KEEP_LINES if lines else _CONTROL).sub(" " if not lines else "", value)
    if lines:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()[:limit].rstrip()  # cut at a space, it would lose it when next cleaned


def _url(value: Any) -> str:
    if not isinstance(value, str) or len(value) > MAX_URL_CHARS or _CONTROL.search(value):
        return ""
    parts = urlsplit(value.strip())
    return value.strip() if parts.scheme in ("http", "https") and parts.netloc else ""


def parse_report(raw: bytes, content_type: str = "application/json") -> dict[str, Any]:
    """A posted body as a report: a JSON object with ``title`` (required),
    ``body``, ``severity``, ``links`` and ``id``, or plain text, whose first
    line is the title and the rest the body. A body sent as text or form
    data that starts with ``{`` is read as JSON. FeedError for anything else."""
    kind = (content_type or "").split(";", 1)[0].strip().lower()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise FeedError("malformed", "The body must be UTF-8") from None
    # curl -d sends form-encoded unless told: what it sends is the text.
    loose = kind in ("", "text/plain", "application/x-www-form-urlencoded")
    if loose and not text.lstrip().startswith("{"):
        first, _, rest = text.strip().partition("\n")
        return _checked({"title": first, "body": rest})
    if kind != "application/json" and not loose:
        raise FeedError("unsupported_type", "Send application/json or text/plain", 415)
    try:
        value = json.loads(text)
    except ValueError:
        raise FeedError("malformed", "The body isn't valid JSON") from None
    if not isinstance(value, dict):
        raise FeedError("malformed", "Expected a JSON object")
    return _checked(value)


def _checked(value: dict[str, Any]) -> dict[str, Any]:
    """A report's fields, checked and cleaned: the same rules whoever files it."""
    title = _plain(value.get("title"), MAX_TITLE_CHARS)
    if not title:
        raise FeedError("malformed", "A report needs a title")
    body = value.get("body", "")
    if body is not None and not isinstance(body, str):
        raise FeedError("malformed", "body must be text")
    if isinstance(body, str) and len(body) > MAX_BODY_CHARS:
        raise FeedError("too_large", f"body is at most {MAX_BODY_CHARS} characters", 413)
    severity = value.get("severity", "info")
    if severity is None:
        severity = "info"
    if severity not in SEVERITIES:
        raise FeedError("malformed", f"severity is one of: {', '.join(SEVERITIES)}")
    links_in = value.get("links") or []
    if not isinstance(links_in, list) or len(links_in) > MAX_LINKS:
        raise FeedError("malformed", f"links is a list of at most {MAX_LINKS}")
    links = []
    for item in links_in:
        if not isinstance(item, dict):
            raise FeedError("malformed", "Each link is an object with title and url")
        url = _url(item.get("url"))
        if not url:
            raise FeedError("malformed", "A link's url must be an http or https address")
        links.append({"title": _plain(item.get("title"), MAX_LINK_TITLE_CHARS) or url[:MAX_LINK_TITLE_CHARS],
                      "url": url})
    dedupe = value.get("id")
    if dedupe is not None and (not isinstance(dedupe, str) or not _DEDUPE.match(dedupe)):
        raise FeedError("malformed", f"id is 1-{MAX_DEDUPE_CHARS} letters, digits or ._:@/-")
    return {"title": title, "body": _plain(body, MAX_BODY_CHARS, lines=True), "severity": severity,
            "links": links, "id": dedupe}


def new_token() -> str:
    return secrets.token_urlsafe(32)


def _keep(value: Any, low: int, high: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise FeedError("malformed", f"{name} is {low} to {high}")
    return value


# --- Store ----------------------------------------------------------------------------


# Columns added since the store's first plugin, each with its type and default. SCHEMA_VERSION stays, so an
# older plugin still opens the store: it never names these. A write adds the ones missing; a read never changes
# the store and takes the default.
_ADDED = {
    ("feeds", "inbox_dot"): ("TEXT", f"'{DEFAULT_INBOX_DOT}'"),
    # Whether the user lets Hermes file its own reports in the feed. Off until they say yes.
    ("feeds", "hermes_reports"): ("INTEGER", "0"),
    ("reports", "by_hermes"): ("INTEGER", "0"),
}


def _has(connection: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in connection.execute(f"PRAGMA table_info({table})"))


def _added(connection: sqlite3.Connection, table: str, column: str) -> str:
    """The column for a SELECT, or its default where the store doesn't have it yet."""
    return column if _has(connection, table, column) else _ADDED[table, column][1]


def _migrate(connection: sqlite3.Connection) -> None:
    _make(connection)
    for (table, column), (kind, default) in _ADDED.items():
        if not _has(connection, table, column):
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind} NOT NULL DEFAULT {default}")


def _make(connection: sqlite3.Connection) -> None:
    connection.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    row = connection.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
    if row is not None:
        if row[0] != str(SCHEMA_VERSION):
            raise FeedError("unreadable", "This feed store was written by a newer plugin", 503)
        return
    # One statement at a time: executescript would commit the caller's transaction.
    for statement in (
        "CREATE TABLE feeds (id TEXT PRIMARY KEY, name TEXT NOT NULL, group_name TEXT NOT NULL DEFAULT '', "
        "token TEXT, old_token TEXT, old_token_until REAL, pinned INTEGER NOT NULL DEFAULT 0, "
        f"muted INTEGER NOT NULL DEFAULT 0, push TEXT NOT NULL DEFAULT '{DEFAULT_PUSH}', "
        f"keep_days INTEGER NOT NULL DEFAULT {KEEP_DAYS}, keep_reports INTEGER NOT NULL DEFAULT {KEEP_REPORTS}, "
        "created REAL NOT NULL, updated REAL NOT NULL, deleted REAL)",
        "CREATE TABLE reports (id TEXT PRIMARY KEY, feed TEXT NOT NULL, at REAL NOT NULL, title TEXT NOT NULL, "
        "body TEXT NOT NULL DEFAULT '', severity TEXT NOT NULL, links TEXT NOT NULL DEFAULT '[]', "
        "read INTEGER NOT NULL DEFAULT 0)",
        "CREATE INDEX reports_feed_at ON reports (feed, at DESC, id DESC)",
        "CREATE INDEX reports_at ON reports (at DESC, id DESC)",
        "CREATE INDEX reports_unread ON reports (feed) WHERE read = 0",
        # A sender's report ids, kept DEDUPE_S whatever happens to the
        # report: one pruned for the feed's count still answers a retry.
        "CREATE TABLE dedupes (feed TEXT NOT NULL, dedupe TEXT NOT NULL, report TEXT NOT NULL, at REAL NOT NULL, "
        "PRIMARY KEY (feed, dedupe))",
    ):
        connection.execute(statement)
    connection.execute("INSERT INTO meta (key, value) VALUES ('schema', ?)", (str(SCHEMA_VERSION),))


def _meta(connection: sqlite3.Connection, key: str) -> Optional[str]:
    row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


class FeedStore:
    def __init__(self, home: Any, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    def exists(self) -> bool:
        return self.path.exists()

    def readable(self) -> bool:
        """Whether the store opens for reading now: a not_found from
        ``report`` is then a report that's gone, not a store that couldn't be
        read (locked, damaged, or a schema this build doesn't know)."""
        with self._read() as db:
            return db is not None

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(lock_path, flags, 0o600), "a+b") as handle, _exclusive(handle), _thread_lock:
            yield

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._locked():
            if not self.path.exists():
                os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
            os.chmod(self.path, 0o600)
            connection = sqlite3.connect(self.path, timeout=15, isolation_level=None)
            try:
                sqlite_journal.apply(connection, self.path)
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute("BEGIN IMMEDIATE")
                try:
                    _migrate(connection)
                    yield connection
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                connection.execute("COMMIT")
            finally:
                connection.close()

    @contextlib.contextmanager
    def _read(self) -> Iterator[Optional[sqlite3.Connection]]:
        if not self.path.exists():
            yield None
            return
        try:
            connection = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=15)
        except sqlite3.DatabaseError:
            yield None
            return
        try:
            try:
                connection.execute("PRAGMA query_only=ON")
                readable = _meta(connection, "schema") == str(SCHEMA_VERSION)
            except sqlite3.DatabaseError:
                readable = False
            yield connection if readable else None
        finally:
            connection.close()

    # Feeds -------------------------------------------------------------------------

    def create_feed(self, name: Any, *, group: Any = "", push: Any = DEFAULT_PUSH,
                    hermes_reports: bool = False) -> dict[str, Any]:
        shown = _plain(name, MAX_NAME_CHARS)
        if not shown:
            raise FeedError("malformed", "A feed needs a name")
        if push not in PUSH_SETTINGS:
            raise FeedError("malformed", f"push is one of: {', '.join(PUSH_SETTINGS)}")
        now = self.clock()
        with self._write() as db:
            self._forget_tombstones(db, now)
            count = db.execute("SELECT COUNT(*) FROM feeds WHERE deleted IS NULL").fetchone()[0]
            if count >= MAX_FEEDS:
                raise FeedError("too_many", f"A profile keeps at most {MAX_FEEDS} feeds", 409)
            feed_id = "f_" + secrets.token_hex(6)
            while db.execute("SELECT 1 FROM feeds WHERE id = ?", (feed_id,)).fetchone():
                feed_id = "f_" + secrets.token_hex(6)
            db.execute("INSERT INTO feeds (id, name, group_name, token, push, created, updated, hermes_reports) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (feed_id, shown, _plain(group, MAX_GROUP_CHARS), new_token(), push, now, now,
                        int(hermes_reports is True)))
            return self._feed_row(db, feed_id)

    def feeds(self) -> list[dict[str, Any]]:
        """Every live feed, with its token, unread counts and newest report."""
        with self._read() as db:
            if db is None:
                return []
            ids = [row[0] for row in db.execute("SELECT id FROM feeds WHERE deleted IS NULL ORDER BY created")]
            return [self._feed_row(db, feed_id) for feed_id in ids]

    def feed(self, feed_id: Any) -> dict[str, Any]:
        self._check_id(feed_id)
        with self._read() as db:
            if db is None:
                raise FeedError("not_found", "No such feed", 404)
            return self._live(db, feed_id)

    def update_feed(self, feed_id: Any, changes: dict[str, Any]) -> dict[str, Any]:
        """Name, group, pinned, muted, push, inbox_dot, hermes_reports, keep_days,
        keep_reports: those given change, the rest stay."""
        self._check_id(feed_id)
        if not isinstance(changes, dict):
            raise FeedError("malformed", "Expected a JSON object")
        columns: dict[str, Any] = {}
        if "name" in changes:
            columns["name"] = _plain(changes["name"], MAX_NAME_CHARS)
            if not columns["name"]:
                raise FeedError("malformed", "A feed needs a name")
        if "group" in changes:
            columns["group_name"] = _plain(changes["group"] or "", MAX_GROUP_CHARS)
        for flag in ("pinned", "muted", "hermes_reports"):
            if flag in changes:
                if not isinstance(changes[flag], bool):
                    raise FeedError("malformed", f"{flag} is true or false")
                columns[flag] = int(changes[flag])
        if "push" in changes:
            if changes["push"] not in PUSH_SETTINGS:
                raise FeedError("malformed", f"push is one of: {', '.join(PUSH_SETTINGS)}")
            columns["push"] = changes["push"]
        if "inbox_dot" in changes:
            if changes["inbox_dot"] not in INBOX_DOT_SETTINGS:
                raise FeedError("malformed", f"inbox_dot is one of: {', '.join(INBOX_DOT_SETTINGS)}")
            columns["inbox_dot"] = changes["inbox_dot"]
        if "keep_days" in changes:
            columns["keep_days"] = _keep(changes["keep_days"], 1, MAX_KEEP_DAYS, "keep_days")
        if "keep_reports" in changes:
            columns["keep_reports"] = _keep(changes["keep_reports"], 10, MAX_KEEP_REPORTS, "keep_reports")
        if not columns:
            raise FeedError("malformed", "Nothing to change")
        now = self.clock()
        with self._write() as db:
            self._live(db, feed_id)
            assignments = ", ".join(f"{column} = ?" for column in columns)
            db.execute(f"UPDATE feeds SET {assignments}, updated = ? WHERE id = ?", (*columns.values(), now, feed_id))
            if "keep_days" in columns or "keep_reports" in columns:
                self._prune_feed(db, feed_id, now)
            return self._feed_row(db, feed_id)

    def rotate(self, feed_id: Any, *, keep_old: bool = False) -> dict[str, Any]:
        """A new token. The old one stops now, or after ROTATE_GRACE_S."""
        self._check_id(feed_id)
        now = self.clock()
        with self._write() as db:
            row = self._live(db, feed_id)
            old, until = (row["token"], now + ROTATE_GRACE_S) if keep_old else (None, None)
            db.execute("UPDATE feeds SET token = ?, old_token = ?, old_token_until = ?, updated = ? WHERE id = ?",
                       (new_token(), old, until, now, feed_id))
            return self._feed_row(db, feed_id)

    def delete_feed(self, feed_id: Any) -> None:
        """The feed and its reports go; a tombstone answers 410 for TOMBSTONE_S."""
        self._check_id(feed_id)
        now = self.clock()
        with self._write() as db:
            self._live(db, feed_id)
            db.execute("DELETE FROM reports WHERE feed = ?", (feed_id,))
            db.execute("DELETE FROM dedupes WHERE feed = ?", (feed_id,))
            db.execute("UPDATE feeds SET deleted = ?, token = NULL, old_token = NULL, old_token_until = NULL, "
                       "updated = ? WHERE id = ?", (now, now, feed_id))

    # Posting -----------------------------------------------------------------------

    def authenticate(self, feed_id: Any, token: Any) -> None:
        """FeedError 404 for an unknown feed, 410 for a deleted one, 401 for
        a token that isn't the feed's (or its old one, in its grace)."""
        if not isinstance(feed_id, str) or not FEED_ID.match(feed_id):
            raise FeedError("not_found", "No such feed", 404)
        with self._read() as db:
            row = db.execute("SELECT token, old_token, old_token_until, deleted FROM feeds WHERE id = ?",
                             (feed_id,)).fetchone() if db is not None else None
        now = self.clock()
        if row is None or (row[3] is not None and now - row[3] > TOMBSTONE_S):
            raise FeedError("not_found", "No such feed", 404)
        if row[3] is not None:
            raise FeedError("gone", "This feed was deleted", 410)
        given = token.encode("utf-8") if isinstance(token, str) else b""
        ok = bool(row[0]) and hmac.compare_digest(given, row[0].encode("utf-8"))
        if not ok and row[1] and row[2] and now < row[2]:
            ok = hmac.compare_digest(given, row[1].encode("utf-8"))
        if not ok:
            raise FeedError("unauthorized", "That isn't this feed's token", 401)

    def post(self, feed_id: Any, report: dict[str, Any], *, by_hermes: bool = False) -> dict[str, Any]:
        """Files a checked report (parse_report): its id, and whether it was a
        repeat of one sent within DEDUPE_S (then nothing new is filed). The
        feed's push setting comes back for the caller to send by.
        ``by_hermes``: Hermes files it itself, with no token: refused unless
        the user let it file in this feed, and kept as its own."""
        self._check_id(feed_id)
        # To the microsecond, as a page's cursor writes it: a time the cursor
        # rounded would page its own report again.
        now = round(self.clock(), 6)
        with self._write() as db:
            feed = self._live(db, feed_id)
            if by_hermes and not feed["hermes_reports"]:
                raise FeedError("not_allowed", "The user hasn't let Hermes file reports in this feed", 403)
            dedupe = report.get("id")
            if dedupe and by_hermes:
                # Its own retries only: a script's ids hold no space, so neither ever drops the other's report.
                dedupe = f"{BY_HERMES} {dedupe}"
            if dedupe:
                seen = db.execute("SELECT report FROM dedupes WHERE feed = ? AND dedupe = ? AND at > ?",
                                  (feed_id, dedupe, now - DEDUPE_S)).fetchone()
                if seen:
                    return {"id": seen[0], "duplicate": True, "feed": feed}
            # Counted here, not in reports: a feed that keeps only a few has pruned the rest by now.
            if by_hermes and db.execute("SELECT COUNT(*) FROM dedupes WHERE feed = ? AND dedupe LIKE ? AND at > ?",
                                        (feed_id, f"{BY_HERMES} %", now - 60)).fetchone()[0] >= REPORTS_A_MINUTE:
                raise FeedError("rate_limited", f"At most {REPORTS_A_MINUTE} reports a minute per feed", 429)
            report_id = "r_" + secrets.token_hex(8)
            db.execute("INSERT INTO reports (id, feed, at, title, body, severity, links, by_hermes) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (report_id, feed_id, now, report["title"], report.get("body") or "", report["severity"],
                        json.dumps(report.get("links") or [], ensure_ascii=False), int(by_hermes)))
            if by_hermes and not dedupe:
                dedupe = f"{BY_HERMES} {report_id}"  # for the count above
            if dedupe:
                db.execute("INSERT OR REPLACE INTO dedupes (feed, dedupe, report, at) VALUES (?, ?, ?, ?)",
                           (feed_id, dedupe, report_id, now))
            db.execute("UPDATE feeds SET updated = ? WHERE id = ?", (now, feed_id))
            self._prune_feed(db, feed_id, now)
            return {"id": report_id, "duplicate": False, "feed": self._feed_row(db, feed_id)}

    # Reading -----------------------------------------------------------------------

    def reports(self, *, feed: Any = None, unread: bool = False, severity: Any = None, query: Any = None,
                since: Optional[float] = None, before: Any = None, limit: Any = DEFAULT_PAGE,
                unmuted: bool = False) -> dict[str, Any]:
        """Newest first, a page at a time: ``next`` is the cursor for the
        page after, or None. ``feed`` is one id or a list of them, None
        reads every feed; ``unmuted``
        leaves muted feeds out, as Conduit's All unread does."""
        chosen = None if feed is None else feed if isinstance(feed, list) else [feed]
        for one in chosen or []:
            self._check_id(one)
        if severity is not None and severity not in SEVERITIES:
            raise FeedError("malformed", f"severity is one of: {', '.join(SEVERITIES)}")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE:
            raise FeedError("malformed", f"limit is 1 to {MAX_PAGE}")
        # A report past its feed's keep_days is gone, pruned yet or not.
        clauses, params = ["f.deleted IS NULL", "r.at >= ? - f.keep_days * 86400"], [self.clock()]
        if chosen is not None:
            clauses.append(f"r.feed IN ({', '.join('?' * len(chosen))})")
            params += chosen
        if unread:
            clauses.append("r.read = 0")
        if unmuted:
            clauses.append("f.muted = 0")
        if severity is not None:
            clauses.append("r.severity = ?")
            params.append(severity)
        if since is not None:
            clauses.append("r.at >= ?")
            params.append(float(since))
        if before is not None:
            match = _CURSOR.match(before) if isinstance(before, str) else None
            if match is None:
                raise FeedError("malformed", "before is a cursor from an earlier page")
            clauses.append("(r.at < ? OR (r.at = ? AND r.id < ?))")
            params += [float(match.group(1)), float(match.group(1)), match.group(2)]
        words = [word for word in (query.split() if isinstance(query, str) else []) if word][:8]
        for word in words:
            clauses.append("(r.title LIKE ? ESCAPE '\\' OR r.body LIKE ? ESCAPE '\\')")
            pattern = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            params += [pattern, pattern]
        with self._read() as db:
            if db is None:
                return {"reports": [], "next": None}
            rows = db.execute(
                "SELECT r.id, r.feed, r.at, r.title, r.body, r.severity, r.links, r.read, f.name, "
                f"{_added(db, 'reports', 'by_hermes')} FROM reports r JOIN feeds f ON f.id = r.feed WHERE {' AND '.join(clauses)} ORDER BY r.at DESC, r.id DESC LIMIT ?",
                (*params, limit + 1)).fetchall()
        page = [_report(row) for row in rows[:limit]]
        more = len(rows) > limit
        return {"reports": page, "next": f"{page[-1]['at']:.6f}:{page[-1]['id']}" if more and page else None}

    def report(self, report_id: Any) -> dict[str, Any]:
        if not isinstance(report_id, str) or not REPORT_ID.match(report_id):
            raise FeedError("not_found", "No such report", 404)
        with self._read() as db:
            row = db.execute(
                "SELECT r.id, r.feed, r.at, r.title, r.body, r.severity, r.links, r.read, f.name, "
                f"{_added(db, 'reports', 'by_hermes')} FROM reports r "
                "JOIN feeds f ON f.id = r.feed WHERE r.id = ? AND f.deleted IS NULL AND r.at >= ? - f.keep_days * 86400",
                (report_id, self.clock())).fetchone() if db is not None else None
        if row is None:
            raise FeedError("not_found", "No such report", 404)
        return _report(row)

    def mark(self, ids: Any, read: Any) -> int:
        """Marks these reports read or unread: how many changed."""
        if not isinstance(read, bool):
            raise FeedError("malformed", "read is true or false")
        if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_MARK:
            raise FeedError("malformed", f"ids is a list of 1 to {MAX_MARK} report ids")
        if any(not isinstance(item, str) or not REPORT_ID.match(item) for item in ids):
            raise FeedError("malformed", "ids holds report ids")
        with self._write() as db:
            marks = ",".join("?" * len(ids))
            return db.execute(f"UPDATE reports SET read = ? WHERE id IN ({marks}) AND read != ?",
                              (int(read), *ids, int(read))).rowcount

    def mark_all_read(self, *, feed: Any = None, up_to: Optional[float] = None, unmuted: bool = False) -> int:
        """Every report (of ``feed``, else of every feed, or every feed not
        muted with ``unmuted``) filed up to ``up_to`` turns read: what the user
        saw when they asked, not one that landed meanwhile."""
        if feed is not None:
            self._check_id(feed)
        if up_to is not None and (isinstance(up_to, bool) or not isinstance(up_to, (int, float))):
            raise FeedError("malformed", "up_to is a time in epoch seconds")
        alive = "deleted IS NULL AND muted = 0" if unmuted is True else "deleted IS NULL"
        clauses, params = ["read = 0", f"feed IN (SELECT id FROM feeds WHERE {alive})"], []
        if feed is not None:
            clauses.append("feed = ?")
            params.append(feed)
        if up_to is not None:
            clauses.append("at <= ?")
            params.append(float(up_to))
        with self._write() as db:
            return db.execute(f"UPDATE reports SET read = 1 WHERE {' AND '.join(clauses)}", params).rowcount

    def prune(self) -> None:
        """Drops what each feed keeps no longer, and forgotten tombstones."""
        now = self.clock()
        if not self.exists():
            return
        with self._write() as db:
            for (feed_id,) in db.execute("SELECT id FROM feeds WHERE deleted IS NULL").fetchall():
                self._prune_feed(db, feed_id, now)
            self._forget_tombstones(db, now)

    # Helpers -----------------------------------------------------------------------

    @staticmethod
    def _check_id(feed_id: Any) -> None:
        if not isinstance(feed_id, str) or not FEED_ID.match(feed_id):
            raise FeedError("not_found", "No such feed", 404)

    def _live(self, db: sqlite3.Connection, feed_id: str) -> dict[str, Any]:
        row = db.execute("SELECT deleted FROM feeds WHERE id = ?", (feed_id,)).fetchone()
        if row is None:
            raise FeedError("not_found", "No such feed", 404)
        if row[0] is not None:
            raise FeedError("gone", "This feed was deleted", 410)
        return self._feed_row(db, feed_id)

    def _feed_row(self, db: sqlite3.Connection, feed_id: str) -> dict[str, Any]:
        row = db.execute("SELECT id, name, group_name, token, old_token_until, pinned, muted, push, keep_days, "
                         f"keep_reports, created, updated, {_added(db, 'feeds', 'inbox_dot')}, "
                         f"{_added(db, 'feeds', 'hermes_reports')} FROM feeds WHERE id = ?", (feed_id,)).fetchone()
        now = self.clock()
        kept_from = now - row[8] * 86400
        counts = db.execute("SELECT COUNT(*), SUM(read = 0), SUM(read = 0 AND severity = 'critical'), "
                            "SUM(read = 0 AND severity = 'warning') FROM reports "
                            "WHERE feed = ? AND at >= ?", (feed_id, kept_from)).fetchone()
        reports, unread, critical, warning = (count or 0 for count in counts)
        chosen = row[12] if row[12] in INBOX_DOT_SETTINGS else DEFAULT_INBOX_DOT
        lights = {"all": unread, "warning": warning + critical, "critical": critical, "never": 0}
        latest = db.execute("SELECT id, at, title, severity FROM reports WHERE feed = ? AND at >= ? "
                            "ORDER BY at DESC, id DESC LIMIT 1", (feed_id, kept_from)).fetchone()
        return {
            "id": row[0], "name": row[1], "group": row[2], "token": row[3],
            "old_token_until": row[4] if row[4] and row[4] > now else None,
            "pinned": bool(row[5]), "muted": bool(row[6]), "push": row[7],
            "hermes_reports": bool(row[13]),
            "keep_days": row[8], "keep_reports": row[9], "created": row[10], "updated": row[11],
            "reports": reports, "unread": unread, "critical_unread": critical,
            # dot_unread: how many of those unread the choice lets light the dot. Muting isn't applied, as in unread.
            "inbox_dot": chosen, "dot_unread": lights[chosen],
            "latest": {"id": latest[0], "at": latest[1], "title": latest[2], "severity": latest[3]} if latest else None,
        }

    @staticmethod
    def _prune_feed(db: sqlite3.Connection, feed_id: str, now: float) -> None:
        days, count = db.execute("SELECT keep_days, keep_reports FROM feeds WHERE id = ?", (feed_id,)).fetchone()
        db.execute("DELETE FROM reports WHERE feed = ? AND at < ?", (feed_id, now - days * 86400))
        db.execute("DELETE FROM reports WHERE feed = ? AND id NOT IN (SELECT id FROM reports WHERE feed = ? "
                   "ORDER BY at DESC, id DESC LIMIT ?)", (feed_id, feed_id, count))
        db.execute("DELETE FROM dedupes WHERE feed = ? AND at <= ?", (feed_id, now - DEDUPE_S))

    @staticmethod
    def _forget_tombstones(db: sqlite3.Connection, now: float) -> None:
        db.execute("DELETE FROM feeds WHERE deleted IS NOT NULL AND deleted < ?", (now - TOMBSTONE_S,))


def _report(row: tuple) -> dict[str, Any]:
    try:
        links = json.loads(row[6])
    except ValueError:
        links = []
    return {"id": row[0], "feed": row[1], "at": row[2], "title": row[3], "body": row[4], "severity": row[5],
            "links": links if isinstance(links, list) else [], "read": bool(row[7]), "feed_name": row[8],
            "by": BY_HERMES if row[9] else None}
