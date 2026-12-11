"""The feed listener: where the user's scripts post Inbox feed reports.

Hermes' own webhook listener can't carry a report's fields to a plugin (a
``deliver_only`` route hands a platform target its rendered text alone, and
``{__raw__}`` cuts the payload's JSON at 4,000 characters), and the
dashboard's plugin routes all sit behind its sign-in. So the plugin listens
itself, on its own port (PORT by default), as the Linked Rooms bridge does
(room_bridge_home.py):

    POST /p/<profile>/feeds/<feed id>   ("default" for Hermes' main profile)
    GET  /health

with ``Authorization: Bearer <the feed's token>``. A JSON body keeps its
fields (feed_store.parse_report); a plain-text one is a title and a body.
It answers 201 with the report's id (200 for a repeat of one sent within a
day under the same ``id``), 401 for a wrong token, 404 for no such feed,
410 for a deleted one, 413 past MAX_BODY_BYTES, 415 for another content
type and 429 past RATE_LIMIT a minute for one feed, or past FAILURE_LIMIT
refused requests a minute from one address.

Nothing here touches Hermes' config or routes: feeds live in the profile's
feed store, so creating, renaming, rotating or deleting one never restarts
anything. The listener is off until the first feed exists on this host
(``enabled`` in SETTINGS_NAME, in the Hermes root, so one for every
profile), then runs in the dashboard's process. A profile's plugin host
never runs it: every other process that loads the plugin's dashboard tries
the port, the one that binds it serves, and the others try again every
RETRY_S, so one that exits hands over within that. The URL names the
profile, so whichever process serves files a report in the same home. It binds where the dashboard does (``bind: auto``:
loopback when the dashboard is on loopback, every interface when it is),
or where the user picked (``local`` or ``network``).

The dashboard module (dashboard/api/feeds.py) gives it ``home_for``, which
resolves a profile's home, and ``on_report``, which sends the push. This file imports nothing else from the plugin but the
feed store.
"""

from __future__ import annotations

import collections
import http.server
import json
import logging
import os
import re
import socketserver
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import feed_store

logger = logging.getLogger("hermes.plugins.conduit_push")

PORT = 8650
SETTINGS_NAME = "conduit-feeds-listener.json"
BINDS = ("auto", "local", "network")
# A report's body is at most 64K characters, up to 4 UTF-8 bytes each, with
# its JSON around it (escapes included).
MAX_BODY_BYTES = 320 * 1024
RATE_LIMIT = 60
RATE_WINDOW_S = 60.0
# Refused requests (a wrong token, no such feed) from one address: a
# sender with a typo hears why, and guessing is slowed down.
FAILURE_LIMIT = 30
RETRY_S = 10.0
PROBE_TIMEOUT_S = 2.0
SERVICE = "conduit-feeds"
REQUEST_TIMEOUT_S = 15

# A Hermes profile's name, as Hermes keeps them (lowercase).
PROFILE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
_PATH = re.compile(r"^/p/(?P<profile>[a-z0-9][a-z0-9_-]{0,63})/feeds/(?P<feed>f_[0-9a-f]{12})/?\Z")


def feed_path(profile: str, feed_id: str) -> str:
    """The path a sender posts ``feed_id``'s reports to."""
    return f"/p/{profile}/feeds/{feed_id}"


def settings_path(root: Any) -> Path:
    return Path(root) / SETTINGS_NAME


