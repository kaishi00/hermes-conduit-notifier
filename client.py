"""Profile-scoped relay state and non-blocking HTTPS delivery."""

from __future__ import annotations

import atexit
import contextvars
import hashlib
import hmac
import itertools
import json
import logging
import os
import queue
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]

from hermes_constants import get_hermes_home

from . import cron_push_outcomes, e2e, link_status, present_store
from .events import PLUGIN_VERSION, push_confirm, redact_event
from . import push_proxy
from .keep_alive import KeepAliveHTTPSHandler
from .relay_urls import check_claim_base, check_request_url, is_https, paired_relay_url, replaced_pairing_query


DEFAULT_RELAY_URL = "https://push.milim.dev"
# Derived from PLUGIN_VERSION so a version bump updates the UA automatically
# (no second hand-synchronized constant).
USER_AGENT = f"Hermes-Conduit-Notifier/{PLUGIN_VERSION}"
logger = logging.getLogger("hermes.plugins.conduit_push")
# Queued deliveries, the ones somebody is waiting on first (_URGENT), then in
# the order they came: (rank, order, context, event, pairing, generation).
# One failing event can use up RETRY_BUDGET before the next starts, so an
# approval or a question never waits behind a queue of finished-turn notices
# (notifier issue 834). ``pairing`` and ``generation`` are the pairing and the
# plugin load that accepted the event: it goes out only under both.
_events: queue.PriorityQueue[tuple[Any, ...]] = queue.PriorityQueue(maxsize=256)
_URGENT = frozenset({"approval.needed", "input.needed"})
_WAKE = (-1, 0)  # stop()'s wake-up, ahead of everything
_order = itertools.count(1)
_worker_started = False
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()
# Set while the plugin is unloaded (stop()): nothing more is queued or sent.
# A worker from before a stop() exits even when start() ran meanwhile: it
# belongs to an older generation.
_stopped = threading.Event()
_generation = 0


# A profile's pairings, one per device (hermes-conduit#2758). The device it
# paired first, or the one picked since, keeps conduit-push.json: it's the
# main pairing, the one calls ring, the phone's tools reach and every older
# plugin and dashboard read. Every other device's pairing is a file of the
# same shape in DEVICES_DIRECTORY, named by its relay installation id. Each
# has its own credential, gateway, encryption key and refusal pause, and is
# removed on its own. Notifications go to every one of them (enqueue); what
# reaches the phone's data (MAIN_ONLY, send_now, calls) goes to the main one.
# There are others only while the main pairing is there: removing it hands
# the main file to the device paired first after it.
MAIN_STATE_NAME = "conduit-push.json"
DEVICES_DIRECTORY = "conduit-push-devices"
_INSTALLATION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The device whose pairing state_path() and everything reading it use: None
# for the main pairing. Set around one device's send (enqueue) or read.
_device: contextvars.ContextVar[str | None] = contextvars.ContextVar("conduit_push_device", default=None)
# Events that stay with the main pairing: they ask the main device for its own
# data (phone.changes: calendar, reminders, a present prompt).
MAIN_ONLY = frozenset({"phone.changes"})


def main_state_path() -> Path:
    return get_hermes_home() / MAIN_STATE_NAME


def installation_key(installation_id: Any) -> str | None:
    """The relay installation id as a device file is named, or None for
    anything that isn't one (never a path)."""
    if not isinstance(installation_id, str):
        return None
    key = installation_id.strip().lower()
    return key if _INSTALLATION_ID.fullmatch(key) else None


def device_state_path(installation_id: str) -> Path:
    key = installation_key(installation_id)
    if key is None:
        raise ValueError("not a relay installation id")
    return get_hermes_home() / DEVICES_DIRECTORY / f"{key}.json"


def state_path() -> Path:
    device = _device.get()
    return main_state_path() if device is None else device_state_path(device)


@contextmanager
def for_device(installation_id: str | None) -> Iterator[None]:
    """Reads and writes in the block go to ``installation_id``'s pairing
    (None: the main one)."""
    key = None if installation_id is None else installation_key(installation_id)
    if installation_id is not None and key is None:
        raise ValueError("not a relay installation id")
    token = _device.set(key)
    try:
        yield
    finally:
        _device.reset(token)


def _read_pairing(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError, RecursionError):
        return None
    if not isinstance(value, dict) or not value.get("credential"):
        return None
    return value


def _main_pairing() -> dict[str, Any] | None:
    token = _device.set(None)
    try:
        return load_state()
    finally:
        _device.reset(token)


def other_devices(main: dict[str, Any] | None = None) -> list[tuple[str, dict[str, Any]]]:
    """The profile's pairings with other devices than the main one, the
    first paired first: (installation id, state). None without a main one,
    and none for the main device's own installation."""
    main = main if main is not None else _main_pairing()
    if not main:
        return []
    found: list[tuple[str, dict[str, Any]]] = []
    try:
        entries = list((get_hermes_home() / DEVICES_DIRECTORY).iterdir())
    except OSError:
        return []
    for entry in entries:
        key = installation_key(entry.name[:-5]) if entry.name.endswith(".json") else None
        if key is None or key == installation_key(main.get("installation_id")):
            continue
        state = _read_pairing(entry)
        # A file is that installation's only: one holding another's is skipped.
        if state and installation_key(state.get("installation_id")) == key:
            found.append((key, state))
    found.sort(key=lambda item: (str(item[1].get("paired_at") or ""), item[0]))
    return found


def paired_devices() -> list[tuple[str | None, dict[str, Any]]]:
    """Every pairing of this profile, the main one first (its id None)."""
    main = _main_pairing()
    if not main:
        return []
    return [(None, main), *other_devices(main)]


def load_state() -> dict[str, Any] | None:
    """The pairing state_path() names: the main one unless a device's is
    set (for_device)."""
    if _device.get() is not None and not _read_pairing(main_state_path()):
        # Another device's pairing lasts only while the main one does.
        return None
    return _read_pairing(state_path())


def state_lock_path(path: Path) -> Path:
    # dashboard/api/pairing.py locks the same file (_pairing_state_lock_path);
    # tests/test_e2e.py checks the two stay identical.
    return path.with_name(f".{path.name}.lock")


@contextmanager
def state_file_lock(path: Path) -> Iterator[None]:
    """Serializes writers of conduit-push.json across processes.

    The hooks run in the agent process and the dashboard provisions the
    encryption key from its own process; both take this lock (the dashboard
    uses the same lock file) around their writes.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(state_lock_path(path), "a+b") as handle:
        with _exclusive(handle):
            yield


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        # Windows: lock the lock file's first byte. LK_LOCK gives up after
        # about ten seconds; retry for about a minute, then give up loudly.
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


def save_state(value: dict[str, Any]) -> None:
    path = state_path()
    with state_file_lock(path):
        _write_state(value, path)


def update_state(change: Callable[[dict[str, Any]], bool | None]) -> bool:
    """Change the saved pairing in place: read, ``change`` and write it back
    under the state lock, so a pairing another process replaced or removed
    meanwhile is never written over. False when the profile isn't paired or
    ``change`` returned False (nothing written)."""
    path = state_path()
    with state_file_lock(path):
        state = load_state()
        if not state or change(state) is False:
            return False
        _write_state(state, path)
    return True


def _write_state(value: dict[str, Any], path: Path) -> None:
    # Callers hold state_file_lock (a second flock of it from the same
    # process would wait on itself).
    _keep_provisioned_key(value, path)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    # Owner-only from creation: the file holds the relay credential and the
    # pairing secret, so it's never readable by others, even for a moment
    # or if the process dies before the rename.
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(value, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.chmod(0o600)
    temporary.replace(path)
    path.chmod(0o600)


def _keep_provisioned_key(value: dict[str, Any], path: Path) -> None:
    # A caller that loaded the state before the dashboard stored an
    # encryption key must not write it back without the key: that would
    # quietly turn encryption off for the pairing. The key belongs to the
    # pairing, so a new pairing (different installation or gateway) drops it.
    # Likewise a caller holding an older key must not write it back over
    # one the phone has since replaced (keys carry their created_at).
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return
    if (
        not isinstance(current, dict)
        or current.get("e2e") is None
        or current.get("installation_id") != value.get("installation_id")
        or current.get("gateway_id") != value.get("gateway_id")
    ):
        return
    # A tie (two keys stored in the same second) goes to the file: only the
    # dashboard stores keys, so the file's is the newer one.
    if "e2e" not in value or (
        current["e2e"] != value["e2e"] and _key_created_at(current["e2e"]) >= _key_created_at(value["e2e"])
    ):
        value["e2e"] = current["e2e"]
        # The rotation that stored it came with these: the key it replaced
        # and the cleared request.
        for field in ("e2e_previous", "rotate_requested_at", "rotate_without_overlap"):
            if field in current:
                value[field] = current[field]
            else:
                value.pop(field, None)


def _key_created_at(record: Any) -> str:
    return str(record.get("created_at") or "") if isinstance(record, dict) else ""


def remove_state(credential: str | None = None, *, unpaired: bool = False) -> None:
    """Remove the saved pairing; with ``credential``, only while the saved
    pairing still carries it, and with ``unpaired`` only while none is saved
    (a leftover file), so a pairing claimed meanwhile stays."""
    path = state_path()
    with state_file_lock(path):
        if (credential is not None or unpaired) and (load_state() or {}).get("credential") not in (None, credential):
            return
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def default_gateway_name(profile: str | None = None) -> str:
    """What a pairing names this gateway at the relay, and so in Conduit's
    list, when nobody named it: the profile's bot's name, else the host's,
    which in Docker is only the container's id (issue 2540), with the
    profile when it isn't the main one. Conduit's Pair names it the same
    (dashboard/api/pairing.py). `profile`: this home's when not given, or
    "current"."""
    bot = ""
    try:
        from . import session_titles

        # None, "" or "current": the profile whose home this runs in (the
        # dashboard scopes its home to the pairing's profile).
        if profile is None or profile.strip().lower() in ("", "current"):
            home = session_titles._home()
            profile = session_titles._profile_of(home) if home is not None else ""
        bot = session_titles.bot_name()
    except Exception:  # noqa: BLE001 - a name is never worth the pairing
        logger.debug("No bot name for the pairing", exc_info=True)
    scoped = (profile or "").strip()
    main = scoped.lower() in ("", "default", "current")
    # A name that is only the profile id names it no more than the id. Ids are
    # lowercase, so "Homie" for homie is a name someone gave (issue 2063).
    if bot and bot != ("default" if main else scoped.lower()):
        return bot[:80]
    name = f"{socket.gethostname()} Hermes"
    return (name if main else f"{name} ({scoped})")[:80]


# A Docker host's name is its container's id: 12 hex characters, or 64.
_CONTAINER_ID = re.compile(r"[0-9a-f]{12}(?:[0-9a-f]{52})?")
_instance_name_cache: tuple[float, str] | None = None


def instance_name() -> str:
    """What Conduit names this Hermes' saved dashboard when the person hasn't
    and its address names nothing (an IP address or localhost): the main
    bot's name, else the host's (its first label), "" when neither says more
    than Hermes or a container's id. The main bot's, whatever profile asks,
    so every profile's answer is the same. Read at most every 30 s."""
    global _instance_name_cache
    now = time.monotonic()
    cached = _instance_name_cache
    if cached is not None and now - cached[0] < 30:
        return cached[1]
    bot = ""
    had_error = False
    try:
        from . import session_titles

        home = session_titles._home()
        if home is not None and home.parent.name == "profiles":
            home = home.parent.parent
        bot = session_titles._given_name(home) if home is not None else ""
    except Exception:  # noqa: BLE001 - a name is never worth the answer
        had_error = True
        logger.debug("No main bot name for the dashboard's name", exc_info=True)
    if bot.lower() in ("default", "hermes"):
        bot = ""
    name = bot
    if not name:
        host = "".join(c for c in socket.gethostname() if c.isprintable()).strip()
        first = host.split(".")[0] if not host.replace(".", "").isdigit() else ""
        if first.lower() not in ("", "localhost") and not _CONTAINER_ID.fullmatch(first.lower()):
            name = first
    name = name[:80]
    if not had_error:
        _instance_name_cache = (now, name)
    return name


