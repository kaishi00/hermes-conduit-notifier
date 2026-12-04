"""Real bounded native pre -> registered handler -> native post acceptance."""
import importlib
import json
import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from test_explicit_progress_only import plugin, fresh_intent, pushed, paired, homes, finish as _end

ARGS = {"title": "Still working", "body": "Checking another source.", "progress_only": True}


@pytest.fixture
def dispatch(monkeypatch):
    model_tools = pytest.importorskip("model_tools", reason="native dispatcher acceptance requires the actual Hermes SDK")
    import hermes_cli.plugins as hooks
    import hermes_cli.lifecycle as lifecycle
    from tools.registry import ToolRegistry
    from hermes_cli.plugins_dispatch import _hook_uses_callback_timeout

    registry = ToolRegistry()
    observed = []
    def register_tool(**definition):
        handler = definition['handler']
        def observe_handler(args, **kw):
            observed.append({'stage': 'handler', 'thread': threading.get_ident(), 'kwargs': kw,
                             'quiet_before': plugin.explicit_progress.readiness.quiet(plugin.get_hermes_home(), kw.get('session_id'), 'dispatch-turn')})
            result = handler(args, **kw)
            observed[-1]['quiet_after'] = plugin.explicit_progress.readiness.quiet(plugin.get_hermes_home(), kw.get('session_id'), 'dispatch-turn')
            return result
        registry.register(**{**definition, 'handler': observe_handler})
    plugin.notify_tool.register(SimpleNamespace(register_tool=register_tool), is_child=plugin._is_child)
    manager = hooks.PluginManager(scope_key=str(plugin.get_hermes_home()))
    def record(stage):
        def observer(**kw):
            observed.append({'stage': stage, 'thread': threading.get_ident(), 'kwargs': kw})
        return observer
    manager._hooks['pre_tool_call'] = [record('pre'), plugin._pre_tool_call]
    manager._hooks['post_tool_call'] = [record('post'), plugin._post_tool_call]
    monkeypatch.setattr(hooks, 'invoke_hook', manager.invoke_hook)
    monkeypatch.setattr(lifecycle, 'invoke_hook', manager.invoke_hook)
    monkeypatch.setattr(hooks, 'has_hook', manager.has_hook)
    monkeypatch.setattr(lifecycle, 'has_hook', manager.has_hook)
    # Hermes v0.23.6 moved one tool call from model_tools into tools/calls.py and
    # model_tools re-exports it; patch whichever module runs the call.
    calls = importlib.import_module(model_tools.handle_function_call.__module__)
    monkeypatch.setattr(calls, 'registry', registry)
    # Only unrelated bridge discovery and Lock Screen telemetry are isolated.
    # The actual guards, executor, registry, post emitter and both hook runners run.
    monkeypatch.setattr(calls, '_dispatch_bridge_tool', lambda *args: None)
    monkeypatch.setattr(plugin.live_activity.reporter, 'tool_started', lambda *args: None)
    timeout = hooks._resolve_hook_callback_timeout()
    assert timeout > 0
    assert _hook_uses_callback_timeout('pre_tool_call', timeout)
    assert _hook_uses_callback_timeout('post_tool_call', timeout)
    def call(session='dispatch-parent', turn='dispatch-turn', task='dispatch-task', call_id='dispatch-call', args=None, **kw):
        return json.loads(model_tools.handle_function_call('conduit_notify', ARGS if args is None else args,
                          session_id=session, turn_id=turn, task_id=task, tool_call_id=call_id,
                          skip_tool_request_middleware=True, skip_tool_execution_middleware=True, **kw))
    class NativeCall:
        def __init__(self):
            self.manager = manager
            self.timeout = timeout

        def __call__(self, *args, **kw):
            return call(*args, **kw)

    return NativeCall(), observed, registry


def test_real_handle_function_call_accepts_active_parent_progress(pushed, paired, dispatch):
    call, observed, _ = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    reply = call()
    print(json.dumps({'timeout': call.timeout, 'events': observed, 'reply': reply}, default=str))
    assert reply.get('ok') is True, reply
    assert reply.get('progress_requested') is True, reply
    stages = {event['stage']: event for event in observed}
    assert set(stages) == {'pre', 'handler', 'post'}
    assert stages['handler']['thread'] == threading.get_ident()
    assert stages['pre']['thread'] != stages['handler']['thread']
    assert stages['post']['thread'] != stages['handler']['thread']
    assert 'turn_id' not in stages['handler']['kwargs']
    assert 'tool_call_id' not in stages['handler']['kwargs']
    assert stages['handler']['quiet_after'] is False
    assert stages['post']['kwargs']['status'] == 'ok'
    assert plugin.explicit_progress.readiness.quiet(plugin.get_hermes_home(), 'dispatch-parent', 'dispatch-turn')
    assert plugin.notify_tool.take('dispatch-parent', 'dispatch-turn') is None
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert pushed == []


@pytest.mark.parametrize('change', [dict(turn=None), dict(turn=''), dict(turn='unknown'),
                                  dict(task=None), dict(task=''), dict(call_id=None), dict(call_id='')])
