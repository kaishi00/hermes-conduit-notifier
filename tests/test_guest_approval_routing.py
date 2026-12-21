"""The owner hook can beat the guest's run.started. No timers or real notifications here."""
import sys
import types

import pytest

from test_guest_loop import ledger_module
from test_turn_end_pushes import plugin, pushed  # noqa: F401


@pytest.fixture
def routing(pushed, tmp_path, monkeypatch):
    ledger = ledger_module.Ledger(tmp_path)
    ledger.begin('turn-candidate', 'guest', 'shared', 'default')
    visible, timers = [], []
    for module, names in ((plugin.calls, ['alert', 'note_waiting', 'cancel_alerts']),
                          (plugin.work_tool, ['needs_you', 'steps_wait', 'wait_pushed', 'answered', 'steps_resume']),
                          (plugin.live_activity.reporter, ['waiting', 'thinking']), (plugin.live_steps, ['step'])):
        for name in names:
            monkeypatch.setattr(module, name, lambda *a, label=name, **kw: visible.append(label))
    monkeypatch.setattr(plugin, '_later', lambda delay, fn: timers.append(fn))
    monkeypatch.setattr(plugin, '_approval_holds', {})
    queue = {'run_guest': 'req_guest', 'run_owner': 'req_owner'}
    gate = types.ModuleType('approval.gate')
    gate.get_pending_gateway_approval = lambda key: (dict(command='example', description='ask', request_id=queue[key])
                                                     if key in queue else None)
    monkeypatch.setitem(sys.modules, 'approval.gate', gate)

    def ask(key, chat='shared'):
        plugin._pre_approval_request(session_key=key, session_id=chat, command='example', description='ask')

    return ledger, visible, timers, queue, ask


@pytest.mark.parametrize('mode', ['shared', 'private'])
def test_guest_hook_before_stream_has_no_owner_effects(mode, routing, pushed):
    ledger, visible, timers, _, ask = routing
    ledger.add_chat(ledger_module.Chat('shared', 'default', 'guest', mode, 1))
    ask('run_guest')
    assert not visible and not pushed
    ledger.set_run('turn-candidate', 'run_guest')
    timers.pop()()
    plugin._post_approval_response(session_key='run_guest', session_id='shared', choice='deny')
    assert not visible and not pushed and not plugin._approval_holds


def test_only_the_distinct_still_pending_owner_gets_one_alert(routing, pushed):
    ledger, visible, timers, _, ask = routing
    ask('run_owner')
    ask('run_owner')  # duplicate observer delivery while held
    ask('run_guest')
    assert len(timers) == 2 and not visible and not pushed
    timers.pop(0)()  # still no binding
    assert not visible and not pushed
    ledger.set_run('turn-candidate', 'run_guest')
    while timers:
        timers.pop(0)()
    assert [e['type'] for e in pushed] == ['approval.needed']
    assert pushed[0]['decision']['session_key'] == 'run_owner'
    for effect in ('needs_you', 'steps_wait', 'alert', 'note_waiting', 'waiting', 'step'):
        assert visible.count(effect) == 1
    plugin._post_approval_response(session_key='run_guest', session_id='shared', choice='once')
    assert 'cancel_alerts' not in visible
    plugin._post_approval_response(session_key='run_owner', session_id='shared', choice='deny')
    assert visible.count('cancel_alerts') == 1
    assert not plugin._approval_holds


@pytest.mark.parametrize('outcome', ['timeout', 'answered', 'replaced', 'forgotten', 'lost', 'unload', 'missing'])
def test_an_uncertain_or_settled_prompt_never_defaults_to_owner(outcome, routing, pushed):
    ledger, visible, timers, queue, ask = routing
    if outcome == 'missing':
        queue.clear()
    ask('run_guest')
    if outcome == 'forgotten':
        ledger.forget_guest('guest', chats=True)
    elif outcome == 'lost':
        ledger.end_lost('turn-candidate')
    elif outcome in ('answered', 'replaced'):
        queue.clear()
        if outcome == 'replaced':
            queue['run_guest'] = 'different-request'
        ledger.set_run('turn-candidate', 'run_other')
    elif outcome == 'unload':
        plugin._approval_holds.clear()
        ledger.set_run('turn-candidate', 'run_other')
    for _ in range(10):
        if timers:
            timers.pop(0)()
    assert not timers and not plugin._approval_holds and not visible and not pushed


def test_unrelated_owner_does_not_wait_and_guest_without_chat_id_does(routing, pushed):
    ledger, visible, timers, _, ask = routing
    ask('run_owner', 'other')
    assert len(pushed) == 1 and visible.count('alert') == 1 and not timers
    ask('run_guest', '')
    ledger.set_run('turn-candidate', 'run_guest')
    timers.pop()()
    assert len(pushed) == 1 and visible.count('alert') == 1