def claim_pairing(code: str, relay_url: str = DEFAULT_RELAY_URL, gateway_name: str = "") -> dict[str, Any]:
    """Claim a pairing code and save the pairing (rules in relay_urls.py).

    A bad relay URL raises RelayURLError (a ValueError) before the code is sent.
    """
    base = check_claim_base(relay_url)
    name = gateway_name.strip() or default_gateway_name()
    body = _request(
        f"{base}/v1/pairings/claim",
        method="POST",
        payload={"pairing_code": code, "gateway_name": name},
        timeout=15.0,
    )
    if not isinstance(body, dict) or not all(isinstance(body.get(key), str) and body[key]
                                             for key in ("credential", "installation_id")):
        raise ValueError("The relay sent an unexpected pairing answer.")
    state = {
        "credential": body["credential"],
        "gateway_id": body.get("gateway_id"),
        "gateway_name": name,
        "installation_id": body["installation_id"],
        "relay_url": paired_relay_url(body.get("relay_url"), base),
    }
    # Re-pairing over an existing pairing must not silently drop the
    # profile's privacy choice, even one switched on meanwhile.
    path = state_path()
    with state_file_lock(path):
        previous = load_state() or {}
        if previous.get("redact_content"):
            state["redact_content"] = True
        if previous.get("redact_key"):
            state["redact_key"] = previous["redact_key"]
        _write_state(state, path)
    _revoke_replaced(previous, state["credential"], state)
    # This device was one of the others: it's the main one now, once.
    _drop_device(state.get("installation_id"), replaced_by=state)
    # Paired by hand: a removal from Conduit is undone, as POST /pair does.
    try:
        _forget_removed_device(state.get("installation_id"))
    except OSError as error:  # the pairing is saved: clearing the mark is best effort
        logger.warning("Conduit could not clear a removed device's mark: %s", error)
    return state


# Devices removed from this profile's notifications in Conduit (the
# dashboard's POST /pair/remove keeps the list, dashboard/api/pairing.py).
REMOVED_DEVICES_NAME = "conduit-push-removed.json"


def _forget_removed_device(installation_id: Any) -> None:
    key = installation_key(installation_id)
    if key is None:
        return
    path = get_hermes_home() / REMOVED_DEVICES_NAME
    with state_file_lock(path):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, OSError, RecursionError):
            return
        listed = value.get("removed") if isinstance(value, dict) else None
        if not isinstance(listed, list) or key not in listed:
            return
        kept = [item for item in listed if item != key]
        if kept:
            _write_state({"removed": kept}, path)
        else:
            path.unlink(missing_ok=True)


def _drop_device(installation_id: Any, *, replaced_by: dict[str, Any] | None = None) -> bool:
    """Removes ``installation_id``'s pairing among the others and revokes its
    credential at its relay, best effort. False when there was none."""
    key = installation_key(installation_id)
    if key is None:
        return False
    path = get_hermes_home() / DEVICES_DIRECTORY / f"{key}.json"
    with state_file_lock(path):
        previous = _read_pairing(path)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    if not previous:
        return False
    _revoke_replaced(previous, "", replaced_by or {})
    return True


def _revoke_replaced(previous: dict[str, Any], credential: str, current: dict[str, Any]) -> None:
    """Best-effort revoke of the credential a re-pair replaced: the relay
    mints a new gateway per claim, so the old one would stay live and take
    one of the phone's gateway slots (#250). The new pairing works either way."""
    old = previous.get("credential")
    if not isinstance(old, str) or not old or old == credential:
        return
    try:
        url = check_request_url(f"{str(previous.get('relay_url') or '').rstrip('/')}/v1/gateways/current")
        # Checked without the query, which is ours (request_json refuses any).
        _request(url + replaced_pairing_query(previous, current), method="DELETE", credential=old, timeout=5.0)
    except RelayRejected as error:
        if error.status != 401:
            logger.info("Conduit relay did not revoke the replaced pairing: %s", error)
    except Exception as error:
        logger.info("Conduit relay did not revoke the replaced pairing: %s", type(error).__name__)


class UnpairedLocally(RuntimeError):
    """The pairing was removed here, but its relay URL can't carry the
    credential any more (a pairing saved before HTTPS was required), so the
    relay still holds it until the phone removes this gateway."""


def unpair() -> bool:
    """Unpairs this profile from every device: the others first, then the
    main one (`hermes conduit-push unpair`)."""
    main = _read_pairing(main_state_path())
    for installation_id, _state in (other_devices(main) if main else []):
        _drop_device(installation_id)
    return _unpair_main()


def _unpair_main() -> bool:
    state = load_state()
    if not state:
        remove_state(unpaired=True)
        return False
    try:
        url = check_request_url(f"{str(state.get('relay_url') or '').rstrip('/')}/v1/gateways/current")
    except ValueError as exc:
        remove_state(state["credential"])
        # relay_urls' messages never echo the URL, so the reason is shown as it is.
        raise UnpairedLocally(
            f"Removed this profile's pairing, but the relay was not told: {exc} "
            "Remove this gateway in Conduit to revoke it there."
        ) from None
    request_json(url, method="DELETE", credential=state["credential"])
    # A pairing claimed while the relay revoked this one is not the one revoked.
    remove_state(state["credential"])
    return True


def enqueue(event: dict[str, Any]) -> bool:
    """Queue an event for asynchronous relay delivery.

    Returns True when the event was accepted by the local delivery queue and
    False when it was DROPPED (queue full, the profile lost its pairing
    between the caller's check and here, or the relay refused this pairing
    and its notifications are paused). Fire-and-forget callers can ignore
    the result; the clarify middleware MUST NOT — it parks a relay decision
    on this event, so a drop has to fall back to the native clarify path
    instead of polling an answer that can never arrive.
    """
    if _stopped.is_set():
        if _quietly_watched(event):
            _outcome(cron_push_outcomes.held, event, "failed", "plugin_stopped")
        return False
    event = _with_confirm(event)
    # Every device the profile is paired with gets it (hermes-conduit#2758),
    # each through its own pairing; MAIN_ONLY events only the main one. A
    # caller already inside one device's pairing (for_device) sends to it.
    if _device.get() is not None or event.get("type") in MAIN_ONLY:
        state = load_state()
        targets = [(_device.get(), state)] if state else []
    else:
        targets = paired_devices()
    # A scheduled run's push: each device's end is the run's outcome (cron_push_outcomes).
    watched = _quietly_watched(event)
    if not targets:
        if watched:
            _outcome(cron_push_outcomes.unsent, event, "unpaired")
        return False
    rank = 0 if event.get("type") in _URGENT else 1
    accepted = False
    for device, state in targets:
        if _paused_until(state) > time.monotonic():
            logger.info("Conduit notification dropped for %s: %s", _log_tag(event), _pause_reason(state))
            if watched:
                _outcome(cron_push_outcomes.settled, event, _pairing_of(state)[0], "failed", "paused_after_refusal")
            continue
        # Hermes can serve several profiles in one process, each through a
        # context variable for its home that a new thread doesn't inherit.
        # The event goes out under the profile that accepted it here: its
        # pairing, credential and encryption key, not the launch profile's.
        context = contextvars.copy_context()
        context.run(_device.set, device)
        if watched:  # before the queue, which may send it at once
            _outcome(cron_push_outcomes.queued, event, _pairing_of(state)[0])
        # With stop(), so an event is never accepted by a plugin that stopped
        # meanwhile and left queued with no worker.
        with _worker_lock:
            if _stopped.is_set():
                if watched:
                    _outcome(cron_push_outcomes.settled, event, _pairing_of(state)[0], "failed", "plugin_stopped")
                return False
            try:
                _events.put_nowait((rank, next(_order), context, event, _pairing_of(state), _generation,
                                    time.monotonic()))
            except queue.Full:
                logger.warning("Conduit notification queue is full; dropping %s", _log_tag(event))
                if watched:
                    _outcome(cron_push_outcomes.settled, event, _pairing_of(state)[0], "failed", "queue_full")
                continue
            _start_worker_locked()
        accepted = True
    return accepted


