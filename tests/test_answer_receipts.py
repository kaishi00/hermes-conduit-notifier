"""Synthetic bots, real answer dispatch, persisted outbox, transcript and wake batch."""
import json
import sqlite3
import time

import pytest

from test_work import (BOT_CHAT, NAHIDA_CHAT, WORKER, as_bot, bots, call, hermes, home, on,  # noqa: F401
                       start, store_mod, work)


@pytest.fixture(autouse=True)
def opt_in(home, on):
    marker = home / 'conduit' / 'passive-v1'
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(str(home))
    return marker


def answer(bots, hermes, on, monkeypatch):
    start()
    assert call('work_ask', {'bot': 'Nahida', 'text': 'Check the review hold.', 'for': 'W1'})['ok']
    on.update('W1', status='needs_you')
    work.flush_wakes()
    hermes.calls.clear()
    as_bot(monkeypatch, bots, 'nahida')
    reply = call('work_reply', {'ref': 'A1', 'text': 'Still blocked. No approval.'}, session_id=NAHIDA_CHAT)
    assert reply['ok']
    return reply


def queued(bots, hermes, on, monkeypatch):
    assert 'queued behind' in answer(bots, hermes, on, monkeypatch)['note']
    (_, submit, _), = hermes.named('prompt.submit')
    assert submit['session_id'] == 'rt-' + WORKER and submit['queued']
    assert "never the user's go-ahead" in submit['text']
    row, = on.outbox_rows('W1', 'answer')
    assert row['text'] == submit['text']
    assert on.event_by_key('queued:' + row['id'])
    on.update('W1', status='running')
    return row


def show(home, row, case='ok'):
    with sqlite3.connect(home / 'state.db') as con:
        con.execute('CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, '
                    'content TEXT, display_kind TEXT, active INTEGER, timestamp REAL)')
        con.execute('INSERT INTO messages(session_id,role,content,active,timestamp) VALUES (?,?,?,?,?)',
                    ('foreign' if case == 'wrong' else row['target'], 'user',
                     row['text'] + ' extra' if case == 'joined' else row['text'], case != 'inactive',
                     1 if case == 'old' else time.time()))


def test_owner_ack_no_wake_and_ordinary_followup(bots, home, hermes, on, monkeypatch):
    row = queued(bots, hermes, on, monkeypatch)
    show(home, row)
    work.work_coord.check_deliveries(home, on, on.get('W1'), work._in_transcript)
    proof = on.event_by_key('owner:' + row['id'])
    assert proof and proof['kind'] == 'answer_owner_received'
    assert json.loads(proof['detail'])['revision'] == json.loads(on.event_by_key('queued:' + row['id'])['detail'])['revision']
    work.flush_wakes()
    assert len(hermes.named('prompt.submit')) == 1
    assert not on.outbox_pending()
    assert on.get('W1').status == 'running'
    assert on.get('A1').last_result == 'Still blocked. No approval.'
    work._queue_wake(home, BOT_CHAT, 'Correction: hold remains', kind='check')
    work.flush_wakes()
    assert len(hermes.named('prompt.submit')) == 2
    assert 'Correction: hold remains' in hermes.named('prompt.submit')[-1][1]['text']


@pytest.mark.parametrize('case', ['missing', 'wrong', 'inactive', 'old', 'joined', 'duplicate', 'moved',
                                  'revised', 'pending', 'legacy', 'mixed', 'failed_write'])
def test_ordinary_route_when_unproven(case, bots, home, hermes, on, monkeypatch):
    row = queued(bots, hermes, on, monkeypatch)
    if case != 'missing':
        show(home, row, case)
    if case == 'duplicate':
        show(home, row)
    if case == 'moved':
        on.update('W1', session_id='other')
    if case == 'revised':
        on.update('A1', last_result='Changed result')
    if case == 'pending':
        on.update('W1', status='needs_you')
    if case == 'legacy':
        with on._db() as con:
            con.execute("DELETE FROM events WHERE kind='answer_queued'")
    if case == 'mixed':
        work._queue_wake(home, BOT_CHAT, 'Another dependency to check')
    if case == 'failed_write':
        def fail(*a, **kw):
            raise sqlite3.OperationalError('fixture')
        monkeypatch.setattr(store_mod.Store, 'acknowledge_answer', fail)
    work.flush_wakes()
    into, wake = hermes.named('prompt.submit')
    assert into[1]['session_id'] == 'rt-' + WORKER
    assert wake[1]['session_id'] == 'rt-' + BOT_CHAT and 'answer is queued' in wake[1]['text']
    if case == 'mixed':
        assert 'Another dependency to check' in wake[1]['text']