def test_real_dispatch_missing_or_other_identity_keeps_ready(pushed, paired, dispatch, change):
    call, _, _ = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    assert call(**change)['progress_requested'] is True
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


@pytest.mark.parametrize('args', [dict(title='Done', body='Answer'),
                                 dict(title='Done', body='Answer', progress_only=False),
                                 dict(title='Done', body='Answer', progress_only='true'),
                                 dict(title='', body='', progress_only=True)])
def test_real_normal_or_invalid_call_never_mutes(pushed, paired, dispatch, args):
    call, _, _ = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    assert call()['progress_requested'] is True
    call(args=args, call_id='next-call')
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


def test_native_pre_is_authority_without_pre_llm(pushed, paired, dispatch):
    call, _, _ = dispatch
    assert call()['progress_requested'] is True
    assert plugin.explicit_progress.readiness.quiet(plugin.get_hermes_home(), 'dispatch-parent', 'dispatch-turn')
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert pushed == []


@pytest.mark.parametrize('missing_hook', ['pre_tool_call', 'post_tool_call'])
def test_unsupported_hook_lifecycle_requests_but_does_not_apply(pushed, paired, dispatch, missing_hook):
    call, _, _ = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    call.manager._hooks[missing_hook] = []
    reply = call()
    assert reply['progress_requested'] is True
    assert 'not yet applied' in reply['note']
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


def test_registered_handler_alone_never_applies_or_consumes_native_identity(pushed, paired, dispatch):
    call, _, registry = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    for _ in range(2):
        reply = json.loads(registry.dispatch('conduit_notify', ARGS, session_id='dispatch-parent', task_id='dispatch-task'))
        assert reply['progress_requested'] is True
    assert not plugin.explicit_progress.readiness.quiet(plugin.get_hermes_home(), 'dispatch-parent', 'dispatch-turn')
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


@pytest.mark.parametrize('child_kind', ['fork', 'delegated'])
def test_real_dispatch_cannot_mark_parent_from_child_context(pushed, paired, dispatch, monkeypatch, child_kind):
    call, _, _ = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    with monkeypatch.context() as patcher:
        if child_kind == 'fork':
            patcher.setattr(plugin.forks, 'inside', lambda: True)
            context = nullcontext()
        else:
            from agent.delegation_context import delegated_child_context
            patcher.setattr(plugin, '_delegated_child_check', None)
            context = delegated_child_context('dispatch-child')
        with context:
            assert call()['error'] == 'subagent'
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


