"""Only explicit current-turn intent adds response-ready suppression."""
import json
import pytest
from test_turn_end_pushes import plugin, pushed, paired, homes

@pytest.fixture(autouse=True)
def fresh_intent(monkeypatch):
    state = plugin.explicit_progress.readiness
    state.clear()
    monkeypatch.setattr(plugin.live_activity.reporter, 'turn_started', lambda *a: None)
    monkeypatch.setattr(plugin.live_activity.reporter, 'turn_ended', lambda *a: None)
    yield
    state.clear()

def dispatch_background(session='explicit-parent', turn='explicit-turn'):
    plugin._post_tool_call(session_id=session, turn_id=turn, task_id='task',
        tool_call_id='delegate-call', tool_name='delegate_task', args={}, status='ok',
        result=json.dumps({'status':'dispatched', 'mode':'background', 'delegation_id':'deleg-batch',
                           'units':[{'delegation_id':'deleg-a'},{'delegation_id':'deleg-b'}],
                           'subagent_ids':['agent-a','agent-b']}))

def finish(session='explicit-parent', turn='explicit-turn', response='A readable answer.', **outcome):
    plugin._post_llm_call(session_id=session, turn_id=turn, assistant_response=response)
    plugin._on_session_end(session_id=session, turn_id=turn,
                           **({'completed':True, 'failed':False} | outcome))

def partial_history():
    return [{'role':'assistant','tool_calls':[{'id':'delegate-call','function':{'name':'delegate_task'}}]},
            {'role':'tool','tool_call_id':'delegate-call','content':json.dumps({
                'status':'dispatched','mode':'background','units':[{'delegation_id':'deleg-a'},{'delegation_id':'deleg-b'}]})},
            {'role':'assistant','content':'Research started.'},
            {'role':'user','content':'First result.', 'display_kind':'async_delegation_complete',
             'display_metadata':{'delegation_id':'deleg-a'}}]

def test_untagged_dispatch_then_tool_then_actionable_prose_notifies(pushed):
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    dispatch_background()
    plugin._pre_tool_call(session_id='explicit-parent', turn_id='explicit-turn',
                          tool_name='terminal', task_id='task', tool_call_id='ordinary-call', args={})
    text = 'Please sign in to continue. Which account should I use?'
    finish(response=text)
    assert [(e['type'], e['body']) for e in pushed] == [('response.ready', text)]

def test_untagged_partial_sibling_result_notifies(pushed):
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn', conversation_history=partial_history())
    finish(response='The first result is ready; please choose a destination.')
    assert [e['type'] for e in pushed] == ['response.ready']


def mark(session='explicit-parent', turn='explicit-turn'):
    args = {'title':'Still working', 'body':'Checking.', 'progress_only':True}
    identity = dict(session_id=session, turn_id=turn, task_id='task', tool_call_id='progress-call',
                    tool_name='conduit_notify', args=args)
    plugin._pre_tool_call(**identity)
    result = plugin.notify_tool.handle(args, session_id=session, is_child=plugin._is_child)
    plugin._post_tool_call(**identity, result=result, status='ok')
    assert json.loads(result)['progress_requested'] is True


def test_compaction_rotation_fails_open_without_reading_ancestors(pushed, paired, monkeypatch):
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    mark()
    reads = []
    monkeypatch.setattr(plugin, '_compaction_ancestors', lambda session: reads.append(session) or ['explicit-parent'])
    finish(session='rotated-parent')
    assert [e['type'] for e in pushed] == ['response.ready']
    assert reads == [], 'Notification eligibility must not read session ancestry'


def test_new_turn_revokes_prior_turn_intent_even_if_prior_final_arrives_late(pushed, paired):
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    mark()
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='next-turn')
    finish()
    assert [e['type'] for e in pushed] == ['response.ready']


def test_missing_session_native_attempt_cannot_leave_stale_opt_out(pushed, paired):
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    mark()
    plugin._pre_tool_call(tool_name='terminal', args={})
    finish()
    assert [e['type'] for e in pushed] == ['response.ready']


@pytest.mark.parametrize('flag', [None, False, 'true', 1, {}, []])
def test_false_or_uncertain_flags_leave_native_ready_eligible(pushed, paired, flag):
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    args = {'title':'Answer ready', 'body':'Please review.', 'progress_only':flag}
    identity = dict(session_id='explicit-parent', turn_id='explicit-turn', task_id='task',
                    tool_call_id='flag-call', tool_name='conduit_notify', args=args)
    plugin._pre_tool_call(**identity)
    result = plugin.notify_tool.handle(args, session_id='explicit-parent', is_child=plugin._is_child)
    plugin._post_tool_call(**identity, result=result, status='ok')
    finish()
    assert [e['type'] for e in pushed] == ['response.ready']


def test_explicit_progress_after_delegation_suppresses_only_this_ready(pushed, paired):
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    dispatch_background()
    mark()
    finish()
    assert pushed == []
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='next-turn')
    finish(turn='next-turn', response='The useful answer is ready.')
    assert [e['type'] for e in pushed] == ['response.ready']