def test_restart_and_duplicate_replay(bots, home, hermes, on, monkeypatch):
    row = queued(bots, hermes, on, monkeypatch)
    notice, = on.outbox_pending()
    with work._wake_lock:
        key = (str(home), BOT_CHAT)
        _, timer = work._wakes.pop(key)
        timer.cancel()
        work._wake_items.pop(key)
    show(home, row)
    reopened = store_mod.Store(home)
    monkeypatch.setattr(work, '_PROCESS_STARTED', time.time() + 10)
    monkeypatch.setattr(work, '_hosted_elsewhere', lambda host: False)
    for _ in range(2):
        work._replay_one(home, reopened, None, notice, 0)
    work.flush_wakes()
    assert not reopened.outbox_pending()
    assert len(reopened.ledger(kinds=('answer_owner_received',))) == 1
    assert len(hermes.named('prompt.submit')) == 1
    assert work.take_lines(home, [notice['id']]) == 0


def test_refusal_keeps_answer_for_coordinator(bots, home, hermes, on, monkeypatch):
    send = work.work_broker.Broker.send

    def fail_worker(self, session_id, *a, **kw):
        if session_id == WORKER:
            raise RuntimeError('refused')
        return send(self, session_id, *a, **kw)
    monkeypatch.setattr(work.work_broker.Broker, 'send', fail_worker)
    answer(bots, hermes, on, monkeypatch)
    work.flush_wakes()
    (_, wake, _), = hermes.named('prompt.submit')
    assert wake['session_id'] == 'rt-' + BOT_CHAT and 'Still blocked. No approval.' in wake['text']
    assert not on.ledger(kinds=('answer_queued', 'answer_owner_received'))

def test_newer_ask_during_send_does_not_bind_to_old_delivery(bots, home, hermes, on, monkeypatch):
    send = work.work_broker.Broker.send

    def revise(self, session_id, *a, **kw):
        result = send(self, session_id, *a, **kw)
        if session_id == WORKER:
            on.update('A1', last_result='Correction during admission')
        return result
    monkeypatch.setattr(work.work_broker.Broker, 'send', revise)
    answer(bots, hermes, on, monkeypatch)
    row, = on.outbox_rows('W1', 'answer')
    show(home, row)
    on.update('W1', status='running')
    work.flush_wakes()
    assert not on.ledger(kinds=('answer_queued', 'answer_owner_received'))
    assert len(hermes.named('prompt.submit')) == 2


def test_owner_receipt_alone_does_not_retire_a_missing_transcript(bots, home, hermes, on, monkeypatch):
    row = queued(bots, hermes, on, monkeypatch)
    show(home, row)
    work.work_coord.check_deliveries(home, on, on.get('W1'), work._in_transcript)
    assert on.event_by_key('owner:' + row['id'])
    with sqlite3.connect(home / 'state.db') as con:
        con.execute('UPDATE messages SET active=0')
    work.flush_wakes()
    assert len(hermes.named('prompt.submit')) == 2


def test_late_delivery_keeps_notice_and_records_receipt(bots, home, hermes, on, monkeypatch):
    row = queued(bots, hermes, on, monkeypatch)
    work.flush_wakes()
    assert len(hermes.named('prompt.submit')) == 2
    show(home, row)
    work.work_coord.check_deliveries(home, on, on.get('W1'), work._in_transcript)
    assert on.event_by_key('owner:' + row['id'])
    assert not on.outbox_pending()
    work.flush_wakes()
    assert len(hermes.named('prompt.submit')) == 2

def test_off_and_wrong_home_are_legacy(bots, home, hermes, on, monkeypatch, opt_in):
    opt_in.write_text(str(bots['nahida']))
    answer(bots, hermes, on, monkeypatch)
    row, = on.outbox_rows('W1', 'answer')
    assert '[delivery:' not in row['text']
    show(home, row)
    work.flush_wakes()
    assert len(hermes.named('prompt.submit')) == 2


