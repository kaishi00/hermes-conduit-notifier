import json
import sqlite3
import time

import pytest
from test_work import (on,home,hermes,work,WORKER_1,BOT_CHAT,submitted_to,batched,start)
from test_work_event_wait import begin,finish,HANDLE,WAIT
from test_work_rejoin import job
from test_work_watch import two,watch,told,Helper,FLAG


@pytest.fixture(autouse=True)
def private(on,home):
    (home/'conduit'/'passive-v1').write_text(str(home))


def launch(home,on,hermes,job):
    begin(on,hermes)
    job.pid=711
    job.started_at=time.time()
    with sqlite3.connect(home/'state.db') as db:
        db.execute('CREATE TABLE messages(session_id TEXT, role TEXT, tool_name TEXT, tool_call_id TEXT, content TEXT, timestamp REAL, active INTEGER)')
        db.execute("INSERT INTO messages VALUES (?,'tool','terminal','launch',?,?,1)",
                   (WORKER_1,json.dumps(dict(session_id=HANDLE,pid=711,exit_code=0,notify_on_complete=True)),time.time()))
    finish()
    work.turn_started(WORKER_1)
    work._rejoins.clear()


def test_saved_launch_and_registry_reconcile_without_relaunch(home,on,hermes,job):
    launch(home,on,hermes,job)
    finish()
    assert on.get('W1').status=='running'
    assert not hermes.named('prompt.submit') and not hermes.named('session.steer')
    key=(str(home),'W1')
    assert 0<work._held_timers[key].interval<=work._PROCESS_LIMIT
    job.exited=True
    work.turn_started(WORKER_1)
    finish('Actual completion: needs review')
    assert len(submitted_to(hermes,BOT_CHAT))==1


@pytest.mark.parametrize('copy',[None,(1,0),(0,1)])
def test_a_condense_doesnt_lose_a_running_jobs_launch(home,on,hermes,job,copy):
    """Its copy has a new time and shortened words, and the launch itself is marked as if taken back."""
    launch(home,on,hermes,job)
    with sqlite3.connect(home/'state.db') as db:
        db.execute('ALTER TABLE messages ADD COLUMN compacted DEFAULT 0');db.execute('UPDATE messages SET active=0')
        if copy:db.execute("INSERT INTO messages SELECT session_id,role,tool_name,tool_call_id,'[shortened]',timestamp+900,?,? FROM messages",copy)
    finish();assert on.get('W1').status==('running' if copy else 'interrupted')


@pytest.mark.parametrize('change',[{'pid':999},{'parent_session_id':'other'},{'detached':True},
                                   {'notify_on_complete':False},{'exited':True,'exit_code':0},
                                   {'exited':True,'exit_code':7},{'started_at':1.0}])
def test_uncertainty_not_failure(home,on,hermes,job,change):
    launch(home,on,hermes,job)
    vars(job).update(change)
    finish()
    wake,=submitted_to(hermes,BOT_CHAT)
    if change.get('exit_code')==7:
        assert on.get('W1').status=='failed' and 'code 7' in wake['text']
    else:
        assert on.get('W1').status=='interrupted' and not on.get('W1').error
        assert 'unconfirmed' in wake['text']
    assert not submitted_to(hermes,WORKER_1)


def test_duplicate_unconfirmed_wait_and_new_evidence(home,on,hermes,job):
    launch(home,on,hermes,job)
    job.notify_on_complete=False
    finish()
    work.turn_started(WORKER_1)
    finish()
    assert len(submitted_to(hermes,BOT_CHAT))==1
    work.turn_started(WORKER_1)
    hermes.live(BOT_CHAT,running=False)
    on.event_add('W1','found','worker','Actual new blocker')
    finish()
    assert len(submitted_to(hermes,BOT_CHAT))==2


def test_no_speculative_page_without_grounding(on,home,told):
    two(on)
    on.event_add('W1','found','worker','A different package changed')
    helper=Helper(dict(FLAG,why='These seem similar'))
    assert watch.check(home,ask=helper) is None
    assert len(on.ledger(kinds=('unconfirmed_overlap',)))==1 and not batched()
    watch.check(home,ask=helper)
    assert len(helper.read)==1


