"""Lifecycle tests: production plugin hooks, scratch homes, synthetic gateway transports only."""
import json
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest
from test_work import work,plugin,home,on,bots,hermes,start,call,as_bot,BOT_CHAT,WORKER,NAHIDA_CHAT,submitted_to

rt=work.work_runtime


REAL_RESUME=rt.resume_owner  # the fixture below stands in for it


@pytest.fixture
def runtime(home,on,bots,hermes,monkeypatch):
    for name in ('assignment-v1','passive-v1','worker-ask-v1'):
        (home/'conduit'/name).write_text(str(home))
    on.set_coordination('auto')
    monkeypatch.setattr(sys.modules[work.__package__],'_guest_sandbox',plugin._guest_sandbox,raising=False)
    monkeypatch.setattr(rt,'_stopped',False)
    monkeypatch.setattr(work.work_broker,'_gateway_runs_here',lambda:False)
    monkeypatch.setattr(work.work_watch,'_ask',lambda *a:pytest.fail('unexpected helper inference'))
    dbfile=home/'state.db'
    with sqlite3.connect(dbfile) as db:
        db.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT)')
        db.executemany('INSERT INTO sessions VALUES (?,?)',[(sid,'local') for sid in (BOT_CHAT,WORKER)])
        db.execute('CREATE TABLE session_admissions(seq INTEGER PRIMARY KEY,target_session_id,principal_id,request_id,status,outcome,payload_json)')
    messages={WORKER:[],BOT_CHAT:[]}
    def append(chat,key,text,kind,metadata):
        messages[chat].append(dict(id=42,role='user',content=text,display_kind=kind,display_metadata=dict(metadata,completion_admission=key)))
    handle=SimpleNamespace(get_messages=lambda sid:messages[sid],close=lambda:None,append_completion_note=append)
    monkeypatch.setattr(rt.hermes_store,'open_store',lambda *a,**kw:handle)
    jobs={}; queue=[]
    reg=SimpleNamespace(get=jobs.get,is_completion_consumed=lambda h:False)
    monkeypatch.setattr(rt,'resume_owner',lambda store,a,name,job:queue.append(name) or 'owner-recovery')
    monkeypatch.setitem(sys.modules,'terminal_backends.process_registry',SimpleNamespace(process_registry=reg))
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *a:pytest.fail('unexpected coordinator inference'))
    yield SimpleNamespace(messages=messages,handle=handle,jobs=jobs,queue=queue,db=dbfile)
    rt.cancel(None)


def assign(on,hermes,direct=True):
    result=start('Runtime task','Compare independent inputs and report.',report_only=direct)
    assert result['ok'],result
    assert 'Assignment runtime' in submitted_to(hermes,WORKER)[0]['text']
    work.turn_started(WORKER)
    assert rt.state(on,'W1')=='working'
    hermes.calls.clear()


def launch(runtime,name,pid):
    job=SimpleNamespace(id=name,pid=pid,started_at=time.time(),owner_task_id='owner',session_key='route',
                        parent_session_id=WORKER,notify_on_complete=True,exited=False,exit_code=None,detached=False)
    runtime.jobs[name]=job
    work.step_started(WORKER,'terminal',{'command':'test'},tool_call_id=name)
    work.step_ended(WORKER,'terminal',tool_call_id=name,status='ok',result={'exit_code':0,'pid':pid,'session_id':name,'notify_on_complete':True})
    return job


def end(runtime,body='',intent='waiting',failed=False):
    if intent:
        result=call('work_progress',{'assignment':intent},WORKER)
        assert result['ok'],result
    if body:
        runtime.messages[WORKER].append(dict(role='assistant',id=10+len(runtime.messages[WORKER]),timestamp=time.time(),content=body))
    work.turn_ended(WORKER,body)
    work.turn_finished(WORKER,failed=failed,interrupted=False)
    work.flush_wakes()


