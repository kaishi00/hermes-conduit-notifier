"""Hermes' canonical session.resume is where resume_trace expects it
(resume_trace).

The plugin wraps ``gateway.session_controls.AuthorityConnection.resume`` to
say in the log where a slow resume's time went. It needs the method on the
class, a coroutine function taking ``(self, ref, params)``; the wrapper passes
every argument through and returns what Hermes returns. It also wraps the
class's ``__init__`` (a new socket's connection, made right after the socket is
accepted, ``tui_gateway/ws.py``) and its ``dispatch(request)`` coroutine, which
answers each of the socket's requests, so a socket's first resume is timed
from the socket's opening.
"""

from __future__ import annotations

import importlib.util
import inspect
import sys

import pytest

from conftest import ROOT


def test_the_trace_goes_on_hermes_resume_and_comes_off() -> None:
    # Newer than v0.22.5, whose resumes go unwatched (install() returns False there).
    AuthorityConnection = pytest.importorskip("gateway.session_controls").AuthorityConnection

    own = AuthorityConnection.__dict__["resume"]
    assert inspect.iscoroutinefunction(own)
    assert list(inspect.signature(own).parameters)[:3] == ["self", "ref", "params"]
    own_init, own_dispatch = AuthorityConnection.__dict__["__init__"], AuthorityConnection.__dict__["dispatch"]
    assert inspect.iscoroutinefunction(own_dispatch)
    assert list(inspect.signature(own_dispatch).parameters) == ["self", "request"]
    # A socket's connection is told by its transport, the second argument (tui_gateway/ws.py).
    assert list(inspect.signature(own_init).parameters)[:3] == ["self", "authority", "transport"]
    assert pytest.importorskip("tui_gateway.ws").WSTransport.__name__ == "WSTransport"

    spec = importlib.util.spec_from_file_location("conduit_resume_trace", ROOT / "resume_trace.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    try:
        assert module.install()
        on_duty = AuthorityConnection.__dict__["resume"]
        assert on_duty is not own and on_duty.__wrapped__ is own
        assert inspect.iscoroutinefunction(on_duty)
        assert AuthorityConnection.__dict__["__init__"].__wrapped__ is own_init
        dispatch = AuthorityConnection.__dict__["dispatch"]
        assert dispatch.__wrapped__ is own_dispatch and inspect.iscoroutinefunction(dispatch)
    finally:
        module.uninstall()
        sys.modules.pop(spec.name, None)
    assert AuthorityConnection.__dict__["resume"] is own
    assert AuthorityConnection.__dict__["__init__"] is own_init
    assert AuthorityConnection.__dict__["dispatch"] is own_dispatch


def test_hermes_reads_history_pages_on_the_transcript_pool_the_trace_samples() -> None:
    # resume_trace marks the pool's threads by their name; a renamed pool
    # would leave a slow history page's line without them.
    sessions = pytest.importorskip("hermes_cli.web_routers.sessions")
    pool = getattr(sessions, "_TRANSCRIPT_POOL", None)
    if pool is None:
        pytest.skip("this Hermes reads history pages on the default pool, which the trace samples")
    spec = importlib.util.spec_from_file_location("conduit_resume_trace_pool", ROOT / "resume_trace.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert pool._thread_name_prefix.startswith(module.TRANSCRIPT_POOL_PREFIX)