def _with_confirm(event: dict[str, Any]) -> dict[str, Any]:
    """A confirm prompt's wake (``phone.changes``, ``present:<id>``) with what
    its notification needs to answer it. Added here, so every caller gets it:
    conduit_present, and a plugin that keeps a prompt with
    ``PresentStore.confirm`` and wakes the phone itself (hermes-conduit issue
    5409). Never fails the wake."""
    identifier = event.get("event_id")
    if event.get("type") != "phone.changes" or event.get("mode") != "alert" \
            or not isinstance(identifier, str) or not identifier.startswith("present:"):
        return event
    prompt_id = identifier.removeprefix("present:")
    try:
        prompt = present_store.PresentStore(get_hermes_home()).pushed(prompt_id)
        return {**event, "confirm": push_confirm(prompt_id, prompt["title"], prompt["preview"])} if prompt else event
    except Exception:  # noqa: BLE001 — the wake still goes, its panel answers
        logger.warning("conduit_push: a confirm prompt's notification goes without its buttons", exc_info=True)
        return event


def _quietly_watched(event: dict[str, Any]) -> bool:
    try:
        return cron_push_outcomes.watched(event)
    except Exception:  # noqa: BLE001 — the outcome record never costs the push
        return False


def _outcome(record: Callable[..., None], event: dict[str, Any], *args: Any) -> None:
    """Records what a scheduled run's push came to; never fails a delivery."""
    try:
        record(event, *args)
    except Exception:  # noqa: BLE001
        logger.debug("Conduit could not record a scheduled push's outcome", exc_info=True)


def _pairing_of(state: dict[str, Any]) -> tuple[str, str, str]:
    """Which pairing ``state`` is, whatever its keys: a key rotation keeps
    it, pairing again (even with the same phone) doesn't. Held by the
    credential's digest, never the credential."""
    return (hashlib.sha256(str(state.get("credential")).encode()).hexdigest(),
            str(state.get("installation_id") or ""), str(state.get("gateway_id") or ""))


