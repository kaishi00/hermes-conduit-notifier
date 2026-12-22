"""Memory and Personality: what this host's Hermes remembers, and the profile's
SOUL.md.

Memory: Gemini Live can see what this host's Hermes remembers without Conduit
knowing the backend: the built-in MEMORY.md / USER.md snapshot plus whatever
external provider `memory.provider` names (Honcho, Mem0, …). Read-only.

Personality: the profile's SOUL.md as Hermes loads it, so voice keeps the
agent's personality. Read-only.
"""

from __future__ import annotations

import asyncio
import atexit
import contextvars
import importlib.util
import inspect
import os
import re
import sys
import threading
import time
import types
import weakref
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core

logger = core.logger
router = core.router


# --- Memory -----------------------------------------------------------------
#
# Read-only view of the host's memory for Gemini Live: never sync_turn, never
# a write. The built-in store is read fresh per request (it is a couple of
# small files); an external provider is initialized once per profile and kept,
# since initializing one can open network clients.

MEMORY_CONTEXT_MAX_CHARS = 8000
# Inspect a bounded prefix even if a provider or builtin store returns much
# more text. The last line of a truncated prefix is never used as a fact.
MEMORY_CONTEXT_INPUT_MAX_CHARS = 64_000
MEMORY_RECALL_MAX_CHARS = 4000
MEMORY_MAX_QUERY_CHARS = 500
# A voice turn recalls at most once; cap a looping client well above that.
MEMORY_RECALL_LIMIT = 30
MEMORY_RECALL_WINDOW_S = 60.0
# The context route starts the provider and reads files: generous, but bounded.
MEMORY_CONTEXT_LIMIT = 30
MEMORY_CONTEXT_WINDOW_S = 60.0
# Budget for one request, provider start included. Each provider call runs on
# its own thread, so a hung call is abandoned rather than holding a worker.
MEMORY_TIMEOUT_S = 10.0
# Optional voice reads share the same provider/limits, but stop waiting much
# sooner. Byte limits apply to the entire returned block, never its prefix.
MEMORY_VOICE_RECALL_MAX_UTF8_BYTES = 4000
MEMORY_VOICE_RECALL_TIMEOUT_MS = 750
MEMORY_VOICE_RECALL_MIN_TIMEOUT_MS = 100
MEMORY_VOICE_RECALL_MAX_TIMEOUT_MS = 2000
MEMORY_VOICE_RECALL_TIMEOUT_SETTING = "voice_recall_timeout_ms"
# A late result is kept briefly for the next turn of the same call. The
# client's failure cooldown is 10 s, so the window must comfortably exceed it.
MEMORY_VOICE_RECALL_LATE_CACHE_TTL_S = 60.0
MEMORY_VOICE_RECALL_LATE_CACHE_MAX_CALLS = 32
MEMORY_VOICE_HTTP_GRACE_S = 0.05
_RECALL_OPTION_MISSING = object()
# A call waits on its context; a provider's voice facts get a share of it,
# then the built-in notes go alone.
MEMORY_VOICE_CONTEXT_TIMEOUT_S = 3.0
MEMORY_WORKERS = 8
# Requests one profile may have running or queued at once, so a slow backend
# can't fill the shared pool for every profile.
MEMORY_MAX_IN_FLIGHT = 2
# How long provider shutdown may take when the process exits.
MEMORY_SHUTDOWN_TIMEOUT_S = 5.0
MEMORY_MAX_BODY_BYTES = 16 * 1024
# A stable session, so providers that key recall state per session reuse it.
MEMORY_SESSION_ID = "conduit-voice"
MEMORY_PLATFORM = "conduit_voice"
# An unavailable or failed provider is retried after this long, so fixing its
# credentials doesn't need a dashboard restart.
MEMORY_PROVIDER_RETRY_S = 60.0
# Same defaults Hermes' agent_init uses for the built-in store.
_BUILTIN_MEMORY_CHAR_LIMIT = 2200
_BUILTIN_USER_CHAR_LIMIT = 1375
_MEMORY_FAILURE = "The memory provider failed; the Hermes log has the details"

_MISSING_MEMORY_MODULES = frozenset({
    "hermes_cli", "hermes_cli.config", "hermes_constants",
    "tools", "tools.memory_tool", "tools.memory_tool_store",
    "agent", "agent.memory_provider", "plugins", "plugins.memory",
})


def _is_missing_memory_modules(exc: ImportError) -> bool:
    # A Hermes without the memory modules, or an older one whose modules lack
    # a name this imports (ImportError.name is then that module). A broken
    # import deeper inside Hermes is a real failure.
    return exc.name in _MISSING_MEMORY_MODULES


def _clip_block(value: Any, limit: int) -> str:
    """Like _clip, but keeps line structure: memory blocks are formatted text."""
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _complete_memory_lines(blocks: tuple[str, ...], limit: int) -> str:
    """Pack complete voice facts first, then builtin notes, without cutting a negation.

    Voice providers opt in to supplying display-ready data. Oversized lines are
    omitted rather than sliced; old providers keep the original snapshot path.
    """
    picked: list[str] = []
    used = 0
    for block in blocks:
        view = block[:MEMORY_CONTEXT_INPUT_MAX_CHARS]
        if len(block) > len(view):
            # A qualifier may be beyond the inspected prefix. Keep only lines
            # whose terminating newline was included, never its partial tail.
            end = view.rfind("\n")
            view = view[:end] if end >= 0 else ""
        lines: list[str] = []
        block_chars = 0
        separator = 2 if picked else 0
        for line in view.strip().splitlines():
            added = len(line) + bool(lines)
            if used + separator + block_chars + added <= limit:
                lines.append(line)
                block_chars += added
        text = "\n".join(lines).strip()
        if text:
            picked.append(text)
            used += separator + len(text)
    return "\n\n".join(picked)


