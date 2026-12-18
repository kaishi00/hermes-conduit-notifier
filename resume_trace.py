"""A slow ``session.resume`` says in the log where its time went.

The phone resumes its chat on every return that needs a new socket, and the
chat isn't current until Hermes answers. On Eric's host the answer took 0.5 to
3.3 s inside the live gateway, where the same steps run alone take a tenth of
a second, and Hermes logs nothing per step (2026-12-04). Which step waits, and
on what (a lock, the thread pool, a probe, the loop itself), can only be seen
from inside the gateway while it happens.

So while a resume is running, a sampler thread notes ten times a second where
the resume is waiting (the innermost frame its coroutine is suspended in, and
Hermes' own step under a library frame), what the loop's thread is doing, and
what the default thread pool's threads are doing, each with its callers, where
the resume's own steps run next to every other request's.
Sampling starts once a resume has run ``SAMPLE_AFTER_S``, so a quick one costs
a dictionary entry; one that took ``SLOW_S`` or more writes one line:

    conduit_push: session.resume took 2.4 s. Waiting at: 1.6 s threads.py:26
    to_thread < session_local_inventory.py:199 snapshot_info; ... Loop: ...
    Pool (up to 8 of 10 busy): 1.2 s web_server_profiles.py:217 _profile_scope
    < tools.py:235 ... ×6; ...

Every list counts samples, so none credits more time than the resume took;
"×6" says six of the pool's threads were at that place at once.

A resume that is quick on its own can still reach the phone late, when the
new socket's own setup (its ready frame) or a request ahead of it on the
socket's serial lane took the time (2026-12-17: four slow returns on Eric's
host left no line above). So a new socket is watched too, from the moment
Hermes makes its connection until its first resume is answered, at most
``OPEN_WATCH_S``; when that took ``SLOW_S`` or more, one line says when the
socket's first request arrived and what each request before the answer took,
with the loop's and the pool's places over the whole wait:

    conduit_push: a new socket's first session.resume was answered 2.4 s
    after it opened. First request at 1.9 s. Requests: session.events.since
    0.02 s at 1.90 s; session.resume 0.45 s at 1.92 s. Loop: ... Pool ...

Frames are a file, a line and a function's name, never a value.
"""

from __future__ import annotations

import asyncio
import collections
import functools
import importlib
import logging
import os
import sys
import threading
import time
import weakref
from typing import Any, Callable, Optional

try:
    from . import on_duty
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location("conduit_push_on_duty", _pathlib.Path(__file__).with_name("on_duty.py"))
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

CONTROLS = "gateway.session_controls"
CONNECTION = "AuthorityConnection"
METHOD = "resume"
# A new socket's connection is made, then its requests are answered here.
OPENED = "__init__"
DISPATCH = "dispatch"
RESUME_METHOD = "session.resume"
# A socket's transport (tui_gateway/ws.py); the plugin's own in-process links
# (gateway_chats) make connections too, and those aren't returns.
SOCKET_TRANSPORT = "WSTransport"
_TRACE_FLAG = "__conduit_resume_trace__"
# Every load's wrapper on duty (on_duty, notifier#1196), one list per method.
ON_DUTY = "conduit_push_resume_trace_wrappers"
ON_DUTY_BY_METHOD = {
    METHOD: ON_DUTY,
    OPENED: "conduit_push_resume_trace_open_wrappers",
    DISPATCH: "conduit_push_resume_trace_dispatch_wrappers",
}
# A new socket is watched this long for its first resume (a return resumes at once).
OPEN_WATCH_S = 5.0
# The requests a slow socket's line names, in the order they came.
MAX_REQUESTS = 8

# A resume this long is written to the log.
SLOW_S = 0.5
# Sampling starts once a resume has run this long, then every INTERVAL_S.
SAMPLE_AFTER_S = 0.2
INTERVAL_S = 0.1
# No resume is sampled longer than this (the app's own timeout is far past it).
MAX_SAMPLES = 150
# The places a line names in each of its three lists.
TOP = 4
# The callers a thread's place names under its innermost frame.
CALLERS = 3
# asyncio's default pool, where ``asyncio.to_thread`` runs a step.
POOL_PREFIX = "asyncio_"
# Hermes' transcript pool (hermes_cli/web_routers/sessions.py _TRANSCRIPT_POOL),
# where a chat's history page is read: its threads are sampled too, their
# places marked with this name.
TRANSCRIPT_POOL_PREFIX = "transcript-read"
_STDLIB = os.path.dirname(os.__file__)