def send_now(event: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    state = load_state()
    if not state:
        raise RuntimeError("This Hermes profile is not paired with Conduit.")
    try:
        answer = _send(event, state, timeout)
    except RelayRejected as error:
        # `test` is a probe too: `status` should say what it just saw. A
        # refusal doesn't start a pause (one person typed it), but an
        # accepted test ends one.
        if error.status in (401, 403):
            record_relay_refusal(state, error)
        _note_push(False, error)
        raise
    except Exception as error:
        _note_push(False, error)
        raise
    record_relay_accepted(state)
    _note_push(True)
    return answer


def _send(event: dict[str, Any], state: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    return _post_outgoing(state, lambda: build_outgoing(event, state), timeout)


def _post_outgoing(state: dict[str, Any], build: Callable[[], dict[str, Any]], timeout: float) -> dict[str, Any]:
    url = f"{state['relay_url'].rstrip('/')}/v1/events"
    try:
        return request_json(url, method="POST", credential=state["credential"], payload=build(), timeout=timeout)
    except RelayRejected as error:
        # A sealed push dated ahead of the relay's clock: its refusal told
        # us the relay's time, so the push is sealed again by it, once. The
        # first sealed push of each process (a cron job's worker) gets here
        # on a host whose clock runs fast (#524).
        if error.status != 400 or error.detail != CLOCK_AHEAD or not _relay_clock_known(state):
            raise
        return request_json(url, method="POST", credential=state["credential"], payload=build(), timeout=timeout)


def set_redact_content(enabled: bool) -> bool:
    """Persist this profile's content-redaction switch (#192).

    Returns False when the profile is not paired (nothing to configure).
    """
    def switch(state: dict[str, Any]) -> None:
        state["redact_content"] = bool(enabled)
        if enabled and not state.get("redact_key"):
            # Local-only key for re-keying event ids; never sent to the relay.
            state["redact_key"] = secrets.token_hex(32)

    return update_state(switch)


def build_outgoing(event: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """The event exactly as it is sent to the relay for this pairing."""
    if event.get("type") == "notifications.clear":
        # Content-free clear: never redacted or sealed. On an E2E pairing the
        # plugin adds the same HMAC thread token a sealed alert carries, so
        # the relay computes the identical scoped thread id.
        return _clear_outgoing(event, _with_profile_privacy(state))
    # Redaction (the user's explicit choice) applies first, then a pairing
    # that provisioned end-to-end encryption seals whatever content is left.
    return _sealed(_redacted(event, _with_profile_privacy(state)), state)


def _clear_outgoing(event: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    clear = event.get("clear")
    if not isinstance(clear, dict):
        return dict(event)
    if state.get("e2e") is None:
        return {**event, "clear": dict(clear)}
    keys = None
    try:
        keys = e2e.keys_from_state(state)
    except Exception as error:  # noqa: BLE001 — the clear still goes, content-free
        logger.warning("Conduit notification clear could not load the pairings key; sending it without a token: %s", error)
    if keys is None:
        return {**event, "clear": dict(clear)}
    session_ids = clear.get("session_ids") if isinstance(clear.get("session_ids"), list) else []
    seed = (f"slot:{clear['slot']}" if clear.get("slot")
            else clear.get("chat") or (session_ids[0] if session_ids else "")
            or clear.get("request_id") or clear.get("room") or "")
    if not isinstance(seed, str) or not seed:
        return {**event, "clear": dict(clear)}
    return {**event, "clear": {**clear, "token": e2e.thread_token(keys, seed)}}


def _with_profile_privacy(state: dict[str, Any]) -> dict[str, Any]:
    """Redacting content is the profile's choice, kept with the main pairing:
    another device's pairing sends under the main one's switch and key."""
    if _device.get() is None:
        return state
    main = _read_pairing(main_state_path()) or {}
    merged = {key: value for key, value in state.items() if key != "redact_content"}
    if main.get("redact_content"):
        merged["redact_content"] = True
    if main.get("redact_key"):
        merged["redact_key"] = main["redact_key"]
    return merged


def _sealed(event: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    # A pairing with a key never sends plaintext content: if sealing fails
    # (no crypto library, a corrupt stored key), the event goes out with its
    # content removed and the phone shows the generic banner. A clarify then
    # parks nothing, so the clarify loop falls back to Hermes' own path.
    # plugin.hello carries no content and keeps its deterministic id, which
    # the relay dedupes across gateways.
    # Presence, not truthiness: an empty or malformed record is a broken key
    # and fails closed like any other.
    if state.get("e2e") is None or event.get("type") in ("plugin.hello", "notifications.clear"):
        # Whether a Pulse push is private is for the phone, sealed: in
        # plaintext its body is already the private copy (pulse_push). So is
        # how many of its cards are due (pulse_due). What a confirm prompt
        # asks travels only sealed, as an approval's command does.
        plain = {key: value for key, value in event.items() if key not in ("private", "pulse_due", "confirm")}
        # An approval's command travels only sealed (hermes-conduit issue
        # 3548): in plaintext the relay and APNs would read it, and its sha
        # could be checked against guessed commands.
        if isinstance(plain.get("decision"), dict) and "command" in plain["decision"]:
            plain["decision"] = {key: value for key, value in plain["decision"].items()
                                 if key not in ("command", "command_sha")}
        # A slot (#1579) is keyed with the local secret, so the relay can't
        # check a guessed conduit_notify key against it.
        if not plain.get("slot"):
            return plain
        try:
            return _keyed_slot(plain, _redact_key(state))
        except OSError as error:
            # The secret couldn't be saved: the push still goes, adding a
            # notification instead of replacing one.
            logger.warning("Conduit notification slot could not be keyed; sending it without one: %s", error)
            return {key: value for key, value in plain.items() if key != "slot"}
    keys = None
    try:
        keys = e2e.keys_from_state(state)
        return e2e.seal_event(
            event,
            keys,
            installation_id=str(state.get("installation_id") or ""),
            gateway_id=str(state.get("gateway_id") or ""),
            now=sealing_time(state),
        )
    except Exception as error:
        logger.warning("Conduit notification could not be encrypted; sending it without content: %s", error)
    if keys is None:
        # No usable key to re-key the event id with: use the local-only
        # redaction key so the relay still never sees the plain digest.
        return e2e.content_free(_rekeyed(event, _redact_key(state)))
    return e2e.content_free(event, keys)


def _redacted(event: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    # send_now is the one egress chokepoint (the delivery worker drains
    # enqueue() through it), so redaction runs exactly once per event and
    # every hook and the clarify loop get it without each builder having to
    # remember. The flag is read at send time, so `redact on` covers events
    # already queued and `redact off` releases them unredacted: the switch
    # governs what leaves from the moment it is flipped.
    if not state.get("redact_content") or event.get("type") == "notifications.clear":
        return event
    redacted = redact_event(event)
    # Plain event ids are an unkeyed digest of hook data (for approvals,
    # the command). Re-key them with a local-only secret the relay never
    # receives: it still dedupes replays (same input -> same id) but cannot
    # recompute the digest for guessed commands. Runs once per event at this
    # chokepoint; the output is not meant to be fed back in.
    return _rekeyed(redacted, _redact_key(state))


def _keyed_slot(event: dict[str, Any], key: str) -> dict[str, Any]:
    slot = event.get("slot")
    if not isinstance(slot, str) or not slot:
        return event
    return {**event, "slot": hmac.new(key.encode(), b"slot\n" + slot.encode(), hashlib.sha256).hexdigest()[:16]}


def _rekeyed(event: dict[str, Any], key: str) -> dict[str, Any]:
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        return event
    prefix = event_id.split(":", 1)[0] if ":" in event_id else "event"
    keyed = hmac.new(key.encode(), event_id.encode(), hashlib.sha256).hexdigest()[:32]
    return {**event, "event_id": f"{prefix}:{keyed}"}


def _redact_key(state: dict[str, Any]) -> str:
    # A state that has redact_content without a key (hand-edited, or written
    # by a pre-key build) gets one minted and persisted once, so ids stay
    # stable across deliveries and relay dedup keeps working.
    key = state.get("redact_key")
    if not key:
        key = secrets.token_hex(32)

        def keep(current: dict[str, Any]) -> bool:
            nonlocal key
            # Only into the pairing this send read: one replaced or removed
            # since keeps the key for this send alone.
            if any(current.get(name) != state.get(name) for name in ("credential", "installation_id", "gateway_id")):
                return False
            if current.get("redact_key"):  # another process minted one first
                key = current["redact_key"]
                return False
            current["redact_key"] = key
            return True

        update_state(keep)
        state["redact_key"] = key
    return str(key)


def poll_decision(request_id: str) -> dict[str, Any]:
    """Poll the relay for a push-delivered clarify answer by plugin-minted id.

    Returns {"status": "answered", "answer": str} once the device responded
    to a single-question decision, {"status": "answered", "answers": {...},
    "remaining": []} for a completed batch, and {"status": "pending",
    "remaining": [...]} while questions are still open. On an E2E pairing,
    an answer not sealed by the paired phone gives {"status": "rejected"},
    with "answers" holding any of a batch's that did open (see
    ``opened_answers``). Raises on transport errors so the caller can decide
    to keep waiting.
    """
    devices = _decision_devices()
    if not devices:
        raise RuntimeError("Notifications are paused for this profile's pairings." if paired_devices()
                           else "This Hermes profile is not paired with Conduit.")
    # Each device the question went to parked it at the relay under its own
    # pairing (hermes-conduit#2758). The first that answers resolves it, and
    # the others are released so a late answer there is refused (409); a
    # pending one keeps the wait going over one that never parked it.
    found: list[dict[str, Any]] = []
    error: Exception | None = None
    for device, state in devices:
        try:
            status = request_json(
                f"{state['relay_url'].rstrip('/')}/v1/decisions/{request_id}",
                method="GET",
                credential=state["credential"],
            )
            opened = opened_answers(status, state, request_id)
        except Exception as failure:  # noqa: BLE001 - another device may still answer
            error = error or failure
            continue
        if isinstance(opened, dict) and opened.get("status") in ("answered", "rejected"):
            if opened.get("status") == "answered":
                _release_elsewhere(request_id, [other for other in _decision_devices(include_paused=True)
                                                if other[0] != device])
            return opened
        found.append(opened)
    if not found:
        raise error or RuntimeError("No pairing answered.")
    pending = [status for status in found if isinstance(status, dict) and status.get("status") == "pending"]
    if not pending:
        return found[0]
    combined = _combined_pending(pending)
    if combined.get("status") == "answered":
        _release_elsewhere(request_id, _decision_devices(include_paused=True))
    return combined


def _combined_pending(pending: list[dict[str, Any]]) -> dict[str, Any]:
    """One wait from every device that has the question pending
    (hermes-conduit#2758): a device whose card can be answered speaks for
    them over one whose can't, and a batch answered partly on one device and
    partly on another keeps every answer, completing once together they
    cover every question."""
    if len(pending) == 1:
        return pending[0]
    base = next((status for status in pending if status.get("deliverable") is not False), pending[0])
    combined = dict(base)
    answers: dict[str, Any] = {}
    remaining: list[Any] | None = None
    for status in pending:
        if isinstance(status.get("answers"), dict):
            answers.update(status["answers"])
        if isinstance(status.get("remaining"), list):
            remaining = [qid for qid in (remaining if remaining is not None else status["remaining"])
                         if qid in status["remaining"]]
    if answers:
        combined["answers"] = {**answers, **(base.get("answers") if isinstance(base.get("answers"), dict) else {})}
    if remaining is not None:
        remaining = [qid for qid in remaining if qid not in combined.get("answers", {})]
        combined["remaining"] = remaining
        if not remaining and answers:
            return {"status": "answered", "answers": combined["answers"], "remaining": []}
    return combined


def _decision_devices(include_paused: bool = False) -> list[tuple[str | None, dict[str, Any]]]:
    """The pairings a decision may wait on: inside one device's pairing only
    that one, else every one not in a refusal pause (every one at all when
    releasing it)."""
    if _device.get() is not None:
        state = load_state()
        return [(_device.get(), state)] if state else []
    now = time.monotonic()
    return [(device, state) for device, state in paired_devices()
            if include_paused or _paused_until(state) <= now]


def _release_elsewhere(request_id: str, devices: list[tuple[str | None, dict[str, Any]]]) -> None:
    """Releases a decision another device answered, off the answer's path
    (paused pairings included: one may have parked it before its pause)."""
    if not devices:
        return
    def release() -> None:
        for _device_id, state in devices:
            _cancel_with(state, request_id)

    threading.Thread(target=release, name="conduit-push-release-elsewhere", daemon=True).start()


def _cancel_with(state: dict[str, Any], request_id: str) -> bool:
    try:
        request_json(
            f"{state['relay_url'].rstrip('/')}/v1/decisions/{request_id}",
            method="DELETE",
            credential=state["credential"],
        )
        return True
    except Exception as error:
        logger.warning("Conduit decision cancel failed for %s: %s", request_id, error)
        return False


def opened_answers(status: dict[str, Any], state: dict[str, Any], request_id: str) -> dict[str, Any]:
    """Decrypts the answers in a relay poll result for an E2E pairing.

    A pairing that provisioned a key only accepts answers sealed with it and
    bound to this request (and question). Plaintext or anything that fails to
    verify came from somewhere other than the paired phone, so the poll
    reports ``rejected``, with any of a batch's answers that did open, and
    the clarify loop ends the question, telling the model the refused answer
    didn't count, instead of answering with it (hermes-conduit#2683).
    """
    if state.get("e2e") is None or not isinstance(status, dict):
        return status
    has_answer = "answer" in status
    has_answers = isinstance(status.get("answers"), dict) and bool(status.get("answers"))
    if not has_answer and not has_answers:
        return status
    context = {
        "installation_id": str(state.get("installation_id") or ""),
        "gateway_id": str(state.get("gateway_id") or ""),
        "request_id": request_id,
    }
    # Bound before the try, so a failure reading the keys fails closed on
    # purpose rather than by a NameError below (hermes-conduit#2692).
    keys: list = []
    try:
        # The key a rotation just replaced still opens answers the phone
        # sealed before it learned of the new one.
        keys = e2e.answer_keys(state)
        opened = dict(status)
        if has_answer:
            opened["answer"] = e2e.open_answer_any(status.get("answer"), keys, question_id="", **context)
        if has_answers:
            opened["answers"] = {
                str(qid): e2e.open_answer_any(value, keys, question_id=str(qid), **context)
                for qid, value in status["answers"].items()
            }
        return opened
    except Exception as error:
        logger.warning("Conduit rejected an answer for %s that was not sealed by the paired phone: %s", request_id, error)
        # A batch's answers the paired phone did seal still count: the
        # clarify loop hands them to Hermes with the notice.
        sealed: dict[str, Any] = {}
        for qid, value in (status["answers"].items() if has_answers else ()):
            try:
                sealed[str(qid)] = e2e.open_answer_any(value, keys, question_id=str(qid), **context)
            except Exception:  # noqa: BLE001 - the refused one, or another like it
                continue
        return {"status": "rejected", **({"answers": sealed} if sealed else {})}


def e2e_status(state: dict[str, Any] | None = None) -> dict[str, Any]:
    """This profile's end-to-end encryption state, without the secret."""
    state = load_state() if state is None else state
    record = (state or {}).get("e2e")
    try:
        usable = e2e.keys_from_state(state or {}) is not None
    except Exception:
        usable = False
    previous = e2e.previous_key_record(state or {})
    return {
        # On only with a key that can actually seal; a broken one sends
        # content-free events and reads as off here.
        "enabled": usable,
        "kid": record.get("kid") if isinstance(record, dict) else None,
        "created_at": record.get("created_at") if isinstance(record, dict) else None,
        "suite": (record.get("suite") or "handover") if isinstance(record, dict) else None,
        "previous_kid": previous.get("kid") if previous else None,
        "rotate_requested": bool((state or {}).get("rotate_requested_at")),
        "rotate_without_overlap": bool((state or {}).get("rotate_without_overlap")),
        "rotation_due": usable and e2e.rotation_due(state or {}),
        "crypto": e2e.available(),
    }


def request_key_rotation(*, without_overlap: bool = False) -> bool:
    """Asks the paired phone for a new encryption key on its next dashboard
    connect. ``without_overlap`` (a key that may have leaked) also drops the
    previous key now, and the current one as soon as the new one arrives;
    until then the current key still seals pushes (unpair cuts it off now).
    False when the profile isn't paired or has no key."""
    def change(state: dict[str, Any]) -> bool:
        if state.get("e2e") is None:
            return False
        state["rotate_requested_at"] = time.strftime(e2e.KEY_TIME_FORMAT, time.gmtime())
        if without_overlap:
            state["rotate_without_overlap"] = True
            state.pop("e2e_previous", None)
        else:
            state.pop("rotate_without_overlap", None)
        return True

    # Every device's key: each pairing has its own (hermes-conduit#2758).
    requested = update_state(change)
    for installation_id, _state in other_devices():
        with for_device(installation_id):
            requested = update_state(change) or requested
    return requested


def post_event(build: Callable[[dict[str, Any]], dict[str, Any]], timeout: float = 15.0) -> dict[str, Any]:
    """POST an outgoing event ``build`` makes from the pairing (diagnostics),
    built again if the relay's clock asks for it, as every push is."""
    state = load_state()
    if not state:
        raise RuntimeError("This Hermes profile is not paired with Conduit.")
    return _post_outgoing(state, lambda: build(state), timeout)


def cancel_decision(request_id: str) -> bool:
    """Release a parked decision the relay loop can no longer complete.

    Called when the ORIGINAL clarify path won the race (desktop/CLI answered
    through the gateway) or the poll budget fell back to it: without this, a
    device answering the stale card would get a 200 "answered" from the relay
    while the tool result is silently discarded — the card would claim an
    answer Hermes never received. Best effort by contract: a relay without
    the endpoint (or a transport blip) must never break the answering path.
    """
    try:
        # A paused pairing's parked decision is released too, as before.
        devices = _decision_devices(include_paused=True)
    except Exception as error:
        logger.warning("Conduit decision cancel failed for %s: %s", request_id, error)
        return False
    # Every device it was parked on (hermes-conduit#2758).
    released = [_cancel_with(state, request_id) for _device_id, state in devices]
    return bool(released) and all(released)


def looks_like_json_object(raw: bytes) -> bool:
    """A body that starts as a JSON object (whitespace and a BOM aside), cut
    short or not: the relay's answer rather than a firewall's."""
    return raw.lstrip().removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"{")


class RelayRejected(RuntimeError):
    """The relay answered with an HTTP error or a redirect (never followed).
    ``status`` tells a redirect (3xx) or refusal (4xx) from the relay failing
    to handle the request (5xx). ``from_relay`` is False when the answer had
    no JSON error body: the relay always sends one, so something in front of
    it (a firewall, a rate limiter, a reverse proxy) answered instead."""

    def __init__(self, status: int, detail: str, *, from_relay: bool = True,
                 reason: str = "", ring_refused: str = "") -> None:
        # Safe to log verbatim: one printable line of 200 characters at most,
        # whatever the relay sent.
        detail = " ".join("".join(ch if ch.isprintable() else " " for ch in str(detail)).split())[:200]
        detail = detail or "request_rejected"
        super().__init__(f"Conduit relay rejected the request: {detail} ({status})." if from_relay
                         else f"Something in front of the Conduit relay refused the request ({status}).")
        self.status = status
        self.detail = detail
        self.from_relay = from_relay
        # Apple's reason when the relay took the event and Apple refused it
        # (apns_rejected), and why a call didn't ring before that (the
        # relay's `ring_refused`): what Settings' test call reports.
        self.reason = _relay_word(reason)
        self.ring_refused = _relay_word(ring_refused)

    @property
    def edge_blocked(self) -> bool:
        """A bare 403 from in front of the relay: this host's address is
        blocked there. Pairing again can't help, it meets the same block."""
        return self.status == 403 and not self.from_relay


def _relay_word(value: Any) -> str:
    """One identifier-like word the relay sent (Apple's reasons are words such
    as BadDeviceToken), else ""."""
    return value[:80] if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value) else ""


def request_json(
    url: str,
    *,
    method: str,
    payload: dict[str, Any] | None = None,
    credential: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """One relay request. ``timeout`` bounds connect and read, but urllib
    cannot bound a pathological DNS resolution — accepted technical debt;
    bounding it would mean a resolver redesign for no realistic gain.

    The URL must be HTTPS (plain HTTP only to this machine), and redirects
    are refused: urllib would resend the Authorization header to wherever
    one points. A refused redirect raises RelayRejected with its 3xx status.
    """
    check_request_url(url)
    return _request(url, method=method, payload=payload, credential=credential, timeout=timeout)


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


# HTTPS to the relay keeps its connection between requests (#562).
_keep_alive = KeepAliveHTTPSHandler()
_opener = urllib.request.build_opener(_RefuseRedirects, _keep_alive)


def _proxied_opener(proxy: urllib.request.ProxyHandler) -> Any:
    # CONDUIT_PUSH_PROXY (push_proxy.py): urllib's own handler tunnels each request.
    return urllib.request.build_opener(_RefuseRedirects, proxy)

# Plain HTTP (loopback, or a LAN/Tailscale pairing claim) never goes through
# an HTTP(S)_PROXY, which would see the credential or pairing code in clear.
_direct_opener = urllib.request.build_opener(_RefuseRedirects, urllib.request.ProxyHandler({}))
MAX_RESPONSE_BYTES = 1024 * 1024


def _request(
    url: str,
    *,
    method: str,
    payload: dict[str, Any] | None = None,
    credential: str = "",
    timeout: float,
) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    if credential:
        headers["Authorization"] = f"Bearer {credential}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        opener = push_proxy.opener(_opener, _proxied_opener) if is_https(url) else _direct_opener
        with opener.open(request, timeout=timeout) as response:
            _note_relay_clock(url, response.headers)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise RelayRejected(response.status, "response_too_large")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        try:
            raw = error.read(4096)
        except Exception:
            raw = None
        finally:
            # Hands a kept connection back once read whole, else closes it.
            error.close()
        try:
            body = json.loads(raw) if raw else None
        except Exception:
            body = None
        # The relay always answers with a JSON object. An empty or non-JSON
        # body is something in front of it; one cut short or unreadable is
        # still counted as the relay's, so a misread never says "blocked".
        from_relay = raw is None or looks_like_json_object(raw)
        if from_relay:
            # Only the relay's own refusal tells its time, not whatever is in front of it.
            _note_relay_clock(url, error.headers)
        detail = (body.get("error") if isinstance(body, dict) else None) or "request_rejected"
        extra = body if from_relay and isinstance(body, dict) else {}
        raise RelayRejected(error.code, detail, from_relay=from_relay,
                            reason=extra.get("reason") or "", ring_refused=extra.get("ring_refused") or "") from error


# How far this host's clock runs ahead of each relay's (seconds, negative
# when behind), from the Date header of the relay's last answer. A sealed
# push's `iat` is what the phone checks against its own clock: more than an
# hour ahead and it shows the generic banner with nothing to open (#524).
# Relays keep good time, so a host that runs ahead seals by the relay's
# clock. Only ever earlier: an earlier `iat` shortens how long an envelope
# opens, so a relay that lies about its time can't lengthen it.
CLOCK_AHEAD = "e2e_clock_ahead"
# Below this the difference is the Date header's second and the trip.
CLOCK_CORRECT_AFTER_S = 60.0
# A Date further off than the phone's day is the header's fault, not drift.
CLOCK_TRUST_UP_TO_S = 24 * 60 * 60.0
# A host this far off is worth a line in the log, once per relay in each
# process (a cron job's worker logs it again: the clock is still wrong).
CLOCK_WARN_AFTER_S = 5 * 60.0
_relay_clock_lock = threading.Lock()
_relay_clock_ahead: dict[str, float] = {}
_relay_clock_warned: set[str] = set()


def _relay_origin(url: str) -> str:
    parts = urllib.parse.urlsplit(str(url or ""))
    return f"{parts.scheme}://{parts.netloc}".lower()


def _note_relay_clock(url: str, headers: Any, *, now: float | None = None) -> None:
    try:
        date = headers.get("Date") if headers is not None else None
        parsed = parsedate_to_datetime(date) if date else None
    except (TypeError, ValueError, IndexError, OverflowError):
        parsed = None
    # "-0000" (zone unknown) parses naive, which .timestamp() would read in
    # this host's zone.
    if parsed is None or parsed.tzinfo is None:
        return
    ahead = (time.time() if now is None else now) - parsed.timestamp()
    if abs(ahead) > CLOCK_TRUST_UP_TO_S:
        # Not a clock that's drifted: a Date that's wrong, which would only
        # date every push out of the relay's day.
        return
    origin = _relay_origin(url)
    with _relay_clock_lock:
        _relay_clock_ahead[origin] = ahead
        warn = abs(ahead) >= CLOCK_WARN_AFTER_S and origin not in _relay_clock_warned
        if warn:
            _relay_clock_warned.add(origin)
    if warn:
        minutes = round(abs(ahead) / 60)
        if ahead > 0:
            logger.warning("This host's clock is about %d minutes ahead of the Conduit relay's. Conduit dates its "
                           "encrypted notifications by the relay's clock meanwhile; set this host's time "
                           "(turn on NTP) to fix it.", minutes)
        else:
            logger.warning("This host's clock is about %d minutes behind the Conduit relay's; set this host's "
                           "time (turn on NTP). Encrypted notifications more than a day behind can't be opened "
                           "on the phone.", minutes)


def _relay_clock_known(state: dict[str, Any]) -> bool:
    """Whether the pairing's relay has told its time. A refusal for a clock
    ahead is sealed again then, even when this host's clock was set right
    meanwhile: sealed again by it, the push goes through."""
    with _relay_clock_lock:
        return _relay_origin(state.get("relay_url") or "") in _relay_clock_ahead


def _clock_ahead_by(state: dict[str, Any]) -> float | None:
    """How far this host runs ahead of the pairing's relay, when it's enough to correct."""
    with _relay_clock_lock:
        ahead = _relay_clock_ahead.get(_relay_origin(state.get("relay_url") or ""))
    return ahead if ahead is not None and ahead >= CLOCK_CORRECT_AFTER_S else None


def sealing_time(state: dict[str, Any], *, now: float | None = None) -> float:
    """The time a sealed push is dated with: this host's, or the relay's when this host runs ahead."""
    now = time.time() if now is None else now
    ahead = _clock_ahead_by(state)
    return now - ahead if ahead is not None else now


def _start_worker() -> None:
    if _worker_started:
        return
    with _worker_lock:
        _start_worker_locked()


def _start_worker_locked() -> None:
    global _worker_started, _worker
    if _worker_started or _stopped.is_set():
        return
    _worker = threading.Thread(target=_delivery_worker, args=(_generation,), name="conduit-push", daemon=True)
    _worker.start()
    _worker_started = True


def start() -> None:
    """Lets events be queued again after stop() (the plugin was enabled
    again without a fresh import)."""
    _clear_refusal()
    _stopped.clear()
    # Back on the exit list stop() took it off, once (unregister drops every
    # copy). Calls' wait runs inside the drain (_before_exit_drain), so the
    # order of start() calls doesn't matter.
    atexit.unregister(_drain_at_exit)
    atexit.register(_drain_at_exit)


def stop(timeout: float = 1.0) -> None:
    """The plugin is being unloaded: events still queued are dropped, the
    worker exits after the send in progress (its retries end), and later
    enqueue() calls are refused. Waits up to ``timeout`` for the worker."""
    global _worker_started, _worker, _generation
    # Off the exit list: it holds this load's module, and every module it
    # imports, after Hermes drops the plugin to load it again (#1262).
    atexit.unregister(_drain_at_exit)
    with _worker_lock:
        _stopped.set()
        _generation += 1
        # A reload (after pairing again, say) starts unpaused.
        _clear_refusal()
        _keep_alive.close_idle()
        running, _worker, _worker_started = _worker, None, False
        dropped = 0
        unsent = []
        while True:
            try:
                item = _events.get_nowait()
            except queue.Empty:
                break
            _events.task_done()
            dropped += 1
            if item is not None and len(item) >= 6:
                unsent.append(item)
        if running is not None:
            _events.put_nowait(_WAKE)  # wakes the worker; the queue was just emptied
    if dropped:
        logger.info("Conduit dropped %d queued notification(s): the plugin was unloaded", dropped)
    # A scheduled run's copy dropped here never went out.
    for item in unsent:
        if _quietly_watched(item[3]):
            _outcome(cron_push_outcomes.settled, item[3], item[4][0], "failed", "plugin_stopped")
    if running is not None:
        running.join(timeout)
        # The send that was in progress may have handed its connection back.
        _keep_alive.close_idle()


# A delivery that fails on the way (no connection, a timeout, the relay busy
# or failing) is sent again. That's safe: the relay keeps each accepted
# event_id per pairing and answers a repeat as a duplicate, and an event's id
# stays the same from one send to the next (redaction and encryption re-key it
# the same way every time). One thread delivers everything, so the retries of
# one event stop after RETRY_BUDGET seconds instead of holding up the rest:
# the waits for an answer count, so a send is cut to what the budget has left.
RETRY_DELAYS = (1.0, 2.0, 4.0)
RETRY_BUDGET = 30.0
SEND_TIMEOUT = 15.0
MIN_SEND_TIMEOUT = 1.0

# A 401 or 403 is the relay (or something in front of it) refusing this host,
# and the next event would be refused the same way. Notifications are parked
# for the pairing instead: 1 minute after the first refusal, doubling with
# each refusal in a row up to 30 minutes, and events queued meanwhile are
# dropped. The first event after the pause goes out as the probe; an accepted
# one ends it. Each pairing (credential) has its own pause: profiles served
# by one process don't share one, and pairing again isn't held by the old one.
REFUSED_FIRST_S = 60.0
REFUSED_MAX_S = 30 * 60.0
_refusals: dict[str, dict[str, Any]] = {}
_refusal_lock = threading.Lock()


def _paused_until(state: dict[str, Any]) -> float:
    """When this pairing's refusal pause ends (0 when it has none)."""
    with _refusal_lock:
        return _refusals.get(str(state.get("credential")), {}).get("until", 0.0)


def notifications_paused() -> bool:
    """Whether this profile's pairing is in a refusal pause: its events are
    dropped, and nothing should poll the relay for it meanwhile."""
    devices = [(_device.get(), load_state())] if _device.get() is not None else paired_devices()
    now = time.monotonic()
    # Paused only when every device's pairing is: one still taking pushes
    # carries the question (hermes-conduit#2758).
    return bool(devices) and all(state and _paused_until(state) > now for _device_id, state in devices)


def _pause_reason(state: dict[str, Any]) -> str:
    with _refusal_lock:
        blocked = _refusals.get(str(state.get("credential")), {}).get("edge_blocked")
    return ("something in front of the relay is blocking this host, notifications are paused" if blocked
            else "the relay refused this pairing, notifications are paused")


def _clear_refusal(credential: Any = None) -> None:
    """Ends every pause, or only the one held for ``credential``."""
    with _refusal_lock:
        if credential is None:
            _refusals.clear()
        else:
            _refusals.pop(str(credential), None)


# Events a relay from before them refuses (it answers a type it doesn't know
# 400), by the relay capability that says it takes them: such an event goes
# only to a relay whose GET /v1/meta lists it. Relay 0.21+ answers that read
# for the pairing's own credential, and a relay from before answers it 401,
# which counts as taking none. What a pairing's relay takes is held for
# RELAY_TAKES_S, a refused read as long.
CLEAR_CAPABILITY = "notifications-clear"
RELAY_GATED = {"room.invite": "room-invites", "feed.report": "feed-reports",
               "notifications.clear": CLEAR_CAPABILITY}
RELAY_TAKES_S = 60 * 60.0
CLEAR_RECHECK_S = 300.0


class _RelayCapabilities(NamedTuple):
    expires: float
    listed: frozenset[str]
    clear_warned: bool = False


_relay_takes: dict[tuple[str, str], _RelayCapabilities] = {}
_relay_takes_lock = threading.Lock()


def _relay_cache_key(state: dict[str, Any]) -> tuple[str, str]:
    # Held by the credential's digest, never the credential.
    return (str(state.get("relay_url") or "").rstrip("/"),
            hashlib.sha256(str(state.get("credential")).encode()).hexdigest())


def _clear_unavailable(state: dict[str, Any], now: float, reason: str) -> None:
    # A rollback can invalidate a positive meta answer. Don't pause other
    # pushes or replay old clears later: they could erase a newer reply.
    key = _relay_cache_key(state)
    with _relay_takes_lock:
        held = _relay_takes.get(key)
        if held is None or held.clear_warned:
            return
        _relay_takes[key] = _RelayCapabilities(min(held.expires, now + CLEAR_RECHECK_S),
                                              held.listed - {CLEAR_CAPABILITY}, True)
    logger.warning("Conduit notifications.clear unavailable (%s): remote push alerts may remain; "
                   "check relay 0.35+ and notifications-clear support. Will recheck on a later clear "
                   "in at most five minutes of continued use. Desktop clear history is independent.", reason)


def relay_takes(state: dict[str, Any], capability: str, *, timeout: float = SEND_TIMEOUT,
                clock: Callable[[], float] = time.monotonic) -> bool:
    """Whether this pairing's relay lists ``capability``. A read that fails on
    the way (no connection, 408, 429, the relay failing) raises, as a send
    does, so the delivery loop tries it again; nothing about the read pauses
    or marks the pairing."""
    key = _relay_cache_key(state)
    relay_url = key[0]
    now = clock()
    with _relay_takes_lock:
        held = _relay_takes.get(key)
    if held is not None and now < held.expires:
        return capability in held.listed
    try:
        meta = request_json(f"{relay_url}/v1/meta", method="GET", credential=state["credential"], timeout=timeout)
        listed = meta.get("capabilities") if isinstance(meta, dict) else None
        takes = frozenset(item for item in listed if isinstance(item, str)) if isinstance(listed, list) else frozenset()
    except RelayRejected as error:
        if _worth_retrying(error):
            raise
        takes = frozenset()
    except ValueError:  # an answer that isn't JSON says nothing it takes
        takes = frozenset()
    with _relay_takes_lock:
        # A concurrent lookup (e.g. ring settlement) can finish after a
        # clear POST disproved its listing. Keep the winner's fresh answer.
        current = _relay_takes.get(key)
        if current is not None and current is not held and clock() < current.expires:
            return capability in current.listed
        _relay_takes[key] = _RelayCapabilities(now + RELAY_TAKES_S, takes)
    return capability in takes


def _delivery_worker(generation: int = 0) -> None:
    while generation == _generation:
        item = _events.get()
        try:
            if item is None or len(item) < 6:  # stop()'s wake-up
                continue
            if generation != _generation:
                # Queued for the worker started after a stop(): hand it back.
                _requeue(item)
                continue
            _, _, context, event, pairing, accepted = item[:6]
            queued = item[6] if len(item) > 6 else None
            context.run(lambda: _deliver(event, pairing=pairing, generation=accepted, queued=queued))
        except Exception as error:  # the worker thread must outlive any one event
            logger.warning("Conduit notification delivery failed for %s: %s",
                           _log_tag(item[3]) if item and len(item) >= 6 else "event", error)
        finally:
            _events.task_done()


# How long the process's exit waits for queued notifications to go out. A cron
# job's worker process exits right after its turn, and the delivery thread
# dies with it (#388).
EXIT_DRAIN_S = 3.0


# Waits that run at exit before the drain, so what they queue still goes out
# (calls' wait queues a call's fallback push, #388). Kept here rather than as
# atexit entries of their own, so the order doesn't hang on which module
# registered last (notifier 1272).
_before_exit_drain: list[Callable[[], None]] = []


def run_before_exit_drain(wait: Callable[[], None]) -> None:
    """Runs ``wait`` at exit before the drain, once however often it's asked."""
    if wait not in _before_exit_drain:
        _before_exit_drain.append(wait)


def stop_running_before_exit_drain(wait: Callable[[], None]) -> None:
    if wait in _before_exit_drain:
        _before_exit_drain.remove(wait)


def _drain_at_exit() -> None:
    """At interpreter exit: runs the waits that go first, then waits up to
    EXIT_DRAIN_S for the queue to empty and the send in progress to end.
    Daemon threads still run while atexit does."""
    for wait in list(_before_exit_drain):
        try:
            wait()
        except Exception:  # noqa: BLE001 - one wait failing leaves the drain to run
            logger.exception("Conduit's wait before the exit drain failed")
    with _worker_lock:
        if _stopped.is_set() or not _worker_started:
            return
    deadline = time.monotonic() + EXIT_DRAIN_S
    with _events.all_tasks_done:
        while _events.unfinished_tasks:
            left = deadline - time.monotonic()
            if left <= 0:
                logger.info("Conduit left %d notification(s) unsent at exit", _events.unfinished_tasks)
                break
            _events.all_tasks_done.wait(left)
    # A scheduled run's push still unsent may or may not go out now.
    try:
        cron_push_outcomes.unfinished_at_exit()
    except Exception:  # noqa: BLE001
        logger.debug("Conduit could not record unfinished scheduled pushes", exc_info=True)


atexit.register(_drain_at_exit)


def _requeue(item: Any) -> None:
    try:
        _events.put_nowait(item)
    except queue.Full:
        logger.warning("Conduit notification queue is full; dropping %s", _log_tag(item[3]))


def _pause(seconds: float) -> None:
    # A stop() ends the wait (and _deliver then gives up).
    _stopped.wait(seconds)


def _deliver(event: dict[str, Any], *, sleep: Callable[[float], None] = _pause,
             clock: Callable[[], float] = time.monotonic, pairing: tuple[str, str, str] | None = None,
             generation: int | None = None, queued: float | None = None) -> bool:
    """Sends ``event``, with retries. ``pairing`` and ``generation`` are the
    pairing and the plugin load that accepted it (enqueue): every attempt
    checks both again, so what one pairing accepted never reaches a device
    paired since, and a load that was stopped never retries into the next
    one (notifier issue 834). ``queued`` is when enqueue took it (the
    monotonic clock), so its log lines say how long it waited.

    Every line names the event by ``_log_tag``: its type and a short digest
    of its id, the same on each line for one event, never its content."""
    started = clock()
    generation = _generation if generation is None else generation
    tag = _log_tag(event)
    tries = 0
    # A scheduled run's push says how each device's copy ended (cron_push_outcomes).
    # An attempt that timed out may have reached the relay, so a later failure
    # doesn't make it a sure one.
    watched = _quietly_watched(event)
    ambiguous = False

    def end(outcome: str, reason: str) -> None:
        if watched:
            if outcome == "failed" and ambiguous:
                outcome, reason = "uncertain", "timed_out"
            _outcome(cron_push_outcomes.settled, event, (pairing or ("",))[0], outcome, reason)

    def relay_not_ready() -> bool:
        end("failed", "relay_not_ready")
        return False

    for delay in (*RETRY_DELAYS, None):
        # The generation too: start() may have cleared the flag meanwhile.
        if _stopped.is_set() or generation != _generation:
            logger.info("Conduit notification dropped for %s: the plugin was unloaded", tag)
            end("failed", "plugin_stopped")
            return False
        state = load_state()
        if not state:
            logger.warning("Conduit notification dropped for %s: this profile is no longer paired", tag)
            end("failed", "unpaired")
            return False
        if pairing is None:
            pairing = _pairing_of(state)  # a direct call: the pairing of its first attempt
        elif _pairing_of(state) != pairing:
            logger.info("Conduit notification dropped for %s: this profile was paired again since it was queued",
                        tag)
            end("failed", "paired_again")
            return False
        paused_until, now = _paused_until(state), clock()
        if now < paused_until:
            logger.info("Conduit notification dropped for %s: %s for %d more seconds",
                        tag, _pause_reason(state), paused_until - now)
            end("failed", "paused_after_refusal")
            return False
        try:
            timeout = max(MIN_SEND_TIMEOUT, min(SEND_TIMEOUT, started + RETRY_BUDGET - now))
            # A capability read that fails is a try too: the trace counts
            # every round trip to the relay.
            tries += 1
            gate = RELAY_GATED.get(str(event.get("type")))
            if gate and not relay_takes(state, gate, timeout=timeout, clock=clock):
                if gate == CLEAR_CAPABILITY:
                    _clear_unavailable(state, clock(), "capability not advertised")
                else:
                    logger.info("Conduit notification for %s not sent: the relay doesn't take it yet", tag)
                return relay_not_ready()
            try:
                answer = _send(event, state, timeout=timeout)
            except RelayRejected as rejection:
                if (gate == CLEAR_CAPABILITY and rejection.from_relay and rejection.status == 400
                        and rejection.detail == "invalid_event_type"):
                    _clear_unavailable(state, clock(), rejection.detail)
                    return relay_not_ready()
                raise
        except Exception as error:
            ambiguous = ambiguous or _maybe_arrived(error)
            if delay is not None and _worth_retrying(error) and clock() - started + delay <= RETRY_BUDGET:
                logger.info("Conduit notification delivery for %s will be retried (try %d): %s", tag, tries, error)
                sleep(delay)
                continue
            logger.warning("Conduit notification delivery failed for %s after %d tries (%s): %s",
                           tag, tries, _timing(queued, started, clock()), error)
            _note_push(False, error)
            end("failed", push_outcome_reason(error))
            if isinstance(error, RelayRejected) and error.status in (401, 403):
                _refused(state, error, clock(), generation)
            return False
        record_relay_accepted(state)
        _note_push(True)
        _log_accepted(tag, answer, tries, _timing(queued, started, clock()))
        declined = (isinstance(answer, dict) and answer.get("delivered") is False and not answer.get("duplicate"))
        # A duplicate after a timeout is the timed-out try's: the relay took
        # it then, but this answer doesn't say whether it pushed or declined.
        repeat = isinstance(answer, dict) and bool(answer.get("duplicate")) and ambiguous
        end("muted" if declined else "uncertain" if repeat else "delivered",
            (_relay_word(answer.get("reason")) or "device_preferences") if declined else "timed_out" if repeat else "")
        return True
    return False  # not reached: the last attempt has no delay


def _log_tag(event: dict[str, Any]) -> str:
    """How log lines name one event: its type and the first 10 hex of a
    digest of its id. The id itself can be an unkeyed digest of hook data
    (an approval's command), so it isn't logged; the digest still matches
    every line of one event, retries and the relay's answer included."""
    kind = str(event.get("type") or "event")
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        return kind
    return f"{kind} #{hashlib.sha256(event_id.encode()).hexdigest()[:10]}"


def _timing(queued: float | None, started: float, now: float) -> str:
    """Where a notification's time went: queued before the first try, then
    sending (retries and their waits included)."""
    sending = f"{max(0.0, now - started):.1f}s sending"
    if queued is None:
        return sending
    return f"{max(0.0, started - queued):.1f}s queued, {sending}"


def _log_accepted(tag: str, answer: Any, tries: int, timing: str) -> None:
    """One line for each event the relay took, with what it did with it,
    so a notification that never reached the phone can be traced: the
    relay pushed it, saw a duplicate, or chose not to push (the phone's
    delivery preferences). Never content."""
    try:
        answer = answer if isinstance(answer, dict) else {}
        if answer.get("duplicate"):
            logger.info("Conduit relay took %s as a duplicate, no new push (try %d, %s)", tag, tries, timing)
        elif answer.get("delivered") is False and not tag.startswith("plugin.hello"):
            reason = str(answer.get("reason") or "the phone's delivery preferences")[:80]
            logger.warning("Conduit relay took %s but did not push it: %s (try %d, %s)", tag, reason, tries, timing)
        elif "delivered" in answer:
            logger.info("Conduit relay took %s (delivered=%s, try %d, %s)", tag, answer.get("delivered"), tries, timing)
        else:
            logger.info("Conduit relay took %s (try %d, %s)", tag, tries, timing)
    except Exception:  # noqa: BLE001
        logger.debug("Conduit could not log an accepted push", exc_info=True)


def _note_push(ok: bool, error: Exception | None = None) -> None:
    """For the dashboard's Conduit card (link_status.py); never fails a delivery."""
    try:
        link_status.push_result(get_hermes_home(), ok, "" if ok else push_failure_reason(error))
    except Exception:  # noqa: BLE001
        logger.debug("Conduit could not record the last push for the dashboard", exc_info=True)


def push_failure_reason(error: Exception | None) -> str:
    """A short, host-free reason for the card: never the error's own text,
    which can carry URLs and addresses."""
    if isinstance(error, RelayRejected):
        if error.status == 401 and error.from_relay:
            return "The relay no longer knows this host. Pair Conduit again."
        if error.edge_blocked:
            return "Something in front of the relay is blocking this host (403)."
        if error.status == 400 and error.detail == CLOCK_AHEAD:
            return "This host's clock is ahead of the relay's. Set its time (turn on NTP)."
        return f"The relay answered {error.status}."
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, ssl.SSLCertVerificationError):
        return "The relay's certificate didn't verify."
    if isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError, socket.timeout)):
        return "Couldn't reach the relay."
    return "The delivery failed."


def push_outcome_reason(error: Exception | None) -> str:
    """A scheduled push's failure as a word (cron_push_outcomes): never the
    error's own text."""
    if isinstance(error, RelayRejected):
        if error.status == 401 and error.from_relay:
            return "relay_forgot_host"
        if error.edge_blocked:
            return "blocked_before_relay"
        if error.status == 400 and error.detail == CLOCK_AHEAD:
            return "clock_ahead"
        word = _relay_word(error.reason) or _relay_word(error.detail)
        return f"relay_refused:{error.status}" + (f":{word}" if word and word != "request_rejected" else "")
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, ssl.SSLCertVerificationError):
        return "certificate"
    if isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError, socket.timeout)):
        return "unreachable"
    return "error"