def admit(runtime,job):
    job.exited=True;job.exit_code=0
    key=json.dumps(['completion',job.id,job.started_at],separators=(',',':'))
    with sqlite3.connect(runtime.db) as db:
        db.execute('INSERT INTO session_admissions VALUES (NULL,?,?,?,?,?,?)',(WORKER,'automation:route',key,'terminal','completed',json.dumps(dict(local_automation_v1=dict(route='route',target=WORKER,owner=WORKER,identity=key,display_kind='process_complete')))))


def snapshot(on):
    with on._db(write=False) as con:return rt.get(con,'W1')


@pytest.mark.parametrize('ids',[('proc_69101bbe65e9','proc_f27279b6bd5b'),('proc_2a1a743b48c4','proc_860f1794fd60','proc_f12303767db9')])
def test_assignment_lives_across_jobs_restart_peer_and_late_receipt(runtime,on,home,hermes,bots,monkeypatch,ids):
    assign(on,hermes)
    jobs=[launch(runtime,h,100+i) for i,h in enumerate(ids)]
    ask=call('work_ask',{'bot':'Nahida','text':'Return timing only.'},WORKER)
    assert ask['ok'],ask
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:'queued' if sid==NAHIDA_CHAT else pytest.fail('unexpected Herta wake'))
    work.flush_wakes()
    end(runtime,'Waiting for '+ids[0]+'.')
    a=snapshot(on);assert a['state']=='waiting' and set(a['jobs'])==set(ids)
    rt.shutdown();on.update('W1',status='interrupted')
    work._recover(home,on,None,['W1']);rt.recover(on)
    assert snapshot(on)['state']=='recovering'
    for j in jobs[1:]:admit(runtime,j)
    missed=jobs[0];missed.exited=True;missed.exit_code=0
    with monkeypatch.context() as m:
        m.setattr(rt,'GRACE',0)
        m.setattr(work.work_broker,'_gateway_runs_here',lambda:True)
        rt.reconcile(on,'W1',a['id'])
        assert runtime.queue==[ids[0]]
        admit(runtime,missed)
        rt.reconcile(on,'W1',a['id'])
        assert runtime.queue==[ids[0]]
    hermes.live(WORKER,running=False)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida')
        assert call('work_reply',{'ref':'A1','text':'11 seconds'},NAHIDA_CHAT)['ok']
        work.flush_wakes()
    answer,=submitted_to(hermes,WORKER)
    runtime.messages[WORKER].append(dict(role='user',active=1,timestamp=time.time(),content=answer['text']))
    work.turn_started(WORKER)
    end(runtime,'Compared both inputs: 11 seconds.','completed')
    assert snapshot(on)['state']=='completed'
    note,=runtime.messages[BOT_CHAT]
    assert '11 seconds' in note['content'] and WORKER in note['content']
    assert not on.ledger(kinds=('watch','ended'))
    assert not on._read("SELECT 1 FROM outbox WHERE kind='wake' AND target=?",(BOT_CHAT,))
    with on._db() as con:con.execute("UPDATE outbox SET outcome='' WHERE id LIKE 'result-%'")
    rt.recover(on);work.flush_wakes()
    assert len(runtime.messages[BOT_CHAT])==1 and not on.outbox_pending()


def test_stop_fence(runtime,on,hermes):
    assign(on,hermes);j=launch(runtime,'proc_992dba986f95',61)
    end(runtime);a=snapshot(on)
    assert call('work_stop',{'ref':'W1'})['ok']
    j.exited=True;j.exit_code=0
    rt.reconcile(on,'W1',a['id']);rt.recover(on)
    assert snapshot(on)['state']=='stopped' and not runtime.queue and not runtime.messages[BOT_CHAT]