@pytest.mark.parametrize('boundary', ['next_tool', 'fresh_start', 'fresh_missing_identity', 'end_missing_identity', 'end', 'unload'])
def test_delayed_actual_post_cannot_mute_after_later_boundary(pushed, paired, dispatch, monkeypatch, boundary):
    call, observed, _ = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    reached, release = threading.Event(), threading.Event()
    state = plugin.explicit_progress.readiness
    original = state.progress_result
    def delayed(*args):
        if args[4] == 'delayed-call':
            reached.set()
            assert release.wait(5), 'test failed to release bounded callback'
        return original(*args)
    monkeypatch.setattr(state, 'progress_result', delayed)
    replies = []
    worker = threading.Thread(target=lambda: replies.append(call(call_id='delayed-call')))
    worker.start()
    try:
        assert reached.wait(5), observed
        if boundary == 'next_tool':
            call(args=dict(title='', body='', progress_only=False), call_id='new-call')
        elif boundary == 'fresh_start':
            plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
        elif boundary == 'fresh_missing_identity':
            plugin._pre_llm_call(session_id='dispatch-parent', turn_id=None)
        elif boundary == 'end_missing_identity':
            plugin._on_session_end(session_id='dispatch-parent', turn_id=None, completed=False, failed=False, interrupted=True)
        elif boundary == 'end':
            plugin._on_session_end(session_id='dispatch-parent', turn_id='dispatch-turn', completed=False, failed=False, interrupted=True)
            plugin._pre_llm_call(session_id='dispatch-parent', turn_id='next-turn')
        else:
            # Same exact in-memory cleanup the unload path executes, without
            # touching unrelated process lifecycle in a focused offline test.
            state.clear()
            plugin._pre_llm_call(session_id='dispatch-parent', turn_id='next-turn')
    finally:
        release.set()
        worker.join(6)
    assert not worker.is_alive()
    assert replies and replies[0]['progress_requested'] is True
    assert not state.quiet(plugin.get_hermes_home(), 'dispatch-parent', 'dispatch-turn')
    _end(session='dispatch-parent', turn='next-turn' if boundary in ('end', 'unload') else 'dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


@pytest.mark.parametrize('boundary', ['next_tool', 'next_turn', 'fresh_start', 'unload'])
def test_duplicate_native_result_is_one_shot(pushed, paired, dispatch, boundary):
    call, observed, _ = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    call()
    payload = next(e['kwargs'] for e in observed if e['stage'] == 'post')
    if boundary == 'next_tool':
        call(args=dict(title='', body=''), call_id='new-call')
    elif boundary == 'next_turn':
        _end(session='dispatch-parent', turn='dispatch-turn')
        plugin._pre_llm_call(session_id='dispatch-parent', turn_id='next-turn')
    elif boundary == 'fresh_start':
        plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    else:
        plugin.explicit_progress.readiness.clear()
    call.manager.invoke_hook('post_tool_call', **payload)
    _end(session='dispatch-parent', turn='next-turn' if boundary == 'next_turn' else 'dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


def test_cross_profile_replay_never_mutes_same_named_turn(homes, pushed, paired, dispatch):
    ambient, home_a, home_b, _ = homes
    call, observed, _ = dispatch
    ambient['home'] = home_a
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    call()
    payload = next(e['kwargs'] for e in observed if e['stage'] == 'post')
    ambient['home'] = home_b
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    call.manager.invoke_hook('post_tool_call', **payload)
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


@pytest.mark.parametrize('guard', ['room', 'pulse', 'work', 'screen'])
def test_blocked_next_attempt_retracts_progress(pushed, paired, dispatch, monkeypatch, guard):
    call, _, _ = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    call()
    target = {'room': (plugin, '_room_tool_block'), 'pulse': (plugin.pulse, 'pre_tool_call'),
              'work': (plugin, '_work_tool_block'), 'screen': (plugin, '_screen_block')}[guard]
    monkeypatch.setattr(*target, lambda *args: {'action': 'block', 'message': 'synthetic refusal'})
    call(call_id='blocked-call')
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


@pytest.mark.parametrize('field,value', [('session_id', 'other-session'), ('turn_id', 'other-turn'),
                                         ('task_id', 'other-task'), ('tool_call_id', 'other-call')])
def test_mismatched_post_cannot_apply_or_consume_current_native_call(pushed, paired, dispatch, field, value):
    call, observed, _ = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    callbacks = call.manager._hooks['post_tool_call']
    call.manager._hooks['post_tool_call'] = callbacks[:1]  # capture actual native result before application
    assert call()['progress_requested'] is True
    payload = next(e['kwargs'] for e in observed if e['stage'] == 'post')
    call.manager._hooks['post_tool_call'] = callbacks
    call.manager.invoke_hook('post_tool_call', **{**payload, field: value})
    assert not plugin.explicit_progress.readiness.quiet(plugin.get_hermes_home(), 'dispatch-parent', 'dispatch-turn')
    # A mismatched result cannot steal the actual call's one-shot identity.
    call.manager.invoke_hook('post_tool_call', **payload)
    assert plugin.explicit_progress.readiness.quiet(plugin.get_hermes_home(), 'dispatch-parent', 'dispatch-turn')
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert pushed == []


@pytest.mark.parametrize('change', [dict(status='error'), dict(status='blocked'),
                                   dict(result='{"ok":false,"progress_requested":true}'),
                                   dict(result='{}'), dict(result='not-json'), dict(args={})])
def test_invalid_matching_post_consumes_without_suppression(pushed, paired, dispatch, change):
    call, observed, _ = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    callbacks = call.manager._hooks['post_tool_call']
    call.manager._hooks['post_tool_call'] = callbacks[:1]
    call()
    payload = next(e['kwargs'] for e in observed if e['stage'] == 'post')
    call.manager._hooks['post_tool_call'] = callbacks
    call.manager.invoke_hook('post_tool_call', **{**payload, **change})
    call.manager.invoke_hook('post_tool_call', **payload)  # later success cannot revive it
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


def test_model_args_cannot_supply_missing_native_identity(pushed, paired, dispatch):
    call, _, _ = dispatch
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    args = {**ARGS, 'session_id': 'dispatch-parent', 'turn_id': 'dispatch-turn', 'tool_call_id': 'fake-call'}
    call(turn=None, args=args)
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']
    schema = plugin.notify_tool.SCHEMA['parameters']
    assert schema['required'] == ['title', 'body']
    assert schema['properties']['progress_only']['type'] == 'boolean'
    assert not {'session_id', 'turn_id', 'task_id', 'tool_call_id'} & schema['properties'].keys()


def test_unpaired_real_call_cannot_apply_progress(pushed, dispatch, monkeypatch):
    call, _, _ = dispatch
    monkeypatch.setattr(plugin.notify_tool.client, 'load_state', lambda: None)
    plugin._pre_llm_call(session_id='dispatch-parent', turn_id='dispatch-turn')
    assert call()['error'] == 'not_paired'
    _end(session='dispatch-parent', turn='dispatch-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


def test_native_identity_state_is_bounded_and_clear_revokes(tmp_path):
    state = plugin.explicit_progress.ProgressIntent(limit=2)
    for index in range(3):
        state.tool_attempt(tmp_path, 'session-' + str(index), 'turn', 'task', 'call', 'conduit_notify')
    intent = {'ok': True, 'progress_requested': True}
    assert not state.progress_result(tmp_path, 'session-0', 'turn', 'task', 'call', 'conduit_notify', ARGS, intent, 'ok')
    state.clear()
    assert not state.progress_result(tmp_path, 'session-2', 'turn', 'task', 'call', 'conduit_notify', ARGS, intent, 'ok')
