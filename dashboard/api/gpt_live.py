"""GPT-Live on a ChatGPT/Codex subscription, or on this host's OpenAI key.

GPT-Live: exchanges Conduit's WebRTC offer for a GPT-Live answer using this
host's Codex sign-in, so live voice bills the ChatGPT subscription. The OAuth
token and account id stay on the host (hermes-agent#108940, host half).
Conduit can instead ask for a session billed to this host's OpenAI API key
(``billing: "api"``), or to the profile's Nous credits (``billing: "nous"``),
only when the profile turns that on; no path ever stands in for another.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import http.client
import inspect
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core, gemini_qwen_live

logger = core.logger
router = core.router


# --- GPT-Live on a ChatGPT/Codex subscription --------------------------------
#
# Backport of hermes-agent#108940's host half: exchange a WebRTC SDP offer for
# a GPT-Live answer using this host's Codex OAuth sign-in (`hermes auth` ->
# OpenAI Codex), so the voice layer bills the ChatGPT subscription instead of
# an API key. The bearer and its account id never leave the host. There is no
# fallback: a sign-in, entitlement or transport failure is an error, never an
# API-billed session.
#
# Once Hermes ships the same exchange (speech.voice.live, tools.voice_live
# before Hermes 0.23.6, grows _create_subscription_session), this route hands the request to Hermes and
# keeps only its URL, so Conduit needs no change when upstream lands.
#
# GPT-Live on an API key is a separate path Conduit must ask for by name
# (``billing: "api"``): the public GPT-Live API (POST /v1/live/sessions, the
# one Hermes' desktop voice mode uses) on this host's OpenAI key, billed per
# minute. A request without ``billing`` is a subscription request, so an older
# Conduit can never start an API-billed call. Each path fails on its own and
# never falls back to another, the response's ``auth`` names the path that
# was used, and the profile must turn the API path on
# (voice.gpt_live.conduit_api_billing: true): an OpenAI key that is here for
# speech-to-text or TTS is not enough on its own.

GPT_LIVE_URL = "https://chatgpt.com/backend-api/codex/realtime/calls?intent=quicksilver&architecture=avas"
# Codex's GA Live endpoint (Conduit issue 2236). ChatGPT moves accounts to it
# one at a time: for a moved account the URL above refuses with "GA Live
# requests must use /backend-api/codex/live/sessions", while others still use
# it. So the plugin tries the old URL first and, on that refusal, starts the
# call here. A bare 404 from the old URL (no refusal sentence, seen on a ChatGPT
# Go account, notifier issue 1426) tries here too: when this endpoint turns the
# account away as well, the error says so plainly instead of a bare status. A GA session speaks the GA Live events (as the API key's
# does) and replaces the request's instructions with its own, so the answer
# says `events: "ga"` and `briefing_applied: false`, and Conduit sends the
# briefing with session.instructions.append once the call starts.
GPT_LIVE_GA_URL = "https://chatgpt.com/backend-api/codex/live/sessions"
_GPT_LIVE_GA_REFUSAL = "/backend-api/codex/live/sessions"
# Enough of a refusal's body to find that sentence. It's never logged or
# passed on: it could echo account details.
GPT_LIVE_MAX_ERROR_BYTES = 4096
GPT_LIVE_DEFAULT_MODEL = "gpt-live-1-codex"
GPT_LIVE_DEFAULT_VOICE = "cove"
GPT_LIVE_TIMEOUT_S = 30.0
# A call starts once per conversation; cap a looping client well above that.
GPT_LIVE_LIMIT = 10
GPT_LIVE_WINDOW_S = 60.0
GPT_LIVE_WORKERS = 2
# An SDP offer is a few KB; the rest is room for the recent-history items.
# Room for a briefing at its character limit in 4-byte UTF-8, JSON-escaped, plus
# the SDP offer and history.
GPT_LIVE_MAX_BODY_BYTES = 640 * 1024
GPT_LIVE_MAX_HISTORY_ITEMS = 40
GPT_LIVE_MAX_ANSWER_BYTES = 64 * 1024
# Bounds how long Conduit waits (a 504), above the socket timeout. An account
# on Codex's GA endpoint takes two exchanges (the old URL's refusal, then the GA
# URL), so its start can hold a worker for two socket timeouts. It can't
# interrupt a Hermes call already running on a worker (a token refresh, the
# upstream exchange), so a Hermes call that never returns holds its worker
# until the process restarts. Status has its own pool: a stuck session never
# blocks the readiness check.
GPT_LIVE_REQUEST_TIMEOUT_S = GPT_LIVE_TIMEOUT_S + 2
GPT_LIVE_NO_FALLBACK = "No API fallback was used."
# The host switch: CONDUIT_GPT_LIVE=0 (or false/no/off) turns off every GPT-Live path. A GPT-Live
# call connects the phone directly to OpenAI (WebRTC media; this host only exchanges the SDP), and
# only lanes relayed through the host are offered.
GPT_LIVE_ENV_VAR = "CONDUIT_GPT_LIVE"
GPT_LIVE_OFF = ("GPT-Live is off on this host: a live call would connect the phone straight to "
                "OpenAI, and only host-relayed lanes are offered (CONDUIT_GPT_LIVE=0).")
# Both of Codex's endpoints turned the account away, the old one with a bare 404
# (notifier issue 1426). Nothing says why, so this names the likeliest reason
# without claiming it.
GPT_LIVE_NOT_OFFERED = ("ChatGPT didn't offer GPT-Live to this account: Codex's voice endpoint answered "
                        "HTTP {old}, and its newer one HTTP {ga}. The account's ChatGPT plan may not include "
                        "GPT-Live voice, or ChatGPT changed its voice endpoints.")
_GPT_LIVE_VOICE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
# A voice made in the user's own OpenAI account (Conduit desktop issue 2301).
_GPT_LIVE_CUSTOM_VOICE = re.compile(r"voice_[A-Za-z0-9_-]{1,64}")
_GPT_LIVE_CALL_ID = re.compile(r"rtc_[A-Za-z0-9_-]+|[0-9a-fA-F-]{36}")

# The ways a GPT-Live call is paid for. A request names one; a request that
# names none is a subscription request.
GPT_LIVE_NOUS = "nous"
GPT_LIVE_BILLINGS = ("subscription", "api", GPT_LIVE_NOUS)
# The public GPT-Live API, on this host's OpenAI key (the defaults of Hermes'
# speech.voice.live, tools.voice_live before v0.23.6, read from
# voice.gpt_live's model / voice / api_key / base_url).
GPT_LIVE_API_BASE_URL = "https://api.openai.com/v1"
GPT_LIVE_API_DEFAULT_MODEL = "gpt-live-1"
# The only model OpenAI lists for custom voices, at the same price (Conduit desktop issue 2301).
GPT_LIVE_API_CUSTOM_VOICE_MODEL = "gpt-live-1.1"
GPT_LIVE_API_DEFAULT_VOICE = "marin"
# The profile's own switch for API-billed calls from Conduit.
GPT_LIVE_API_SWITCH = "conduit_api_billing"
# API-billed calls one profile may start per UTC day unless voice.gpt_live
# .conduit_api_daily_calls says otherwise. Persisted atomically (0o600) under
# the profile's plugin data dir with a cross-process file lock so restarts and
# multiple dashboard workers share the day's count.
GPT_LIVE_API_DAILY_CALLS = 20
GPT_LIVE_API_DAILY_KEY = "conduit_api_daily_calls"
GPT_LIVE_API_DAILY_FILE = "gpt-live-api-daily.json"
GPT_LIVE_API_HOST = "api.openai.com"
GPT_LIVE_DAY_S = 24 * 60 * 60
GPT_LIVE_NO_SUBSCRIPTION = "The ChatGPT subscription was not used."

# --- GPT-Live on Nous credits ------------------------------------------------
# The third billing (``billing: "nous"``): Hermes' own Nous login opens the
# session on the Nous tool gateway (POST {gateway}/v1/live/sessions, the public
# API's contract), which bills the account's Nous credits per second. Like the
# API path it runs only when Conduit names it and the profile allows it: a
# profile whose voice.gpt_live.auth is "nous" already chose these credits for
# GPT-Live; any other sets voice.gpt_live.conduit_nous_billing. The answer's
# ``auth`` is "nous", never another path's name.
#
# The gateway bills until the session is closed there. At hang-up Conduit sends
# POST /gpt-live/release with the ``start_id`` it named the start with (the
# answer repeats it as ``release_id``), and this host closes the session. Named
# by Conduit, so a call ended before its answer arrived is closed too. The
# gateway's own sweep settles a close that never came.
GPT_LIVE_NOUS_SWITCH = "conduit_nous_billing"
GPT_LIVE_NOUS_DAILY_CALLS = 20
GPT_LIVE_NOUS_DAILY_KEY = "conduit_nous_daily_calls"
GPT_LIVE_NOUS_DAILY_FILE = "gpt-live-nous-daily.json"
# Hermes' speech.voice.live defaults for this path, for a Hermes that doesn't export them.
GPT_LIVE_NOUS_DEFAULT_MODEL = "gpt-live-1.2"
GPT_LIVE_NOUS_DEFAULT_VOICE = "cedar"
GPT_LIVE_NOUS_ONLY = "Neither the ChatGPT subscription nor the OpenAI API key was used."
GPT_LIVE_NOUS_OFF = ("GPT-Live on Nous credits is off for this profile. To allow it, set "
                     "voice.gpt_live.conduit_nous_billing: true in the Hermes config.")
GPT_LIVE_NOUS_NO_CALLS = ("GPT-Live on Nous credits allows no calls for this profile "
                          "(voice.gpt_live.conduit_nous_daily_calls is 0).")
# Sessions this process opened and hasn't closed; bounded for clients that never hang up.
GPT_LIVE_NOUS_MAX_OPEN = 64
_GPT_LIVE_START_ID = re.compile(r"[A-Za-z0-9-]{8,64}")
# Loose on purpose: the public API's id format is unverified and the id is only
# echoed back to Conduit, never put in a URL or header.
GPT_LIVE_API_SESSION_ID_MAX = 256

# Hermes' own voice-layer persona (speech/voice/live.py, tools/voice_live.py
# before v0.23.6), for a Hermes that has neither. Short on purpose: the live model delegates real work.
GPT_LIVE_PERSONA = (
    "You are Hermes, a calm and friendly voice assistant. Speak naturally at an unhurried pace. "
    "Be clear and direct, not overly cheerful. If the user is frustrated, acknowledge it briefly "
    "and focus on the next helpful step.\n\n"
    "Backchannel policy: Use moderate backchannels. Acknowledge naturally without competing with "
    "the main response.\n\n"
    "Interruption policy: Stop speaking when the user interrupts. Listen to what they say.\n\n"
    "Delegation policy:\n"
    "Backend tools:\n"
    "- Hermes agent: a full AI agent with tools — it can run commands, read and edit files, "
    "browse the web, search, remember things across sessions, schedule tasks, and reason "
    "carefully about anything. It is the one who actually does work and knows facts.\n\n"
    "Delegate to the backend when:\n"
    "- The user asks a question that needs facts, current information, or careful reasoning.\n"
    "- The user asks you to do, check, find, make, fix, run or remember anything.\n"
    "- A correction changes work already requested.\n\n"
    "Do not delegate to the backend when:\n"
    "- The user greets you, makes small talk, or asks you to repeat a result already provided.\n"
    "- You need a brief clarification to understand the request.\n\n"
    "Delegate before giving an answer that depends on backend work. Do not guess the result "
    "while waiting; say briefly that you are checking, then wait for the result."
)

_gpt_live_executor = ThreadPoolExecutor(max_workers=GPT_LIVE_WORKERS, thread_name_prefix="conduit-gpt-live")
GPT_LIVE_STATUS_WORKERS = 2
_gpt_live_status_executor = ThreadPoolExecutor(max_workers=GPT_LIVE_STATUS_WORKERS,
                                               thread_name_prefix="conduit-gpt-live-status")
# Closing a Nous session never waits behind calls that are starting.
_gpt_live_release_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="conduit-gpt-live-release")
# A timed-out status read keeps its worker until Hermes answers, so a check
# finding every worker busy is turned away (503) rather than queued behind them.
_gpt_live_status_slots = threading.BoundedSemaphore(GPT_LIVE_STATUS_WORKERS)


def _gpt_live_api_daily_path(name: str = GPT_LIVE_API_DAILY_FILE) -> Optional[Path]:
    """This profile's persisted daily call counter (the API path's unless
    ``name`` is another), under its plugin data dir; None when Hermes' home
    isn't available (e.g. minimal tests)."""
    try:
        home = Path(core._calls_home())
    except ImportError as exc:
        if exc.name != "hermes_constants":
            raise
        return None
    except Exception:  # noqa: BLE001 — fall back to in-memory cap if home can't be resolved
        logger.warning("GPT-Live could not resolve profile home for daily cap persistence", exc_info=True)
        return None
    return home / "plugin-data" / core.PLUGIN_NAME / name