def _maybe_arrived(error: Exception) -> bool:
    """Whether the relay may have taken the request before this failure: it
    timed out or the connection dropped after it went out. A refusal, or no
    connection at all, is a sure no."""
    if isinstance(error, urllib.error.URLError) and not isinstance(error, urllib.error.HTTPError):
        error = error.reason if isinstance(error.reason, Exception) else error
    return isinstance(error, (TimeoutError, socket.timeout, ConnectionResetError, ConnectionAbortedError))


def _worth_retrying(error: Exception) -> bool:
    if isinstance(error, RelayRejected):
        # 408/429 and the relay failing; any other answer would be the same.
        return error.status in (408, 429) or 500 <= error.status <= 599
    if isinstance(error, urllib.error.URLError):
        # No connection, DNS, a reset: worth another go. A certificate the
        # relay's name doesn't match won't fix itself in seconds.
        return not isinstance(error.reason, ssl.SSLCertVerificationError)
    return isinstance(error, (TimeoutError, ConnectionError))


def _refused(state: dict[str, Any], error: RelayRejected, now: float, generation: int) -> None:
    with _refusal_lock:
        # A refusal in flight across a stop() mustn't pause the reload.
        if generation != _generation:
            return
        previous = _refusals.get(str(state.get("credential")), {}).get("paused_for")
        paused_for = min(previous * 2, REFUSED_MAX_S) if previous else REFUSED_FIRST_S
        _refusals[str(state.get("credential"))] = {"paused_for": paused_for, "until": now + paused_for,
                                                   "edge_blocked": error.edge_blocked}
    logger.warning("Conduit notifications paused for %d minute(s): %s", paused_for // 60,
                   "something in front of the relay is blocking this host (an empty 403)" if error.edge_blocked
                   else f"the relay answered {error.status}")
    record_relay_refusal(state, error)