@pytest.mark.parametrize('mode',['error','approval','failure','deadline','unknown','untyped','late-flag'])
def test_unsafe_escalates(mode,runtime,on,home,hermes,monkeypatch):
    wakes=[]
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:wakes.append(sid) or 'queued')
    assign(on,hermes)
    if mode in ('deadline','unknown','failure'):
        j=launch(runtime,'proc_992dba986f95',61);end(runtime);a=snapshot(on)
        if mode=='deadline':
            with on._db() as con:
                a['until']=0;rt.save(con,a,'waiting','deadline')
        if mode=='unknown':j.parent_session_id='other'
        if mode=='failure':j.exited=True;j.exit_code=1
        rt.reconcile(on,'W1',a['id']);work.flush_wakes()
    else:
        # The owner decides completion (442aa41); an open decision or news it hasn't seen still stops it.
        if mode=='approval':
            on.proposal_add(['W1'],'Proceed?');assert not call('work_progress',{'assignment':'completed'},WORKER)['ok']
        if mode=='late-flag':
            assert call('work_progress',{'assignment':'completed'},WORKER)['ok'];on.event_add('W1','flag','watch','Dependency unresolved')
        end(runtime,'Needs review',None if mode in ('untyped','approval','late-flag') else 'completed',mode=='error')
    assert wakes==[BOT_CHAT] and not runtime.messages[BOT_CHAT]
    assert snapshot(on)['state']==('needs_input' if mode=='approval' else 'blocked') and not on.get('W1').closed_at
    assert on.ledger(kinds=('runtime',))[-1]['text']=='coordinator-submit'


def test_transport_retry_never_repeats_effect(runtime,on,hermes,monkeypatch):
    assign(on,hermes)
    j=launch(runtime,'proc_f78508d79865',51)
    end(runtime,'Still working.')
    j.exited=True;j.exit_code=0
    monkeypatch.setattr(work.work_broker,'_gateway_runs_here',lambda:True)
    monkeypatch.setattr(rt,'GRACE',0)
    # Drive only the first retry deadline manually; a second timer must
    # never race the controlled delivery acknowledgement under CPU contention.
    original=rt.resume_owner
    def unavailable(*args):raise TimeoutError
    monkeypatch.setattr(rt,'resume_owner',unavailable)
    key=snapshot(on)['id']
    rt.reconcile(on,'W1',key)
    assert not runtime.queue and snapshot(on)['state']=='recovering'
    monkeypatch.setattr(rt,'resume_owner',original)
    with on._db() as con:
        a=rt.get(con,'W1')
        assert a['jobs'][j.id]['next']>time.time()
        a['jobs'][j.id]['next']=time.time()-1
        rt.save(con,a,'recovering','advance-clock')
    rt.reconcile(on,'W1',key)
    assert runtime.queue==[j.id]
    monkeypatch.setattr(work.work_broker,'_gateway_runs_here',lambda:False)
    admit(runtime,j)
    work.turn_started(WORKER)
    end(runtime,'The answer is 42.','completed')
    assert len(runtime.messages[BOT_CHAT])==1
    assert not submitted_to(hermes,WORKER)


def test_stop_restart_late_owner(runtime,on,home,hermes,monkeypatch):
    assign(on,hermes)
    launch(runtime,'proc_60e50d8c33e2',61);end(runtime)
    assert call('work_stop',{'ref':'W1'})['ok']
    rt.shutdown();rt.recover(on)
    work._stopped_agents.clear()
    import threading
    stopped=threading.Event()
    monkeypatch.setattr(work,'_stop_late_turn',lambda h,sid:stopped.set() if sid==WORKER else None)
    work.turn_started(WORKER)
    assert stopped.wait(2) and on.get('W1').status=='stopped'
    assert not call('work_progress',{'assignment':'completed'},WORKER)['ok']


def test_history_response_lost(runtime,on,hermes):
    assign(on,hermes)
    append=runtime.handle.append_completion_note
    def uncertain(*args):
        append(*args)
        raise TimeoutError
    runtime.handle.append_completion_note=uncertain
    end(runtime,'The answer is 42.','completed')
    assert len(runtime.messages[BOT_CHAT])==1 and not on.outbox_pending()
    assert snapshot(on)['state']=='completed'