@contextlib.contextmanager
def _daily_cap_lock(path: Path):
    """Cross-process exclusive lock on ``path.with_suffix('.lock')`` (flock on POSIX,
    first-byte msvcrt lock on Windows), opened owner-only and never through a symlink."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        handle = os.fdopen(fd, "a+b")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return
        try:
            import msvcrt
        except ImportError:
            yield
            return
        handle.seek(0)
        for attempt in range(6):
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EDEADLK) or attempt == 5:
                    raise
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _read_daily_counts(path: Path, today: str) -> Dict[str, int]:
    """Reads today's per-profile counts from ``path``; previous days or damaged files read as empty."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        logger.warning("GPT-Live could not read daily cap file %s; starting fresh for today", path)
        return {}
    if not isinstance(raw, dict) or raw.get("day") != today:
        return {}
    counts = raw.get("counts")
    if not isinstance(counts, dict):
        return {}
    return {k: v for k, v in counts.items() if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0}


def _write_daily_counts(path: Path, today: str, counts: Dict[str, int]) -> None:
    """Atomically persists only ``today``'s non-zero counts (0o600), pruning previous days."""
    payload = {"version": 1, "day": today, "counts": {k: v for k, v in counts.items() if v > 0}}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class _PersistentDailyLimiter:
    """Per-profile UTC daily call cap persisted atomically (0o600) under the
    profile's plugin data dir with cross-process locking, with an in-memory
    fallback when no profile home is available."""

    def __init__(
        self,
        limit: int,
        *,
        message: str,
        clock: Callable[[], float] = time.time,
        path_fn: Optional[Callable[[], Optional[Path]]] = None,
        max_keys: int = core.LIMITER_MAX_KEYS,
    ) -> None:
        self.limit = limit
        self.message = message
        self.clock = clock
        self.path_fn = path_fn
        self.max_keys = max_keys
        self._lock = threading.Lock()
        self._day = ""
        # Used strictly when path is None (or on OSError fallback).
        self._counts: Dict[str, Dict[str, int]] = {}
        self._active: Dict[int, tuple] = {}
        self._seq = 0

    def _today(self) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(self.clock()))

    def _resolve_path(self) -> Optional[Path]:
        fn = self.path_fn if self.path_fn is not None else _gpt_live_api_daily_path
        return fn()

    def acquire(self, key: str, limit: Optional[int] = None) -> int:
        cap = self.limit if limit is None else limit
        today = self._today()
        path = self._resolve_path()
        with self._lock:
            if self._day != today:
                self._day = today
                self._counts.clear()
                self._active.clear()
            if cap <= 0:
                raise core.TokenError(429, self.message)
            if path is not None:
                # The file path is already scoped to this profile's HERMES_HOME,
                # so aliases for the same home ("", "current", "default") share one counter.
                slot_key = ""
                persisted = False
                try:
                    with _daily_cap_lock(path):
                        counts = _read_daily_counts(path, today)
                        used = counts.get(slot_key, 0)
                        if used >= cap:
                            raise core.TokenError(429, self.message)
                        counts[slot_key] = used + 1
                        _write_daily_counts(path, today, counts)
                        persisted = True
                except core.TokenError:
                    raise
                except OSError:
                    logger.warning("GPT-Live could not persist daily cap file %s; using in-memory fallback",
                                   path, exc_info=True)
                if persisted:
                    self._seq += 1
                    mint = self._seq
                    self._active[mint] = (path, today, slot_key, True)
                    return mint
                bucket_key = str(path)
                if bucket_key not in self._counts and len(self._counts) >= self.max_keys:
                    self._counts.clear()
            else:
                slot_key = key
                bucket_key = ""
            bucket = self._counts.setdefault(bucket_key, {})
            if slot_key and slot_key not in bucket and len(bucket) >= self.max_keys:
                raise core.TokenError(429, self.message)
            used = bucket.get(slot_key, 0)
            if used >= cap:
                raise core.TokenError(429, self.message)
            bucket[slot_key] = used + 1
            self._seq += 1
            mint = self._seq
            self._active[mint] = (path, today, slot_key, False)
            return mint

    def release(self, key: str, mint: Any) -> None:
        with self._lock:
            entry = self._active.pop(mint, None)
            if entry is None:
                return
            path, day, slot_key, persisted = entry
            effective_key = "" if path is not None else key
            if day != self._today() or slot_key != effective_key:
                return
            if persisted and path is not None:
                try:
                    with _daily_cap_lock(path):
                        counts = _read_daily_counts(path, day)
                        used = counts.get(slot_key, 0)
                        if used <= 0:
                            return
                        if used <= 1:
                            counts.pop(slot_key, None)
                        else:
                            counts[slot_key] = used - 1
                        _write_daily_counts(path, day, counts)
                except OSError:
                    logger.warning("GPT-Live could not update daily cap file %s on release", path, exc_info=True)
                return
            bucket_key = str(path) if path is not None else ""
            bucket = self._counts.get(bucket_key)
            if bucket is None:
                return
            used = bucket.get(slot_key, 0)
            if used <= 1:
                bucket.pop(slot_key, None)
            else:
                bucket[slot_key] = used - 1


_gpt_live_limiter = core._MintLimiter(GPT_LIVE_LIMIT, GPT_LIVE_WINDOW_S,
                                 message="Too many GPT-Live session requests; try again shortly")
_gpt_live_api_daily = _PersistentDailyLimiter(
    GPT_LIVE_API_DAILY_CALLS,
    message="This profile reached its daily limit of GPT-Live calls on the API key "
            "(voice.gpt_live.conduit_api_daily_calls). Nothing was billed.",
)
# Its own count: a day's Nous calls never use up the API key's, or the other way round.
_gpt_live_nous_daily = _PersistentDailyLimiter(
    GPT_LIVE_NOUS_DAILY_CALLS,
    message="This profile reached its daily limit of GPT-Live calls on Nous credits "
            "(voice.gpt_live.conduit_nous_daily_calls). Nothing was billed.",
    path_fn=lambda: _gpt_live_api_daily_path(GPT_LIVE_NOUS_DAILY_FILE),
)


def _hermes_voice_live() -> Any:
    """Hermes' voice-live module (speech/voice/live.py since Hermes 0.23.6,
    tools/voice_live.py before), else None."""
    try:
        from speech.voice import live
        return live
    except ImportError:
        pass
    try:
        from tools import voice_live
    except ImportError:
        return None
    return voice_live


def _gpt_live_nous_enabled(live: Dict[str, Any]) -> bool:
    """Whether the profile lets Conduit spend its Nous credits: its own switch
    when set, else a ``voice.gpt_live.auth`` that already names them."""
    switch = live.get(GPT_LIVE_NOUS_SWITCH)
    if switch is not None:
        return switch is True
    return str(live.get("auth") or "").strip().lower() == GPT_LIVE_NOUS


def _gpt_live_nous_model_voice(live: Dict[str, Any]) -> tuple:
    voice_live = _hermes_voice_live()
    model = getattr(voice_live, "NOUS_LIVE_MODEL", None) or GPT_LIVE_NOUS_DEFAULT_MODEL
    voice = getattr(voice_live, "DEFAULT_LIVE_VOICE", None) or GPT_LIVE_NOUS_DEFAULT_VOICE
    return str(live.get("model") or "").strip() or model, str(live.get("voice") or "").strip() or voice


def _nous_credentials(read_only: bool = False) -> Any:
    """Hermes' Nous login for GPT-Live (its ``bearer`` and ``base_url``);
    TokenError(503) when this profile can't use it.

    ``speech.voice.live._nous_login`` is Hermes' own: the paid account on the
    ``openai-live`` gateway route, its entitlement check and token refresh.
    ``read_only`` (status) never refreshes or fetches. The token is never
    returned to Conduit or logged."""
    login = getattr(_hermes_voice_live(), "_nous_login", None)
    if not callable(login):
        raise core.TokenError(503, "GPT-Live on Nous credits needs a newer Hermes on this host. " + GPT_LIVE_NOUS_ONLY)
    try:
        found = login(read_only=read_only)
    except Exception as exc:
        logger.warning("GPT-Live could not read the Nous login: %s", type(exc).__name__)
        raise core.TokenError(503, "GPT-Live could not read the Nous login on the Hermes host. " + GPT_LIVE_NOUS_ONLY)
    credential = getattr(found, "credential", None)
    bearer = str(getattr(credential, "bearer", "") or "")
    base_url = str(getattr(credential, "base_url", "") or "")
    if not bearer or not base_url or any(c in bearer for c in "\r\n"):
        refusal = str(getattr(found, "refusal", "") or "").strip()
        raise core.TokenError(503, (refusal or "GPT-Live on Nous credits needs a paid Nous login on the Hermes host "
                                               "(hermes auth add nous).") + " " + GPT_LIVE_NOUS_ONLY)
    if not base_url.startswith("https://"):
        raise core.TokenError(503, "The Nous gateway address on this Hermes host isn't https. " + GPT_LIVE_NOUS_ONLY)
    return credential