_lock = threading.Lock()
# Hermes' class, and per method its own function and this load's wrapper.
_installed: Optional[tuple[Any, dict[str, tuple[Callable[..., Any], Callable[..., Any]]]]] = None
_running: dict[int, "_Resume"] = {}
# The new sockets still waiting for their first resume, by connection.
_opens: "weakref.WeakKeyDictionary[Any, _Open]" = weakref.WeakKeyDictionary()
_sampler: Optional[threading.Thread] = None


class _Resume:
    """One resume being answered: its coroutine and what the sampler saw."""

    def __init__(self, coroutine: Any, loop_thread: int) -> None:
        self.coroutine = coroutine
        self.loop_thread = loop_thread
        self.started = time.monotonic()
        self.samples = 0
        # The sampler adds to the counts while the resume's own task may be reading them.
        self.lock = threading.Lock()
        self.waiting: collections.Counter = collections.Counter()
        self.loop: collections.Counter = collections.Counter()
        # One count per sample a place was seen in, as for the other two, so no
        # place out-reports the resume (issue 1327); how many threads sat there
        # at once, and the busiest the pool got, are kept beside the counts.
        self.pool: collections.Counter = collections.Counter()
        self.pool_threads: dict[str, int] = {}
        self.busy = (0, 0)
        # Past this (monotonic) the watch is dropped unreported; None: until it ends.
        self.expires: Optional[float] = None


class _Open(_Resume):
    """A new socket until its first resume is answered: no coroutine of its
    own, so only the loop and the pool are sampled, and the requests it was
    answered, each as (method, began, took) from the socket's opening."""

    def __init__(self, loop_thread: int) -> None:
        super().__init__(None, loop_thread)
        self.expires = self.started + OPEN_WATCH_S
        self.requests: list[tuple[str, float, float]] = []
        # Every request answered, past the list's cap too.
        self.answered = 0
        self.done = False


def _place(frame: Any) -> str:
    code = frame.f_code
    return f"{os.path.basename(code.co_filename)}:{frame.f_lineno} {code.co_name}"


def _awaited(coroutine: Any) -> str:
    """Where *coroutine* is suspended: the innermost coroutine's frame under
    it and, when that one is the library's (``asyncio.to_thread``), the step
    of Hermes' that awaits it. "running" while the loop is inside it."""
    if getattr(coroutine, "cr_running", False):
        return "running"
    frames, seen = [], 0
    while coroutine is not None and seen < 64:
        seen += 1
        frame = getattr(coroutine, "cr_frame", None) or getattr(coroutine, "gi_frame", None)
        if frame is not None:
            frames.append(frame)
        coroutine = getattr(coroutine, "cr_await", None) or getattr(coroutine, "gi_yieldfrom", None)
    if not frames:
        return "between steps"
    place = _place(frames[-1])
    if _library(frames[-1]):
        own = next((frame for frame in reversed(frames) if not _library(frame)), None)
        if own is not None:
            place = f"{place} < {_place(own)}"
    return place


def _library(frame: Any) -> bool:
    """A frame of Python's own library or an installed package (the web
    framework, the thread pool), which says nothing about whose work it is."""
    name = frame.f_code.co_filename
    return name.startswith(_STDLIB + os.sep) or "site-packages" in name or name.startswith("<frozen")


def _thread_place(frame: Any) -> str:
    """A thread's innermost frame, then the nearest ``CALLERS`` frames under
    it in Hermes' or the plugin's own code: what waits on that lock, read or
    process, and which request or step asked for it."""
    places = [_place(frame)]
    caller = frame.f_back
    while caller is not None and len(places) <= CALLERS:
        if not _library(caller):
            places.append(_place(caller))
        caller = caller.f_back
    return " < ".join(places)


def _idle(frame: Any) -> bool:
    """A pool thread waiting for work (``concurrent.futures.thread._worker``)."""
    return frame.f_code.co_name == "_worker" and frame.f_code.co_filename.endswith("thread.py")


