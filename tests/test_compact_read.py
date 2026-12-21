from test_work import BOT_CHAT, WORKER, call, hermes, home, on, start, work  # noqa: F401


def test_compact_read_preserves_status_and_safety_and_full_recovery(on, hermes):
    start()
    for i in range(4):
        for k in ('found', 'changed', 'assumes', 'sent', 'user'):
            on.event_add('W1', k, 'user' if k == 'user' else 'worker', f'{k} {i}')
    for i in range(3):
        on.step_started('W1', WORKER, 'terminal', tool_call_id=str(i), summary=f'command {i}')
        if i != 2:
            on.step_ended('W1', tool='terminal', tool_call_id=str(i), outcome='error' if i else 'ok')
    args = {'ref': 'W1'}
    full = call('work_read', args)
    assert len(full['events']) == 20 and 'omitted' not in full
    for value in (False, 1, 'true', None):
        assert call('work_read', dict(args, compact=value)) == full
    for session in (BOT_CHAT, WORKER):
        brief = call('work_read', dict(args, compact=True), session_id=session)
        assert brief['link'] == full['link'] and brief['goal'] == full['goal']
        assert [ev['text'] for ev in brief['events']] == [ev['text'] for ev in full['events']
                                                       if ev['what'] not in ('found', 'changed') or ev['text'].endswith('3')]
        assert [s['outcome'] for s in brief['recent_steps']] == ['error', 'running']
        assert brief['omitted']['reports'] == 6 and brief['omitted']['steps'] == 1
    assert call('work_read', args) == full
    assert call('work_read', dict(args, compact=True, transcript=True)) == call('work_read', dict(args, transcript=True))


def test_compact_does_not_expose_an_ask_to_a_worker(on, hermes):
    start()
    on.add('ask_out', title='Private', status='waiting', executor={'bot': 'peer'})
    assert not call('work_read', {'ref': 'A1', 'compact': True}, session_id=WORKER)['ok']
    assert call('work_read', {'ref': 'A1', 'compact': True}) == call('work_read', {'ref': 'A1'})