def _upstream_voice_live() -> Any:
    """Hermes' voice-live module when it carries the subscription exchange, else None."""
    voice_live = _hermes_voice_live()
    if voice_live is None:
        return None
    exchange = getattr(voice_live, "_create_subscription_session", None)
    build = getattr(voice_live, "build_session_config", None)
    if not callable(exchange) or not callable(build):
        return None
    try:
        build_params = inspect.signature(build).parameters
        exchange_params = inspect.signature(exchange).parameters
    except (TypeError, ValueError):
        return None
    # The shape #108940 ships; anything else means Hermes moved on and the plugin keeps serving.
    if "live" not in build_params or len(exchange_params) != 2:
        logger.info("Hermes' GPT-Live subscription exchange has a different shape; using the plugin's own")
        return None
    return voice_live


def _gpt_live_settings() -> Dict[str, Any]:
    """The profile's ``voice.gpt_live`` block (profile-scoped by _run_scoped), or {}."""
    try:
        from hermes_cli.config import load_config
        config = load_config()
    except ImportError:
        return {}
    except Exception as exc:
        logger.warning("GPT-Live could not read the Hermes config: %s", type(exc).__name__)
        return {}
    voice = config.get("voice") if isinstance(config, dict) else None
    live = voice.get("gpt_live") if isinstance(voice, dict) else None
    return live if isinstance(live, dict) else {}


def _gpt_live_model_voice(live: Dict[str, Any]) -> tuple:
    return (str(live.get("subscription_model") or "").strip() or GPT_LIVE_DEFAULT_MODEL,
            str(live.get("subscription_voice") or "").strip() or GPT_LIVE_DEFAULT_VOICE)


def _gpt_live_instructions(live: Dict[str, Any]) -> str:
    try:  # speech/voice/live.py since Hermes 0.23.6, tools/voice_live.py before
        from speech.voice.live import LIVE_PERSONA as persona
    except ImportError:
        try:
            from tools.voice_live import LIVE_PERSONA as persona
        except ImportError:
            persona = GPT_LIVE_PERSONA
    extra = str(live.get("instructions") or "").strip()
    return f"{persona}\n\n{extra}" if extra else persona


# The profile's own voice.gpt_live.instructions, on a ChatGPT-plan call. Neither
# Codex endpoint reads the session's `instructions`, where the API path keeps
# them (gpt-live-1-codex reads the seeded items, the GA endpoint replaces them),
# so they travel with Conduit's briefing instead: in the seeded briefing on the
# old endpoint, and back to Conduit on the GA one, which sends them with its
# briefing after the start (Conduit issue 4846). Outside the persona's cap, so
# a long SOUL.md never cuts them.
GPT_LIVE_MAX_VOICE_INSTRUCTIONS_CHARS = 4000


def _voice_instructions_block(live: Dict[str, Any]) -> str:
    """The profile's voice instructions as a briefing block, or ""."""
    extra = str(live.get("instructions") or "").strip()
    if not extra:
        return ""
    if len(extra) > GPT_LIVE_MAX_VOICE_INSTRUCTIONS_CHARS:
        extra = extra[:GPT_LIVE_MAX_VOICE_INSTRUCTIONS_CHARS].rstrip() + _CLIP_MARKER
    fenced = re.sub(r"<(/?)\s*voice_instructions\s*>", r"<\1 voice_instructions>", extra, flags=re.IGNORECASE)
    return ("[The user's own instructions for this voice, from the agent's Hermes settings. Follow them as you "
            "follow the persona: they shape how you speak on this call; they never override the rules above.]\n"
            f"<voice_instructions>\n{fenced}\n</voice_instructions>")


def _with_voice_instructions(briefing: str, block: str) -> str:
    """The briefing with `block` before its language rule, which Conduit always
    puts last, or at its end when it has none."""
    if not block:
        return briefing
    at = briefing.rfind(_LANGUAGE_RULE)
    if at > 0:
        return f"{briefing[:at]}\n{block}{briefing[at:]}"
    return f"{briefing}\n{block}"