def test_concrete_cross_ref_scopes_helper(on,home,told):
    two(on);start('Unrelated job','Prepare the slide deck')
    on.event_add('W1','found','worker','W2 is blocked on a removal')
    helper=Helper(FLAG)
    assert watch.check(home,ask=helper)['woke']
    assert 'Unrelated job' not in helper.read[0]


def test_uncertain_dependency_preserved(on,home,told):
    two(on)
    on.event_add('W1','assumes','worker','The old interface is stable')
    helper=Helper(FLAG)
    assert watch.check(home,ask=helper)['woke']
    assert 'Billing export' in helper.read[0]

@pytest.mark.parametrize('handle,others,pid,age',[
    ('proc_69101bbe65e9',['proc_f27279b6bd5b'],2821466,49),
    ('proc_2a1a743b48c4',['proc_860f1794fd60','proc_f12303767db9'],2822089,115),
    ('proc_992dba986f95',[],2717711,2181),
])
def test_matching_launch_beats_different_last_receipt(home,on,hermes,job,monkeypatch,handle,others,pid,age):
    # Sanitized launch order, elapsed seconds and owner PID; no command or output.
    import sys
    from types import SimpleNamespace
    from test_work import start
    start()
    now=time.time()
    with on._db() as db:
        db.execute('UPDATE work SET created_at=? WHERE ref=?',(now-age-5,'W1'))
    work.turn_started(WORKER_1)
    hermes.calls.clear()
    key=(str(home),'W1')
    sessions={}
    registry=sys.modules['terminal_backends.process_registry'].process_registry
    monkeypatch.setattr(registry,'get',sessions.get)
    with sqlite3.connect(home/'state.db') as db:
        db.execute('CREATE TABLE messages(session_id TEXT, role TEXT, tool_name TEXT, tool_call_id TEXT, content TEXT, timestamp REAL, active INTEGER)')
        for i,h in enumerate([handle,*others]):
            proc=SimpleNamespace(**dict(vars(job), id=h,pid=pid+i,started_at=now-age+i))
            sessions[h]=proc
            data=json.dumps(dict(session_id=h,pid=proc.pid,notify_on_complete=True,error=None,exit_code=0))
            db.execute("INSERT INTO messages VALUES (?,'tool','terminal',?,?,?,1)", (WORKER_1,h,data,proc.started_at+0.032))
            if others:
                work.step_started(WORKER_1,'terminal',{'command':'test'},tool_call_id=h)
                work.step_ended(WORKER_1,'terminal',status='ok',tool_call_id=h,result=data)
    if not others:
        work._rejoins[key]=work._Rejoin(on.get('W1').turn_at,work._Owner(HANDLE,WORKER_1,'original','chat',now-30),time.monotonic()+220)
    finish(f'Waiting for {handle}.')
    assert on.get('W1').status=='running'
    assert not hermes.named('prompt.submit') and not on.ledger(kinds=('notification_check',))
    assert work._rejoins[key].owner.handle==handle and work._held_timers[key].interval<=work._PROCESS_LIMIT-age+1
    assert len(work._held_timers)==1
    work.turn_started(WORKER_1)
    finish('New result from the job')
    assert len(submitted_to(hermes,BOT_CHAT))==1


@pytest.mark.parametrize('mismatch',['owner','deadline'])
def test_same_handle_conflict_cannot_replace_authority(on,home,hermes,job,mismatch):
    launch(home,on,hermes,job)
    owner=work._live_owner(HANDLE,WORKER_1)
    if mismatch=='owner':owner=owner._replace(task='changed')
    work._rejoins[(str(home),'W1')]=work._Rejoin(on.get('W1').turn_at,owner,0 if mismatch=='deadline' else time.monotonic()+120)
    finish()
    assert on.get('W1').status=='interrupted'
    assert len(submitted_to(hermes,BOT_CHAT))==1