def read_settings(root: Any) -> dict[str, Any]:
    try:
        value = json.loads(settings_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = {}
    port = value.get("port") if isinstance(value, dict) else None
    bind = value.get("bind") if isinstance(value, dict) else None
    return {
        "enabled": bool(value.get("enabled")) if isinstance(value, dict) else False,
        "port": port if isinstance(port, int) and not isinstance(port, bool) and 1024 <= port <= 65535 else PORT,
        "bind": bind if bind in BINDS else "auto",
    }


def write_settings(root: Any, **changes: Any) -> dict[str, Any]:
    current = read_settings(root)
    if "port" in changes:
        port = changes["port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
            raise feed_store.FeedError("malformed", "port is 1024 to 65535")
        current["port"] = port
    if "bind" in changes:
        if changes["bind"] not in BINDS:
            raise feed_store.FeedError("malformed", f"bind is one of: {', '.join(BINDS)}")
        current["bind"] = changes["bind"]
    if "enabled" in changes:
        current["enabled"] = bool(changes["enabled"])
    path = settings_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(current), encoding="utf-8")
    os.replace(temporary, path)
    return current


def dashboard_bind() -> Optional[str]:
    """The host the dashboard listens on, when Hermes says (its app's
    ``state.bound_host``); None when it can't be read."""
    import sys

    server = sys.modules.get("hermes_cli.web_server")
    app = getattr(server, "app", None)
    host = getattr(getattr(app, "state", None), "bound_host", None)
    return host if isinstance(host, str) and host else None


def bind_host(choice: str, dashboard: Optional[str] = None) -> str:
    """The address the listener binds for the user's choice: ``local`` is
    loopback, ``network`` every interface, and ``auto`` follows the
    dashboard (loopback when it can't be read)."""
    if choice == "network":
        return "0.0.0.0"
    if choice == "local":
        return "127.0.0.1"
    host = dashboard if dashboard is not None else dashboard_bind()
    if host in (None, "", "localhost", "127.0.0.1", "::1"):
        return "127.0.0.1"
    if host in ("0.0.0.0", "::", "*"):
        return "0.0.0.0"
    return host


class _Limiter:
    def __init__(self, limit: int, window: float, clock: Callable[[], float]) -> None:
        self.limit, self.window, self.clock = limit, window, clock
        self.hits: dict[tuple, collections.deque] = {}
        self.lock = threading.Lock()

    def allow(self, key: tuple) -> bool:
        now = self.clock()
        with self.lock:
            hits = self.hits.setdefault(key, collections.deque())
            while hits and now - hits[0] > self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            if len(self.hits) > 4096:  # forget idle feeds
                for stale in [k for k, v in self.hits.items() if not v or now - v[-1] > self.window]:
                    del self.hits[stale]
            return True


def probe(port: int, host: str = "127.0.0.1", timeout: float = PROBE_TIMEOUT_S) -> str:
    """Who answers on ``port``: "listening" (a feed listener, in whichever
    process), "taken" (another program) or "off" (nothing)."""
    import http.client

    connection = http.client.HTTPConnection("127.0.0.1" if host == "0.0.0.0" else host, port, timeout=timeout)
    try:
        connection.request("GET", "/health")
        answer = connection.getresponse()
        body = answer.read(4096)
    except (OSError, http.client.HTTPException):
        return "off"
    finally:
        connection.close()
    try:
        value = json.loads(body)
    except ValueError:
        return "taken"
    return "listening" if isinstance(value, dict) and value.get("service") == SERVICE else "taken"


class Listener:
    """One host's listener. ``home_for(profile)`` is the profile's home
    (LookupError for a profile Hermes doesn't have); ``on_report(profile,
    result)`` runs after a report is filed (feed_store.post's answer)."""

    def __init__(self, root: Any, home_for: Callable[[str], Any],
                 on_report: Callable[[str, dict[str, Any]], None],
                 clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic) -> None:
        self.root = Path(root)
        self.home_for = home_for
        self.on_report = on_report
        self.clock = clock
        self.limiter = _Limiter(RATE_LIMIT, RATE_WINDOW_S, monotonic)
        self.failures = _Limiter(FAILURE_LIMIT, RATE_WINDOW_S, monotonic)
        self._server: Optional[_Server] = None
        self._serving: Optional[tuple[str, int]] = None
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._watching = False

    # Running ---------------------------------------------------------------------

    def serving(self) -> Optional[tuple[str, int]]:
        """Where this process serves, or None."""
        with self._lock:
            return self._serving

    def watch(self) -> None:
        """Runs the listener while it's enabled, trying the port again every
        RETRY_S while another process has it. Again does nothing."""
        with self._lock:
            if self._watching:
                return
            self._watching = True
        threading.Thread(target=self._watch, name="conduit-feed-listener-watch", daemon=True).start()

    def nudge(self) -> None:
        """Look at the settings now (a feed was created, the port changed)."""
        self._wake.set()

    def _watch(self) -> None:
        while True:
            self._wake.clear()
            try:
                self.step()
            except Exception:  # noqa: BLE001 — the watch outlives a bad step
                logger.warning("conduit_push: feed listener step failed", exc_info=True)
            self._wake.wait(RETRY_S)

    def step(self) -> None:
        settings = read_settings(self.root)
        want = (bind_host(settings["bind"]), settings["port"]) if settings["enabled"] else None
        with self._lock:
            if self._serving == want:
                return
            self._stop_locked()
            if want is None:
                return
            try:
                server = _Server(want, self)
            except OSError:
                return  # another process has it, or the port is taken: try again later
            self._server, self._serving = server, want
            threading.Thread(target=server.serve_forever, name="conduit-feed-listener", daemon=True).start()
            logger.info("conduit_push: feed listener on %s:%d", want[0], want[1])

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        server, self._server, self._serving = self._server, None, None
        if server is not None:
            server.shutdown()
            server.server_close()

    # Answering -------------------------------------------------------------------

    def answer(self, method: str, path: str, headers: Any, body: bytes,
               client: str = "") -> tuple[int, dict[str, Any], dict[str, str]]:
        """(status, JSON answer, extra headers) for one request from address ``client``."""
        route = path.split("?", 1)[0]
        if route == "/health":
            return ((200, {"ok": True, "service": SERVICE}, {}) if method == "GET"
                    else (405, _error("method_not_allowed"), {"Allow": "GET"}))
        status, answer, extra = self._answer(method, route, headers, body)
        if status in (401, 404, 410) and not self.failures.allow((client,)):
            return 429, _error("rate_limited", "Too many refused requests; wait a minute"), {"Retry-After": "60"}
        return status, answer, extra

    def _answer(self, method: str, route: str, headers: Any, body: bytes) -> tuple[int, dict[str, Any], dict[str, str]]:
        match = _PATH.match(route)
        if match is None:
            return 404, _error("not_found"), {}
        if method != "POST":
            return 405, _error("method_not_allowed"), {"Allow": "POST"}
        profile, feed_id = match.group("profile"), match.group("feed")
        auth = str(headers.get("Authorization") or "")
        token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        if not token:
            return 401, _error("unauthorized", "Send Authorization: Bearer <the feed's token>"), {"WWW-Authenticate": "Bearer"}
        try:
            store = feed_store.FeedStore(self.home_for(profile), clock=self.clock)
            store.authenticate(feed_id, token)
            if not self.limiter.allow((profile, feed_id)):
                return 429, _error("rate_limited", f"At most {RATE_LIMIT} reports a minute per feed"), {"Retry-After": "60"}
            report = feed_store.parse_report(body, str(headers.get("Content-Type") or ""))
            result = {**store.post(feed_id, report), "report": report}
        except feed_store.FeedError as error:
            extra = {"WWW-Authenticate": "Bearer"} if error.status == 401 else {}
            return error.status, _error(error.code, str(error)), extra
        except LookupError:  # a profile Hermes doesn't have
            return 404, _error("not_found"), {}
        except Exception:  # noqa: BLE001 — the sender gets a 500, the log the cause
            logger.warning("conduit_push: feed listener couldn't file a report", exc_info=True)
            return 500, _error("unavailable", "The report couldn't be filed"), {}
        if not result["duplicate"]:
            threading.Thread(target=self._tell, args=(profile, result), name="conduit-feed-report", daemon=True).start()
        return (200 if result["duplicate"] else 201), {"ok": True, "id": result["id"], "duplicate": result["duplicate"]}, {}

    def _tell(self, profile: str, result: dict[str, Any]) -> None:
        try:
            self.on_report(profile, result)
        except Exception:  # noqa: BLE001 — a push never fails the report
            logger.warning("conduit_push: feed report push failed", exc_info=True)


def _error(code: str, message: str = "") -> dict[str, Any]:
    return {"ok": False, "error": code, **({"message": message} if message else {})}


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "ConduitFeeds/1"
    sys_version = ""
    timeout = REQUEST_TIMEOUT_S

    def do_GET(self) -> None:  # noqa: N802 - http.server's names
        self._serve()

    def do_POST(self) -> None:  # noqa: N802
        self._serve()

    def do_PUT(self) -> None:  # noqa: N802
        self._serve()

    def do_DELETE(self) -> None:  # noqa: N802
        self._serve()

    def _serve(self) -> None:
        extra: dict[str, str] = {}
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if self.headers.get("Transfer-Encoding"):
            status, answer = 411, _error("length_required", "Send Content-Length")
        elif length < 0:
            status, answer = 400, _error("invalid_request")
        elif length > MAX_BODY_BYTES:
            status, answer = 413, _error("too_large", f"At most {MAX_BODY_BYTES} bytes")
        else:
            body = self.rfile.read(length) if length else b""
            status, answer, extra = self.server.listener.answer(self.command, self.path, self.headers, body,
                                                                 str(self.client_address[0]))
        raw = json.dumps(answer, separators=(",", ":")).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for name, value in extra.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's name
        pass  # its lines would name every request and sender


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    # Rebinding over a closed connection's TIME_WAIT is fine where that's
    # all SO_REUSEADDR does; on Windows it would let a second process take a
    # port that's in use. No SO_REUSEPORT: one process serves.
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False

    def __init__(self, address: tuple[str, int], listener: Listener) -> None:
        self.listener = listener
        super().__init__(address, _Handler)

    def server_bind(self) -> None:
        # HTTPServer's own looks the host's name up, which can take seconds.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.debug("conduit_push: feed listener dropped a connection", exc_info=True)


# --- One per host, in this process ---------------------------------------------------

_running: dict[str, Listener] = {}
_running_lock = threading.Lock()


def start(root: Any, home_for: Callable[[str], Any], on_report: Callable[[str, dict[str, Any]], None]) -> Listener:
    """The listener for the Hermes at ``root`` in this process, watching its
    settings. Again gives the running one these callbacks (the dashboard's
    files loaded anew) and starts nothing more."""
    key = str(Path(root))
    with _running_lock:
        listener = _running.get(key)
        if listener is None:
            listener = _running[key] = Listener(root, home_for, on_report)
        else:
            listener.home_for, listener.on_report = home_for, on_report
    listener.watch()
    return listener


def running(root: Any) -> Optional[Listener]:
    """The listener for ``root`` this process started, if it did."""
    with _running_lock:
        return _running.get(str(Path(root)))
