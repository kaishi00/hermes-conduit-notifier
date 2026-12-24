"""Talking with a workstream stays between the user and it. A peer's fact is never taken for the user."""
import json
import sqlite3
import sys
import time

import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,plugin,assign,launch,end,call,snapshot,WORKER,BOT_CHAT
from test_direct_work import owner_turn,says,digest,intent,routes
from test_semantic_routes import desk,peer,pairs,FACT

JOB='proc_34d0c20fb422'
coord=work.work_coord


@pytest.fixture
def alerts(monkeypatch):
    kept=[];monkeypatch.setattr(routes,'_alert',lambda store,chat,key,title,body,**more:kept.append((chat,title)) or 'accepted');return kept


def turn(runtime,who='user'):
    with sqlite3.connect(runtime.db) as db:
        if 'intent' in {x[1] for x in db.execute('PRAGMA table_info(session_admissions)')}:db.execute("UPDATE session_admissions SET status='terminal'")
    owner_turn(runtime,**{'user':{'request':'typed-'+str(time.time())},'job':{'principal':'automation:x'},'coordinator':{'request':'conduit-plugin-1'}}[who])
    time.sleep(.01);work.turn_started(WORKER)


def test_replies_stay_here(runtime,on,home,hermes,alerts):  # the fixture fails on any coordinator turn
    assign(on,hermes)
    for said in ('What did you find?','And the second one?'):
        turn(runtime);end(runtime,'Here is my answer to: '+said,None)
        w=on.get('W1');assert (w.status,bool(w.closed_at),rt.state(on,'W1'))==('done',False,'needs_input') and said in w.last_result
        assert not work.waits_on_user(w)
    assert not runtime.messages[BOT_CHAT] and alerts==[(WORKER,'New reply')]*2
    turn(runtime);end(runtime,'All finished.','completed');rt.recover(on);work.flush_wakes()
    assert 'All finished.' in runtime.messages[BOT_CHAT][0]['content'] and on.get('W1').closed_at


def test_no_alert_when_the_user_is_here(runtime,on,home,hermes,alerts,monkeypatch):
    monkeypatch.setattr(routes,'reading',lambda *a:True)
    assign(on,hermes);turn(runtime);end(runtime,'Answer.',None)
    assert not alerts and rt.state(on,'W1')=='needs_input'


def test_a_job_started_in_conversation_reports_here(runtime,on,home,hermes,alerts):
    assign(on,hermes);turn(runtime);job=launch(runtime,JOB,7);end(runtime,'Running it, I will tell you.',None)
    assert rt.state(on,'W1')=='waiting' and on.get('W1').status=='running'
    with on._db() as con:
        a=rt.get(con,'W1');a['jobs'][JOB]['seen']=True;rt.save(con,a,'waiting','test')
    turn(runtime,'job');end(runtime,'It passed.',None)
    assert rt.state(on,'W1')=='needs_input' and len(alerts)==2 and not runtime.messages[BOT_CHAT]


def test_delegated_work_still_reports_to_the_coordinator(runtime,on,home,hermes,alerts,monkeypatch):
    woken=[];monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:woken.append(sid) or 'queued')
    assign(on,hermes);turn(runtime);end(runtime,'Answer.',None);assert not woken
    turn(runtime,'coordinator');end(runtime,'I stopped halfway.',None)
    assert woken==[BOT_CHAT] and rt.state(on,'W1')=='blocked' and len(alerts)==1


@pytest.mark.parametrize('case',['failed','ready','blocked','held'])
def test_real_boundaries_survive_a_conversation(runtime,on,home,hermes,alerts,monkeypatch,case):
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *a:'queued')
    assign(on,hermes);turn(runtime)
    if case=='ready':call('work_progress',{'ready':True},WORKER)
    if case=='held':on.proposal_add(['W1'],'Approve?')
    end(runtime,'Here.','blocked' if case=='blocked' else None,failed=case=='failed')
    assert not snapshot(on).get('replied') and not alerts