def _provider_voice_context(entry: Any, deadline: float) -> Optional[str]:
    """A provider's own voice facts (``voice_prompt_block()``), or None.

    Optional and not part of Hermes' provider interface (Nyx 7.24.1 has it).
    Never a generic tool prompt. A failure, wrong type or slow answer falls back
    to the built-in snapshot, so the method can't cost a call its notes.
    """
    # Inspect without invoking __getattr__ or a property on legacy providers.
    capability = inspect.getattr_static(entry.provider, "voice_prompt_block", None)
    if not (callable(capability) or isinstance(capability, (classmethod, staticmethod))):
        return None

    def read() -> str:
        block = entry.provider.voice_prompt_block()
        if not isinstance(block, str):
            raise TypeError("voice_prompt_block must return text")
        return block.strip()

    try:
        # A provider slower than this budget may still be healthy: the call's
        # recall then waits its turn rather than being refused as hung.
        return entry.call(read, min(deadline, time.monotonic() + MEMORY_VOICE_CONTEXT_TIMEOUT_S), "context",
                          mark_stuck=False)
    except Exception:  # noqa: BLE001 — backend text can carry private hosts or credentials
        logger.warning("Memory provider %r voice context for Conduit failed; using built-in memory",
                       entry.name, exc_info=_watch_read_allowed.get() is None)
        return None


def _hermes_memory_config() -> Dict[str, Any]:
    """The active profile's Hermes config (profile-scoped by _run_scoped)."""
    from hermes_cli.config import load_config

    config = load_config()
    return config if isinstance(config, dict) else {}


def _int_or(value: Any, default: int) -> int:
    try:
        return max(int(value), 0)
    except (TypeError, ValueError, OverflowError):
        return default


_voice_recall_setting_warnings: set = set()
_voice_recall_setting_lock = threading.Lock()


def _voice_recall_default_timeout_ms(config: Dict[str, Any]) -> int:
    """The profile's configured voice recall deadline: 100-2000 ms, default 750.

    Read from ``plugins.entries.conduit_push.settings.voice_recall_timeout_ms``
    (where Hermes keeps a plugin's settings). An unreadable or out-of-range
    value keeps the default and is logged once.
    """
    section: Any = config
    for name in ("plugins", "entries", "conduit_push", "settings"):
        if not isinstance(section, dict) or name not in section:
            return MEMORY_VOICE_RECALL_TIMEOUT_MS
        section = section[name]
    if not isinstance(section, dict) or MEMORY_VOICE_RECALL_TIMEOUT_SETTING not in section:
        return MEMORY_VOICE_RECALL_TIMEOUT_MS
    value = section[MEMORY_VOICE_RECALL_TIMEOUT_SETTING]
    if type(value) is int and MEMORY_VOICE_RECALL_MIN_TIMEOUT_MS <= value <= MEMORY_VOICE_RECALL_MAX_TIMEOUT_MS:
        return value
    warning_key = repr(value)
    with _voice_recall_setting_lock:
        if warning_key not in _voice_recall_setting_warnings:
            _voice_recall_setting_warnings.add(warning_key)
            logger.warning(
                "conduit_push: voice_recall_timeout_ms is %r, not an integer from %d to %d; "
                "using %d ms for voice memory recall",
                value, MEMORY_VOICE_RECALL_MIN_TIMEOUT_MS, MEMORY_VOICE_RECALL_MAX_TIMEOUT_MS,
                MEMORY_VOICE_RECALL_TIMEOUT_MS)
    return MEMORY_VOICE_RECALL_TIMEOUT_MS


_voice_recall_coord_module: Any = None


