"""W34, events 5458-5506: telling the user where things stand beside a recorded wait woke the coordinator, and so did
each answer to a question the workstream had asked itself."""
import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,assign,launch,end,call,snapshot,WORKER,BOT_CHAT
from test_conversation import turn,alerts
from test_work import as_bot,NAHIDA_CHAT

JOB='proc_67ed05637c77'
SAID='The iPhone tests pass. I am still waiting for the pictures.'


@pytest.fixture
def woken(monkeypatch):
    kept=[];monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:kept.append((sid,text)) or 'queued');return kept


def why(on):return [e['text'] for e in on.ledger(kinds=('runtime',))]


def test_an_update_beside_a_recorded_wait_is_not_a_judgment(runtime,on,home,hermes,woken):
    assign(on,hermes);turn(runtime,'coordinator');launch(runtime,JOB,7)
    end(runtime,SAID)
    assert not woken and rt.state(on,'W1')=='waiting' and on.get('W1').last_result==SAID and not on.get('W1').closed_at
    assert 'wait-with-update-v28' in why(on) and not runtime.messages[BOT_CHAT]
    assert not snapshot(on)['jobs'][JOB]['seen']


@pytest.mark.parametrize('case',['no-wait-said','job-lost','failed-turn','blocked','ready'])
def test_what_needs_the_coordinator_still_reaches_it(runtime,on,home,hermes,woken,case):
    assign(on,hermes);turn(runtime,'coordinator');job=launch(runtime,JOB,7)
    if case=='ready':call('work_progress',{'ready':True},WORKER)
    if case=='job-lost':
        assert call('work_progress',{'assignment':'waiting'},WORKER)['ok'];runtime.jobs.clear()
    end(runtime,SAID,{'no-wait-said':None,'job-lost':None,'blocked':'blocked','ready':None}.get(case,'waiting'),failed=case=='failed-turn')
    assert rt.state(on,'W1')=={'ready':'needs_input','no-wait-said':'waiting'}.get(case,'blocked')
    assert [sid for sid,_ in woken]==[BOT_CHAT]
    if case=='no-wait-said':assert SAID in woken[0][1] and 'needs judgment' not in woken[0][1]


@pytest.mark.parametrize('case',['own','waits-on-user','asked-by-coordinator'])
def test_an_answer_to_its_own_question(runtime,on,home,hermes,bots,monkeypatch,woken,case):
    assign(on,hermes)
    if case=='asked-by-coordinator':asked=call('work_ask',{'bot':'Nahida','text':'Return timing only.','for':'W1'})
    else:asked=call('work_ask',{'bot':'Nahida','text':'Return timing only.'},WORKER)
    assert asked['ok'],asked
    work.flush_wakes();woken.clear()
    if case=='waits-on-user':
        with on._db() as con:rt.save(con,rt.get(con,'W1'),'needs_input','test')
    sent=[];monkeypatch.setattr(work.work_broker.Broker,'send',lambda _,sid,text,how,yolo=None:sent.append((sid,text)) or ('queued',sid))
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');assert call('work_reply',{'ref':'A1','text':'11 seconds'},NAHIDA_CHAT)['ok']
        work.flush_wakes()
    (sid,text),=sent;assert sid==WORKER and '11 seconds' in text
    told=[t for s,t in woken if s==BOT_CHAT]
    assert bool(told)==(case!='own')
    item,=on._read("SELECT id,outcome,accepted_at FROM outbox WHERE kind='answer'",())
    assert item['outcome']=='queued' and item['accepted_at']


@pytest.mark.parametrize('case',['replaced','nothing-left','killed-by-something-else'])
def test_a_wait_after_stopping_a_job_on_purpose(runtime,on,home,hermes,woken,case):
    """W34, event 5546: replacing an installer refused the wait for the new one."""
    assign(on,hermes);turn(runtime,'coordinator');old=launch(runtime,JOB,7)
    old.exited=True;old.exit_code=-15;old.completion_reason='killed';old.termination_source='process.kill'
    if case=='killed-by-something-else':old.termination_source='backend_lost';old.parent_session_id='other'
    if case!='nothing-left':launch(runtime,'proc_fc7ba3ff3f30',8)
    ok=call('work_progress',{'assignment':'waiting'},WORKER)['ok']
    assert ok==(case=='replaced')
    if ok:
        end(runtime,SAID,None);assert not woken and rt.state(on,'W1')=='waiting'


@pytest.mark.parametrize('case',['own','coordinators','reworded','not-talking'])
def test_an_answer_it_asked_for_keeps_the_conversation(runtime,on,home,hermes,bots,monkeypatch,woken,alerts,case):
    """W34, event 5632: an answer read as new work from the coordinator, so telling the user about it woke that."""
    import sqlite3
    assign(on,hermes);turn(runtime,'coordinator' if case=='not-talking' else 'user')
    if case=='coordinators':asked=call('work_ask',{'bot':'Nahida','text':'Return timing only.','for':'W1'})
    else:asked=call('work_ask',{'bot':'Nahida','text':'Return timing only.'},WORKER)
    assert asked['ok'],asked
    if case!='not-talking':end(runtime,'I asked Nahida.',None);assert rt.state(on,'W1')==('waiting')
    else:end(runtime,'[SILENT]',None)
    work.flush_wakes()
    monkeypatch.setattr(work.work_broker.Broker,'send',lambda _,sid,text,how,yolo=None:('queued',sid))
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');assert call('work_reply',{'ref':'A1','text':'11 seconds'},NAHIDA_CHAT)['ok']
    work.flush_wakes();woken.clear()
    text=on._read("SELECT text FROM outbox WHERE kind='answer'",())[0]['text']
    with sqlite3.connect(runtime.db) as db:
        db.execute("UPDATE session_admissions SET status='terminal'")
        db.execute("INSERT INTO session_admissions(target_session_id,principal_id,request_id,status,payload_json) VALUES (?,'me',?,'started',?)",
                   (WORKER,'conduit-plugin-'+'a'*32,__import__('json').dumps(dict(text=text+(' And do this too.' if case=='reworded' else '')))))
    runtime.messages[WORKER].append(dict(role='user',active=1,id=50,timestamp=__import__('time').time(),content=text))
    __import__('time').sleep(.01);work.turn_started(WORKER);end(runtime,'It took 11 seconds.',None)
    assert (rt.state(on,'W1'),bool(woken))==(('needs_input',False) if case=='own' else ('blocked',True))
