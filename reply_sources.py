"""Where the message a reply answers came from, and which of those sources
get a "reply ready" push (#115).

Someone who also talks to Hermes in Desktop, a messaging app or the terminal
gets the reply there; a push from Conduit as well is noise. The user picks,
per profile in Conduit's Settings > Notifications, which sources notify.
Every source notifies until the user turns it off, so a host this file was
never written on behaves as before.

A reply's source is where the message that started its turn was sent, not
where the chat began: a Telegram chat continued in Conduit is a Conduit turn.
Hermes' app gateway binds each turn to the connection that submitted it last
before the turn started (a message queued meanwhile belongs to the next
turn), so the turn's hooks read that connection:
- Conduit's socket carries ``X-Conduit-Client`` (and the plugin's own Watch
  jobs say so on their transport): "conduit".
- A browser engine without that header (Hermes Desktop, the web dashboard):
  "desktop".
- On the gateway's session authority no connection is bound: the turn names
  its client (``turn_client_source``).
- No app connection: the turn's ``platform`` tells. ``cli`` is the terminal;
  a Hermes messaging platform (Telegram, Discord, Slack, a plugin platform…)
  is "messaging".
Anything else is unknown and pushes whatever is set, so a turn this can't
place, or a Hermes that changed, can only let a push through.

Only the reply-ready push follows this. Approvals, questions, failures,
background tasks, cron runs (they have their own switch) and calls don't.

The dashboard routes write ``conduit-notifications.json`` in the profile's
home; the hooks (agent process) only read it. The dashboard loads this file
by path, so it imports nothing from the plugin package.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

FILE_NAME = "conduit-notifications.json"
VERSION = 1
SOURCES = ("conduit", "desktop", "messaging", "terminal")

# Hermes messaging platforms (gateway.config.Platform), for a Hermes whose
# own list can't be read. "local" is the app's own sessions, not messaging.
_MESSAGING_FALLBACK = frozenset({
    "telegram", "discord", "whatsapp", "whatsapp_cloud", "slack", "signal", "mattermost", "matrix", "email",
    "sms", "dingtalk", "api_server", "webhook", "msgraph_webhook", "feishu", "wecom", "wecom_callback",
    "weixin", "bluebubbles", "qqbot", "yuanbao", "relay", "homeassistant", "teams",
})
_NOT_MESSAGING = frozenset({"", "local", "cli", "tui", "desktop", "cron"})
_thread_lock = threading.Lock()


class ReplySourcesStore:
    def __init__(self, home: Any, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    def settings(self) -> dict[str, bool]:
        """Each source and whether its replies notify."""
        muted = self._load()
        return {source: source not in muted for source in SOURCES}

    def notifies(self, source: Any) -> bool:
        return source not in SOURCES or source not in self._load()

    def set_notify(self, source: Any, notify: Any) -> dict[str, bool]:
        if source not in SOURCES:
            raise ValueError(f"source must be one of {', '.join(SOURCES)}")
        if not isinstance(notify, bool):
            raise ValueError("notify must be true or false")
        # Dashboard processes sharing a home serialize the whole update.
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _thread_lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            muted = self._load(for_write=True)
            muted.pop(source, None)
            if not notify:
                muted[source] = self.clock()
            if muted or self.path.exists():
                self._save({"version": VERSION, "muted_reply_sources": muted})
        return self.settings()

    def _load(self, *, for_write: bool = False) -> dict[str, float]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            return {}
        except OSError:
            # Unreadable for now (not missing, not corrupt): a write would
            # replace the choices it couldn't read, so it fails instead.
            if for_write:
                raise
            return {}
        entries = raw.get("muted_reply_sources") if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            return {}
        # A hand-edited time too big for a float reads as unset, not a crash.
        return {key: float(at) for key, at in entries.items()
                if key in SOURCES and isinstance(at, (int, float)) and not isinstance(at, bool) and abs(at) < 1e15}

    def _save(self, state: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            try:
                handle = os.fdopen(descriptor, "w", encoding="utf-8")
            except BaseException:
                os.close(descriptor)
                raise
            with handle:
                handle.write(json.dumps(state, separators=(",", ":")) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self.path)
        except BaseException:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise
        if os.name == "posix":
            # Best effort, as the other stores: the rename itself survives a crash.
            try:
                directory = os.open(self.path.parent, os.O_RDONLY)
            except OSError:
                return
            try:
                os.fsync(directory)
            except OSError:
                pass
            finally:
                os.close(directory)


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        for attempt in range(6):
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


def turn_source(platform: Any, transport: Any = None) -> str | None:
    """Where the message this turn answers was sent, or None when unknown."""
    peers = _fanout_peers(transport)
    if peers is not None:
        # Hermes shows a chat open on several clients through one fanout, and
        # binds it, not the sender, to the turn: its clients say where the
        # turn came from when they all agree (Eric's Bot Chat on .52,
        # 2026-11-07: no board rule while it was open on two screens).
        found = {turn_source(None, peer) for peer in peers}
        return found.pop() if len(found) == 1 else None
    if getattr(transport, "conduit_client", None) == "conduit":
        return "conduit"
    if _is_app_socket(transport):
        headers = _headers(transport)
        if headers is None:
            return None
        if str(headers.get("x-conduit-client") or "").strip().lower() == "conduit":
            return "conduit"
        if str(headers.get("user-agent") or "").startswith("Mozilla/"):
            return "desktop"
        return None
    name = platform.strip().lower() if isinstance(platform, str) else ""
    if name == "cli":
        return "terminal"
    return "messaging" if _is_messaging(name) else None


def conduit_among(transport: Any) -> bool:
    """Whether a Conduit is among the live clients of a chat open on several
    (Hermes' fanout), whatever the others are."""
    peers = _fanout_peers(transport)
    return bool(peers) and any(turn_source(None, peer) == "conduit" for peer in peers)


def is_desktop_app(transport: Any) -> bool:
    """Whether the turn's socket is Hermes Desktop's own (an Electron
    browser engine), not the web dashboard in a browser, which turn_source
    also counts as "desktop"."""
    peers = _fanout_peers(transport)
    if peers is not None:
        return bool(peers) and all(is_desktop_app(peer) for peer in peers)
    if not _is_app_socket(transport):
        return False
    headers = _headers(transport) or {}
    agent = str(headers.get("user-agent") or "")
    return agent.startswith("Mozilla/") and "Electron/" in agent


def _fanout_peers(transport: Any) -> list | None:
    """The live clients behind Hermes' FanoutTransport (one chat shown on
    several clients), or None for any other transport. A client whose socket
    has closed (a failed write prunes it later) isn't counted, as in
    conduit_claims.clients. A fanout inside a fanout, or one whose clients
    can't be read, counts as no clients."""
    peers = getattr(transport, "transports", None)
    if transport is None or not callable(peers):
        return None
    try:
        found = list(peers())
    except Exception:  # noqa: BLE001 — unreadable: unknown
        return []
    if any(callable(getattr(peer, "transports", None)) for peer in found):
        return []
    return [peer for peer in found if not _socket_closed(peer)]


def _socket_closed(transport: Any) -> bool:
    try:
        closed = getattr(transport, "closed", None)
        if closed is None:
            closed = getattr(transport, "_closed", None)
        if callable(closed):
            closed = closed()
    except Exception:  # noqa: BLE001 — unreadable: not counted
        return True
    return bool(closed)


def _is_app_socket(transport: Any) -> bool:
    """Hermes' WSTransport: an instance of the gateway's class when it is
    loaded, or a class of that name (a socket opened before a reload)."""
    if transport is None:
        return False
    socket_type = getattr(sys.modules.get("tui_gateway.ws"), "WSTransport", None)
    if isinstance(socket_type, type) and isinstance(transport, socket_type):
        return True
    return type(transport).__name__ == "WSTransport"


def current_transport() -> Any:
    """The app connection Hermes bound to this turn, if Hermes' app gateway
    runs in this process. Never imports it: a copy this plugin imported
    would be a private one no client uses."""
    getter = getattr(sys.modules.get("tui_gateway.transport"), "current_transport", None)
    try:
        return getter() if callable(getter) else None
    except Exception:  # noqa: BLE001 — unknown: the push goes out
        return None


# The client kinds Hermes stamps on a turn (``hermes_cli.plugin_session.turn_client``), as sources.
_CLIENT_KINDS = {"desktop": "desktop", "webapp": "desktop", "tui": "terminal"}


def turn_client_source() -> str | None:
    """The source of the client that submitted the running turn, as its
    connection announced itself to the gateway (Hermes' ``turn_client()``:
    Hermes Desktop says ``desktop``, the web dashboard ``webapp``, the TUI
    ``tui``). The session authority binds no client to a turn, so this is
    what tells them apart there (notifier#1254). None outside the gateway
    process, for automation, and for a client that announced nothing (as
    Conduit doesn't: its report says it sent the message). The TUI may
    announce nothing either (Hermes v1.0.7 and v1.0.8), but asks for the
    terminal's reply format with each message it sends, so that names it
    (notifier#1775). Never imports the gateway, as above."""
    getter = getattr(sys.modules.get("hermes_cli.plugin_session"), "turn_client", None)
    try:
        client = getter() if callable(getter) else None
        if client is None and _turn_surface() == "tui":
            return "terminal"
    except Exception:  # noqa: BLE001 — unknown: the push goes out
        return None
    kind = client.get("kind") if isinstance(client, dict) else None
    return _CLIENT_KINDS.get(kind) if isinstance(kind, str) else None


def _turn_surface() -> str | None:
    """The ``surface`` the running turn's message was sent with
    (gateway/session_surface.py keeps it with the client's label, and has no
    call that hands it over). None for automation, and in a delegated child,
    whose parent's message it is."""
    in_child = getattr(sys.modules.get("hermes_cli.plugin_session"), "in_delegated_child", None)
    turn = getattr(sys.modules.get("gateway.session_surface"), "_surface_turn", None)
    if turn is None or (callable(in_child) and in_child()):
        return None
    sent = turn.get()
    return sent.get("surface") if isinstance(sent, dict) else None


def current_platform() -> str | None:
    """The platform Hermes' messaging gateway bound to this turn (telegram,
    discord…), if its session context is loaded in this process. Tools get no
    platform of their own; never imports it, as above."""
    getter = getattr(sys.modules.get("gateway.session_context"), "get_session_env", None)
    try:
        return getter("HERMES_SESSION_PLATFORM", "") if callable(getter) else None
    except Exception:  # noqa: BLE001 — unknown
        return None


def is_messaging(name: str) -> bool:
    """Whether ``name`` is one of Hermes' messaging platforms (Pulse's Do it
    reads it for a card's chat, issue 3827)."""
    return _is_messaging(name)


def _is_messaging(name: str) -> bool:
    if name in _NOT_MESSAGING:
        return False
    try:
        from gateway.config import Platform
    except Exception:  # noqa: BLE001 — an older or trimmed Hermes
        return name in _MESSAGING_FALLBACK
    try:
        # Plugin platforms (Buzz, IRC…) resolve too; anything else raises,
        # and a name this Hermes doesn't know is unknown here too.
        return Platform(name) is not None
    except Exception:  # noqa: BLE001
        return False


def _headers(transport: Any) -> dict[str, Any] | None:
    """The WebSocket upgrade's headers with lower-cased names, or None."""
    try:
        items = getattr(getattr(getattr(transport, "_ws", None), "headers", None), "items", None)
        if not callable(items):
            return None
        lowered: dict[str, Any] = {}
        for name, value in items():
            if isinstance(name, bytes):
                name = name.decode("latin-1")
            if isinstance(value, bytes):
                value = value.decode("latin-1")
            lowered.setdefault(str(name).lower(), value)
        return lowered
    except Exception:  # noqa: BLE001
        return None
