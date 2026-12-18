"""A slow session.resume says in the log where its time went (resume_trace)."""
import asyncio
import re
import importlib.util
import logging
import sys
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def trace(monkeypatch):
    """resume_trace, loaded fresh, beside a stand-in for Hermes' session
    controls whose resume runs the steps a test gives it."""
    controls = types.ModuleType("gateway.session_controls")

    class AuthorityConnection:
        def __init__(self, authority=None, transport=None, identity=None, *, operator=False):
            self.authority = authority

        async def resume(self, ref, params):
            return await params["steps"](ref)

        async def dispatch(self, request):
            params = request.get("params") or {}
            if "wait" in params:
                await asyncio.sleep(params["wait"])
            if params.get("refuse"):
                return {"jsonrpc": "2.0", "id": request.get("id"), "error": {"code": 4001, "message": "not_found"}}
            if request.get("method") == "session.resume":
                return await self.resume(None, params)
            return {"ok": True}

    controls.AuthorityConnection = AuthorityConnection
    gateway = types.ModuleType("gateway")
    gateway.session_controls = controls
    monkeypatch.setitem(sys.modules, "gateway", gateway)
    monkeypatch.setitem(sys.modules, "gateway.session_controls", controls)
    spec = importlib.util.spec_from_file_location("conduit_push_resume_trace_test", ROOT / "resume_trace.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "SLOW_S", 0.25)
    monkeypatch.setattr(module, "SAMPLE_AFTER_S", 0.05)
    monkeypatch.setattr(module, "INTERVAL_S", 0.02)
    # A test's sockets stop being watched soon, so no test's sampler outlives the next one's checks.
    monkeypatch.setattr(module, "OPEN_WATCH_S", 0.5)
    module.connection, module.own = AuthorityConnection, AuthorityConnection.__dict__["resume"]
    yield module
    module.uninstall()


def _resumes(trace):
    """The resumes being watched, without the new sockets'."""
    return [watch for watch in trace._running.values() if not isinstance(watch, trace._Open)]


def _lines(caplog):
    return [record.getMessage() for record in caplog.records if "session.resume" in record.getMessage()]


def slow_probe():
    time.sleep(0.4)
    return "probed"


def a_request_handler():
    return slow_probe()


async def inventory_step(ref):
    return await asyncio.to_thread(a_request_handler)


def test_a_slow_resume_names_where_it_waited_and_what_the_pool_ran(trace, caplog):
    assert trace.install()
    caplog.set_level(logging.INFO)

    assert asyncio.run(trace.connection().resume("ref", {"steps": inventory_step})) == "probed"

    (line,) = _lines(caplog)
    assert line.startswith("conduit_push: session.resume took 0.")
    waiting, rest = line.split(" Waiting at: ")[1].split(" Loop: ")
    # Where the resume's own coroutine was suspended: the step that awaited the pool.
    assert " to_thread < test_resume_trace.py:" in waiting and " inventory_step" in waiting
    loop, pool = rest.split(" Pool (")
    assert loop
    # What the pool's thread was doing meanwhile, and how much of the pool was busy.
    assert pool.startswith("up to 1 of 1 busy): ")
    # The thread's place names what it is doing and who asked: the caller's frame follows it.
    assert " slow_probe < test_resume_trace.py:" in pool and " a_request_handler" in pool


def test_a_quick_resume_writes_nothing(trace, caplog):
    assert trace.install()
    caplog.set_level(logging.INFO)

    async def quick(ref):
        return ref

    assert asyncio.run(trace.connection().resume("ref", {"steps": quick})) == "ref"
    assert _lines(caplog) == []
    assert _resumes(trace) == []


def test_a_resume_that_blocks_the_loop_says_running_and_where(trace, caplog):
    assert trace.install()
    caplog.set_level(logging.INFO)

    async def blocks_the_loop(ref):
        time.sleep(0.4)
        return ref

    asyncio.run(trace.connection().resume("ref", {"steps": blocks_the_loop}))
    (line,) = _lines(caplog)
    assert "s running" in line.split(" Loop: ")[0]
    assert "blocks_the_loop" in line.split(" Loop: ")[1].split(" Pool (")[0]


def test_a_failed_slow_resume_is_reported_and_its_error_kept(trace, caplog):
    assert trace.install()
    caplog.set_level(logging.INFO)

    async def fails(ref):
        await asyncio.sleep(0.3)
        raise LookupError("no such chat")

    with pytest.raises(LookupError, match="no such chat"):
        asyncio.run(trace.connection().resume("ref", {"steps": fails}))
    (line,) = _lines(caplog)
    assert line.startswith("conduit_push: session.resume failed after 0.")
    assert _resumes(trace) == []


def test_the_sampler_stops_when_no_resume_is_running(trace, monkeypatch):
    # The new socket the resume came on is watched only this long.
    monkeypatch.setattr(trace, "OPEN_WATCH_S", 0.1)
    assert trace.install()
    asyncio.run(trace.connection().resume("ref", {"steps": inventory_step}))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and any(t.name == "conduit-resume-trace" for t in threading.enumerate()):
        time.sleep(0.02)
    assert not any(t.name == "conduit-resume-trace" for t in threading.enumerate())
    assert trace._sampler is None


def test_install_is_once_and_uninstall_puts_hermes_resume_back(trace):
    assert trace.install() and trace.install()
    wrapper = trace.connection.__dict__["resume"]
    assert wrapper is not trace.own and wrapper.__wrapped__ is trace.own
    trace.uninstall()
    assert trace.connection.__dict__["resume"] is trace.own


def test_a_second_load_wraps_hermes_own_resume_not_the_first_trace(trace):
    assert trace.install()
    spec = importlib.util.spec_from_file_location("conduit_push_resume_trace_test_2", ROOT / "resume_trace.py")
    second = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(second)
    try:
        assert second.install()
        assert trace.connection.__dict__["resume"].__wrapped__ is trace.own
        # The first load unloads: the second's trace stays on duty.
        trace.uninstall()
        assert trace.connection.__dict__["resume"].__wrapped__ is trace.own
        assert trace.connection.__dict__["resume"] is not trace.own
    finally:
        second.uninstall()
    assert trace.connection.__dict__["resume"] is trace.own


def test_without_hermes_session_controls_nothing_is_installed(trace, monkeypatch):
    monkeypatch.setitem(sys.modules, "gateway.session_controls", types.ModuleType("gateway.session_controls"))
    assert trace.install() is False


def test_a_cancelled_slow_resume_says_cancelled_not_failed(trace, caplog):
    assert trace.install()
    caplog.set_level(logging.INFO)

    async def hangs(ref):
        await asyncio.sleep(30)

    async def dropped():
        task = asyncio.ensure_future(trace.connection().resume("ref", {"steps": hangs}))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(dropped())
    (line,) = _lines(caplog)
    assert line.startswith("conduit_push: session.resume was cancelled after 0.")
    assert _resumes(trace) == []


def test_a_trace_that_cannot_be_written_leaves_the_resumes_answer(trace, monkeypatch):
    assert trace.install()
    monkeypatch.setattr(trace, "report", lambda *args: 1 / 0)
    assert asyncio.run(trace.connection().resume("ref", {"steps": inventory_step})) == "probed"
    assert _resumes(trace) == []


def test_no_thread_for_the_sampler_leaves_the_resume_unwatched_and_the_next_one_tries_again(trace, monkeypatch):
    assert trace.install()
    real_thread = threading.Thread

    class NoThread(real_thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(trace.threading, "Thread", NoThread)

    async def quick(ref):
        return ref

    assert asyncio.run(trace.connection().resume("ref", {"steps": quick})) == "ref"
    assert trace._running == {} and trace._sampler is None
    monkeypatch.setattr(trace.threading, "Thread", real_thread)
    assert asyncio.run(trace.connection().resume("ref", {"steps": inventory_step})) == "probed"


def test_threads_at_one_place_count_once_per_sample(trace):
    # Issue 1327: eight pool threads at one place in a sample are one sample there, not eight,
    # so no place out-reports the resume, and the busy count takes no place's slot.
    release = threading.Event()

    def hold_many():
        release.wait(5)

    def hold_one():
        release.wait(5)

    threads = [threading.Thread(target=hold_many) for _ in range(8)] + [threading.Thread(target=hold_one)]
    for thread in threads:
        thread.start()
    try:
        # Every thread at its holding point before the samples, however busy the runner.
        deadline = time.monotonic() + 5
        while True:
            frames = sys._current_frames()
            held = [frames.get(thread.ident) for thread in threads]
            if all(frame is not None and frame.f_code.co_name == "wait" for frame in held):
                break
            assert time.monotonic() < deadline, "the threads never reached their wait"
            time.sleep(0.01)
        resume = trace._Resume(None, loop_thread=0)
        for _ in range(10):
            trace._sample(resume, frames, [thread.ident for thread in threads])
    finally:
        release.set()
        for thread in threads:
            thread.join(5)
    line = trace.report(resume, took=10 * trace.INTERVAL_S)
    pool = line.split(" Pool (")[1]
    whole = f"{10 * trace.INTERVAL_S:.1f} s "
    assert pool.startswith("up to 9 of 9 busy): ")
    places = pool.split("): ", 1)[1].rstrip(".").split("; ")
    assert len(places) == 2 and "busy" not in pool.split("): ", 1)[1]
    assert places[0].startswith(whole) and "hold_many" in places[0] and places[0].endswith(" ×8")
    assert places[1].startswith(whole) and "hold_one" in places[1] and "×" not in places[1]


class WSTransport:
    """Stands in for tui_gateway/ws.py's socket transport, by its name."""


def _socket(trace):
    return trace.connection(None, WSTransport(), {})


def _took(line, outcome):
    """The seconds a new socket's line says its first resume took, for *outcome*."""
    return float(re.search(rf"first session\.resume {outcome} (\d+\.\d+) s after it opened", line).group(1))


def _open_lines(caplog):
    return [record.getMessage() for record in caplog.records if "new socket" in record.getMessage()]


async def quick(ref):
    return {"resumed": True}


def test_a_late_first_resume_on_a_new_socket_names_its_requests_and_the_pool(trace, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(trace, "OPEN_WATCH_S", 2.0)
    assert trace.install()

    async def a_return():
        connection = _socket(trace)
        # The socket's own setup holds the pool before its first request is read.
        await asyncio.to_thread(a_request_handler)
        await connection.dispatch({"method": "session.events.since", "params": {}})
        return await connection.dispatch({"method": "session.resume", "params": {"steps": quick}})

    assert asyncio.run(a_return()) == {"resumed": True}
    [line] = _open_lines(caplog)
    # The socket's setup slept 0.4 s; a loaded machine only adds to it.
    assert _took(line, "was answered") >= 0.4
    assert float(re.search(r"First request at (\d+\.\d+) s", line).group(1)) >= 0.4
    assert re.search(r"Requests: session\.events\.since [\d.]+ s at [\d.]+ s; session\.resume [\d.]+ s at ", line)
    assert "slow_probe < test_resume_trace.py" in line and "a_request_handler" in line
    # The resume itself was quick, so it writes no line of its own.
    assert not [entry for entry in _lines(caplog) if "new socket" not in entry]


def test_a_new_socket_that_resumes_at_once_writes_nothing(trace, caplog):
    caplog.set_level(logging.INFO)
    assert trace.install()

    async def a_return():
        connection = _socket(trace)
        return await connection.dispatch({"method": "session.resume", "params": {"steps": quick}})

    asyncio.run(a_return())
    assert _open_lines(caplog) == []
    assert len(trace._opens) == 0 and trace._running == {}


def test_only_a_sockets_first_resume_is_timed_from_its_opening(trace, caplog):
    caplog.set_level(logging.INFO)
    assert trace.install()

    async def two_resumes():
        connection = _socket(trace)
        await connection.dispatch({"method": "session.resume", "params": {"steps": quick}})
        await asyncio.sleep(0.3)
        await connection.dispatch({"method": "session.resume", "params": {"steps": quick}})

    asyncio.run(two_resumes())
    assert _open_lines(caplog) == []


def test_a_socket_that_never_resumes_stops_being_watched(trace, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(trace, "OPEN_WATCH_S", 0.1)
    assert trace.install()

    async def an_idle_socket():
        connection = _socket(trace)
        await asyncio.sleep(0.3)
        # Past the watch, a resume is no return: nothing timed from the opening.
        await connection.dispatch({"method": "session.resume", "params": {"steps": quick}})
        return connection

    connection = asyncio.run(an_idle_socket())
    assert _open_lines(caplog) == []
    deadline = time.monotonic() + 2
    while trace._running and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not trace._running
    assert connection.authority is None  # Hermes' own __init__ still ran


def test_the_socket_traces_come_off_with_the_resume_trace(trace):
    own_init, own_dispatch = trace.connection.__dict__["__init__"], trace.connection.__dict__["dispatch"]
    assert trace.install()
    assert trace.connection.__dict__["__init__"].__wrapped__ is own_init
    assert trace.connection.__dict__["dispatch"].__wrapped__ is own_dispatch
    trace.uninstall()
    assert trace.connection.__dict__["__init__"] is own_init
    assert trace.connection.__dict__["dispatch"] is own_dispatch
    assert trace.connection.__dict__["resume"] is trace.own


def test_a_connection_without_its_own_dispatch_keeps_the_resume_trace_alone(trace):
    own_init = trace.connection.__dict__["__init__"]
    del trace.connection.dispatch
    assert trace.install()
    assert trace.connection.__dict__["__init__"] is own_init
    assert getattr(trace.connection.__dict__["resume"], "__wrapped__", None) is trace.own


def test_two_first_resumes_that_began_together_report_once(trace, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(trace, "OPEN_WATCH_S", 2.0)
    assert trace.install()

    async def two_chats():
        connection = _socket(trace)
        await asyncio.gather(
            connection.dispatch({"method": "session.resume", "params": {"wait": 0.3, "steps": quick}}),
            connection.dispatch({"method": "session.resume", "params": {"wait": 0.4, "steps": quick}}))

    asyncio.run(two_chats())
    [line] = _open_lines(caplog)
    assert _took(line, "was answered") >= 0.3


def test_a_failed_first_resume_says_failed(trace, caplog):
    caplog.set_level(logging.INFO)
    assert trace.install()

    async def refused(ref):
        raise LookupError("no such chat")

    async def a_return():
        connection = _socket(trace)
        await connection.dispatch({"method": "session.resume", "params": {"wait": 0.3, "steps": refused}})

    with pytest.raises(LookupError):
        asyncio.run(a_return())
    [line] = _open_lines(caplog)
    assert _took(line, "failed") >= 0.3



def test_the_plugins_own_in_process_link_is_no_new_socket(trace, caplog):
    caplog.set_level(logging.INFO)
    assert trace.install()

    class _AuthorityLink:
        pass

    async def a_fence_read():
        connection = trace.connection(None, _AuthorityLink(), {})
        await connection.dispatch({"method": "session.resume", "params": {"wait": 0.3, "steps": quick}})

    asyncio.run(a_fence_read())
    assert _open_lines(caplog) == [] and len(trace._opens) == 0


def test_a_chatty_socket_lists_its_resume_and_counts_every_request(trace, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(trace, "MAX_REQUESTS", 2)
    assert trace.install()

    async def a_chatty_return():
        connection = _socket(trace)
        for _ in range(10):
            await connection.dispatch({"method": "session.events.since", "params": {}})
        await connection.dispatch({"method": "session.resume", "params": {"wait": 0.3, "steps": quick}})

    asyncio.run(a_chatty_return())
    [line] = _open_lines(caplog)
    assert re.search(r"Requests: session\.events\.since [\d.]+ s at [\d.]+ s; session\.resume ([\d.]+) s", line)
    assert float(re.search(r"; session\.resume ([\d.]+) s", line).group(1)) >= 0.3
    assert "; 9 more." in line


def test_an_expired_socket_stops_being_looked_up(trace, monkeypatch):
    monkeypatch.setattr(trace, "OPEN_WATCH_S", 0.05)
    assert trace.install()

    async def an_idle_socket():
        connection = _socket(trace)
        await asyncio.sleep(0.1)
        await connection.dispatch({"method": "session.events.since", "params": {}})
        return connection

    connection = asyncio.run(an_idle_socket())
    assert connection not in trace._opens


def test_a_first_resume_answered_with_a_refusal_says_refused(trace, caplog):
    caplog.set_level(logging.INFO)
    assert trace.install()

    async def a_return():
        connection = _socket(trace)
        return await connection.dispatch({"method": "session.resume", "params": {"wait": 0.3, "refuse": True}})

    assert asyncio.run(a_return())["error"]["message"] == "not_found"
    [line] = _open_lines(caplog)
    assert _took(line, "was refused") >= 0.3


def test_a_connection_that_cannot_be_weakly_held_is_still_made(trace):
    class Slotted:
        __slots__ = ("authority",)

        def __init__(self, authority=None, transport=None, identity=None):
            self.authority = authority

    made = trace._traced_open(Slotted.__init__)
    connection = Slotted.__new__(Slotted)
    made(connection, "home", WSTransport(), {})
    assert connection.authority == "home"
    assert len(trace._opens) == 0


def test_a_slow_watched_request_names_its_label_and_hermes_transcript_pool(trace, caplog):
    # The history page runs through watched(): its line says "history page",
    # and Hermes' transcript pool's threads are sampled beside asyncio's.
    from concurrent.futures import ThreadPoolExecutor

    caplog.set_level(logging.INFO)
    transcript_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=trace.TRANSCRIPT_POOL_PREFIX)

    async def page():
        return await asyncio.get_running_loop().run_in_executor(transcript_pool, a_request_handler)

    try:
        assert asyncio.run(trace.watched("history page", page())) == "probed"
    finally:
        transcript_pool.shutdown(wait=True)
    (line,) = [record.getMessage() for record in caplog.records if "history page" in record.getMessage()]
    assert line.startswith("conduit_push: history page took 0.")
    assert "[transcript-read] " in line.split(" Pool (")[1] and "slow_probe" in line.split(" Pool (")[1]
    assert _resumes(trace) == []


def test_a_quick_watched_request_writes_nothing_and_a_failed_one_keeps_its_error(trace, caplog):
    caplog.set_level(logging.INFO)

    async def quick():
        return "page"

    async def fails():
        await asyncio.sleep(0.3)
        raise LookupError("no such chat")

    assert asyncio.run(trace.watched("history page", quick())) == "page"
    assert not [record for record in caplog.records if "history page" in record.getMessage()]
    with pytest.raises(LookupError, match="no such chat"):
        asyncio.run(trace.watched("history page", fails()))
    (line,) = [record.getMessage() for record in caplog.records if "history page" in record.getMessage()]
    assert line.startswith("conduit_push: history page failed after 0.")