def _sample(resume: _Resume, frames: dict[int, Any], pool: list[int],
            tags: Optional[dict[int, str]] = None) -> None:
    waiting = _awaited(resume.coroutine) if resume.coroutine is not None else ""
    loop_frame = frames.get(resume.loop_thread)
    loop = _thread_place(loop_frame) if loop_frame is not None else ""
    working = [f"{(tags or {}).get(ident, '')}{_thread_place(frame)}"
               for ident, frame in ((ident, frames.get(ident)) for ident in pool)
               if frame is not None and not _idle(frame)]
    with resume.lock:
        resume.samples += 1
        if waiting:
            resume.waiting[waiting] += 1
        if loop:
            resume.loop[loop] += 1
        at_once = collections.Counter(working)
        resume.pool.update(at_once.keys())
        for place, threads in at_once.items():
            resume.pool_threads[place] = max(threads, resume.pool_threads.get(place, 0))
        if len(working) >= resume.busy[0]:
            resume.busy = (len(working), len(pool))


def _sample_running() -> bool:
    """One pass over the resumes that have run long enough. False when none
    is running, and the sampler stops."""
    now = time.monotonic()
    with _lock:
        for key, resume in list(_running.items()):
            if resume.expires is not None and now >= resume.expires:
                # A socket that never resumed (a computer's, or one left idle): no return to report.
                del _running[key]
        if not _running:
            return False
        due = [resume for resume in _running.values()
               if now - resume.started >= SAMPLE_AFTER_S and resume.samples < MAX_SAMPLES]
    if due:
        frames = sys._current_frames()
        pool, tags = [], {}
        for thread in threading.enumerate():
            if thread.ident is None:
                continue
            if thread.name.startswith(POOL_PREFIX):
                pool.append(thread.ident)
            elif thread.name.startswith(TRANSCRIPT_POOL_PREFIX):
                pool.append(thread.ident)
                tags[thread.ident] = f"[{TRANSCRIPT_POOL_PREFIX}] "
        for resume in due:
            try:
                _sample(resume, frames, pool, tags)
            except Exception:  # noqa: BLE001 - a frame gone mid-read; the next pass reads again
                logger.debug("conduit_push: a resume sample failed", exc_info=True)
    return True


def _sampler_loop() -> None:
    global _sampler
    while True:
        time.sleep(INTERVAL_S)
        if not _sample_running():
            with _lock:
                if not _running:
                    _sampler = None
                    return


def _begin(resume: _Resume) -> None:
    global _sampler
    with _lock:
        _running[id(resume)] = resume
        if _sampler is None:
            sampler = threading.Thread(target=_sampler_loop, name="conduit-resume-trace", daemon=True)
            try:
                sampler.start()
            except Exception:  # no thread to be had: this resume goes unwatched, the next one tries again
                _running.pop(id(resume), None)
                raise
            _sampler = sampler


def _listed(counts: collections.Counter, threads: Optional[dict[str, int]] = None) -> str:
    """The TOP places, each with the seconds of samples it was seen in, and
    for the pool "×n" when n threads were there at once."""
    def at_once(place: str) -> str:
        n = (threads or {}).get(place, 1)
        return f" ×{n}" if n > 1 else ""
    return "; ".join(f"{count * INTERVAL_S:.1f} s {place}{at_once(place)}" for place, count in counts.most_common(TOP))


TOOK, FAILED, CANCELLED = "took", "failed after", "was cancelled after"


def report(resume: _Resume, took: float, outcome: str = TOOK, label: str = RESUME_METHOD) -> str:
    """The log line for a resume (or another watched request, *label*) that
    took *took* seconds."""
    line = f"conduit_push: {label} {outcome} {took:.2f} s."
    with resume.lock:
        if not resume.samples:
            return line + " Not sampled."
        busy, size = resume.busy
        return (f"{line} Waiting at: {_listed(resume.waiting)}. Loop: {_listed(resume.loop)}. "
                f"Pool (up to {busy} of {size} busy): {_listed(resume.pool, resume.pool_threads)}.")


# Hermes answers a refusal (not found, a retired runtime) with an error frame, not a raise.
REFUSED = "was refused"
OPEN_OUTCOMES = {TOOK: "was answered", FAILED: "failed", CANCELLED: "was cancelled", REFUSED: "was refused"}