def test_accepted_child_after_parent_end_keeps_stock_background_notification(pushed, paired):
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    plugin._subagent_start(parent_session_id='explicit-parent', parent_turn_id='explicit-turn',
                           child_session_id='explicit-child', child_subagent_id='agent-a')
    dispatch_background()
    mark()
    finish()
    assert pushed == []
    plugin._subagent_stop(parent_session_id='explicit-parent', parent_turn_id='explicit-turn',
                          child_session_id='explicit-child', child_status='completed', child_summary='Result ready.')
    assert [e['type'] for e in pushed] == ['background_task.finished']


def test_unrelated_session_retraction_does_not_cancel_valid_intent(pushed, paired):
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    mark()
    plugin._pre_tool_call(session_id='other-parent', turn_id='other-turn', tool_name='terminal', args={})
    finish()
    assert pushed == []


def test_interruption_drops_ready_and_next_turn_is_normal(pushed, paired, monkeypatch):
    ended = []
    monkeypatch.setattr(plugin.live_activity.reporter, 'turn_ended', lambda *a: ended.append(a))
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='explicit-turn')
    mark()
    finish(completed=False, interrupted=True)
    assert pushed == []
    assert ended and ended[0][0] == 'explicit-parent'
    plugin._pre_llm_call(session_id='explicit-parent', turn_id='next-turn')
    finish(turn='next-turn')
    assert [e['type'] for e in pushed] == ['response.ready']


@pytest.mark.parametrize('missing', [None, '', False, 7, {}, []])
def test_uncertain_store_identity_never_suppresses(tmp_path, missing):
    state = plugin.explicit_progress.ProgressIntent(limit=2)
    state.started(tmp_path, 'session', missing)
    state.tool_attempt(tmp_path, 'session', missing, 'task', 'call', 'conduit_notify')
    assert not state.progress_result(tmp_path, 'session', missing, 'task', 'call', 'conduit_notify',
                                     {'progress_only':True}, {'ok':True, 'progress_requested':True}, 'ok')
    state.ended(tmp_path, 'session', missing)
    assert not state.quiet(tmp_path, 'session', 'turn')


def test_one_bounded_entry_per_home_session_and_atomic_consume(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    state = plugin.explicit_progress.ProgressIntent(limit=2)
    args = {'progress_only':True}
    result = {'ok':True, 'progress_requested':True}
    for session in ('old', 'other', 'current'):
        state.tool_attempt(tmp_path, session, 'turn', 'task', 'call', 'conduit_notify')
    assert len(state._sessions) == 2
    assert not state.progress_result(tmp_path, 'old', 'turn', 'task', 'call', 'conduit_notify', args, result, 'ok')
    def consume(_):
        return state.progress_result(tmp_path, 'current', 'turn', 'task', 'call', 'conduit_notify', args, result, 'ok')
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(consume, range(16))).count(True) == 1
    assert state.quiet(tmp_path, 'current', 'turn')
    assert not state.quiet(tmp_path / 'other-home', 'current', 'turn')
    for turn in ('next', 'latest'):
        state.started(tmp_path, 'current', turn)
        assert len(state._sessions) == 2
        assert not state.quiet(tmp_path, 'current', 'turn')
    state.clear()
    assert not state._sessions


def test_sessionless_call_takes_back_only_its_own_chats_mark(tmp_path):
    state = plugin.explicit_progress.ProgressIntent(limit=4)
    args = {'progress_only':True}
    result = {'ok':True, 'progress_requested':True}
    for session in ('a', 'b'):
        state.tool_attempt(tmp_path, session, 'turn', 'task', 'call', 'conduit_notify')
        assert state.progress_result(tmp_path, session, 'turn', 'task', 'call', 'conduit_notify', args, result, 'ok')
    # chat b's execute_code script calls a tool: only b's mark goes.
    state.tool_attempt(tmp_path, None, None, 'code-task', 'inner', 'terminal', 'b')
    assert state.quiet(tmp_path, 'a', 'turn')
    assert not state.quiet(tmp_path, 'b', 'turn')
    # an owner nobody knows still clears every mark.
    state.tool_attempt(tmp_path, None, None, 'code-task', 'inner', 'terminal')
    assert not state._sessions


@pytest.mark.parametrize('flag', [None, False])
def test_unset_progress_flag_keeps_the_headline(paired, flag):
    result = plugin.notify_tool.handle({'title': 'Answer ready', 'body': 'Please review.', 'progress_only': flag},
                                       session_id='explicit-parent', is_child=plugin._is_child)
    result = json.loads(result)
    assert result.get('ok') is True and 'progress_requested' not in result


def test_a_scripts_tool_call_keeps_its_chats_turn_for_the_calls_it_makes(paired, monkeypatch):
    """A tool an execute_code script calls comes with only the script's task: the Hermes tools its
    handler runs still belong to the chat's turn, so a guard that refuses calls in none lets them by."""
    work, dispatch = plugin.work_tool, plugin.tool_dispatch
    monkeypatch.setattr(work, "_code_cells", {})
    work._code_began('explicit-parent', 'explicit-turn', 'task-script')
    plugin._pre_tool_call(session_id='', task_id='task-script', tool_name='conduit_call_watch', args={'action': 'list'})
    seen = []
    monkeypatch.setattr(dispatch, "dispatcher", lambda: lambda name, args, **ids: seen.append(ids.get("turn_id")))
    dispatch.run("cronjob_manage", {}, session_id='', task_id='task-script', own_rules=False)
    assert seen == ['explicit-turn']