def _voice_recall_coord() -> Any:
    """voice_recall_coord.py in the plugin's folder, loaded once."""
    global _voice_recall_coord_module
    with core._calls_store_lock:
        if _voice_recall_coord_module is None:
            path = os.path.join(core._plugin_root(), "voice_recall_coord.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_voice_recall_coord", path)
            if spec is None or spec.loader is None:
                raise core.TokenError(501, "This plugin install is missing voice_recall_coord.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _voice_recall_coord_module = module
        return _voice_recall_coord_module


def _start_voice_recall_marker(key: str) -> Any:
    """Mark a voice provider call running for the profile home ``key``; None is a no-op."""
    try:
        return _voice_recall_coord().begin(key)
    except Exception:  # noqa: BLE001 — coordination is best-effort
        logger.debug("Memory voice recall coordination unavailable", exc_info=True)
        return None


def _end_voice_recall_marker(marker: Any) -> None:
    if marker is None:
        return
    try:
        _voice_recall_coord().end(marker)
    except Exception:  # noqa: BLE001
        logger.debug("Memory voice recall coordination cleanup failed", exc_info=True)


class _VoiceRecallLateCache:
    """Completed provider results that arrived after their request gave up.

    One entry per call (keyed by profile, provider and call id), consumed by
    the next bounded recall of the same call, within the TTL. The text is
    kept whole; the consuming request's byte budget decides whether it fits.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 ttl: float = MEMORY_VOICE_RECALL_LATE_CACHE_TTL_S,
                 max_calls: int = MEMORY_VOICE_RECALL_LATE_CACHE_MAX_CALLS) -> None:
        self.clock = clock
        self.ttl = ttl
        self.max_calls = max_calls
        self._lock = threading.Lock()
        self._entries: Dict[tuple, tuple[str, float]] = {}

    @staticmethod
    def _valid_text(text: Any) -> Optional[str]:
        if not isinstance(text, str) or not text.strip():
            return None
        if len(text) > MEMORY_VOICE_RECALL_MAX_UTF8_BYTES or len(text.encode("utf-8")) > MEMORY_VOICE_RECALL_MAX_UTF8_BYTES:
            return None
        return text

    def _prune(self, now: float) -> None:
        for entry_key in [k for k, v in self._entries.items() if now - v[1] > self.ttl]:
            del self._entries[entry_key]
        while len(self._entries) > self.max_calls:
            del self._entries[next(iter(self._entries))]

    def store(self, key: tuple, text: Any) -> bool:
        valid = self._valid_text(text)
        if valid is None:
            return False
        now = self.clock()
        with self._lock:
            self._prune(now)
            self._entries.pop(key, None)
            self._entries[key] = (valid, now)
        return True

    def take(self, key: tuple, max_utf8_bytes: int) -> Optional[str]:
        now = self.clock()
        with self._lock:
            self._prune(now)
            entry = self._entries.pop(key, None)
        if entry is None:
            return None
        text = entry[0]
        if len(text) > max_utf8_bytes or len(text.encode("utf-8")) > max_utf8_bytes:
            return None
        return text


_voice_recall_late_cache = _VoiceRecallLateCache()


def _hermes_builtin_memory(config: Dict[str, Any]) -> str:
    """MEMORY.md + USER.md exactly as Hermes renders them into its system prompt."""
    from tools.memory_tool import (
        MemoryStore, get_builtin_memory_config, get_builtin_memory_store_flags, get_memory_dir)

    section = get_builtin_memory_config(config)
    section = section if isinstance(section, dict) else {}
    memory_on, user_on = get_builtin_memory_store_flags(config)
    # load_from_disk creates the memories dir; nothing stored means nothing to read.
    if not (memory_on or user_on) or not get_memory_dir().is_dir():
        return ""
    store = MemoryStore(
        _int_or(section.get("memory_char_limit"), _BUILTIN_MEMORY_CHAR_LIMIT),
        _int_or(section.get("user_char_limit"), _BUILTIN_USER_CHAR_LIMIT),
        memory_enabled=memory_on,
        user_profile_enabled=user_on,
    )
    store.load_from_disk()
    blocks = [store.format_for_system_prompt(kind) for on, kind in ((memory_on, "memory"), (user_on, "user")) if on]
    return "\n\n".join(b for b in blocks if b)


def _configured_memory_provider(config: Dict[str, Any]) -> Optional[str]:
    """The external provider ``memory.provider`` names, or None for the built-in store."""
    section = config.get("memory") if isinstance(config, dict) else None
    name = str((section or {}).get("provider") or "").strip() if isinstance(section, dict) else ""
    if not name:
        return None
    try:
        from agent.memory_provider import is_core_memory_provider
    except ImportError as exc:
        if not _is_missing_memory_modules(exc):
            raise
        return None  # a Hermes without external providers
    return None if is_core_memory_provider(name) else name


def _hermes_load_memory_provider(name: str) -> Any:
    from plugins.memory import load_memory_provider

    return load_memory_provider(name)


def _memory_provider_init_kwargs() -> Dict[str, Any]:
    """What agent_init's _memory_provider_init_kwargs gives a provider, minus the agent."""
    from hermes_constants import get_hermes_home

    kwargs: Dict[str, Any] = {
        "platform": MEMORY_PLATFORM,
        "hermes_home": str(get_hermes_home()),
        # Some providers skip recall as well as writes outside "primary". The
        # recall provider never writes (no sync_turn, no memory tool), so it is
        # safe there; a call's end needs it to write the call to memory.
        "agent_context": "primary",
    }
    try:
        from hermes_cli.profiles import get_active_profile_name

        kwargs["agent_identity"] = get_active_profile_name()
        kwargs["agent_workspace"] = "hermes"
    except Exception:  # noqa: BLE001 — identity is optional scoping
        logger.debug("Could not name the active profile for the memory provider", exc_info=True)
    return kwargs


def _start_memory_provider(name: str) -> Any:
    """A loaded, available, initialized provider, or None. Never raises."""
    try:
        provider = _hermes_load_memory_provider(name)
        if provider is None:
            logger.info("Memory provider %r for Conduit voice is not installed", name)
            return None
        if not provider.is_available():
            logger.info("Memory provider %r for Conduit voice is not available", name)
            return None
        provider.initialize(session_id=MEMORY_SESSION_ID, **_memory_provider_init_kwargs())
        return provider
    except Exception:  # noqa: BLE001 — a provider must never break the route
        logger.warning("Memory provider %r failed to start for Conduit voice", name, exc_info=_watch_read_allowed.get() is None)
        return None


def _memory_cache_key(profile: Optional[str]) -> str:
    """The provider cache key: the profile's resolved Hermes home, exactly.

    Runs inside _run_scoped. Unlike _limiter_key it doesn't fold case, so on a
    case-sensitive host two profiles never share a provider.
    """
    try:
        from hermes_constants import get_hermes_home

        return str(get_hermes_home().resolve())
    except ImportError as exc:
        if not _is_missing_memory_modules(exc):
            raise
    name = (profile or "").strip()
    return "" if name.lower() in ("", "current") else name


_MEMORY_BUSY = "The memory provider is not responding; try again shortly"


# Optional for Watch v1 only. The provider thread inherits this context:
# a read queued on call_lock must check *after* acquiring it, immediately
# before dispatching any private query, not just when joining the queue.
_watch_read_allowed: contextvars.ContextVar[Optional[Callable[[], bool]]] = contextvars.ContextVar(
    "conduit_watch_memory_read_allowed", default=None)


class _ProviderEntry:
    """One profile's provider. Every call into it (initialize, prefetch,
    shutdown) holds ``call_lock``, so they run one at a time, and runs on its
    own thread with a deadline, so a hung call is abandoned, not waited on."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.provider: Any = None
        self.started = False
        self.started_at = 0.0
        self.call_lock = threading.Lock()
        self._state = threading.Lock()
        self._running = False
        self.stuck = False  # a call outlived its deadline and still holds call_lock

    def call(self, fn: Callable[[], Any], deadline: float, what: str, mark_stuck: bool = True,
             log_timeout: bool = True,
             late: Optional[Callable[[Any, Optional[BaseException]], None]] = None) -> Any:
        """``mark_stuck=False`` gives up waiting without calling the provider
        hung: a short budget lapsing isn't the provider failing.

        ``late`` is called from the worker when the caller has already given
        up but the provider call still finishes, with its value or error. It
        runs before the provider lock is released, so the next request sees
        anything it saved.
        """
        if self.stuck:
            raise core.TokenError(503, _MEMORY_BUSY)
        if not self.call_lock.acquire(timeout=max(deadline - time.monotonic(), 0.0)):
            raise core.TokenError(503 if self.stuck else 504, _MEMORY_BUSY if self.stuck else f"Memory {what} timed out")
        box: Dict[str, Any] = {}
        done = threading.Event()
        # The profile scope lives in contextvars; the call thread must see it.
        ctx = contextvars.copy_context()
        abandon_lock = threading.Lock()
        abandoned = [False]
        late_payload: list = []

        def run() -> None:
            try:
                allowed = ctx.get(_watch_read_allowed)
                if allowed is not None and what in ("start", "context", "recall") and not allowed():
                    raise core.TokenError(403, "Watch memory permission ended")
                box["value"] = ctx.run(fn)
            except BaseException as exc:  # noqa: BLE001 — re-raised on the caller's thread
                box["error"] = exc
            finally:
                with self._state:
                    self._running = False
                    self.stuck = False
                with abandon_lock:
                    was_abandoned = abandoned[0]
                    if was_abandoned and late is not None:
                        late_payload.append((box.get("value"), box.get("error") if "error" in box else None))
                    if not late_payload:
                        done.set()
                if late_payload:
                    try:
                        late(*late_payload[0])
                    except Exception:  # noqa: BLE001 — never break the provider thread
                        logger.debug("Memory provider %r late result callback failed", self.name, exc_info=True)
                    with abandon_lock:
                        done.set()
                self.call_lock.release()

        with self._state:
            self._running = True
        try:
            threading.Thread(target=run, name=f"conduit-memory-{what}", daemon=True).start()
        except BaseException:
            with self._state:
                self._running = False
            self.call_lock.release()
            raise
        if not done.wait(max(deadline - time.monotonic(), 0.0)):
            with abandon_lock:
                finished = done.is_set()
                if not finished:
                    abandoned[0] = True
            if not finished:
                with self._state:
                    if self._running and mark_stuck:
                        self.stuck = True
                if log_timeout:
                    logger.warning("Memory provider %r %s for Conduit timed out; abandoning the call", self.name, what)
                raise core.TokenError(504, f"Memory {what} timed out")
        if "error" in box:
            raise box["error"]
        return box.get("value")


def _stop_memory_provider(entry: _ProviderEntry, timeout: float = MEMORY_SHUTDOWN_TIMEOUT_S) -> None:
    if entry.provider is None:
        return
    try:
        entry.call(entry.provider.shutdown, time.monotonic() + timeout, "shutdown")
    except Exception:  # noqa: BLE001
        logger.warning("Memory provider %r shutdown failed", entry.name, exc_info=True)


class _MemoryProviders:
    """One initialized provider per profile, rebuilt when memory.provider changes.

    The registry lock only guards the dict; it is never held across provider
    I/O. The first request for a profile starts its provider under that
    entry's call lock, and concurrent requests wait on it with their deadline.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._entries: Dict[str, _ProviderEntry] = {}
        self._in_flight: Dict[str, int] = {}
        self._lock = threading.Lock()

    def _drop(self, entry: _ProviderEntry) -> None:
        # Shut down off the request path: it waits for the entry's calls.
        threading.Thread(target=_stop_memory_provider, args=(entry,), name="conduit-memory-stop", daemon=True).start()

    def get(self, key: str, name: Optional[str], deadline: Optional[float] = None,
            start: Optional[Callable[[str], Any]] = None, *, mark_stuck: bool = True) -> Optional[_ProviderEntry]:
        """The started entry for ``key``, or None when no provider is usable."""
        deadline = time.monotonic() + MEMORY_TIMEOUT_S if deadline is None else deadline
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and (entry.name != name or (
                    entry.started and entry.provider is None
                    and self.clock() - entry.started_at >= MEMORY_PROVIDER_RETRY_S)):
                del self._entries[key]
                self._drop(entry)
                entry = None
            if name is None:
                return None
            if entry is None:
                entry = self._entries[key] = _ProviderEntry(name)
        if not entry.started:
            def begin() -> None:
                if not entry.started:  # another request may have started it meanwhile
                    if not mark_stuck and time.monotonic() >= deadline:
                        raise core.TokenError(504, "Memory start timed out")
                    entry.provider = (start or _start_memory_provider)(name)
                    entry.started_at = self.clock()
                    entry.started = True

            entry.call(begin, deadline, "start", mark_stuck=mark_stuck)
        return entry if entry.provider is not None else None

    def enter(self, key: str) -> None:
        with self._lock:
            if self._in_flight.get(key, 0) >= MEMORY_MAX_IN_FLIGHT:
                raise core.TokenError(503, _MEMORY_BUSY)
            self._in_flight[key] = self._in_flight.get(key, 0) + 1

    def leave(self, key: str) -> None:
        with self._lock:
            count = self._in_flight.get(key, 0) - 1
            if count > 0:
                self._in_flight[key] = count
            else:
                self._in_flight.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            entries, self._entries = list(self._entries.values()), {}
        for entry in entries:
            _stop_memory_provider(entry)


_MEMORY_ATEXIT = "conduit_push_memory_atexit"


def _memory_atexit_holder() -> Any:
    """Process-wide holder with one module-free atexit dispatcher holding only
    weak references to live provider tables, so reloads never accumulate
    callbacks or pin old module graphs."""
    def _dispatch(lock: Any, refs: Any) -> None:
        with lock:
            entries = [*refs.values()]
            refs.clear()
        for target in entries:
            try:
                target.clear()
            except Exception:
                pass

    fresh = types.ModuleType(_MEMORY_ATEXIT)
    fresh.lock = threading.Lock()
    fresh.refs = weakref.WeakValueDictionary()
    fresh.dispatcher = types.FunctionType(_dispatch.__code__, {"Exception": Exception}, "_dispatch")
    holder = sys.modules.setdefault(_MEMORY_ATEXIT, fresh)
    if holder is fresh:
        atexit.register(holder.dispatcher, holder.lock, holder.refs)
    return holder


def _register_memory_atexit(providers: _MemoryProviders) -> Any:
    """Register ``providers`` for exit cleanup without pinning it or this module."""
    holder = _memory_atexit_holder()
    with holder.lock:
        holder.refs[__name__] = providers
    return holder.dispatcher


def _unregister_memory_atexit() -> None:
    """Remove this load's provider table from the process exit cleanup registry."""
    holder = sys.modules.get(_MEMORY_ATEXIT)
    if holder is None or getattr(holder, "refs", None) is None:
        return
    with holder.lock:
        holder.refs.pop(__name__, None)


_memory_providers = _MemoryProviders()
_memory_limiter = core._MintLimiter(MEMORY_RECALL_LIMIT, MEMORY_RECALL_WINDOW_S,
                               message="Too many memory lookups; try again shortly")
_memory_context_limiter = core._MintLimiter(MEMORY_CONTEXT_LIMIT, MEMORY_CONTEXT_WINDOW_S,
                                       message="Too many memory requests; try again shortly")
_memory_executor = ThreadPoolExecutor(max_workers=MEMORY_WORKERS, thread_name_prefix="conduit-memory")
# Let providers flush and close their clients when the dashboard exits.
_memory_atexit_cb = _register_memory_atexit(_memory_providers)


def memory_context(key: str = "", limiter_key: Optional[str] = None) -> Dict[str, Any]:
    """What Hermes injects into its own system prompt from memory, for Gemini Live."""
    deadline = time.monotonic() + MEMORY_TIMEOUT_S
    if limiter_key is not None:
        _memory_context_limiter.acquire(limiter_key)
    try:
        config = _hermes_memory_config()
        builtin = _hermes_builtin_memory(config)
        name = _configured_memory_provider(config)
    except ImportError as exc:
        if not _is_missing_memory_modules(exc):
            raise
        return {"available": False, "reason": "unsupported", "provider": None, "recall": False, "context": "",
                "voice_recall_timeout_ms": MEMORY_VOICE_RECALL_TIMEOUT_MS}
    entry = _memory_providers.get(key, name, deadline)
    # Not the provider's system_prompt_block(): that is mostly instructions
    # for its own tools, which the voice model can't call. Its memory is
    # reached through recall, unless it offers voice facts of its own.
    voice = _provider_voice_context(entry, deadline) if entry is not None else None
    if not voice and _watch_read_allowed.get() is None:
        context = _clip_block(builtin, MEMORY_CONTEXT_MAX_CHARS) if builtin else ""
    else:
        # The Watch gets whole lines from Hermes' own notes too: no cut fact, and no
        # guessing whether a line's last "…" is the note's or a cut's.
        context = _complete_memory_lines((voice or "", builtin), MEMORY_CONTEXT_MAX_CHARS)
    recall = entry is not None
    label = name if recall else ("builtin" if builtin else None)
    result: Dict[str, Any] = {
        "available": bool(context) or recall, "provider": label, "recall": recall, "context": context,
        "voice_recall_timeout_ms": _voice_recall_default_timeout_ms(config),
    }
    if not result["available"]:
        result["reason"] = "disabled"
    return result


def _voice_recall_options(max_utf8_bytes: Any = _RECALL_OPTION_MISSING,
                         timeout_ms: Any = _RECALL_OPTION_MISSING,
                         default_timeout_ms: int = MEMORY_VOICE_RECALL_TIMEOUT_MS) -> Optional[tuple[int, int]]:
    """Explicit options opt in; old readers retain their original contract."""
    if max_utf8_bytes is _RECALL_OPTION_MISSING and timeout_ms is _RECALL_OPTION_MISSING:
        return None
    if max_utf8_bytes is _RECALL_OPTION_MISSING:
        max_utf8_bytes = MEMORY_VOICE_RECALL_MAX_UTF8_BYTES
    if timeout_ms is _RECALL_OPTION_MISSING:
        timeout_ms = default_timeout_ms
    if type(max_utf8_bytes) is not int or not 1 <= max_utf8_bytes <= MEMORY_VOICE_RECALL_MAX_UTF8_BYTES:
        raise core.TokenError(400, f"max_utf8_bytes must be an integer from 1 to {MEMORY_VOICE_RECALL_MAX_UTF8_BYTES}")
    if type(timeout_ms) is not int or not MEMORY_VOICE_RECALL_MIN_TIMEOUT_MS <= timeout_ms <= MEMORY_VOICE_RECALL_MAX_TIMEOUT_MS:
        raise core.TokenError(400, f"timeout_ms must be an integer from {MEMORY_VOICE_RECALL_MIN_TIMEOUT_MS} to {MEMORY_VOICE_RECALL_MAX_TIMEOUT_MS}")
    return max_utf8_bytes, timeout_ms


_VOICE_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def _voice_turn(value, options):
    if value is _RECALL_OPTION_MISSING:
        return None
    if not options or not isinstance(value, dict) or set(value) - {
            "call_id", "turn_id", "revision", "previous_revision"}:
        raise core.TokenError(400, "invalid bounded voice_turn")
    for field in ("call_id", "turn_id"):
        if not isinstance(value.get(field), str) or not _VOICE_UUID.fullmatch(value[field]):
            raise core.TokenError(400, "invalid voice turn identifier")
    revision = value.get("revision")
    if type(revision) is not int or not 1 <= revision <= 2**53 - 1:
        raise core.TokenError(400, "invalid voice revision")
    if "previous_revision" in value:
        prior = value["previous_revision"]
        if type(prior) is not int or not 1 <= prior < revision:
            raise core.TokenError(400, "invalid previous voice revision")
    return dict(value)


def _voice_recall_method(provider: Any) -> Optional[Callable[..., str]]:
    """Only normal methods opt in; never evaluate a legacy property/descriptor."""
    capability = inspect.getattr_static(provider, "voice_recall_block", None)
    if not (inspect.isfunction(capability) or inspect.ismethod(capability)
            or inspect.isbuiltin(capability) or type(capability) in (staticmethod, classmethod)):
        return None
    method = getattr(provider, "voice_recall_block")
    return (method if callable(method) and not inspect.iscoroutinefunction(method)
            and not inspect.isasyncgenfunction(method) else None)


def _accepts_voice_turn(method: Callable) -> bool:
    try:
        parameter = inspect.signature(method).parameters.get("voice_turn")
    except (TypeError, ValueError):
        return False
    return parameter is not None and parameter.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


def run_memory_recall(query: Any, key: str = "", limiter_key: Optional[str] = None, *,
                      max_utf8_bytes: Any = _RECALL_OPTION_MISSING,
                      timeout_ms: Any = _RECALL_OPTION_MISSING,
                      voice_turn: Any = _RECALL_OPTION_MISSING, _deadline: Optional[float] = None,
                      started_at: Optional[float] = None) -> Dict[str, Any]:
    """The external provider's recall for ``query``; built-in memory is already in the context."""
    started = time.monotonic() if started_at is None else started_at
    options = _voice_recall_options(max_utf8_bytes, timeout_ms)
    turn = _voice_turn(voice_turn, options)
    raw_query = str(query or "")
    # Bounded before normalizing, so a huge body isn't tokenized first.
    if len(raw_query) > MEMORY_MAX_QUERY_CHARS * 4:
        raise core.TokenError(400, f"query is longer than {MEMORY_MAX_QUERY_CHARS} characters")
    query = " ".join(raw_query.split())
    if not query:
        raise core.TokenError(400, "query is required")
    if len(query) > MEMORY_MAX_QUERY_CHARS:
        raise core.TokenError(400, f"query is longer than {MEMORY_MAX_QUERY_CHARS} characters")
    if options:
        if _deadline is not None:
            deadline = _deadline
        elif timeout_ms is not _RECALL_OPTION_MISSING:
            deadline = started + options[1] / 1000.0
        else:
            deadline = None  # resolved from the profile setting after config read
    else:
        deadline = started + MEMORY_TIMEOUT_S
    # A request whose deadline already lapsed (its job sat behind others in
    # the executor) is never answered, so it takes no quota slot.
    if options and deadline is not None and time.monotonic() >= deadline:
        raise core.TokenError(504, "Memory recall timed out")
    try:
        config = _hermes_memory_config()
        name = _configured_memory_provider(config)
    except ImportError as exc:
        if not _is_missing_memory_modules(exc):
            raise
        config = {}
        name = None
    if options:
        if timeout_ms is _RECALL_OPTION_MISSING:
            timeout_value = _voice_recall_default_timeout_ms(config)
            options = (options[0], timeout_value)
            if deadline is None:
                deadline = started + timeout_value / 1000.0
        if time.monotonic() >= deadline:
            raise core.TokenError(504, "Memory recall timed out")
    if limiter_key is not None:
        _memory_limiter.acquire(limiter_key)
    cache_key = (key, name or "", turn["call_id"]) if options and turn else None
    if cache_key is not None:
        cached = _voice_recall_late_cache.take(cache_key, options[0])
        if cached is not None:
            if time.monotonic() >= deadline:
                # Keep it for the next turn if this request expired mid-take.
                _voice_recall_late_cache.store(cache_key, cached)
                raise core.TokenError(504, "Memory recall timed out")
            return {"available": True, "results": cached}
    entry = (_memory_providers.get(key, name, deadline, mark_stuck=False) if options
             else _memory_providers.get(key, name, deadline))
    if entry is None:
        return {"available": False, "results": ""}
    provider = entry.provider
    try:
        if options:
            def late(value: Any, error: Optional[BaseException]) -> None:
                if error is None and cache_key is not None:
                    if _voice_recall_late_cache.store(cache_key, value):
                        logger.debug("Saved a late voice memory recall for the next turn of the call")

            def read() -> str:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise core.TokenError(504, "Memory recall timed out")
                if cache_key is not None:
                    cached = _voice_recall_late_cache.take(cache_key, options[0])
                    if cached is not None:
                        return cached
                marker = _start_voice_recall_marker(key)
                try:
                    method = _voice_recall_method(provider)
                    kwargs = dict(session_id=MEMORY_SESSION_ID, max_utf8_bytes=options[0], timeout_seconds=remaining)
                    if method is not None and turn and _accepts_voice_turn(method):
                        kwargs.update(session_id="conduit-voice:" + turn["call_id"], voice_turn=turn)
                    result = (method(query, **kwargs) if method is not None
                              else provider.prefetch(query, session_id=MEMORY_SESSION_ID))
                    if not isinstance(result, str):
                        if inspect.iscoroutine(result):
                            result.close()
                        raise TypeError("voice recall must return text")
                    return result
                finally:
                    _end_voice_recall_marker(marker)

            text = entry.call(read, deadline, "recall", mark_stuck=False, log_timeout=False, late=late)
            # A completed worker can be observed after the caller was
            # descheduled beyond its deadline. Late facts are not delivered
            # now, but are kept for the call's next turn.
            if time.monotonic() >= deadline:
                if cache_key is not None and _voice_recall_late_cache.store(cache_key, text):
                    logger.debug("Saved a late voice memory recall for the next turn of the call")
                raise core.TokenError(504, "Memory recall timed out")
            # Nothing came back, however many spaces it took: not oversized.
            if not text.strip():
                return {"available": False, "results": "", "reason": "empty"}
            # Every code point costs at least one UTF-8 byte; this also
            # avoids encoding an unbounded legacy provider response.
            if len(text) > options[0] or len(text.encode("utf-8")) > options[0]:
                return {"available": False, "results": "", "reason": "utf8_budget_exceeded"}
            return {"available": True, "results": text}
        else:
            text = entry.call(lambda: provider.prefetch(query, session_id=MEMORY_SESSION_ID), deadline, "recall")
    except core.TokenError:
        raise
    except TimeoutError:
        if options:
            raise core.TokenError(504, "Memory recall timed out")
        logger.warning("Memory provider %r recall for Conduit failed", name, exc_info=_watch_read_allowed.get() is None)
        raise core.TokenError(502, _MEMORY_FAILURE)
    except Exception:  # noqa: BLE001 — its text can carry hosts or keys
        logger.warning("Memory provider %r recall for Conduit failed", name, exc_info=_watch_read_allowed.get() is None)
        raise core.TokenError(502, _MEMORY_FAILURE)
    return {"available": True, "results": _clip_block(text, MEMORY_RECALL_MAX_CHARS)}


def _memory_job(profile: Optional[str], job: Callable[[str, str], Dict[str, Any]]) -> Callable[[], Dict[str, Any]]:
    """Wrap ``job(cache_key, limiter_key)`` with the per-profile in-flight cap."""
    def run() -> Dict[str, Any]:
        key = _memory_cache_key(profile)
        _memory_providers.enter(key)
        try:
            return job(key, core._limiter_key(profile))
        finally:
            _memory_providers.leave(key)

    return run


async def _run_memory(profile: Optional[str], fn: Callable[[], Dict[str, Any]], what: str, *,
                      timeout_seconds: Optional[float] = None) -> Dict[str, Any]:
    wait = MEMORY_TIMEOUT_S + 2.0 if timeout_seconds is None else max(0.0, timeout_seconds)
    try:
        # A backstop: the provider calls enforce MEMORY_TIMEOUT_S themselves.
        return await asyncio.wait_for(core._run_scoped(profile, fn, _memory_executor), timeout=wait)
    except asyncio.TimeoutError:
        logger.warning("Memory %s for Conduit timed out after %ss", what, wait)
        raise HTTPException(status_code=504, detail=f"Memory {what} timed out", headers={"Cache-Control": "no-store"})
    except core.TokenError as exc:
        logger.warning("Memory %s for Conduit failed: %s", what, exc)
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected(what, exc, feature="Memory")


@router.get("/memory/context")
async def get_memory_context(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    job = _memory_job(profile, lambda key, limiter_key: memory_context(key, limiter_key=limiter_key))
    return {"ok": True, **(await _run_memory(profile, job, "context"))}


MEMORY_VOICE_SETTING_LOOKUP_TIMEOUT_S = 0.25
# One dedicated worker for the profile setting read: a stuck config read must
# not occupy the shared default executor or queue unbounded lookups.
_voice_timeout_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="conduit-memory-setting")
_voice_timeout_lookups: Dict[tuple, Any] = {}


def _read_voice_recall_timeout(profile: Optional[str]) -> int:
    try:
        with core._profile_scope(profile):
            return _voice_recall_default_timeout_ms(_hermes_memory_config())
    except (core.TokenError, HTTPException):
        raise
    except Exception:  # noqa: BLE001 — an unreadable setting keeps the default
        logger.debug("Could not read the voice_recall_timeout_ms setting; using the default", exc_info=True)
        return MEMORY_VOICE_RECALL_TIMEOUT_MS


async def _voice_recall_default_for_profile(profile: Optional[str]) -> int:
    """The profile's configured voice recall deadline, bounded for the route.

    Concurrent callers for the same profile and loop share one in-flight read
    on the dedicated worker; a read that outlives the small lookup bound keeps
    the 750 ms default for this request.
    """
    loop = asyncio.get_running_loop()
    key = (id(loop), profile or "")
    future = _voice_timeout_lookups.get(key)
    if future is None or future.done():
        future = loop.run_in_executor(_voice_timeout_executor, _read_voice_recall_timeout, profile)
        _voice_timeout_lookups[key] = future

        def _drop(done: Any, lookup_key: tuple = key) -> None:
            if _voice_timeout_lookups.get(lookup_key) is done:
                _voice_timeout_lookups.pop(lookup_key, None)
            if not done.cancelled():
                try:
                    error = done.exception()
                except Exception:  # noqa: BLE001 — a done callback must never raise
                    error = None
                if error is not None:
                    # A read that failed: retrieve its exception here so
                    # asyncio doesn't log it as an unretrieved future
                    # exception. A request that waited gets the error; one
                    # that already timed out kept the default.
                    logger.debug("Reading voice_recall_timeout_ms failed; a timed-out request keeps the default %d ms",
                                 MEMORY_VOICE_RECALL_TIMEOUT_MS,
                                 exc_info=(type(error), error, error.__traceback__))

        future.add_done_callback(_drop)
    try:
        return await asyncio.wait_for(asyncio.shield(future), timeout=MEMORY_VOICE_SETTING_LOOKUP_TIMEOUT_S)
    except (asyncio.TimeoutError, TimeoutError):
        logger.debug("Reading voice_recall_timeout_ms took over %.2fs; using the default %d ms",
                     MEMORY_VOICE_SETTING_LOOKUP_TIMEOUT_S, MEMORY_VOICE_RECALL_TIMEOUT_MS)
        return MEMORY_VOICE_RECALL_TIMEOUT_MS


@router.post("/memory/recall")
async def post_memory_recall(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, MEMORY_MAX_BODY_BYTES)
    query = body.get("query") if isinstance(body, dict) else None
    raw_bytes = body.get("max_utf8_bytes", _RECALL_OPTION_MISSING) if isinstance(body, dict) else _RECALL_OPTION_MISSING
    raw_timeout = body.get("timeout_ms", _RECALL_OPTION_MISSING) if isinstance(body, dict) else _RECALL_OPTION_MISSING
    # Start the bounded request's clock before any settings lookup or queue
    # wait; the profile's configured deadline is resolved within it.
    started = time.monotonic()
    try:
        options = _voice_recall_options(raw_bytes, raw_timeout)
        turn = body.get("voice_turn", _RECALL_OPTION_MISSING) if isinstance(body, dict) else _RECALL_OPTION_MISSING
        _voice_turn(turn, options)
        if options and raw_timeout is _RECALL_OPTION_MISSING:
            options = (options[0], await _voice_recall_default_for_profile(profile))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:  # noqa: BLE001 — named like the recall job's unexpected errors
        raise core._unexpected("recall", exc, feature="Memory")
    if options:
        deadline = started + options[1] / 1000.0
        job = _memory_job(profile, lambda key, limiter_key: run_memory_recall(
            query, key, limiter_key=limiter_key, max_utf8_bytes=options[0], timeout_ms=options[1],
            voice_turn=turn, _deadline=deadline, started_at=started))
        return {"ok": True, **(await _run_memory(profile, job, "recall",
                timeout_seconds=max(0.0, deadline - time.monotonic()) + MEMORY_VOICE_HTTP_GRACE_S))}
    job = _memory_job(profile, lambda key, limiter_key: run_memory_recall(query, key, limiter_key=limiter_key))
    return {"ok": True, **(await _run_memory(profile, job, "recall"))}


# --- Personality ------------------------------------------------------------
#
# The profile's SOUL.md as Hermes itself loads it (injection scan, legacy
# protocol stripped), so a voice model can keep the agent's personality.
# Read-only; the voice-side rules against stage directions live in the
# pre_llm_call hook and in Conduit's own voice prompt.
PERSONALITY_MAX_CHARS = 8000
PERSONALITY_LIMIT = 30
PERSONALITY_WINDOW_S = 60.0
PERSONALITY_TIMEOUT_S = 10.0
PERSONALITY_WORKERS = 2

_MISSING_PERSONALITY_MODULES = frozenset({"agent", "agent.prompt_builder", "hermes_constants"})

# Its own small pool: a hung filesystem read can't pin the default executor
# or the memory and search pools.
_personality_executor = ThreadPoolExecutor(max_workers=PERSONALITY_WORKERS, thread_name_prefix="conduit-personality")
_personality_limiter = core._MintLimiter(PERSONALITY_LIMIT, PERSONALITY_WINDOW_S,
                                    message="Too many personality requests; try again shortly")


def _hermes_soul_md() -> Optional[str]:
    """SOUL.md for the active profile (profile-scoped by _run_scoped), or None."""
    from agent.prompt_builder import load_soul_md
    from hermes_constants import get_hermes_home

    # Pin the home explicitly: this runs on a worker thread, and Hermes'
    # ambient lookup there could fall back to the launch profile.
    try:
        return load_soul_md(home_override=get_hermes_home())
    except TypeError:
        # A Hermes whose load_soul_md predates home_override: the profile
        # scope _run_scoped entered is what its ambient lookup reads.
        return load_soul_md()


def personality(limiter_key: Optional[str] = None) -> Dict[str, Any]:
    """The agent's SOUL.md for Conduit voice; ``available`` is false when there is none."""
    if limiter_key is not None:
        _personality_limiter.acquire(limiter_key)
    try:
        soul = _hermes_soul_md()
    except ImportError as exc:
        # An older Hermes without load_soul_md (or without Hermes at all).
        if exc.name not in _MISSING_PERSONALITY_MODULES:
            raise
        return {"available": False, "text": ""}
    text = _clip_block(soul, PERSONALITY_MAX_CHARS) if soul else ""
    return {"available": bool(text), "text": text}


@router.get("/personality")
async def get_personality(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        result = await asyncio.wait_for(
            core._run_scoped(profile, lambda: personality(limiter_key=core._limiter_key(profile)), _personality_executor),
            timeout=PERSONALITY_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        logger.warning("Personality for Conduit timed out after %ss", PERSONALITY_TIMEOUT_S)
        raise HTTPException(status_code=504, detail="Personality timed out", headers={"Cache-Control": "no-store"})
    except core.TokenError as exc:
        logger.warning("Personality for Conduit failed: %s", exc)
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("request", exc, feature="Personality")
    return {"ok": True, **result}