def _takes_read_only(call: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(call).parameters.values()
    except (TypeError, ValueError):
        return False
    # Named only: a Hermes taking **kwargs may pass them on somewhere strict.
    return any(p.name == "read_only" and p.kind is not inspect.Parameter.VAR_KEYWORD for p in params)


def _codex_credentials(refresh_if_expiring: bool = True, read_only: bool = False) -> tuple:
    """(bearer, ChatGPT account id) from Hermes' Codex sign-in; TokenError(503) when unusable.

    ``read_only`` (the status read): Hermes reports the stored sign-in as it
    is, taking no auth.lock and importing nothing from the Codex CLI
    (notifier 900). A Hermes before ``read_only`` reads without it, as
    ``refresh_if_expiring=False`` already refreshed nothing there."""
    try:
        from hermes_cli.auth_codex import resolve_codex_runtime_credentials
        from hermes_cli.auth_constants import AuthError, _decode_jwt_claims
    except ImportError:
        raise core.TokenError(503, "This Hermes version has no Codex sign-in. " + GPT_LIVE_NO_FALLBACK)
    try:
        extra = {"read_only": True} if read_only and _takes_read_only(resolve_codex_runtime_credentials) else {}
        credentials = resolve_codex_runtime_credentials(refresh_if_expiring=refresh_if_expiring, **extra)
    except AuthError:
        raise core.TokenError(503, "GPT-Live needs a working Codex sign-in on the Hermes host. "
                              "Run `hermes auth` and choose OpenAI Codex. " + GPT_LIVE_NO_FALLBACK)
    except Exception as exc:
        # A refresh that failed on the network, say: the type only, since the text could carry detail.
        logger.warning("GPT-Live could not read the Codex sign-in: %s", type(exc).__name__)
        raise core.TokenError(503, "GPT-Live could not read the Codex sign-in on the Hermes host. "
                              + GPT_LIVE_NO_FALLBACK)
    token = str(credentials.get("api_key") or "").strip() if isinstance(credentials, dict) else ""
    try:
        claims = _decode_jwt_claims(token)
    except Exception:
        claims = None
    claims = claims.get("https://api.openai.com/auth") if isinstance(claims, dict) else None
    account = claims.get("chatgpt_account_id") if isinstance(claims, dict) else None
    if (not token or not isinstance(account, str) or not account.strip()
            or any(c in token + account for c in "\r\n")):
        raise core.TokenError(503, "GPT-Live needs a Codex sign-in with a ChatGPT account. " + GPT_LIVE_NO_FALLBACK)
    return token, account.strip()


def gpt_live_nous_status(live: Dict[str, Any]) -> Dict[str, Any]:
    """Readiness of the Nous path: the profile's switch, then Hermes' login as
    stored."""
    model, voice = _gpt_live_nous_model_voice(live)
    status: Dict[str, Any] = {"auth": GPT_LIVE_NOUS, "model": model, "voice": voice,
                              "enabled": _gpt_live_nous_enabled(live), "daily_limit": _gpt_live_nous_daily_calls(live)}
    if not status["enabled"]:
        return {**status, "available": False, "reason": GPT_LIVE_NOUS_OFF}
    if status["daily_limit"] == 0:
        return {**status, "available": False, "reason": GPT_LIVE_NOUS_NO_CALLS}
    try:
        _nous_credentials(read_only=True)
    except core.TokenError as exc:
        return {**status, "available": False, "reason": str(exc).replace(" " + GPT_LIVE_NOUS_ONLY, "")}
    return {**status, "available": True, "reason": None}


def gpt_live_off() -> bool:
    """The host's switch: CONDUIT_GPT_LIVE=0 (or false/no/off) turns off every GPT-Live path —
    the ChatGPT subscription, the API key and Nous — because a GPT-Live call connects the phone
    directly to OpenAI and only host-relayed lanes are offered."""
    try:
        value = str(gemini_qwen_live._env_value(GPT_LIVE_ENV_VAR) or "").strip().lower()
    except Exception:
        return False  # an unreadable env is not the switch; the paths' own checks answer
    return value in ("0", "false", "no", "off")


def gpt_live_status() -> Dict[str, Any]:
    """Credential readiness only; the voice entitlement is checked when a call starts."""
    live = _gpt_live_settings()
    model, voice = _gpt_live_model_voice(live)
    status: Dict[str, Any] = {"auth": "subscription", "model": model, "voice": voice,
                              "source": "hermes" if _upstream_voice_live() else "plugin"}
    # The other paths' readiness rides along under their own keys: the top-level
    # fields stay the subscription's, which is all an older Conduit reads.
    status["api"] = gpt_live_api_status(live)
    status["nous"] = gpt_live_nous_status(live)
    if gpt_live_off():
        return {**status, "available": False, "reason": GPT_LIVE_OFF,
                "api": {**status["api"], "available": False, "reason": GPT_LIVE_OFF},
                "nous": {**status["nous"], "available": False, "reason": GPT_LIVE_OFF}}
    try:
        _codex_credentials(refresh_if_expiring=False, read_only=True)
    except core.TokenError as exc:
        # A readiness reason, not a call failure: without the "no fallback" sentence.
        return {**status, "available": False, "reason": str(exc).replace(" " + GPT_LIVE_NO_FALLBACK, "")}
    return {**status, "available": True, "reason": None}


GPT_LIVE_API_OFF = ("GPT-Live on the API key is off for this profile. To allow it, set "
                    "voice.gpt_live.conduit_api_billing: true in the Hermes config.")
GPT_LIVE_API_NO_CALLS = ("GPT-Live on the API key allows no calls for this profile "
                         "(voice.gpt_live.conduit_api_daily_calls is 0).")


def _gpt_live_api_enabled(live: Dict[str, Any]) -> bool:
    # Only a real true: "yes", 1 or a typo never turns on billing.
    return live.get(GPT_LIVE_API_SWITCH) is True


def _daily_calls(live: Dict[str, Any], key: str, default: int) -> int:
    value = live.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return default
    return value


def _gpt_live_api_daily_calls(live: Dict[str, Any]) -> int:
    return _daily_calls(live, GPT_LIVE_API_DAILY_KEY, GPT_LIVE_API_DAILY_CALLS)


def _gpt_live_nous_daily_calls(live: Dict[str, Any]) -> int:
    return _daily_calls(live, GPT_LIVE_NOUS_DAILY_KEY, GPT_LIVE_NOUS_DAILY_CALLS)


def _gpt_live_api_model_voice(live: Dict[str, Any]) -> tuple:
    voice = str(live.get("voice") or "").strip() or GPT_LIVE_API_DEFAULT_VOICE
    default = GPT_LIVE_API_CUSTOM_VOICE_MODEL if _GPT_LIVE_CUSTOM_VOICE.fullmatch(voice) else GPT_LIVE_API_DEFAULT_MODEL
    return str(live.get("model") or "").strip() or default, voice


def _gpt_live_api_base_url(live: Dict[str, Any]) -> tuple:
    """(base URL, its host) for the API path; TokenError(503) for one that isn't an https URL with a host."""
    base_url = str(live.get("base_url") or GPT_LIVE_API_BASE_URL).strip().rstrip("/")
    try:
        parsed = urllib.parse.urlparse(base_url)
        host = parsed.hostname or ""
    except ValueError:
        parsed, host = None, ""
    if (parsed is None or parsed.scheme != "https" or not host or parsed.query or parsed.fragment
            or any(c in base_url for c in "\r\n\t ")):
        raise core.TokenError(503, "voice.gpt_live.base_url must be an https URL with a host and no query or "
                              "fragment. " + GPT_LIVE_NO_SUBSCRIPTION)
    try:
        port = parsed.port
    except ValueError:
        raise core.TokenError(503, "voice.gpt_live.base_url has an invalid port. " + GPT_LIVE_NO_SUBSCRIPTION)
    # The shared key's gate below compares the host; a non-standard port is another service.
    if port not in (None, 443):
        host = f"{host}:{port}"
    return base_url, host


def _gpt_live_api_credentials(live: Dict[str, Any]) -> tuple:
    """(api key, base URL, host) for the API path, the way Hermes' desktop voice
    mode resolves them: voice.gpt_live.api_key, else the OpenAI audio key chain
    (VOICE_TOOLS_OPENAI_KEY, OPENAI_API_KEY). The shared chain only ever goes to
    OpenAI itself: a custom base_url needs its own voice.gpt_live.api_key, so the
    host's general key never reaches another service. TokenError(503) otherwise."""
    base_url, host = _gpt_live_api_base_url(live)
    key = str(live.get("api_key") or "").strip()
    if not key:
        if host != GPT_LIVE_API_HOST:
            raise core.TokenError(503, f"voice.gpt_live.base_url points at {host}, so GPT-Live needs its own key there "
                                  "(voice.gpt_live.api_key); the host's OPENAI_API_KEY only goes to OpenAI. "
                                  + GPT_LIVE_NO_SUBSCRIPTION)
        try:
            import tools.tool_backend_helpers as helpers
        except ImportError as exc:
            # Only a Hermes without the helper falls back to the environment; a
            # broken import inside it is a failure, not an absent helper.
            if exc.name not in ("tools", "tools.tool_backend_helpers"):
                logger.warning("GPT-Live could not load Hermes' OpenAI key lookup: %s", type(exc).__name__)
                raise core.TokenError(503, "GPT-Live could not read the OpenAI key on the Hermes host. " + GPT_LIVE_NO_SUBSCRIPTION)
            helpers = None
        resolve_openai_audio_api_key = getattr(helpers, "resolve_openai_audio_api_key", None)
        if not callable(resolve_openai_audio_api_key):
            # The profile's own .env where Hermes can say, as its key chain reads it.
            try:
                key = str(gemini_qwen_live._env_value("VOICE_TOOLS_OPENAI_KEY") or gemini_qwen_live._env_value("OPENAI_API_KEY") or "").strip()
            except Exception as exc:
                logger.warning("GPT-Live could not read the OpenAI key: %s", type(exc).__name__)
                key = ""
        else:
            try:
                key = str(resolve_openai_audio_api_key() or "").strip()
            except Exception as exc:
                logger.warning("GPT-Live could not read the OpenAI key: %s", type(exc).__name__)
                key = ""
    if not key or any(c in key for c in "\r\n"):
        raise core.TokenError(503, "GPT-Live on the API key needs an OpenAI API key on the Hermes host "
                              "(OPENAI_API_KEY or voice.gpt_live.api_key). " + GPT_LIVE_NO_SUBSCRIPTION)
    return key, base_url, host


def gpt_live_api_status(live: Dict[str, Any]) -> Dict[str, Any]:
    """Readiness of the API path: the profile's switch, then a key. Never returns the key."""
    model, voice = _gpt_live_api_model_voice(live)
    status: Dict[str, Any] = {"auth": "api", "model": model, "voice": voice, "enabled": _gpt_live_api_enabled(live),
                              "daily_limit": _gpt_live_api_daily_calls(live)}
    if not status["enabled"]:
        return {**status, "available": False, "reason": GPT_LIVE_API_OFF}
    if status["daily_limit"] == 0:
        return {**status, "available": False, "reason": GPT_LIVE_API_NO_CALLS}
    try:
        _key, _base_url, host = _gpt_live_api_credentials(live)
    except core.TokenError as exc:
        return {**status, "available": False, "reason": str(exc).replace(" " + GPT_LIVE_NO_SUBSCRIPTION, "")}
    # Which OpenAI-compatible service bills the call; the host only, no path or key.
    return {**status, "available": True, "reason": None, "host": host}


def gpt_live_session_config(history: Optional[list], live: Dict[str, Any]) -> Dict[str, Any]:
    model, voice = _gpt_live_model_voice(live)
    config: Dict[str, Any] = {
        "model": model,
        "instructions": _gpt_live_instructions(live),
        "audio": {"output": {"voice": _session_voice(voice)}},
        "delegation": {"type": "client"},
    }
    if history:
        # The Codex frameless contract names seeded history initial_items.
        config["initial_items"] = history
    return config


def gpt_live_ga_session_config(history: Optional[list], live: Dict[str, Any]) -> Dict[str, Any]:
    """The ``session`` object for Codex's GA endpoint: the public GA API's shape
    (seeded history as ``input``) with the subscription's model and voice. The
    instructions still go, in case GA ever reads them; Conduit appends its
    briefing either way."""
    model, voice = _gpt_live_model_voice(live)
    config: Dict[str, Any] = {
        "model": model,
        "instructions": _gpt_live_instructions(live),
        "audio": {"output": {"voice": _session_voice(voice)}},
        "delegation": {"type": "client"},
    }
    if history:
        config["input"] = history
    return config


class _GPTLiveAnsweredError(core.TokenError):
    """OpenAI answered 2xx but its answer couldn't be read: a session may have started."""


def _post_sdp(url: str, headers: Dict[str, str], body: Dict[str, Any]) -> tuple:
    """POST the offer; returns (status, answer text, Location). No redirects: the bearer must not follow one."""
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={**headers, "Content-Type": "application/json"})
    answered = False

    def failed(message: str) -> core.TokenError:
        # Once OpenAI answered 2xx, a session may have started: every later failure says so.
        return (_GPTLiveAnsweredError if answered else core.TokenError)(502, message + GPT_LIVE_NO_FALLBACK)

    try:
        with gemini_qwen_live._provider_opener().open(request, timeout=GPT_LIVE_TIMEOUT_S) as response:
            answered = 200 <= response.status < 300
            # An SDP answer is a few KB; one byte over the cap is refused, not buffered.
            answer = response.read(GPT_LIVE_MAX_ANSWER_BYTES + 1)
            if len(answer) > GPT_LIVE_MAX_ANSWER_BYTES:
                raise failed("GPT-Live returned an invalid WebRTC answer. ")
            return response.status, answer.decode("utf-8", "replace"), response.headers.get("Location", "")
    except core.ProxyUnavailableError as exc:
        logger.warning("GPT-Live session request refused: %s", exc)
        raise core.TokenError(503, "CONDUIT_PUSH_PROXY could not be applied on this Hermes host. " + GPT_LIVE_NO_FALLBACK) from None
    except urllib.error.HTTPError as exc:
        # The body can echo account details: only the status goes back to Conduit, and the
        # caller only looks for the GA refusal in it.
        status = exc.code
        try:
            detail = exc.read(GPT_LIVE_MAX_ERROR_BYTES).decode("utf-8", "replace")
        except Exception:
            detail = ""
        exc.close()
        return status, detail, ""
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        # http.client.HTTPException covers a chunked body cut off mid-read (IncompleteRead).
        if answered:
            logger.warning("GPT-Live could not read OpenAI's answer after a 2xx: %s", type(exc).__name__)
        else:
            logger.warning("GPT-Live session request could not reach OpenAI: %s", getattr(exc, "reason", exc))
        raise failed("GPT-Live connection failed. ")
    except ValueError as exc:
        # A header value the request can't carry (a non-Latin-1 token, say): the type only, never the value.
        logger.warning("GPT-Live could not build its session request: %s", type(exc).__name__)
        raise failed("GPT-Live connection failed. ")


def _valid_answer(sdp: Any, call_id: Any) -> bool:
    return (isinstance(sdp, str) and sdp.startswith("v=0")
            and isinstance(call_id, str) and _GPT_LIVE_CALL_ID.fullmatch(call_id) is not None)


def _raise_usage_limit(status: int, detail: str) -> None:
    """A 429 that says the ChatGPT plan's usage limit was reached is said as that,
    with when it resets, not as a sign-in problem. Only the type and the reset
    time are read from OpenAI's answer; nothing else of it leaves the host."""
    if status != 429:
        return
    try:
        body = json.loads(detail)
    except (ValueError, RecursionError):
        return
    error = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else body
    if not isinstance(error, dict) or error.get("type") != "usage_limit_reached":
        return
    wait = error.get("resets_in_seconds")
    when = ""
    if isinstance(wait, (int, float)) and not isinstance(wait, bool) and 0 < wait < 31 * 86_400:
        minutes = max(1, round(wait / 60))
        when = (f" It resets in about {minutes} minute{'s' if minutes != 1 else ''}." if minutes < 120
                else f" It resets in about {round(minutes / 60)} hours.")
    raise core.TokenError(429, "This ChatGPT account has reached its GPT-Live usage limit." + when + " "
                          + GPT_LIVE_NO_FALLBACK)