def open_report(watch: _Open, took: float, outcome: str = TOOK) -> str:
    """The log line for a new socket whose first resume ended *took* seconds
    after Hermes began making its connection."""
    line = (f"conduit_push: a new socket's first session.resume {OPEN_OUTCOMES.get(outcome, outcome)} "
            f"{took:.2f} s after it opened.")
    with watch.lock:
        requests = list(watch.requests)
        if requests:
            # The list keeps a socket's earliest requests, so its first is the first.
            first = min(began for _, began, _ in requests)
            shown = requests[:MAX_REQUESTS]
            if len(requests) > MAX_REQUESTS and requests[-1][0] == RESUME_METHOD:
                shown = requests[:MAX_REQUESTS - 1] + [requests[-1]]  # the resume itself, always
            more = watch.answered - len(shown)
            listed = "; ".join(f"{method} {spent:.2f} s at {began:.2f} s" for method, began, spent in shown)
            line += f" First request at {first:.2f} s. Requests: {listed}{f'; {more} more' if more > 0 else ''}."
        if not watch.samples:
            return line + " Not sampled."
        busy, size = watch.busy
        return (f"{line} Loop: {_listed(watch.loop)}. "
                f"Pool (up to {busy} of {size} busy): {_listed(watch.pool, watch.pool_threads)}.")


def _end(resume: _Resume, outcome: str, label: str = RESUME_METHOD) -> None:
    """The resume is answered: off the sampler's list, and into the log when
    it was slow. Never raises, so the resume's own answer or error stands."""
    try:
        with _lock:
            _running.pop(id(resume), None)
        took = time.monotonic() - resume.started
        if took >= SLOW_S:
            logger.info("%s", report(resume, took, outcome, label))
    except Exception:  # noqa: BLE001 - the trace only watches
        logger.debug("conduit_push: a resume's trace wasn't written", exc_info=True)


def _traced(own: Callable[..., Any]) -> Callable[..., Any]:
    async def resume(self: Any, *args: Any, **kwargs: Any) -> Any:
        coroutine = own(self, *args, **kwargs)
        try:
            watched = _Resume(coroutine, threading.get_ident())
            _begin(watched)
        except Exception:  # noqa: BLE001 - the resume is answered whether or not it is watched
            logger.debug("conduit_push: a resume went unwatched", exc_info=True)
            return await coroutine
        outcome = FAILED
        try:
            result = await coroutine
            outcome = TOOK
            return result
        except asyncio.CancelledError:
            # The phone dropped the socket, or the gateway is stopping: nothing failed.
            outcome = CANCELLED
            raise
        finally:
            _end(watched, outcome)

    functools.update_wrapper(resume, own)
    setattr(resume, _TRACE_FLAG, True)
    return resume


async def watched(label: str, coroutine: Any) -> Any:
    """*coroutine*'s answer, watched as a resume is: one that took ``SLOW_S``
    or more writes one line under *label* saying where it waited, what the
    loop ran and what the pools ran meanwhile. The plugin's history page
    (dashboard/api/history.py) runs through it: every return to a chat reads
    one, and on Eric's host it took 0.8 to 2.3 s for a page with nothing new
    while the resume beside it took a tenth of that (2026-12-18). Its first
    ``MAX_SAMPLES`` samples (15 s) are counted, as for a resume."""
    try:
        watch = _Resume(coroutine, threading.get_ident())
        _begin(watch)
    except Exception:  # noqa: BLE001 - answered whether or not it is watched
        logger.debug("conduit_push: %s went unwatched", label, exc_info=True)
        return await coroutine
    outcome = FAILED
    try:
        result = await coroutine
        outcome = TOOK
        return result
    except asyncio.CancelledError:
        outcome = CANCELLED
        raise
    finally:
        _end(watch, outcome, label)


def _traced_open(own: Callable[..., Any]) -> Callable[..., Any]:
    def __init__(self: Any, *args: Any, **kwargs: Any) -> None:
        try:
            transport = kwargs.get("transport", args[1] if len(args) > 1 else None)
            # Made first, so the connection's own making is inside the time.
            watch: Optional[_Open] = (_Open(threading.get_ident())
                                      if type(transport).__name__ == SOCKET_TRANSPORT else None)
        except Exception:  # noqa: BLE001 - the socket is served whether or not it is watched
            watch = None
        own(self, *args, **kwargs)
        if watch is None:
            return
        try:
            with _lock:
                _opens[self] = watch
            _begin(watch)
        except Exception:  # noqa: BLE001 - the socket is served whether or not it is watched
            try:
                with _lock:
                    _opens.pop(self, None)
            except TypeError:  # a connection that can't be weakly held was never listed
                pass
            logger.debug("conduit_push: a new socket went unwatched", exc_info=True)

    functools.update_wrapper(__init__, own)
    setattr(__init__, _TRACE_FLAG, True)
    return __init__


