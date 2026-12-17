"""This profile's speech server as the plugin dials it: the URL, the key and the model.

``voice.speech_server`` is read by the dashboard (dashboard/api/speech_server.py),
which runs the live voice through it, and by the gateway (calls.py), which
warms it while a call rings. Both dial what these rules allow and nothing
else: a URL that looks like ws(s)://host/v1/realtime, never a cloud metadata
address, plain ws:// only to a private host, and a key that is ``api_key``
or else what ``api_key_file`` holds, when that file isn't one of Hermes' or
Conduit's own secrets.

A setting that can't be used raises ValueError with the sentence to show;
the dashboard turns it into its 503.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import stat
import urllib.parse
from pathlib import Path
from typing import Any

from . import relay_urls, workspace_files

DEFAULT_PATH = "/v1/realtime"
NOT_CONFIGURED = "No speech server is set for this profile (voice.speech_server.url)."
METADATA_REFUSED = "The speech server can't be a cloud metadata address."
KEY_FILE_UNUSABLE = "The speech server key file (voice.speech_server.api_key_file) can't be used."
MAX_NAME_CHARS = 128
MAX_KEY_FILE_BYTES = 16 * 1024
_LAN_SUFFIXES = (".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain", ".ts.net")
_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # Tailscale addresses


class KeyFileError(ValueError):
    """A set key file that can't be used; ``reason`` is for the log only, so
    what is shown can't be used to probe the host's files."""

    def __init__(self, reason: str) -> None:
        super().__init__(KEY_FILE_UNUSABLE)
        self.reason = reason


def name(value: Any) -> str:
    """A model or voice name as it can go on to a server, or ""."""
    text = value.strip() if isinstance(value, str) else ""
    if len(text) > MAX_NAME_CHARS or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in text):
        return ""
    return text


def with_model(url: str, model: str) -> str:
    """The URL asking for the set model, unless it names one itself."""
    if not model:
        return url
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    if any(key == "model" for key, _ in query):
        return url
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query + [("model", model)])))


def host_is_metadata(host: str) -> bool:
    """A cloud provider's metadata address or name, which the plugin never
    dials (it answers whoever reaches it with the host's own credentials)."""
    return bool(relay_urls.is_metadata(host))


def host_is_private(host: str) -> bool:
    """Loopback, private, link-local or Tailscale (CGNAT) address, or a LAN-style name.

    Names are judged by their shape, never resolved: this only decides whether
    plain ws:// is allowed, and the user picks the server anyway.
    """
    text = host.strip("[]").lower().rstrip(".")
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        try:
            # Shorthand IPv4 the resolver still dials, such as 134744072 or 0x08080808.
            address = ipaddress.IPv4Address(socket.inet_aton(text))
        except (OSError, ValueError):
            return text == "localhost" or "." not in text or text.endswith(_LAN_SUFFIXES)
    if address.version == 4 and address in _CGNAT:
        return True
    return address.is_loopback or address.is_private or address.is_link_local


def url(raw: Any) -> str:
    """The configured URL as the WebSocket URL to dial; ValueError saying what's wrong.

    http(s) is accepted and turned into ws(s); a bare host gets the OpenAI
    Realtime path. Plain ws:// only reaches private hosts.
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError(NOT_CONFIGURED)
    if "://" not in text:
        text = "ws://" + text
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        raise ValueError("The speech server URL is not valid.") from None
    scheme = {"http": "ws", "https": "wss"}.get(parts.scheme.lower(), parts.scheme.lower())
    host = parts.hostname or ""
    if scheme not in ("ws", "wss") or not host or parts.username or parts.password or parts.fragment \
            or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in text):
        raise ValueError("The speech server URL must look like ws://host:8765/v1/realtime.")
    if host_is_metadata(host):
        raise ValueError(METADATA_REFUSED)
    if scheme == "ws" and not host_is_private(host):
        raise ValueError(f"{host} is a public address, so the speech server needs wss://.")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    path = parts.path if parts.path not in ("", "/") else DEFAULT_PATH
    return urllib.parse.urlunsplit((scheme, netloc, path, parts.query, ""))


def key_file_pinned(config_key: str) -> bool:
    """Whether the administrator set this key file in Hermes' managed config."""
    try:
        from hermes_cli.managed_scope import is_key_managed
        return bool(is_key_managed(config_key))
    except Exception:
        return False


def key_file_refused(path: str) -> bool:
    """A file holding Hermes' or Conduit's own secrets, which would go out as
    the speech server's key: the managed config folder, a process's memory or
    environment, a .env or key file, or what Hermes' file routes refuse.
    Container secrets (/run/secrets) are what this setting is for."""
    norm = os.path.normpath(path)
    if any(norm == prefix or norm.startswith(prefix + os.sep) for prefix in ("/etc/hermes", "/proc")):
        return True
    try:
        if workspace_files.default_sensitive(norm):
            return True
    except Exception:
        return True
    try:
        from hermes_cli.web_routers.files import _is_sensitive_path
    except ImportError:
        return False
    except Exception:
        return True
    try:
        return bool(_is_sensitive_path(Path(norm)))
    except Exception:
        return True


def read_key_file(path: str) -> str:
    # Non-blocking, so a FIFO or a device never holds a thread.
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("not a regular file")
        data = handle.read(MAX_KEY_FILE_BYTES + 1)
    if len(data) > MAX_KEY_FILE_BYTES:
        raise ValueError("larger than 16 KiB")
    try:
        text = data.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        raise ValueError("not UTF-8 text") from None
    if not text:
        raise ValueError("empty")
    return text


def key(settings: dict[str, Any], config_key: str = "voice.speech_server.api_key_file", *,
        refused: Any = None, pinned: Any = None, read: Any = None) -> str:
    """The key: ``api_key``, else the contents of ``api_key_file``.

    The file is read on every connection, so a key that rotates on disk (a
    Kubernetes projected service-account token, a sidecar-refreshed secret)
    is always current. A set file that can't be used (missing, not a regular
    file, empty, too large, not text, a file that holds Hermes' or Conduit's
    own secrets) raises KeyFileError, never "no key". A file the host's
    administrator pins in Hermes' managed config is read as set. ``refused``,
    ``pinned`` and ``read`` default to this module's own checks.
    """
    refused = refused or key_file_refused
    pinned = pinned or key_file_pinned
    read = read or read_key_file
    inline = str(settings.get("api_key") or "").strip()
    path = str(settings.get("api_key_file") or "").strip()
    if inline or not path:
        return inline
    try:
        path = os.path.expanduser(path)
        if not pinned(config_key) and (refused(path) or refused(os.path.realpath(path))):
            raise ValueError("a file that holds Hermes' or Conduit's own secrets")
        return read(path)
    except (OSError, ValueError) as exc:
        raise KeyFileError(str(exc) if isinstance(exc, ValueError) else type(exc).__name__) from None


def target(settings: dict[str, Any]) -> tuple[str, str]:
    """(url, key) to dial: the checked URL asking for the set model, and the
    key. ValueError when the URL or the key can't be used."""
    dial = with_model(url(settings.get("url")), name(settings.get("model")))
    secret = key(settings)
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in secret):
        raise ValueError("The speech server key contains a control character.")
    return dial, secret