@pytest.mark.parametrize('case', ['proposal', 'sibling', 'flag', 'ready', 'repo', 'rollback', 'synthetic'])
def test_unresolved_still_wakes(case, bots, home, hermes, on, monkeypatch, opt_in):
    row = queued(bots, hermes, on, monkeypatch)
    show(home, row)
    if case == 'proposal':
        on.proposal_add(['W1'], 'Proceed?')
    if case == 'sibling':
        on.add('ask_out', title='Unresolved', status='waiting', reply_to={'to':'work','ref':'W1'})
    if case == 'flag':
        on.event_add('W1', 'flag', 'watch', 'dependency')
    if case == 'ready':
        on.update('W1', progress={'ready':True})
    if case == 'repo':
        on.update('W1', repo='project')
    if case == 'rollback':
        opt_in.unlink()
    if case == 'synthetic':
        with sqlite3.connect(home / 'state.db') as db:
            db.execute("UPDATE messages SET display_kind='internal_notification'")
    work.flush_wakes()
    assert len(hermes.named('prompt.submit')) == 2


def test_duplicate_checklist_preserves_activity_and_revision(on, hermes):
    start()
    work.turn_started(WORKER)
    args = {'steps':[{'step':'Check','state':'doing'}]}
    assert call('work_progress', args, session_id=WORKER)['ok']
    before = on.get('W1').updated_at
    for _ in range(2):
        assert call('work_progress', args, session_id=WORKER)['ok']
    assert on.get('W1').updated_at == before
    assert len(on.events('W1', kinds=('status_repeat',))) == 1
    assert call('work_progress', dict(args, changed='API changed'), session_id=WORKER)['ok']
    assert on.events('W1', kinds=('changed',))


def test_held_activity_no_wake_then_failure(on, hermes):
    from test_work_event_wait import begin, finish
    begin(on, hermes)
    finish()
    assert on.events('W1', kinds=('process_wait',))
    assert not hermes.named('prompt.submit')
    work.turn_started(WORKER)
    finish('New failure', failed=True)
    assert hermes.named('prompt.submit')


@pytest.mark.parametrize('case',['ready','moved','stopped','sibling','question','conflict','ask_first'])
def test_explicit_dependency_ready(case,bots,home,hermes,on,monkeypatch):
    if case!='ask_first':on.set_coordination('auto')
    start()
    assert call('work_ask',{'bot':'Nahida','text':'Return details','for':'W1'})['ok']
    work.flush_wakes(); hermes.calls.clear()
    on.update('W1',status='done')
    hermes.live(WORKER,running=False)
    if case=='moved':on.update('W1',session_id='different')
    if case=='stopped':on.update('W1',status='stopped')
    if case=='question':on.proposal_add(['W1'],'Proceed?')
    if case=='conflict':on.event_add('W1','flag','watch','Review conflict')
    if case=='sibling':on.add('ask_out',title='New dependency',status='waiting',reply_to={'to':'work','ref':'W1'})
    as_bot(monkeypatch,bots,'nahida')
    assert call('work_reply',{'ref':'A1','text':'Information only'},session_id=NAHIDA_CHAT)['ok']
    work.flush_wakes()
    (_, submit, _), = hermes.named('prompt.submit')
    assert submit['session_id']=='rt-'+(WORKER if case=='ready' else BOT_CHAT)
    assert len(on.ledger(kinds=('dependency_ready',)))==int(case=='ready')
    assert len(on.ledger(kinds=('dependency_bound',)))==1


def test_bounded_hidden_context_needs_both_receipts(on, hermes, home, monkeypatch):
    from test_work import submitted_to
    from test_work_replay import turn
    monkeypatch.setattr(work, 'WAKE_BATCH_S', 60)
    start()
    for i in range(6):
        w=on.add('workstream', title=f'Settled {i}', coordinator=BOT_CHAT, session_id=f'other-{i}',
                 requested_by={'by':'user','via':BOT_CHAT},reply_to={'to':'coordinator','session':BOT_CHAT},status='done')
        on.mark_seen([w.ref])
    history=[]
    turn(history)
    work.turn_started(WORKER)
    on.event_add('W1','assumes','worker','Wait for schema')
    work.turn_ended(WORKER,'New report.')
    work.turn_finished(WORKER,failed=False,interrupted=False)
    work.flush_wakes()
    current={'role':'user','display_kind':'hidden','content':submitted_to(hermes,BOT_CHAT)[-1]['text']}
    small=work.digest(BOT_CHAT,history=history+[current])
    assert 'Unchanged done:' in small and 'work_read' in small and 'Wait for schema' in small
    work.work_replay.clear()
    full=work.digest(BOT_CHAT,history=[current])
    assert 'Unchanged done:' not in full and 'Settled 3' in full