def record_relay_refusal(sent_with: dict[str, Any], error: RelayRejected) -> None:
    """What `status` (and Conduit) should say about a refusal: a 401 means the
    relay no longer knows this gateway, a bare 403 that this host is blocked
    in front of the relay. A relay's own 403 is neither."""
    # The newest answer stands: one kind of refusal replaces the other. A 401
    # without the relay's JSON came from in front of it: it says nothing
    # about the pairing.
    if error.status == 401 and error.from_relay:
        _mark_relay_rejected(sent_with, True, replaces="relay_blocked_at")
        try:
            move_main_off_refused(sent_with)
        except (OSError, ValueError) as move_error:
            logger.warning("Conduit could not move calls off a pairing the relay refused: %s", move_error)
    elif error.edge_blocked:
        _mark_relay_rejected(sent_with, True, field="relay_blocked_at", replaces="relay_rejected_at")


# The profile's privacy choice: it stays with the main pairing whichever
# device holds it (dashboard/api/pairing.py make_main_device).
_PROFILE_PRIVACY = ("redact_content", "redact_key")


def move_main_off_refused(sent_with: dict[str, Any]) -> dict[str, Any] | None:
    """The relay answered the main pairing 401: it no longer knows that
    gateway (the iPhone registered a new installation, which retires the old
    one, or it removed this host). Calls, Lock Screen progress and the phone's
    tools move to the first device paired after it that the relay hasn't
    refused, as Ring calls here would; the refused pairing stays among the
    others, marked, so Conduit lists it to remove or pair again and a relay
    restored from a backup still reaches it. Returns the new main pairing, or
    None when ``sent_with`` isn't the main pairing (any more) or no other
    device can take it."""
    main_path = main_state_path()
    with state_file_lock(main_path):
        main = _read_pairing(main_path)
        if not main or any(main.get(name) != sent_with.get(name)
                           for name in ("credential", "installation_id", "gateway_id")):
            return None
        old_key = installation_key(main.get("installation_id"))
        if old_key is None:
            return None
        for key, _listed in other_devices(main):
            other_path = device_state_path(key)
            old_path = device_state_path(old_key)
            with state_file_lock(other_path), state_file_lock(old_path):
                other = _read_pairing(other_path)
                if (not other or installation_key(other.get("installation_id")) != key
                        or other.get("relay_rejected_at") or other.get("relay_blocked_at")):
                    continue
                now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                privacy = {name: main[name] for name in _PROFILE_PRIVACY if main.get(name)}
                demoted = {name: value for name, value in main.items()
                           if name not in _PROFILE_PRIVACY and name != "main_moved"}
                demoted.setdefault("relay_rejected_at", now)
                promoted = {name: value for name, value in other.items() if name not in _PROFILE_PRIVACY}
                promoted.update(privacy)
                # What `status` says about the move: when, and from which device.
                promoted["main_moved"] = {"at": now, "from_installation_id": old_key,
                                          "from_device_name": main.get("device_name")}
                _write_state(demoted, old_path)
                _write_state(promoted, main_path)
                other_path.unlink(missing_ok=True)
            logger.warning("Conduit calls now ring %s: the relay no longer knows the main pairing (%s), "
                           "so it moved to the next paired device",
                           _device_label(promoted, key), _device_label(main, old_key))
            return promoted
    return None