def _note_request(connection: Any, watch: _Open, method: Any, began: float, outcome: str = TOOK) -> None:
    """One request answered on a watched socket; its first resume ends the
    watch, into the log when the answer came late. Never raises."""
    try:
        now = time.monotonic()
        with watch.lock:
            watch.answered += 1
            # The resume that ends the watch is always listed.
            if len(watch.requests) < MAX_REQUESTS * 4 or method == RESUME_METHOD:
                watch.requests.append((method if isinstance(method, str) else "?",
                                       began - watch.started, now - began))
        if method != RESUME_METHOD:
            return
        with _lock:
            if watch.done:
                return  # two resumes that began together: the first answer is the return's
            watch.done = True
            _opens.pop(connection, None)
            _running.pop(id(watch), None)
        took = now - watch.started
        if took >= SLOW_S:
            logger.info("%s", open_report(watch, took, outcome))
    except Exception:  # noqa: BLE001 - the trace only watches
        logger.debug("conduit_push: a new socket's trace wasn't written", exc_info=True)


def _traced_dispatch(own: Callable[..., Any]) -> Callable[..., Any]:
    async def dispatch(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        watch = _opens.get(self)
        if watch is not None and (watch.done or (watch.expires is not None and time.monotonic() >= watch.expires)):
            with _lock:
                _opens.pop(self, None)  # watched no longer: its later requests go straight through
            watch = None
        if watch is None:
            return await own(self, request, *args, **kwargs)
        method = request.get("method") if isinstance(request, dict) else None
        began = time.monotonic()
        outcome = FAILED
        try:
            result = await own(self, request, *args, **kwargs)
            outcome = REFUSED if isinstance(result, dict) and result.get("error") is not None else TOOK
            return result
        except asyncio.CancelledError:
            outcome = CANCELLED
            raise
        finally:
            _note_request(self, watch, method, began, outcome)

    functools.update_wrapper(dispatch, own)
    setattr(dispatch, _TRACE_FLAG, True)
    return dispatch


_WRAPS: dict[str, Callable[[Callable[..., Any]], Callable[..., Any]]] = {
    METHOD: _traced, OPENED: _traced_open, DISPATCH: _traced_dispatch,
}


def _hermes_own(connection: Any, name: str) -> Optional[Callable[..., Any]]:
    """Hermes' own *name* on *connection*, under any trace an earlier load of
    the plugin left on it."""
    own = vars(connection).get(name)
    while callable(own) and getattr(own, _TRACE_FLAG, False):
        own = getattr(own, "__wrapped__", None)
    return own if callable(own) else None


def install() -> bool:
    """Puts the trace on Hermes' resume, and on its connections' making and
    answering, once per process. False when this Hermes has no session
    authority, whose resumes then go unwatched. A connection without
    ``__init__`` or ``dispatch`` of its own keeps the resume's trace alone."""
    global _installed
    with _lock:
        if _installed is not None:
            return True
        try:
            connection = getattr(importlib.import_module(CONTROLS), CONNECTION, None)
        except Exception:  # noqa: BLE001 - not in Hermes' process (tests, the CLI), or an older Hermes
            logger.debug("conduit_push: no Hermes session controls to trace", exc_info=True)
            return False
        if not isinstance(connection, type) or _hermes_own(connection, METHOD) is None:
            logger.info("conduit_push: this Hermes has no %s.%s, so a slow resume isn't traced", CONNECTION, METHOD)
            return False
        names = [METHOD] + [name for name in (OPENED, DISPATCH) if _hermes_own(connection, name) is not None]
        if len(names) == 2:
            names = [METHOD]  # a socket is watched from its making to its answers, or not at all
        wrapped: dict[str, tuple[Callable[..., Any], Callable[..., Any]]] = {}
        for name in names:
            own = _hermes_own(connection, name)
            wrapper = _WRAPS[name](own)
            on_duty.put_on(ON_DUTY_BY_METHOD[name], connection, name, wrapper)
            wrapped[name] = (own, wrapper)
        _installed = (connection, wrapped)
        return True


def uninstall() -> None:
    """Takes this load's traces off duty (the plugin unloads): another load's
    take over, else Hermes' own functions go back (on_duty)."""
    global _installed
    with _lock:
        installed, _installed = _installed, None
    if installed is not None:
        connection, wrapped = installed
        for name, (own, wrapper) in wrapped.items():
            on_duty.hand_back(ON_DUTY_BY_METHOD[name], connection, name, own, wrapper)
