"""Optional explicit intent never makes lifecycle metadata faults fatal or quiet."""
import pytest

from test_explicit_progress_only import plugin, pushed, paired, fresh_intent, mark, finish


@pytest.mark.parametrize('fault', ['home', 'store'])
@pytest.mark.parametrize('hook,method,payload', [
    ('_pre_tool_call', 'tool_attempt', dict(session_id='explicit-parent', turn_id='explicit-turn', tool_name='terminal', args={})),
    ('_post_tool_call', 'progress_result', dict(session_id='explicit-parent', turn_id='explicit-turn', tool_name='terminal', args={}, result='ok', status='ok')),
    ('_pre_llm_call', 'started', dict(session_id='explicit-parent', turn_id='explicit-turn')),
    ('_on_session_end', 'ended', dict(session_id='explicit-parent', turn_id='explicit-turn', completed=True, failed=False)),
])
def test_metadata_fault_revokes_opt_out_and_pending_identity(pushed, paired, monkeypatch, fault, hook, method, payload):
    home = plugin.get_hermes_home()
    state = plugin.explicit_progress.readiness
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    mark()
    assert state.quiet(home, 'explicit-parent', 'explicit-turn')

    def broken(*args, **kwargs):
        raise RuntimeError('synthetic optional metadata fault')

    with monkeypatch.context() as patch:
        patch.setattr(plugin, '_session_homes', {})
        if fault == 'home':
            patch.setattr(plugin, 'get_hermes_home', broken)
        else:
            patch.setattr(state, method, broken)
        getattr(plugin, hook)(**payload)
    assert not state.quiet(home, 'explicit-parent', 'explicit-turn')
    assert not state.progress_result(home, 'explicit-parent', 'explicit-turn', 'task', 'progress-call',
                                     'conduit_notify', {'progress_only':True},
                                     {'ok':True, 'progress_requested':True}, 'ok')
    pushed.clear()
    finish(response='A substantive result after uncertain metadata.')
    assert [event['type'] for event in pushed] == ['response.ready']


def test_failed_quiet_lookup_revokes_stale_progress(pushed, paired, monkeypatch):
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    mark()
    def broken(*args):
        raise RuntimeError('synthetic lookup failure')
    with monkeypatch.context() as patch:
        patch.setattr(plugin.explicit_progress.readiness, 'quiet', broken)
        assert plugin._progress_quiet('explicit-parent', 'explicit-turn') is False
    finish()
    assert [event['type'] for event in pushed] == ['response.ready']