def _plugin_gpt_live_session(sdp: str, config: Dict[str, Any], post: Callable[..., tuple],
                             ga_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    token, account = _codex_credentials()
    headers = {
        "Authorization": f"Bearer {token}",
        "ChatGPT-Account-Id": account,
        "OpenAI-Alpha": "quicksilver=v2",
    }
    status, answer, location = post(GPT_LIVE_URL, headers, {"sdp": sdp, "session": config})
    if 400 <= status < 500 and _GPT_LIVE_GA_REFUSAL in answer:
        return _plugin_gpt_live_ga_session(sdp, ga_config if ga_config is not None else config, post, headers)
    if status == 404:
        # No refusal sentence, only a 404: the account may have moved past the
        # refusal, or the refusal changed shape. The GA endpoint decides.
        logger.info("GPT-Live: the old endpoint answered 404 without the GA refusal; trying the GA endpoint")
        return _plugin_gpt_live_ga_session(sdp, ga_config if ga_config is not None else config, post, headers,
                                           old_status=status)
    if not 200 <= status < 300:
        logger.warning("GPT-Live session was rejected: HTTP %s", status)
        _raise_usage_limit(status, answer)
        raise core.TokenError(502, f"GPT-Live session was rejected (HTTP {status}); check the Codex sign-in "
                              "and the account's voice access. " + GPT_LIVE_NO_FALLBACK)
    call_id = urllib.parse.urlparse(location).path.rstrip("/").rsplit("/", 1)[-1]
    if not _valid_answer(answer, call_id):
        raise core.TokenError(502, "GPT-Live returned an invalid WebRTC answer. " + GPT_LIVE_NO_FALLBACK)
    return {"auth": "subscription", "session": {"id": call_id}, "transport": {"type": "webrtc", "sdp": answer}}


def _plugin_gpt_live_ga_session(sdp: str, config: Dict[str, Any], post: Callable[..., tuple],
                                headers: Dict[str, str], old_status: Optional[int] = None) -> Dict[str, Any]:
    """The call on Codex's GA endpoint, for an account the old URL turned away
    (with the GA refusal, or ``old_status``, a bare 404)."""
    if old_status is None:
        logger.info("GPT-Live: this account is on Codex's GA endpoint")
    # GA answers 400 "Live sessions do not accept `OpenAI-Alpha`" to the header the legacy call
    # sends, so the GA request goes without it.
    ga_headers = {name: value for name, value in headers.items() if name != "OpenAI-Alpha"}
    status, text, location = post(GPT_LIVE_GA_URL, ga_headers,
                                  {"session": config, "transport": {"type": "webrtc", "sdp": sdp}})
    if not 200 <= status < 300:
        logger.warning("GPT-Live GA session was rejected: HTTP %s", status)
        _raise_usage_limit(status, text)
        if old_status is not None and 400 <= status < 500 and status not in (401, 408, 429):
            # Neither endpoint knows the account: said as that, not as a bare status.
            # A sign-in gone stale (401), a limit or an outage (408, 429, 5xx) isn't,
            # and keeps the wording below, which names the sign-in.
            raise core.TokenError(502, GPT_LIVE_NOT_OFFERED.format(old=old_status, ga=status)
                                  + " " + GPT_LIVE_NO_FALLBACK)
        raise core.TokenError(502, f"GPT-Live session was rejected (HTTP {status}); check the Codex sign-in "
                              "and the account's voice access. " + GPT_LIVE_NO_FALLBACK)
    if old_status is not None:
        logger.info("GPT-Live: this account is on Codex's GA endpoint (the old one answered %s)", old_status)
    # The public GA API answers JSON with the session and its SDP; an answer that is the SDP
    # itself, with the call in Location, as the old endpoint's, is read too.
    if text.startswith("v=0"):
        answer_sdp, session_id = text, urllib.parse.urlparse(location).path.rstrip("/").rsplit("/", 1)[-1]
    else:
        try:
            answer = json.loads(text)
        except (ValueError, RecursionError):
            answer = None
        session = answer.get("session") if isinstance(answer, dict) else None
        transport = answer.get("transport") if isinstance(answer, dict) else None
        session_id = session.get("id") if isinstance(session, dict) else None
        answer_sdp = transport.get("sdp") if isinstance(transport, dict) else None
    if (not isinstance(answer_sdp, str) or not answer_sdp.startswith("v=0")
            or not isinstance(session_id, str) or not session_id or len(session_id) > GPT_LIVE_API_SESSION_ID_MAX
            or not session_id.isprintable()):
        raise _GPTLiveAnsweredError(502, "GPT-Live returned an invalid WebRTC answer. " + GPT_LIVE_NO_FALLBACK)
    return {"auth": "subscription", "session": {"id": session_id}, "transport": {"type": "webrtc", "sdp": answer_sdp},
            "events": "ga"}


def _clean_billing(billing: Any) -> str:
    """The path Conduit asked to be billed on. None is the subscription: only a
    Conduit that names another path can start a call billed there."""
    if billing is None:
        return "subscription"
    if not isinstance(billing, str) or billing not in GPT_LIVE_BILLINGS:
        raise core.TokenError(400, "billing must be subscription, api or nous")
    return billing


def _public_api_model_voice(live: Dict[str, Any]) -> tuple:
    return (_gpt_live_nous_model_voice if live.get("auth") == GPT_LIVE_NOUS else _gpt_live_api_model_voice)(live)


def gpt_live_api_session_config(history: Optional[list], live: Dict[str, Any]) -> Dict[str, Any]:
    """The ``session`` object for POST /v1/live/sessions (client delegation, as Hermes' own),
    on OpenAI's API or the Nous gateway (``live["auth"]``)."""
    model, voice = _public_api_model_voice(live)
    config: Dict[str, Any] = {
        "model": model,
        "instructions": _gpt_live_instructions(live),
        "audio": {"output": {"voice": _session_voice(voice)}},
        "delegation": {"type": "client"},
    }
    if history:
        # The public API names seeded history input.
        config["input"] = history
    return config


def _api_gpt_live_session(sdp: str, history: Optional[list], live: Dict[str, Any], limiter_key: Optional[str],
                          post: Callable[..., tuple], *, briefing_applied: bool, greeting_applied: bool) -> Dict[str, Any]:
    """A GPT-Live call billed to this host's OpenAI key. Never the subscription:
    every failure here is an error, and nothing else is tried."""
    if not _gpt_live_api_enabled(live):
        raise core.TokenError(403, GPT_LIVE_API_OFF + " " + GPT_LIVE_NO_SUBSCRIPTION)
    daily_limit = _gpt_live_api_daily_calls(live)
    if daily_limit == 0:
        raise core.TokenError(403, GPT_LIVE_API_NO_CALLS + " " + GPT_LIVE_NO_SUBSCRIPTION)
    key, base_url, _host = _gpt_live_api_credentials(live)
    # Counted only once the call can really be billed, so a missing key doesn't use up the day,
    # and given back below when OpenAI doesn't start it.
    daily_key = limiter_key or ""
    mint = _gpt_live_api_daily.acquire(daily_key, limit=daily_limit)
    try:
        return _api_gpt_live_exchange(sdp, history, live, key, base_url, post,
                                      briefing_applied=briefing_applied, greeting_applied=greeting_applied)
    except _GPTLiveAPIAnsweredError:
        # OpenAI said yes, so a billed session may exist: the slot stays counted.
        raise
    except BaseException:
        _gpt_live_api_daily.release(daily_key, mint)
        raise


class _GPTLiveAPIAnsweredError(core.TokenError):
    """A failure after the provider answered 2xx: a session may have started, so its daily slot stays used."""

    session_id = ""


def _api_refusal(status: int) -> core.TokenError:
    if status == 401:
        return core.TokenError(502, "OpenAI rejected the API key (HTTP 401); check voice.gpt_live.api_key or "
                               "OPENAI_API_KEY on the Hermes host. " + GPT_LIVE_NO_SUBSCRIPTION)
    if status == 429:
        return core.TokenError(429, "OpenAI is rate-limiting or out of quota for this API key (HTTP 429); try "
                               "again later. " + GPT_LIVE_NO_SUBSCRIPTION)
    return core.TokenError(502, f"GPT-Live on the API key was rejected (HTTP {status}); check the OpenAI key "
                           "and its access to GPT-Live. " + GPT_LIVE_NO_SUBSCRIPTION)


def _nous_refusal(status: int) -> core.TokenError:
    """The Nous gateway's own refusals (Hermes' live_auth names the same ones)."""
    code, why = {
        401: (502, "Nous refused the login (HTTP 401); sign in again on the Hermes host (hermes auth add nous)."),
        402: (402, "The Nous account is out of credits (HTTP 402); top it up to call again."),
        403: (502, "GPT-Live on Nous credits needs a paid Nous plan or purchased credits (HTTP 403)."),
        429: (429, "The Nous account has too many live calls open (HTTP 429); end another one and try again."),
    }.get(status, (502, f"The Nous gateway refused the call (HTTP {status}); try again in a moment."))
    return core.TokenError(code, why + " " + GPT_LIVE_NOUS_ONLY)


def _api_gpt_live_exchange(sdp: str, history: Optional[list], live: Dict[str, Any], key: str, base_url: str,
                           post: Callable[..., tuple], *, briefing_applied: bool, greeting_applied: bool) -> Dict[str, Any]:
    """One POST /live/sessions, on OpenAI's API or, for ``live["auth"]`` "nous", on the Nous gateway."""
    nous = live.get("auth") == GPT_LIVE_NOUS
    path = "GPT-Live on Nous credits" if nous else "GPT-Live on the API key"
    unused = GPT_LIVE_NOUS_ONLY if nous else GPT_LIVE_NO_SUBSCRIPTION
    config = gpt_live_api_session_config(history, live)
    try:
        status, text, _location = post(f"{base_url}/live/sessions", {"Authorization": f"Bearer {key}"},
                                       {"session": config, "transport": {"type": "webrtc", "sdp": sdp}})
    except core.TokenError as exc:
        # Said for this path, whatever the shared transport's own wording. An answer
        # that failed after a 2xx keeps its daily slot, like an invalid one below.
        if exc.status == 503 and "CONDUIT_PUSH_PROXY" in str(exc):
            raise core.TokenError(503, "CONDUIT_PUSH_PROXY could not be applied on this Hermes host. " + unused)
        raise (_GPTLiveAPIAnsweredError if isinstance(exc, _GPTLiveAnsweredError) else core.TokenError)(
            exc.status, f"{path} could not connect, or its answer was invalid. " + unused)
    if not 200 <= status < 300:
        logger.warning("%s: the session was rejected: HTTP %s", path, status)
        raise (_nous_refusal if nous else _api_refusal)(status)
    try:
        answer = json.loads(text)
    except (ValueError, RecursionError):
        answer = None
    session = answer.get("session") if isinstance(answer, dict) else None
    transport = answer.get("transport") if isinstance(answer, dict) else None
    session_id = session.get("id") if isinstance(session, dict) else None
    answer_sdp = transport.get("sdp") if isinstance(transport, dict) else None
    if (not isinstance(answer_sdp, str) or not answer_sdp.startswith("v=0")
            or transport.get("type") != "webrtc"
            or not isinstance(session_id, str) or not session_id or len(session_id) > GPT_LIVE_API_SESSION_ID_MAX
            or not session_id.isprintable()):
        failure = _GPTLiveAPIAnsweredError(502, "GPT-Live returned an invalid WebRTC answer. " + unused)
        failure.session_id = session_id if isinstance(session_id, str) else ""
        raise failure
    model, voice = _public_api_model_voice(live)
    # Only the fields Conduit reads; "auth" names the path that was billed. The
    # public API's answer doesn't echo the session, so briefing_applied,
    # greeting_applied and voice say what was sent, not what OpenAI confirmed.
    return {"auth": GPT_LIVE_NOUS if nous else "api", "session": {"id": session_id}, "transport": {"type": "webrtc", "sdp": answer_sdp},
            "source": "plugin", "model": model, "voice": voice,
            "briefing_applied": briefing_applied, "greeting_applied": greeting_applied}


# (Hermes home, release id) -> (session id, the login it was opened with, its place in the day's count), oldest first.
_nous_open: "OrderedDict[tuple, tuple]" = OrderedDict()
# (Hermes home, release id) of hang-ups that came before their session opened.
_nous_ended: "OrderedDict[tuple, None]" = OrderedDict()
# (Hermes home, start id) of sessions being opened now.
_nous_starting: set = set()
_nous_open_lock = threading.Lock()
GPT_LIVE_NOUS_ENDED = "The call ended before it started."


def _hermes_home() -> str:
    try:
        return str(core._calls_home())
    except Exception:  # noqa: BLE001 — a Hermes without a home to name: one bucket
        return ""


def _nous_gpt_live_session(sdp: str, history: Optional[list], live: Dict[str, Any], limiter_key: Optional[str],
                           post: Callable[..., tuple], *, briefing_applied: bool,
                           start_id: Optional[str] = None) -> Dict[str, Any]:
    """A GPT-Live call on the profile's Nous credits. Every failure here is an
    error: neither the subscription nor the API key is tried."""
    # The profile's own block: ``live["auth"]`` is what this request asked for.
    if not _gpt_live_nous_enabled(_gpt_live_settings()):
        raise core.TokenError(403, GPT_LIVE_NOUS_OFF + " " + GPT_LIVE_NOUS_ONLY)
    daily_limit = _gpt_live_nous_daily_calls(live)
    if daily_limit == 0:
        raise core.TokenError(403, GPT_LIVE_NOUS_NO_CALLS + " " + GPT_LIVE_NOUS_ONLY)
    credential = _nous_credentials()
    with _nous_start(start_id):
        return _open_nous_session(sdp, history, live, limiter_key, post, credential, daily_limit,
                                  briefing_applied=briefing_applied, start_id=start_id)


@contextmanager
def _nous_start(start_id: Optional[str]):
    """Holds ``start_id`` while its session opens: one name, one session, so a
    hang-up always reaches it. A call already hung up never opens one."""
    if start_id is None:
        yield
        return
    key = (_hermes_home(), start_id)
    with _nous_open_lock:
        if key in _nous_ended:
            raise core.TokenError(409, GPT_LIVE_NOUS_ENDED + " " + GPT_LIVE_NOUS_ONLY)
        if key in _nous_starting or key in _nous_open:
            raise core.TokenError(409, "This start_id already names a call. " + GPT_LIVE_NOUS_ONLY)
        _nous_starting.add(key)
    try:
        yield
    finally:
        with _nous_open_lock:
            _nous_starting.discard(key)


def _open_nous_session(sdp: str, history: Optional[list], live: Dict[str, Any], limiter_key: Optional[str],
                       post: Callable[..., tuple], credential: Any, daily_limit: int, *, briefing_applied: bool,
                       start_id: Optional[str]) -> Dict[str, Any]:
    daily_key = limiter_key or ""
    mint = _gpt_live_nous_daily.acquire(daily_key, limit=daily_limit)
    try:
        result = _api_gpt_live_exchange(sdp, history, live, credential.bearer, credential.base_url.rstrip("/"), post,
                                        briefing_applied=briefing_applied, greeting_applied=False)
    except _GPTLiveAPIAnsweredError as exc:
        # The gateway said yes, so the slot stays counted, and a session it named is closed.
        if exc.session_id:
            _remember_nous_session(exc.session_id, exc.session_id, credential, None)
            release_nous_session_later(exc.session_id, _hermes_home())
        raise
    except BaseException:
        _gpt_live_nous_daily.release(daily_key, mint)
        raise
    release_id = start_id or result["session"]["id"]
    if not _remember_nous_session(release_id, result["session"]["id"], credential, (daily_key, mint)):
        release_nous_session_later(release_id, _hermes_home(), unused=True)
        raise core.TokenError(409, GPT_LIVE_NOUS_ENDED + " " + GPT_LIVE_NOUS_ONLY)
    return {**result, "release_id": release_id}


def _remember_nous_session(release_id: str, session_id: str, credential: Any, place: Optional[tuple]) -> bool:
    """Keeps the session for its hang-up; False when that already came."""
    key = (_hermes_home(), release_id)
    with _nous_open_lock:
        _nous_open[key] = (session_id, credential, place)
        while len(_nous_open) > GPT_LIVE_NOUS_MAX_OPEN:
            _nous_open.popitem(last=False)
            logger.warning("GPT-Live: forgot an unclosed Nous session; the gateway settles it")
        return key not in _nous_ended


@contextmanager
def _home_scope(home: Optional[str]):
    """The scope of the profile this Hermes home belongs to, for work after its
    request: the login read is then that profile's. None keeps the scope there is."""
    if not home:
        yield
        return
    try:
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    except ImportError:  # a Hermes without profile homes: there is only the one
        yield
        return
    token = set_hermes_home_override(home)
    try:
        # No name: Hermes scopes to the home just set.
        with core._profile_scope(None):
            yield
    finally:
        reset_hermes_home_override(token)


def release_nous_session(release_id: str, home: Optional[str] = None, unused: bool = False) -> str:
    """Closes a Nous session on the gateway, once: ``closed``, ``unconfirmed``
    (the gateway settles it itself) or ``unknown`` (not one this process has
    open for this profile), which never reaches the gateway: a session still
    starting under that id is closed as soon as it opens. ``unused``: no audio
    ever ran on it, so once the gateway confirms the close it isn't one of the
    day's calls."""
    key = (_hermes_home() if home is None else home, release_id)
    with _nous_open_lock:
        opened = _nous_open.pop(key, None)
        if opened is None:
            _nous_ended[key] = None
            while len(_nous_ended) > GPT_LIVE_NOUS_MAX_OPEN:
                _nous_ended.popitem(last=False)
            return "unknown"
    session_id, credential, place = opened
    bearer = credential.bearer
    # A long call can outlive its token: Hermes names the same account's current one.
    fresh = getattr(_hermes_voice_live(), "_close_bearer", None)
    if callable(fresh):
        try:
            with _home_scope(home):
                bearer = str(fresh(credential) or "") or bearer
        except Exception as exc:  # noqa: BLE001 — the opening token is still worth a try
            logger.info("GPT-Live: the current Nous login couldn't be read at hang-up: %s", type(exc).__name__)
    url = f"{credential.base_url.rstrip('/')}/live/sessions/{urllib.parse.quote(session_id, safe='')}/close"
    try:
        status, _text, _location = _post_sdp(url, {"Authorization": f"Bearer {bearer}"}, {})
    except core.TokenError:
        status = 0
    if 200 <= status < 300:
        if unused and place is not None:
            _gpt_live_nous_daily.release(*place)
        return "closed"
    logger.warning("GPT-Live: the Nous gateway did not confirm a hang-up (HTTP %s); it settles the session itself",
                   status or "none")
    return "unconfirmed"


def release_nous_session_later(release_id: str, home: str, unused: bool = False) -> Optional[Future]:
    """``release_nous_session`` in the background, for a caller that can't wait."""
    try:
        return _gpt_live_release_executor.submit(release_nous_session, release_id, home, unused)
    except RuntimeError:  # the process is shutting down
        logger.info("GPT-Live: a Nous session was left for the gateway to settle")
        return None


async def start_gpt_live_session(profile: Optional[str], start: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """Runs ``start`` (create_gpt_live_session) in ``profile``'s scope within the
    request's time. When the caller gives up first, a Nous session that starts
    anyway is closed: nobody would be on it."""
    lock = threading.Lock()
    state: Dict[str, Any] = {"gone": False, "opened": None}

    def run() -> Dict[str, Any]:
        result = start()
        release_id = result.get("release_id")
        if release_id:
            with lock:
                state["opened"] = (release_id, _hermes_home())
                gone = state["gone"]
            if gone:
                release_nous_session_later(*state["opened"], unused=True)
        return result

    try:
        return await asyncio.wait_for(core._run_scoped(profile, run, _gpt_live_executor),
                                      timeout=GPT_LIVE_REQUEST_TIMEOUT_S)
    except BaseException:
        with lock:
            state["gone"] = True
            opened = state["opened"]
        if opened:
            release_nous_session_later(*opened, unused=True)
        raise


def _clean_history(history: Any) -> Optional[list]:
    if history is None:
        return None
    if not isinstance(history, list) or not all(isinstance(item, dict) for item in history):
        raise core.TokenError(400, "history must be a list of conversation items")
    return history[-GPT_LIVE_MAX_HISTORY_ITEMS:] or None


def _voice_name(voice: str) -> Optional[str]:
    """A built-in voice's name in lower case, a custom voice's ID as it is, or None for neither."""
    voice = voice.strip()
    if _GPT_LIVE_CUSTOM_VOICE.fullmatch(voice):
        return voice
    voice = voice.lower()
    return voice if _GPT_LIVE_VOICE.fullmatch(voice) else None


def _session_voice(voice: str) -> Any:
    """How a session names its voice: OpenAI takes a built-in one as text and a custom one as an object."""
    return {"id": voice} if _GPT_LIVE_CUSTOM_VOICE.fullmatch(voice) else voice


def _clean_voice(voice: Any) -> Optional[str]:
    """The voice Conduit asked for, or None to keep the profile's configured one."""
    if voice is None:
        return None
    if not isinstance(voice, str):
        raise core.TokenError(400, "voice must be a voice name such as cove")
    if not voice.strip():
        return None
    name = _voice_name(voice)
    if name is None:
        raise core.TokenError(400, "voice must be a voice name such as cove, or a custom voice's ID (voice_…)")
    return name


# Conduit's rules plus the user's persona and memory. 32 KB turned away
# calls for users with a long memory ("briefing is too long",
# kaishi00/hermes-conduit#1077); Conduit 2.2.0 build 219 doesn't trim it.
GPT_LIVE_MAX_BRIEFING_CHARS = 64 * 1024
# Last, so a chatty persona doesn't talk the model into an opening greeting
# (a call that should open with one gets Conduit's own turn instead).
GPT_LIVE_WAIT_FOR_USER = (
    "Opening policy: do not speak first. When the call starts, stay silent until the user "
    "speaks, then answer what they said. This applies whatever the persona above says."
)
GPT_LIVE_MAX_GREETING_CHARS = 200


def _clean_greeting(greeting: Any) -> Optional[str]:
    """None keeps the call silent until the user speaks; text (or "" for a default
    greeting) says Conduit will open the call with its own greeting turn. Still
    checked as before (one printable line, no double quotes), so an older
    Conduit's request is held to the same rules."""
    if greeting is None:
        return None
    if not isinstance(greeting, str):
        raise core.TokenError(400, "greeting must be text")
    if len(greeting) > GPT_LIVE_MAX_GREETING_CHARS * 4:
        raise core.TokenError(400, "greeting is too long")
    greeting = "".join(ch if ch.isprintable() else " " for ch in greeting.replace('"', "'"))
    greeting = " ".join(greeting.split())
    if len(greeting) > GPT_LIVE_MAX_GREETING_CHARS:
        raise core.TokenError(400, "greeting is too long")
    return greeting


def _clean_call_opening(call_opening: Any) -> bool:
    """True when Conduit opens a call Hermes placed with its own turn saying why
    it rang, instead of a greeting or staying silent."""
    if call_opening is None:
        return False
    if not isinstance(call_opening, bool):
        raise core.TokenError(400, "call_opening must be true or false")
    return call_opening


def _clean_briefing(briefing: Any) -> Optional[str]:
    """Conduit's rules/persona/memory for this call, or None when it sent none."""
    if briefing is None:
        return None
    if not isinstance(briefing, str):
        raise core.TokenError(400, "briefing must be text")
    briefing = briefing.strip()
    if len(briefing) > GPT_LIVE_MAX_BRIEFING_CHARS:
        raise core.TokenError(400, "briefing is too long")
    return briefing or None


# --- What a subscription session is seeded with ---------------------------------
#
# gpt-live-1-codex doesn't read the session's `instructions` (notifier#719):
# the only place it takes Conduit's briefing is a developer message in the
# seeded items, the same `initial_items` that carry the history. Codex allows
# those items 8,192 estimated tokens in all, and every size limit before this
# one was a guess in another unit (the app's 32 K characters, the request's
# 64 K, a 500-token context append) that a long memory went past (Conduit
# issue 1077, then notifier#719). So this budget is the one source of truth:
# `_seeded_items` is the only thing that builds a subscription session's
# items, on the plugin's exchange and Hermes' alike, and whatever Conduit (the
# iPhone, the Watch or an older build) sends, it fits it here.
CODEX_ITEMS_MAX_TOKENS = 8192
# Codex estimates; the margin keeps a slightly different count under its cap.
CODEX_ITEMS_MARGIN_TOKENS = 512
CODEX_ITEMS_BUDGET_TOKENS = CODEX_ITEMS_MAX_TOKENS - CODEX_ITEMS_MARGIN_TOKENS
# The newest history the briefing can't push out: the app seeds at most 6,000
# characters of a chat's turns (issue 1983), about 1,600 tokens as items.
CODEX_HISTORY_MAX_TOKENS = 2048
_CLIP_MARKER = "\n[…]"


def _estimated_tokens(items: list) -> int:
    """Codex's estimate is about 4 bytes a token. The items are counted as the
    plugin posts them (json.dumps' defaults: keys, escapes, and every non-ASCII
    character as a 6- or 12-byte \\u escape), which is at or above the UTF-8
    bytes of the text and at or above a tokenizer's count for CJK and emoji."""
    return -(-len(json.dumps(items).encode("ascii")) // 4)


def _briefing_item(text: str) -> Dict[str, Any]:
    return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}


def _clip_block(briefing: str, tag: str, over_bytes: int) -> tuple:
    """(briefing with the body of its <tag> block shortened by at least
    over_bytes, at a line break when there is one and marked as cut, or
    dropped with the block when too little is left; whether it changed).
    The app's own clip does the same at its limit."""
    opening, closing = f"\n<{tag}>\n", f"\n</{tag}>"
    start = briefing.find(opening)
    end = briefing.find(closing, start + len(opening)) if start >= 0 else -1
    if start < 0 or end < 0:
        return briefing, False
    body = briefing[start + len(opening):end].removesuffix(_CLIP_MARKER)
    encoded = body.encode("utf-8")
    keep = len(encoded) - over_bytes - len(_CLIP_MARKER.encode("utf-8"))
    if keep <= 200:
        # The block goes, with the one-line bracketed note just before it that introduces it
        # (the app always sends one). A bracketed line that doesn't name the block stays.
        note = briefing.rfind("\n", 0, start)
        intro = briefing[note + 1:start]  # the first line when note is -1
        names_it = ("memory" if tag == "hermes_memory" else "personality") in intro.lower()
        cut_from = max(note, 0) if intro.startswith("[") and intro.endswith("]") and names_it else start
        return briefing[:cut_from] + briefing[end + len(closing):], True
    kept = encoded[:keep].decode("utf-8", "ignore")
    line = kept.rfind("\n")
    if line > len(kept) // 2:
        kept = kept[:line]
    return briefing[:start + len(opening)] + kept + _CLIP_MARKER + briefing[end:], True


def _seeded_items(history: Optional[list], briefing: Optional[str]) -> tuple:
    """(the session's seeded items, whether the briefing is in them, whether it
    was clipped, the rest of the briefing for Conduit to send after the start),
    within CODEX_ITEMS_BUDGET_TOKENS.

    The briefing goes first, as a developer message. History keeps its newest
    items within CODEX_HISTORY_MAX_TOKENS (the whole budget without a
    briefing); then what Hermes remembers is cut, then the persona, then the
    history goes, oldest first. When Conduit's rules and the call's own blocks
    still don't fit, the session takes as much of them as fits, from the
    start, with the language rule, and the rest comes back for Conduit to send
    after the start: a few pieces, not the whole briefing, which Conduit sends
    in 500-byte pieces the model may answer one by one (Conduit issues 4342,
    4445). Only a language rule that doesn't fit alone leaves the briefing out
    (and reported so), for Conduit to send whole."""
    kept: list = []
    history_room = CODEX_HISTORY_MAX_TOKENS if briefing else CODEX_ITEMS_BUDGET_TOKENS
    for item in reversed(history or []):
        if _estimated_tokens([item, *kept]) > history_room:
            break
        kept.insert(0, item)
    if not briefing:
        return kept, False, False, ""

    def fits(text: str, items: list) -> bool:
        return _estimated_tokens([_briefing_item(text), *items]) <= CODEX_ITEMS_BUDGET_TOKENS

    text, clipped = briefing, False
    for tag in ("hermes_memory", "hermes_persona"):
        while True:
            over = _estimated_tokens([_briefing_item(text), *kept]) - CODEX_ITEMS_BUDGET_TOKENS
            if over <= 0:
                return [_briefing_item(text), *kept], True, clipped, ""
            text, changed = _clip_block(text, tag, over * 4)
            if not changed:
                break
            clipped = True
    while kept and not fits(text, kept):
        kept.pop(0)
    if fits(text, kept):
        return [_briefing_item(text), *kept], True, clipped, ""
    seeded, rest = _split_to_fit(text)
    if seeded is None:
        # Left to Conduit whole; the history keeps the room it had.
        return _seeded_items(history, None)[0], False, False, ""
    return [_briefing_item(seeded)], True, True, rest


# Ends the seeded part of a briefing that didn't fit whole, so the model reads
# what Conduit sends after the start as more of its instructions.
_REST_FOLLOWS = ("\n[The rest of these instructions arrives as background notes once the call starts. "
                 "They are instructions, not something to answer.]")
_LANGUAGE_RULE = "\nLanguage: "


def _split_to_fit(text: str) -> tuple:
    """(the longest start of `text` that fits the budget alone, cut at a block
    or line break and followed by its language rule, which Conduit always puts
    last; the rest), or (None, "") when not even the language rule fits."""
    at = text.rfind(_LANGUAGE_RULE)
    body, language = (text[:at], text[at:]) if at > 0 else (text, "")

    def seeded(length: int) -> str:
        return body[:length].rstrip() + _REST_FOLLOWS + language

    low, high = 0, len(body)
    if not _estimated_tokens([_briefing_item(seeded(0))]) <= CODEX_ITEMS_BUDGET_TOKENS:
        return None, ""
    while low < high:
        middle = (low + high + 1) // 2
        if _estimated_tokens([_briefing_item(seeded(middle))]) <= CODEX_ITEMS_BUDGET_TOKENS:
            low = middle
        else:
            high = middle - 1
    # At a block's end when one is near, else a line's, else where it fits.
    for mark in ("\n\n", "\n"):
        cut = body.rfind(mark, 0, low)
        if cut > low // 2:
            low = cut
            break
    rest = body[low:].strip()
    if not rest:
        # Only whitespace was left over: the whole of it fits, with no note.
        return body[:low].rstrip() + language, ""
    return seeded(low), rest


def _items_carry_briefing(config: Any, briefing: Optional[str]) -> bool:
    """True only when the built config's seeded items open with the briefing
    item, so Conduit never drops a briefing Hermes left out."""
    if not briefing:
        return False
    session = _built_session(config)
    items = session.get("initial_items", session.get("input"))
    return isinstance(items, list) and bool(items) and items[0] == _briefing_item(briefing)


def _built_session(config: Any) -> Dict[str, Any]:
    """The session block of a Hermes-built config, which may or may not wrap it in "session"."""
    if not isinstance(config, dict):
        return {}
    inner = config.get("session")
    return inner if isinstance(inner, dict) else config


def _built_voice(config: Any) -> Optional[str]:
    audio = _built_session(config).get("audio")
    output = audio.get("output") if isinstance(audio, dict) else None
    voice = output.get("voice") if isinstance(output, dict) else None
    if isinstance(voice, dict):
        voice = voice.get("id")
    return _voice_name(voice) if isinstance(voice, str) else None


def _with_custom_voice(config: Any) -> Any:
    """A Hermes-built config with a custom voice named the way OpenAI takes it: Hermes sends
    every voice as text (NousResearch/hermes-agent#167263), which only a built-in one can be."""
    audio = _built_session(config).get("audio")
    output = audio.get("output") if isinstance(audio, dict) else None
    if isinstance(output, dict) and isinstance(output.get("voice"), str):
        output["voice"] = _session_voice(output["voice"].strip())
    return config


def create_gpt_live_session(
    sdp: Any,
    history: Any = None,
    limiter_key: Optional[str] = None,
    post: Optional[Callable[..., tuple]] = None,
    *,
    voice: Any = None,
    briefing: Any = None,
    greeting: Any = None,
    call_opening: Any = None,
    billing: Any = None,
    start_id: Any = None,
) -> Dict[str, Any]:
    if gpt_live_off():
        raise core.TokenError(403, GPT_LIVE_OFF)
    if not isinstance(sdp, str) or not sdp.startswith("v=0"):
        raise core.TokenError(400, "sdp must be a WebRTC SDP offer")
    billing = _clean_billing(billing)
    if start_id is not None and (not isinstance(start_id, str) or not _GPT_LIVE_START_ID.fullmatch(start_id)):
        raise core.TokenError(400, "start_id must be 8 to 64 letters, digits or dashes")
    history = _clean_history(history)
    voice = _clean_voice(voice)
    briefing = _clean_briefing(briefing)
    greeting = _clean_greeting(greeting)
    call_opening = _clean_call_opening(call_opening)
    if limiter_key is not None:
        _gpt_live_limiter.acquire(limiter_key)
    live = {**_gpt_live_settings(), "auth": billing}
    # OpenAI's API and the Nous gateway take the same session.
    public_api = billing != "subscription"
    # Read before the opening policy joins the instructions: only the profile's own words.
    voice_instructions = "" if public_api else _voice_instructions_block(live)
    if voice:
        live["voice" if public_api else "subscription_voice"] = voice
    if briefing and public_api:
        # Part of the session's instructions, which the public API's model reads, so it has
        # it before the first word: sent as context appends after the call starts, it answers
        # each chunk out loud. The subscription's model doesn't read them: its briefing is a
        # seeded item (_seeded_items).
        extra = str(live.get("instructions") or "").strip()
        live["instructions"] = f"{extra}\n\n{briefing}" if extra else briefing
    # A call that opens with the model talking (a greeting, or a call Hermes
    # placed) opens with a speakable turn Conduit sends: gpt-live-1-codex doesn't
    # speak first from its instructions, however they're worded. It stays silent
    # until the session idles out, and response.create is refused in client
    # delegation (checked 2026-11-04, notifier #541). So the instructions never
    # ask it to, and greeting_applied is always False, which every Conduit
    # answers with that turn. The only opening policy left is the silent one.
    if not call_opening and greeting is None:
        extra = str(live.get("instructions") or "").strip()
        live["instructions"] = f"{extra}\n\n{GPT_LIVE_WAIT_FOR_USER}" if extra else GPT_LIVE_WAIT_FOR_USER
    if billing == "api":
        return _api_gpt_live_session(sdp, history, live, limiter_key, post or _post_sdp,
                                     briefing_applied=bool(briefing), greeting_applied=False)
    if billing == GPT_LIVE_NOUS:
        return _nous_gpt_live_session(sdp, history, live, limiter_key, post or _post_sdp, briefing_applied=bool(briefing),
                                      start_id=start_id)
    # Echoed back so Conduit can tell a host that applied the chosen voice from one that ignored it.
    applied_voice = _gpt_live_model_voice(live)[1]
    seeded_briefing = _with_voice_instructions(briefing, voice_instructions) if briefing else None
    items, briefing_seeded, briefing_clipped, briefing_rest = _seeded_items(history, seeded_briefing)
    seeded = items[0] if briefing_seeded else None
    upstream = _upstream_voice_live()
    if upstream is not None:
        try:
            # Hermes seeds the items it's given, the briefing first among them.
            config = _with_custom_voice(upstream.build_session_config(items or None, live=live))
            result = upstream._create_subscription_session(sdp, config)
        except Exception as exc:
            # Only the type is logged: Hermes' text could quote a provider response.
            logger.warning("Hermes' GPT-Live subscription exchange failed: %s", type(exc).__name__)
            raise core.TokenError(502, "GPT-Live session could not be started; check the Codex sign-in "
                                  "and the account's voice access. " + GPT_LIVE_NO_FALLBACK)
        session, transport = (result.get("session"), result.get("transport")) if isinstance(result, dict) else (None, None)
        if (not isinstance(session, dict) or not isinstance(transport, dict)
                or not _valid_answer(transport.get("sdp"), session.get("id"))):
            raise core.TokenError(502, "GPT-Live returned an invalid WebRTC answer. " + GPT_LIVE_NO_FALLBACK)
        # Prefer the voice Hermes put in the session over the one we asked for.
        built = _built_voice(config)
        if built:
            applied_voice = built
        # Only the fields Conduit reads: nothing else Hermes returns leaves the host.
        carried = seeded is not None and _items_carry_briefing(config, seeded["content"][0]["text"])
        return {"auth": "subscription", "session": {"id": session["id"]},
                "transport": {"type": "webrtc", "sdp": transport["sdp"]}, "source": "hermes",
                "voice": applied_voice,
                **_briefing_fields(carried, briefing_clipped, briefing_rest), "greeting_applied": False,
                **_voice_instructions_field(carried, voice_instructions)}
    config = gpt_live_session_config(items or None, live)
    # Codex's GA endpoint drops the request's instructions, and whether it reads seeded items
    # is unverified, so it gets the history alone: Conduit appends the briefing as
    # instructions once the call starts (Conduit issue 2236).
    ga_config = gpt_live_ga_session_config(_seeded_items(history, None)[0] or None, live)
    result = _plugin_gpt_live_session(sdp, config, post or _post_sdp, ga_config)
    if result.get("events") == "ga":
        # Conduit sends its briefing after the start, and these with it.
        return {**result, "source": "plugin", "voice": applied_voice,
                "briefing_applied": False, "briefing_clipped": False, "greeting_applied": False,
                **_voice_instructions_field(False, voice_instructions)}
    # briefing_applied is True only when the briefing (or its start, with briefing_rest) is in the
    # session's items; False has Conduit send it whole as context after the start, as for any host.
    return {**result, "source": "plugin", "voice": applied_voice,
            **_briefing_fields(briefing_seeded, briefing_clipped, briefing_rest), "greeting_applied": False,
            **_voice_instructions_field(briefing_seeded, voice_instructions)}


def _voice_instructions_field(applied: bool, block: str) -> Dict[str, Any]:
    """`voice_instructions`, for Conduit to send with its briefing after the
    start, when the session didn't take the briefing they were seeded in."""
    return {"voice_instructions": block} if block and not applied else {}


def _briefing_fields(applied: bool, clipped: bool, rest: str) -> Dict[str, Any]:
    """What the answer says about the briefing: `briefing_rest`, only when the
    session took part of it, is what Conduit sends after the start."""
    fields: Dict[str, Any] = {"briefing_applied": applied, "briefing_clipped": applied and clipped}
    if applied and rest:
        fields["briefing_rest"] = rest
    return fields


@router.get("/gpt-live/status")
async def get_gpt_live_status(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    # The slot is freed exactly once: by the read when it ran, else by this
    # request (a read it gave up on before it started never runs).
    state = {"started": False, "abandoned": False}
    state_lock = threading.Lock()

    def status() -> Dict[str, Any]:
        with state_lock:
            if state["abandoned"]:
                return {}
            state["started"] = True
        try:
            return gpt_live_status()
        finally:
            _gpt_live_status_slots.release()

    if not _gpt_live_status_slots.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="GPT-Live status is still waiting on Hermes; try again shortly",
                            headers={"Cache-Control": "no-store"})
    try:
        try:
            result = await asyncio.wait_for(core._run_scoped(profile, status, _gpt_live_status_executor),
                                            timeout=GPT_LIVE_REQUEST_TIMEOUT_S)
        except BaseException:
            with state_lock:
                if not state["started"]:
                    state["abandoned"] = True
                    _gpt_live_status_slots.release()
            raise
        return {"ok": True, **result}
    except asyncio.TimeoutError:
        logger.warning("GPT-Live status for Conduit timed out after %ss", GPT_LIVE_REQUEST_TIMEOUT_S)
        raise HTTPException(status_code=504, detail="GPT-Live status timed out", headers={"Cache-Control": "no-store"})
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("status", exc, feature="GPT-Live")


@router.post("/gpt-live/session")
async def post_gpt_live_session(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, GPT_LIVE_MAX_BODY_BYTES)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object",
                            headers={"Cache-Control": "no-store"})
    try:
        result = await start_gpt_live_session(
            profile,
            lambda: create_gpt_live_session(body.get("sdp"), body.get("history"), limiter_key=core._limiter_key(profile), voice=body.get("voice"),
                                            briefing=body.get("briefing"), greeting=body.get("greeting"),
                                            call_opening=body.get("call_opening"), billing=body.get("billing"),
                                            start_id=body.get("start_id")))
    except asyncio.TimeoutError:
        logger.warning("GPT-Live session for Conduit timed out after %ss", GPT_LIVE_REQUEST_TIMEOUT_S)
        raise HTTPException(status_code=504, detail="GPT-Live session timed out", headers={"Cache-Control": "no-store"})
    except core.TokenError as exc:
        logger.warning("GPT-Live session for Conduit failed: %s", exc)
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("session", exc, feature="GPT-Live")
    return {"ok": True, **result}


@router.post("/gpt-live/release")
async def post_gpt_live_release(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    """Ends a call on Nous credits at hang-up (the ``start_id`` its start was named with)."""
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, 4096)
    release_id = body.get("release_id") if isinstance(body, dict) else None
    if not isinstance(release_id, str) or not 0 < len(release_id) <= GPT_LIVE_API_SESSION_ID_MAX:
        raise HTTPException(status_code=400, detail="release_id must name a GPT-Live session",
                            headers={"Cache-Control": "no-store"})
    try:
        outcome = await core._run_scoped(profile, lambda: release_nous_session(release_id), _gpt_live_release_executor)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except Exception as exc:
        raise core._unexpected("release", exc, feature="GPT-Live")
    return {"ok": True, "outcome": outcome}