def _device_label(state: dict[str, Any], key: str) -> str:
    name = state.get("device_name")
    return f"{name} ({key[:8]})" if isinstance(name, str) and name else f"device {key[:8]}"


def record_relay_accepted(sent_with: dict[str, Any]) -> None:
    """The relay took a request with this pairing: its notification pause
    ends, and neither mark holds."""
    _clear_refusal(sent_with.get("credential"))
    for field in ("relay_rejected_at", "relay_blocked_at"):
        if sent_with.get(field):
            _mark_relay_rejected(sent_with, False, field=field)


def _mark_relay_rejected(sent_with: dict[str, Any], rejected: bool, *, field: str = "relay_rejected_at",
                         replaces: str | None = None) -> None:
    """Records that the relay refused this pairing's credential (401), or that
    it accepts it again. A 401 means the relay no longer knows the gateway:
    the phone removed it, or the relay lost its data. The pairing is kept
    (it holds the redaction key, and the relay may be restored), but
    `status` tells the user to pair again. ``field`` "relay_blocked_at" marks
    a bare 403 from in front of the relay the same way, which `status` says
    pairing again won't fix; ``replaces`` names the other mark, dropped in
    the same write. Only the pairing that was used is marked: one replaced or
    removed meanwhile is left alone."""

    def mark(current: dict[str, Any]) -> bool:
        if any(current.get(name) != sent_with.get(name) for name in ("credential", "installation_id", "gateway_id")):
            return False
        if rejected:
            replaced = replaces is not None and current.pop(replaces, None) is not None
            if current.get(field):
                return replaced
            current[field] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return True
        return current.pop(field, None) is not None

    try:
        update_state(mark)
    except OSError as error:
        logger.warning("Conduit could not record the relay's answer for this pairing: %s", error)
