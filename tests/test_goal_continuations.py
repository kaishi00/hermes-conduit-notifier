"""A standing goal waits in its chat's queue once (goal_continuations)."""
import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROMPT = "[Continuing toward your standing goal]\nGoal: ship it\n\nContinue."
OTHER = "[Continuing toward your standing goal]\nGoal: ship it and the slides\n\nContinue."


class Row:
    def __init__(self, text, producer, status="queued", native=False):
        descriptor = {"identity": json.dumps([producer, "route", "id"]), "owner": "chat"}
        self.status = status
        self.payload = ({"text": text, "native_text_v1": {"automation": descriptor}} if native
                        else {"text": text, "local_automation_v1": descriptor})


@pytest.fixture
def guard(monkeypatch):
    """goal_continuations, loaded fresh, beside stand-ins for Hermes' queue
    paths; the upstream suite holds the real ones to it
    (upstream/test_goal_continuations.py)."""
    rows = []
    admitted = []
    automation = types.ModuleType("gateway.session_automation")

    async def admit_route_wake(runner, adapter, source, text, producer, metadata=None):
        admitted.append((text, producer))
        rows.append(Row(text, producer))
        return True

    automation.admit_route_wake = admit_route_wake
    automation._route_owner = lambda authority, entry: "chat"
    automation.authority_persistence = lambda authority: types.SimpleNamespace(
        admissions=types.SimpleNamespace(list=lambda session_id: list(rows)))
    authorities = types.ModuleType("gateway.session_authorities")
    authorities.active_authority = lambda runner: object()
    detached = types.ModuleType("gateway.session_detached")
    detached.route_entry = lambda authority, key: object()
    busy = types.ModuleType("gateway.run_busy")

    class GatewayBusySessionMixin:
        def _enqueue_fifo(self, session_key, queued_event, adapter):
            slot = adapter._pending_messages
            if session_key in slot:
                self.overflow.setdefault(session_key, []).append(queued_event)
            else:
                slot[session_key] = queued_event

        def _overflow_queue(self, session_key):
            return self.overflow.get(session_key, [])

        @staticmethod
        def _is_goal_continuation_event(event):
            return str(getattr(event, "text", "")).startswith("[Continuing toward your standing goal]\nGoal:")

    busy.GatewayBusySessionMixin = GatewayBusySessionMixin
    for name, module in (("gateway.run", types.ModuleType("gateway.run")), ("gateway.session_automation", automation),
                         ("gateway.session_authorities", authorities), ("gateway.session_detached", detached),
                         ("gateway.run_busy", busy)):
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("conduit_push_goal_continuations_test", ROOT / "goal_continuations.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.automation, module.busy, module.rows, module.admitted = automation, busy, rows, admitted
    yield module
    module.uninstall()


class Runner:
    def __init__(self, mixin):
        self.mixin = mixin()
        self.mixin.overflow = {}

    def _session_key_for_source(self, source):
        return "route"


def _admit(guard, text, producer="goal-continuation"):
    runner = types.SimpleNamespace(_session_key_for_source=lambda source: "route")
    return asyncio.run(guard.automation.admit_route_wake(runner, None, object(), text, producer))


def test_a_continuation_with_the_same_words_waiting_is_left_out(guard):
    assert guard.install()
    for _ in range(3):
        assert _admit(guard, PROMPT) is True
    assert guard.admitted == [(PROMPT, "goal-continuation")]


def test_other_words_and_other_producers_queue_as_hermes_queues_them(guard):
    assert guard.install()
    _admit(guard, PROMPT)
    _admit(guard, OTHER)
    _admit(guard, PROMPT, producer="loop-tick")
    assert [text for text, _ in guard.admitted] == [PROMPT, OTHER, PROMPT]


def test_a_continuation_that_started_no_longer_holds_the_next_back(guard):
    assert guard.install()
    _admit(guard, PROMPT)
    guard.rows[0].status = "started"
    _admit(guard, PROMPT)
    assert len(guard.admitted) == 2


def test_a_messaging_chats_waiting_row_counts_too(guard):
    assert guard.install()
    guard.rows.append(Row(PROMPT, "goal-continuation", native=True))
    _admit(guard, PROMPT)
    assert guard.admitted == []


def test_a_queue_that_cant_be_read_leaves_hermes_queueing(guard):
    assert guard.install()

    def broken(session_id):
        raise RuntimeError("store closed")

    guard.automation.authority_persistence = lambda authority: types.SimpleNamespace(
        admissions=types.SimpleNamespace(list=broken))
    _admit(guard, PROMPT)
    _admit(guard, PROMPT)
    assert len(guard.admitted) == 2


def test_the_fifo_holds_one_copy_and_keeps_the_users_own_repeats(guard):
    assert guard.install()
    runner = Runner(guard.busy.GatewayBusySessionMixin)
    adapter = types.SimpleNamespace(_pending_messages={})
    for text in (PROMPT, PROMPT, "again", "again", PROMPT, OTHER):
        runner.mixin._enqueue_fifo("route", types.SimpleNamespace(text=text), adapter)
    waiting = [adapter._pending_messages["route"].text] + [event.text for event in runner.mixin.overflow["route"]]
    assert waiting == [PROMPT, "again", "again", OTHER]


def test_uninstall_puts_hermes_own_back(guard):
    own_admit = guard.automation.admit_route_wake
    own_fifo = vars(guard.busy.GatewayBusySessionMixin)["_enqueue_fifo"]
    assert guard.install()
    assert guard.automation.admit_route_wake is not own_admit
    guard.uninstall()
    assert guard.automation.admit_route_wake is own_admit
    assert vars(guard.busy.GatewayBusySessionMixin)["_enqueue_fifo"] is own_fifo


def test_nothing_is_guarded_outside_the_gateway(guard, monkeypatch):
    monkeypatch.delitem(sys.modules, "gateway.run")
    assert guard.install() is False