def test_a_peer_fact_is_not_the_user(runtime,on,home,hermes):
    """W65, events 5100-5116."""
    assign(on,hermes);launch(runtime,JOB,7);end(runtime,'[SILENT]',None);assert rt.state(on,'W1')=='waiting'
    fact='W2: The user decided in its chat: Install it now'
    on.event_add('W1','inform','worker',fact,source='W2')
    with sqlite3.connect(runtime.db) as db:
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,role,content,display_kind,active DEFAULT 1,timestamp)')
        db.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES (?,'user',?,?)",(WORKER,coord.PEER_FACT+fact,time.time()))
    time.sleep(.01);work.turn_started(WORKER);end(runtime,'[SILENT]',None)
    assert not on.events('W1',kinds=('user',)) and rt.state(on,'W1')=='waiting'
    assert not intent.newer_here(home,on,on.get('W1'),0) and 'wrote in its chat' not in digest(on)
    with sqlite3.connect(runtime.db) as db:db.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES (?,'user','Use blue',?)",(WORKER,time.time()))
    coord.read_user_words(home,on,on.get('W1'));assert [e['text'] for e in on.events('W1',kinds=('user',))]==['Use blue']


@pytest.mark.parametrize('state,p,woken',[('waiting',.66,False),('waiting',.9,True),('working',.66,True),('idle',.9,False)])
def test_a_worker_at_rest_is_woken_only_when_it_matters(desk,state,p,woken):
    on=desk.on;desk.say={'iOS':('WAKE_WORKER',p)}
    with on._db() as con:
        a=rt.get(con,'W2')
        if state=='idle':a['replied']=True
        rt.save(con,a,'needs_input' if state=='idle' else state,'test')
    if state=='idle':on.update('W2',status='done')
    desk.report();assert bool(desk.sent)==woken and FACT in desk.context('W2')


@pytest.mark.parametrize('case',['stopped','stopped-silent','failed-job','lost-job'])
def test_job_trouble_in_a_conversation_stays_there(runtime,on,home,hermes,alerts,monkeypatch,case):
    """W34, events 5178-5181: a job the worker stopped itself woke the coordinator."""
    woken=[];monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:woken.append(sid) or 'queued')
    assign(on,hermes);turn(runtime);job=launch(runtime,JOB,7);kept=None
    if case=='lost-job':runtime.jobs.clear()
    else:job.exited=True;job.exit_code=-15 if case.startswith('stopped') else 1;job.completion_reason='killed' if case.startswith('stopped') else 'exited';job.termination_source='process.kill' if case.startswith('stopped') else ''
    if case=='stopped-silent':kept=launch(runtime,'proc_0f2b8f0dc1aa',8)
    end(runtime,'[SILENT]' if kept else 'I stopped that one.',None)
    assert not woken and rt.state(on,'W1') in ('waiting','needs_input')
    assert snapshot(on)['jobs'][JOB]['seen']==case.startswith('stopped')


def test_a_job_killed_by_something_else_is_still_a_failure(runtime,on,home,hermes,monkeypatch):
    woken=[];monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:woken.append(sid) or 'queued')
    assign(on,hermes);job=launch(runtime,JOB,7)
    job.exited=True;job.exit_code=-9;job.completion_reason='killed';job.termination_source='backend_lost'
    end(runtime,'All done.',None)
    assert woken==[BOT_CHAT] and rt.state(on,'W1')=='blocked'


@pytest.mark.parametrize('case',['unverified-launch','expired'])
def test_limits_for_unattended_work_dont_interrupt_a_conversation(runtime,on,home,hermes,alerts,case):
    assign(on,hermes)
    with on._db() as con:
        a=rt.get(con,'W1');a.update({'uncertain':True} if case=='unverified-launch' else {'until':time.time()-5});rt.save(con,a,'working','test')
    turn(runtime);end(runtime,'Here is where it stands.',None)
    assert rt.state(on,'W1')=='needs_input' and snapshot(on)['until']>time.time()+3600
    if case=='unverified-launch':
        turn(runtime);assert call('work_progress',{'assignment':'completed'},WORKER)['ok']  # finishing is still checked
        runtime.messages[WORKER].append(dict(role='assistant',id=99,timestamp=time.time(),content='Done.'))
