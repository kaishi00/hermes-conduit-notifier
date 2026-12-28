"""Both bots on the assignment runtime (W34, 2026-12-22): work done for another bot, and requests nobody is working on."""
import sqlite3,time
import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,assign,launch,call,WORKER,BOT_CHAT
from test_work import as_bot,NAHIDA_CHAT,store_mod

stall=work.work_stall
LANE='20261031_work_2'


@pytest.fixture
def wakes(monkeypatch):
    kept=[];monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:kept.append((sid,text)) or 'queued');return kept


@pytest.fixture
def told(monkeypatch):
    kept=[];monkeypatch.setattr(work.work_routes if hasattr(work,'work_routes') else __import__('conduit_push.work_routes',fromlist=['x']),'alert',
                                lambda store,chat,key,title,body,anyway=False:kept.append((chat,title,body,anyway)));return kept


@pytest.fixture(params=['ask','auto'])
def nahida(request,runtime,home,hermes,bots,monkeypatch,wakes):
    n=bots['nahida'];(n/'conduit').mkdir(exist_ok=True)
    for f in ('assignment-v1','passive-v1','worker-ask-v1'):(n/'conduit'/f).write_text(str(n))
    st=store_mod.Store(n);st.set_coordination(request.param)
    with sqlite3.connect(n/'state.db') as db:
        db.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT)')
        db.executemany('INSERT INTO sessions VALUES (?,?)',[(s,'local') for s in (NAHIDA_CHAT,LANE)])
        db.execute('CREATE TABLE session_admissions(seq INTEGER PRIMARY KEY,target_session_id,principal_id,request_id,status,outcome,payload_json)')
    runtime.messages[NAHIDA_CHAT]=[];runtime.messages[LANE]=[]
    yield st
    stall.cancel()


def finish(runtime,body,intent=None,failed=False):
    r=call('work_progress',{'assignment':intent},LANE) if intent else {'ok':True}
    runtime.messages[LANE].append(dict(role='assistant',id=100+len(runtime.messages[LANE]),timestamp=time.time(),content=body))
    work.turn_ended(LANE,body);work.turn_finished(LANE,failed=failed,interrupted=False);work.flush_wakes();return r


def ask(text='Run the timing test.'):
    r=call('work_ask',{'bot':'Nahida','text':text},WORKER);assert r['ok'],r;work.flush_wakes()


def lane(st,runtime):
    assert call('work_start',{'title':'Mac lane','instructions':'Run Mac tests as asked.'},NAHIDA_CHAT)['ok']
    work.turn_started(LANE);assert rt.state(st,'W1')=='working'
    with st._db() as con:  # an earlier job of its own, settled
        a=rt.get(con,'W1');a['item']='';rt.save(con,a,'completed','test')
    st.update('W1',status='done')


def send(hermes,ref):
    r=call('work_send',{'ref':'W1','text':'Do '+ref,'ask':ref},NAHIDA_CHAT);assert r['ok'],r
    hermes.live(LANE,running=True)


def said(wakes):return [t for s,t in wakes if s==NAHIDA_CHAT]


@pytest.mark.parametrize('how',['start','send'])
@pytest.mark.parametrize('intent',['completed',None])
def test_work_for_another_bot_finishes(runtime,on,hermes,bots,monkeypatch,wakes,nahida,how,intent):
    assign(on,hermes)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida')
        if how=='send':lane(nahida,runtime)
    ask()
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida')
        if how=='send':send(hermes,'A1')
        else:assert call('work_start',{'title':'Timing','instructions':'Run it.','ask':'A1'},NAHIDA_CHAT)['ok']
        work.turn_started(LANE);assert rt.state(nahida,'W1')=='working';wakes.clear()
        assert finish(runtime,'11 seconds.',intent)['ok']
        text,=said(wakes);assert 'finished. In short: 11 seconds.' in text and 'needs judgment' not in text and '"ref": "A1"' in text
        assert nahida.get('W1').status=='done' and rt.state(nahida,'W1')=='completed' and not runtime.messages[NAHIDA_CHAT]
        assert call('work_reply',{'ref':'A1','from':'W1'},NAHIDA_CHAT)['ok'];work.flush_wakes()
    assert on.get('A1').status=='done'


@pytest.mark.parametrize('case',['failed','blocked','needs_input'])
def test_trouble_in_it_still_says_so(runtime,on,hermes,bots,monkeypatch,wakes,nahida,case):
    assign(on,hermes)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');lane(nahida,runtime)
    ask()
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);wakes.clear()
        finish(runtime,'The Mac is off.',None if case=='failed' else case,failed=case=='failed')
        text,=said(wakes);assert {'failed':'failed','blocked':'needs judgment','needs_input':'needs owner input'}[case] in text


def test_a_job_it_starts_for_the_ask_is_waited_for_quietly(runtime,on,hermes,bots,monkeypatch,wakes,nahida):
    assign(on,hermes)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');lane(nahida,runtime)
    ask()
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);wakes.clear()
        job=launch(runtime,'proc_992dba986f95',61);job.parent_session_id=LANE
        work.step_started(LANE,'terminal',{'command':'test'},tool_call_id='c9')
        work.step_ended(LANE,'terminal',tool_call_id='c9',status='ok',result={'exit_code':0,'pid':61,'session_id':job.id,'notify_on_complete':True})
        finish(runtime,'[SILENT]')
        assert rt.state(nahida,'W1')=='waiting' and not said(wakes)
        assert stall.idle_since(nahida,nahida.get('A1')) is None


def test_a_second_request_left_in_the_lane_is_named_then_chased_once_then_told(runtime,on,hermes,bots,monkeypatch,wakes,told,nahida):
    """Raiden's A63: given to the lane, then hidden behind later requests, and never started."""
    assign(on,hermes)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');lane(nahida,runtime)
    ask();ask('Then run the login test.')
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida')
        send(hermes,'A2');send(hermes,'A1');work.turn_started(LANE);wakes.clear()
        finish(runtime,'11 seconds. The login test is next.')
        text,=said(wakes);assert 'W1 was given A2 too, still open' in text
        assert call('work_reply',{'ref':'A1','text':'11 seconds'},NAHIDA_CHAT)['ok'];wakes.clear()
        n=bots['nahida']
        assert 0<stall.check(n)<=stall.IDLE_S and not said(wakes)
        later=time.time()+stall.IDLE_S+60;monkeypatch.setattr(stall.time,'time',lambda:later)
        monkeypatch.setattr(work,'_coordinator_busy',lambda *a:True);assert stall.check(n)==stall.AGAIN_S and not said(wakes)
        monkeypatch.setattr(work,'_coordinator_busy',lambda *a:False)
        assert stall.check(n) and stall.check(n);work.flush_wakes()
        text,=said(wakes);assert "A2: Furina's request is still open" in text and 'work_send to W1 with ask=A2' in text and not told
        later+=stall.STUCK_S+60
        stall.check(n);stall.check(n);work.flush_wakes()
        assert [t[1:] for t in told]==[('A request from Furina is stuck','A2 is open, but nothing is working on it.',True)] and len(said(wakes))==1


@pytest.mark.parametrize('case',['answered','running','queued','needs_you','off'])
def test_a_request_that_is_moving_is_left_alone(runtime,on,hermes,bots,monkeypatch,wakes,told,nahida,case):
    assign(on,hermes)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');lane(nahida,runtime)
    ask()
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida')
        if case!='queued':send(hermes,'A1');work.turn_started(LANE)
        if case=='answered':finish(runtime,'11 seconds.');assert call('work_reply',{'ref':'A1','text':'11'},NAHIDA_CHAT)['ok']
        if case=='needs_you':nahida.update('W1',status='needs_you')
        if case=='queued':nahida.outbox_add('A1','line_ask',NAHIDA_CHAT,'- A1: later')
        if case=='off':finish(runtime,'11 seconds.');(bots['nahida']/'conduit'/'assignment-v1').write_text('off')
        wakes.clear();now=time.time();monkeypatch.setattr(stall.time,'time',lambda:now+9e4)
        assert (stall.check(bots['nahida']) is None)==(case!='queued') and not [1 for r in nahida.outbox_pending() if r['text'].endswith("what's in the way.")] and not told


@pytest.mark.parametrize('who,closed',[('user',False),('user',True),('job',False),('',False)])
def test_typing_in_a_stopped_workstream_starts_it_again(runtime,on,hermes,monkeypatch,who,closed):
    """W67, event 5437: the user's message after Stop was cut off."""
    assign(on,hermes);hermes.live(WORKER,running=True)
    assert call('work_stop',{'ref':'W1'})['ok'];work.turn_finished(WORKER,failed=False,interrupted=True)
    if closed:on.update('W1',closed_at=time.time())
    assert rt.state(on,'W1')=='stopped'
    cut=[];monkeypatch.setattr(work,'_stop_late_turn',lambda *a:cut.append(a));monkeypatch.setattr(work.work_intent,'starter',lambda *a:who)
    time.sleep(.01);work.turn_started(WORKER);time.sleep(.05)
    if who=='user':assert not cut and on.get('W1').status=='running' and rt.state(on,'W1')=='working' and not on.get('W1').closed_at
    else:assert cut and on.get('W1').status=='stopped' and rt.state(on,'W1')=='stopped'


def test_work_for_another_bot_cannot_reach_a_third(runtime,on,hermes,bots,monkeypatch,wakes,nahida):
    assign(on,hermes)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');lane(nahida,runtime)
    ask()
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE)
        w=nahida.get('W1');n=bots['nahida'];gate=work.work_worker_ask
        assert gate.allowed(n,LANE,w,NAHIDA_CHAT) and not gate.may_reach_out(n,LANE,w,NAHIDA_CHAT)
        assert not call('work_ask',{'bot':'Furina','text':'Do this too.'},LANE)['ok'] and not nahida.asks_since('ask_out',0)


LONG='# Inventory\n'+'\n'.join(f'| /tmp/hc-{n} | 78{n%10}M | 12-21 11:25 |' for n in range(110))+'\nFree space: 73 GB.'


def given(runtime,on,hermes,bots,monkeypatch,nahida):
    assign(on,hermes)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');lane(nahida,runtime)
    ask('List the folders.')


def test_a_long_report_arrives_whole(runtime,on,hermes,bots,monkeypatch,wakes,nahida):
    """Raiden's A68: 3,655 characters kept as 2,000, so the answer would have been cut and nothing said so."""
    assert len(LONG)>3600
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);wakes.clear();finish(runtime,LONG)
        text,=said(wakes);assert 'That sends its whole report' in text and 'needs judgment' not in text
        assert 'Free space: 73 GB.' in call('work_read',{'ref':'W1'},NAHIDA_CHAT)['result']
        assert call('work_reply',{'ref':'A1','from':'W1'},NAHIDA_CHAT)['ok'];work.flush_wakes()
    got=[r['text'] for r in on._read("SELECT text FROM outbox WHERE kind='answer' AND ref='W1'")]
    assert len(got)==1 and LONG in got[0]
    with on._db() as con:assert not rt.pending_asks(con,rt.get(con,'W1'))


def test_a_report_too_long_to_keep_is_never_passed_on_cut(runtime,on,hermes,bots,monkeypatch,wakes,nahida):
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);finish(runtime,'x '*9000)
        r=call('work_reply',{'ref':'A1','from':'W1'},NAHIDA_CHAT);assert not r['ok'] and r['error']=='too_long'
    assert on.get('A1').status=='waiting'


@pytest.mark.parametrize('by_user',[False,True])
def test_a_follow_up_stays_with_the_request(runtime,on,hermes,bots,monkeypatch,wakes,told,nahida,by_user):
    """Raiden asked W62 for the rest of its report without naming A68: the second report was nobody's, and nobody answered."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);finish(runtime,'The first part.')
        with monkeypatch.context() as u:
            if by_user:u.setattr(work,'_quoted_words',lambda *a:' The user wrote: «check the logs»')
            assert call('work_send',{'ref':'W1','text':'Paste the rest.'},NAHIDA_CHAT)['ok']
        assert (nahida.get('W1').requested_by.get('ask')=='A1')==(not by_user)
        if by_user:return
        hermes.live(LANE,running=True);work.turn_started(LANE);wakes.clear();finish(runtime,'The rest.')
        text,=said(wakes);assert "It's the work for A1" in text and 'needs judgment' not in text;wakes.clear()
        # It says nothing back: chased in a minute, and told to answer rather than to start.
        n=bots['nahida'];assert 0<stall.check(n)<=stall.REPORTED_S and not said(wakes)
        now=time.time();monkeypatch.setattr(stall.time,'time',lambda:now+stall.REPORTED_S+5)
        stall.check(n);work.flush_wakes();text,=said(wakes)
        assert "W1 has reported on Furina's request" in text and '"from": "W1"' in text and 'Start it now' not in text


def test_it_isnt_chased_while_the_user_decides(runtime,on,hermes,bots,monkeypatch,wakes,told,nahida):
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);finish(runtime,'It would delete 163 GB.')
        nahida.proposal_add(['W1'],'Delete it?');wakes.clear()
        now=time.time();monkeypatch.setattr(stall.time,'time',lambda:now+9e4)
        assert stall.check(bots['nahida']) is None;work.flush_wakes();assert not said(wakes) and not told


@pytest.mark.parametrize('case',['waiting','stopped','off'])
def test_where_it_stands_goes_to_the_workstream_that_asked(runtime,on,home,hermes,bots,monkeypatch,wakes,nahida,case):
    """A71: Herta's Bot Chat was woken to pass Raiden's note on to the workstream it was for."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    if case=='stopped':on.update('W1',status='interrupted')
    if case=='off':(home/'conduit'/'worker-ask-v1').write_text('off')
    hermes.calls.clear();wakes.clear()
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida')
        r=call('work_reply',{'ref':'A1','open':True,'text':'The Mac is asleep.'},NAHIDA_CHAT);assert r['ok'],r
        work.flush_wakes()
    here=[r['text'] for r in on._read("SELECT text FROM outbox WHERE kind='answer' AND ref='W1'")]
    chat=[t for s,t in wakes if s==BOT_CHAT]
    if case=='waiting':assert len(here)==1 and 'is still on A1' in here[0] and 'The Mac is asleep.' in here[0] and not chat
    else:assert not here and len(chat)==1 and 'The Mac is asleep.' in chat[0]
    assert on.get('A1').status=='waiting'


def job_on(runtime,name='proc_0053b3f7ef54',command='test'):
    from types import SimpleNamespace
    job=SimpleNamespace(id=name,pid=77,started_at=time.time(),owner_task_id='owner',session_key='route',parent_session_id=LANE,
                        notify_on_complete=True,exited=False,exit_code=None,detached=False,command=command,completion_reason='exited',termination_source='')
    runtime.jobs[name]=job
    work.step_started(LANE,'terminal',{'command':'test'},tool_call_id=name)
    work.step_ended(LANE,'terminal',tool_call_id=name,status='ok',result={'exit_code':0,'pid':77,'session_id':name,'notify_on_complete':True})
    return job


MESSAGES='CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,session_id,role,content,tool_name,active,timestamp,display_kind)'


def notice(bots,job,reading,code=0):
    """Hermes' notice that the job ended: what this turn answers (``reading``), or still queued behind it."""
    import json
    job.exited=True;job.exit_code=code;key=json.dumps(['completion',job.id,job.started_at],separators=(',',':'));text=f'[IMPORTANT: Background process {job.id} completed normally]'
    with sqlite3.connect(bots['nahida']/'state.db') as db:
        db.execute(MESSAGES)
        db.execute('INSERT INTO session_admissions VALUES (NULL,?,?,?,?,NULL,?)',(LANE,'automation:route',key,'started' if reading else 'queued',json.dumps(
            dict(text=text,local_automation_v1=dict(route='route',target=LANE,owner=LANE,identity=key,display_kind='process_complete')))))
        if reading:db.execute("INSERT INTO messages VALUES (NULL,?,'user',?,NULL,1,?,'process_complete')",(LANE,text,time.time()))


def watched(bots,monkeypatch,job,code=0,command=None,session=LANE):
    """The owner waited for it with process_manage: the exit is in its chat, and Hermes marks it and sends no notice."""
    import json
    job.exited=True;job.exit_code=code
    monkeypatch.setattr(rt.registry(),'is_completion_consumed',lambda name:name==job.id)
    with sqlite3.connect(bots['nahida']/'state.db') as db:
        db.execute(MESSAGES)
        db.execute("INSERT INTO messages VALUES (NULL,?,'tool',?,'process_manage',1,?,NULL)",(session,json.dumps(
            dict(status='exited',command=command or job.command,exit_code=code,completion_reason='exited',output='4 failed')),time.time()))


@pytest.mark.parametrize('code',[0,65])
def test_a_job_it_watched_itself_doesnt_hold_its_report(runtime,on,hermes,bots,monkeypatch,wakes,nahida,code):
    """A74: W62 waited for its rerun itself, so no notice came; its full report was "needs judgment" and couldn't be sent."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);watched(bots,m,job_on(runtime),code);wakes.clear()
        finish(runtime,'12,342 run, 4 failed.')
        assert rt.state(nahida,'W1')=='completed' and nahida.get('W1').status=='done'
        text,=said(wakes);assert "It's the work for A1" in text and 'needs judgment' not in text
        assert call('work_reply',{'ref':'A1','from':'W1'},NAHIDA_CHAT)['ok']
    assert on.get('A1').status=='done'


@pytest.mark.parametrize('case',['other_chat','other_command','other_exit','unmarked'])
def test_an_exit_it_cant_prove_it_read_still_needs_its_bot(runtime,on,hermes,bots,monkeypatch,wakes,nahida,case):
    """It isn't taken for finished, but the report is there to read and its bot may send it on: no dead end."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);job=job_on(runtime)
        watched(bots,m,job,session=NAHIDA_CHAT if case=='other_chat' else LANE,command='rm' if case=='other_command' else None)
        if case=='other_exit':
            with sqlite3.connect(bots['nahida']/'state.db') as db:db.execute("UPDATE messages SET content=replace(content,'\"exit_code\": 0','\"exit_code\": 1')")
        if case=='unmarked':m.setattr(rt.registry(),'is_completion_consumed',lambda name:False)
        wakes.clear();finish(runtime,'12,342 run, 4 failed.')
        assert rt.state(nahida,'W1')=='blocked' and 'needs judgment' in said(wakes)[0]
        assert call('work_read',{'ref':'W1'},NAHIDA_CHAT)['result']=='12,342 run, 4 failed.'
        assert call('work_reply',{'ref':'A1','from':'W1'},NAHIDA_CHAT)['ok']


def test_its_own_failed_job_still_clears_nothing(runtime,on,hermes,bots,monkeypatch,wakes):
    """Work that isn't another bot's request keeps its gate: a failed job needs its bot, read or not."""
    from test_assignment_runtime import end
    assign(on,hermes);job=launch(runtime,'proc_69101bbe65e9',5);job.command='test';job.exited=True;job.exit_code=1;job.completion_reason='exited'
    monkeypatch.setattr(rt.registry(),'is_completion_consumed',lambda name:True)
    monkeypatch.setattr(rt,'read_by_owner',lambda *a:7)
    with on._db() as con:assert 'proc_69101bbe65e9' in rt.get(con,'W1')['jobs']
    end(runtime,'All done.','completed');assert rt.state(on,'W1')=='blocked'
    assert on._read("SELECT text FROM events WHERE ref='W1' AND kind='runtime' ORDER BY id DESC LIMIT 1")[0]['text']=='process-failure'


def card(st,named):
    import json
    st.set_meta('shown:W1',json.dumps(dict(cards=[{'type':'review','title':'Two pictures'}],turn=1.0,**({'named':True} if named else {}))))


@pytest.mark.parametrize('before',[None,'told','untold'])
def test_a_wait_said_in_words_wakes_nobody(runtime,on,hermes,bots,monkeypatch,wakes,told,nahida,before):
    """A74's launch woke Raiden's Bot Chat with "needs judgment" for a run that was simply going. A75's did too: an earlier
    report's card, which he'd been told of, still counted."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    if before:card(nahida,before=='told')
    if before=='untold':
        with monkeypatch.context() as m:
            as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);job_on(runtime);wakes.clear()
            finish(runtime,"Launched the run.");assert len(said(wakes))==1  # cards he hasn't heard of still go to him
        return
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);job=job_on(runtime);wakes.clear()
        finish(runtime,"Launched the run. I'll wait for its notice.")
        assert rt.state(nahida,'W1')=='waiting' and not said(wakes)
        r=call('work_reply',{'ref':'A1','from':'W1'},NAHIDA_CHAT);assert r['error'] in ('still_running','no_report') and on.get('A1').status=='waiting'
        watched(bots,m,job);work.turn_started(LANE);finish(runtime,'853 of 853 passed.')
        text,=said(wakes);assert "It's the work for A1" in text and 'needs judgment' not in text
        assert call('work_reply',{'ref':'A1','from':'W1'},NAHIDA_CHAT)['ok']


@pytest.mark.parametrize('words,mine',[("Herta's W34 asks (A2) - prepare the draft.",'A2'),('Do A1, not A2.',None),('Prepare the draft.',None),('A22 and A20 are done.',None)])
@pytest.mark.parametrize('how',['send','start'])
def test_of_two_requests_at_once_the_one_its_words_name(runtime,on,hermes,bots,monkeypatch,wakes,told,nahida,how,words,mine):
    """W58 got A86 without its number set. Its "checks are running" read as finished, and woke Raiden's Bot Chat."""
    given(runtime,on,hermes,bots,monkeypatch,nahida);ask('Prepare the draft.')
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida')
        m.setattr(work,'_turn_asks',lambda *a:[nahida.get('A1'),nahida.get('A2')])
        if how=='send':r=call('work_send',{'ref':'W1','text':words},NAHIDA_CHAT)
        else:nahida.update('W1',closed_at=time.time());r=call('work_start',{'title':'Draft','instructions':words,'new':True},NAHIDA_CHAT)
        assert r['ok'],r
        got={x:nahida.get_meta('ask-work:'+x) for x in ('A1','A2')}
        assert [x for x in got if got[x]]==([mine] if mine else [])
        if how=='start' or not mine:return
        hermes.live(LANE,running=True);work.turn_started(LANE);job_on(runtime);wakes.clear()
        finish(runtime,'[SILENT] PR #2461 open; checks watcher running in background.')
        assert rt.state(nahida,'W1')=='waiting' and not said(wakes) and nahida.get('A2').status!='done'


@pytest.mark.parametrize('case',['running','gone','hours'])
def test_it_isnt_chased_while_its_own_job_runs(runtime,on,hermes,bots,monkeypatch,wakes,told,nahida,case):
    """A73: W62 said in words that it was waiting on a Mac run, and Raiden was chased a minute later, mid-run."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);job_on(runtime)
        if case=='gone':runtime.jobs.clear()
        finish(runtime,"Launched the run. I'll wait for its notice.");wakes.clear()
        now=time.time();monkeypatch.setattr(stall.time,'time',lambda:now+(stall.JOB_S+60 if case=='hours' else stall.REPORTED_S+5))
        due=stall.check(bots['nahida']);work.flush_wakes()
        if case=='running':assert not said(wakes) and 0<due<=stall.IDLE_S
        else:  # not provably going, or going far too long
            text,=said(wakes);assert ('over an hour' in text)==(case=='hours') and ('Send it now' in text)==(case=='gone')
        assert not told


@pytest.mark.parametrize('named',[True,False])
def test_a_card_told_of_long_ago_doesnt_hold_a_result(runtime,on,hermes,bots,monkeypatch,named):
    """Five of Herta's workstreams had shown a card once, so none of their results could go straight to the Bot Chat again."""
    from test_assignment_runtime import end
    assign(on,hermes);card(on,named)
    if not named:monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *a:'queued')
    end(runtime,'All three inputs agree.','completed')
    assert rt.state(on,'W1')==('completed' if named else 'blocked')


@pytest.mark.parametrize('reading',[True,False])
def test_the_report_that_answers_the_notice_is_the_report(runtime,on,hermes,bots,monkeypatch,wakes,nahida,reading):
    """A75: the notice W62 was answering still counted as on its way, so its final report was filed as "needs judgment"."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);job=job_on(runtime);wakes.clear()
        finish(runtime,'Launched the run.');assert rt.state(nahida,'W1')=='waiting' and not said(wakes)
        notice(bots,job,reading);work.turn_started(LANE);finish(runtime,'All four fail on the public code too.')
        if not reading:assert rt.state(nahida,'W1')=='waiting' and not said(wakes);return  # a turn about something else: its notice comes next
        assert rt.state(nahida,'W1')=='completed'
        text,=said(wakes);assert "It's the work for A1" in text and 'needs judgment' not in text
        assert call('work_reply',{'ref':'A1','from':'W1'},NAHIDA_CHAT)['ok']
    assert on.get('A1').status=='done'


def quiet(runtime):
    from test_assignment_runtime import end
    end(runtime,'[SILENT]',None)


def answered(on,bots,monkeypatch,text='All 40 passed.'):
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');r=call('work_reply',{'ref':'A1','text':text},NAHIDA_CHAT);assert r['ok'],r
        work.flush_wakes()
    return [r['text'] for r in on._read("SELECT text FROM outbox WHERE kind='answer' AND ref='W1' AND outcome!='refused'")]


@pytest.mark.parametrize('jobs',[0,2])
def test_saying_its_still_working_then_going_quiet_is_a_wait(runtime,on,hermes,bots,monkeypatch,wakes,nahida,jobs):
    """W68, 2026-12-23: it noted "working" with its last update, had asked Raiden and started two watchers, then went quiet as
    it's told to. Herta was woken to judge it, and Raiden's answer would have gone to her instead of into it."""
    assign(on,hermes);ask()
    for n in range(jobs):launch(runtime,f'proc_72d0d390139{n}',50+n)
    assert call('work_progress',{'assignment':'working','steps':[{'step':'Mac run','state':'doing'}]},WORKER)['ok']
    wakes.clear();quiet(runtime)
    chat=lambda:[t for s,t in wakes if s==BOT_CHAT]
    assert rt.state(on,'W1')=='waiting' and not chat()
    here=answered(on,bots,monkeypatch);assert len(here)==1 and 'All 40 passed.' in here[0] and not chat()


def test_saying_its_still_working_with_nothing_going_still_needs_its_bot(runtime,on,hermes,wakes):
    assign(on,hermes);assert call('work_progress',{'assignment':'working','steps':[{'step':'Mac run','state':'doing'}]},WORKER)['ok']
    quiet(runtime);assert rt.state(on,'W1')=='blocked' and len([t for s,t in wakes if s==BOT_CHAT])==1


def test_an_answer_reaches_work_left_for_its_bot_to_judge(runtime,on,hermes,bots,monkeypatch,wakes,nahida):
    """Whatever else left it there: the answer it asked for goes to it, not through its bot."""
    assign(on,hermes);ask();quiet(runtime)
    with on._db() as con:
        a=rt.get(con,'W1');rt.save(con,a,'blocked','test')
        con.execute("UPDATE work SET status='waiting' WHERE ref='W1'")
    wakes.clear();here=answered(on,bots,monkeypatch)
    assert len(here)==1 and 'All 40 passed.' in here[0] and not [t for s,t in wakes if s==BOT_CHAT]


@pytest.mark.parametrize('case',['stopped','closed','full'])
def test_an_answer_never_restarts_what_was_stopped(runtime,on,hermes,bots,monkeypatch,wakes,nahida,case):
    assign(on,hermes);ask();quiet(runtime)
    with on._db() as con:
        a=rt.get(con,'W1');rt.save(con,a,'blocked','test')
        con.execute("UPDATE work SET status=?,closed_at=? WHERE ref='W1'",('stopped' if case=='stopped' else 'waiting',time.time() if case=='closed' else 0))
    if case=='full':monkeypatch.setattr(store_mod.Store,'max_running',lambda self:0)
    wakes.clear();hermes.calls.clear();here=answered(on,bots,monkeypatch)
    assert not here and len([t for s,t in wakes if s==BOT_CHAT])==1  # its bot hears it, and decides
    assert on.get('W1').status==('stopped' if case=='stopped' else 'waiting')


def itself(ref='A1',**more):return call('work_reply',{'ref':ref,**more},LANE)


def to_furina(on,ref='A1'):
    """What reached the workstream that asked, once each."""
    return [r['text'] for r in on._read("SELECT text FROM outbox WHERE kind='answer' AND ref='W1' AND outcome!='refused'") if f' answered {ref}, the ask ' in r['text']]


def at_work(runtime,on,hermes,bots,monkeypatch,nahida,m,*refs):
    """Nahida's lane, given these requests, in a turn. Its earlier work of her own was reported."""
    as_bot(m,bots,'nahida')
    for ref in refs or ('A1',):send(hermes,ref)
    with nahida._db() as con:a=rt.get(con,'W1');a['told']=nahida.get('A1').created_at;rt.save(con,a,a['state'],'test')
    work.turn_started(LANE)


@pytest.mark.parametrize('intent',['completed',None])
@pytest.mark.parametrize('how',['closing','now'])
def test_it_answers_who_asked_itself(runtime,on,hermes,bots,monkeypatch,wakes,told,nahida,how,intent):
    """73 of Raiden's 80 answers in two weeks were his workstream's report, passed on by a turn of his Bot Chat."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        at_work(runtime,on,hermes,bots,monkeypatch,nahida,m);wakes.clear()
        r=itself(**({'text':LONG} if how=='now' else {}));assert r['ok'],r
        assert [LONG in t for t in to_furina(on)]==([True] if how=='now' else [])  # sent at once, or with its closing message
        if how=='now':r=itself(text='Again');assert r['error']=='answered' and 'by W1 itself' in r['note']
        finish(runtime,'Answered A1.' if how=='now' else LONG,intent)
        assert not said(wakes) and (nahida.get('W1').status,rt.state(nahida,'W1'),nahida.get('A1').status)==('done','completed','done')
        now=time.time();monkeypatch.setattr(stall.time,'time',lambda:now+9e4);assert stall.check(bots['nahida']) is None and not told
        monkeypatch.setattr(stall.time,'time',lambda:now)
        # Her next turn reads that it's settled, and what it said beside the answer.
        note=work.digest(NAHIDA_CHAT);assert 'answered by W1 itself' in note and ('Answered A1.' in note)==(how=='now')
        r=call('work_reply',{'ref':'A1','text':'Again'},NAHIDA_CHAT);assert r['error']=='answered' and 'by W1 itself' in r['note']
    answer,=to_furina(on);assert LONG in answer and on.get('A1').status=='done'
    with on._db() as con:assert not rt.pending_asks(con,rt.get(con,'W1'))


def test_the_first_answer_doesnt_wait_for_the_seconds_work(runtime,on,hermes,bots,monkeypatch,wakes,nahida):
    """A84 finished at 11:03 and its lane went straight on to A85: Herta still had nothing at 11:20."""
    given(runtime,on,hermes,bots,monkeypatch,nahida);ask('Then run the login test.')
    with monkeypatch.context() as m:
        at_work(runtime,on,hermes,bots,monkeypatch,nahida,m,'A1','A2');wakes.clear()
        job=job_on(runtime)  # the second one's, already going
        assert itself(text='12,495 run, 4 failed.')['ok'] and '12,495 run' in to_furina(on)[0] and on.get('A1').status=='done'
        r=itself('A2');assert not r['ok'] and r['error']=='still_running' and on.get('A2').status=='waiting'  # only its own is left now
        finish(runtime,"The login test is going. I'll wait for its notice.");assert rt.state(nahida,'W1')=='waiting' and not said(wakes)
        watched(bots,m,job);work.turn_started(LANE);assert itself('A2')['ok'];finish(runtime,'The login test passed.')
        assert not said(wakes) and nahida.get('W1').status=='done'
    assert 'The login test passed.' in to_furina(on,'A2')[0] and len(to_furina(on))==1 and on.get('A2').status=='done'


@pytest.mark.parametrize('how',['closing','now'])
@pytest.mark.parametrize('code',[0,65])
@pytest.mark.parametrize('ended',['notice','watched','queued'])
def test_the_run_it_waited_for_doesnt_hold_its_answer(runtime,on,hermes,bots,monkeypatch,wakes,nahida,how,ended,code):
    """How nearly every Mac run goes: launched, waited for, and answered from the turn its notice starts. One failing test
    makes the run itself exit 65."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        at_work(runtime,on,hermes,bots,monkeypatch,nahida,m);job=job_on(runtime);wakes.clear()
        r=itself();assert not r['ok'] and r['error']=='still_running'
        finish(runtime,"Launched the run. I'll wait for its notice.");assert not said(wakes) and not to_furina(on)
        if ended=='watched':watched(bots,m,job,code)
        else:notice(bots,job,ended=='notice',code)
        time.sleep(.01);work.turn_started(LANE)
        r=itself(**({'text':'853 of 853 passed.'} if how=='now' else {}))
        if ended=='queued':  # a turn about something else: its notice comes next
            if not code:assert not r['ok'] and r['error']=='still_running' and not to_furina(on)
            return
        assert r['ok'],r
        finish(runtime,'853 of 853 passed.');assert not said(wakes) and nahida.get('W1').status=='done'
    answer,=to_furina(on);assert '853 of 853 passed.' in answer and on.get('A1').status=='done'


def test_the_next_requests_report_isnt_the_first_ones_answer(runtime,on,hermes,bots,monkeypatch,wakes,nahida):
    """A84 and A85 were both answered with A85's report: Raiden's lane had finished both, and its last report was the second's."""
    given(runtime,on,hermes,bots,monkeypatch,nahida);ask('Then run the login test.')
    with monkeypatch.context() as m:
        at_work(runtime,on,hermes,bots,monkeypatch,nahida,m,'A1','A2');wakes.clear();finish(runtime,'The login test: 40 of 40 failed.')
        text,=said(wakes);assert 'W1 was given A1 too' in text and "isn't that one's answer unless" in text
        reply=lambda ref,**more:call('work_reply',{'ref':ref,'from':'W1',**more},NAHIDA_CHAT)
        r=reply('A1');assert not r['ok'] and r['error']=='another_report' and 'work_send W1 with ask=A1' in r['note'] and nahida.get('A1').status=='running'
        assert reply('A2')['ok'] and not reply('A1')['ok'] and not to_furina(on)
        # Asked for its own result, it gives it.
        send(hermes,'A1');time.sleep(.01);work.turn_started(LANE);wakes.clear();assert itself()['ok'];finish(runtime,'The folders: 12,495 run, 4 failed.')
        assert not said(wakes) and nahida.get('A1').status=='done'
    assert '12,495 run' in to_furina(on)[0] and '40 of 40' not in to_furina(on)[0] and '40 of 40' in to_furina(on,'A2')[0]


def test_a_report_its_bot_says_covers_both_is_sent(runtime,on,hermes,bots,monkeypatch,wakes,nahida):
    given(runtime,on,hermes,bots,monkeypatch,nahida);ask('And how long does it take?')
    with monkeypatch.context() as m:
        at_work(runtime,on,hermes,bots,monkeypatch,nahida,m,'A1','A2');finish(runtime,'40 folders, in 11 seconds.')
        r=call('work_reply',{'ref':'A1','from':'W1','text':'The folders are its first part.'},NAHIDA_CHAT);assert r['ok'],r
    assert 'its first part' in to_furina(on)[0] and '40 folders' in to_furina(on)[0]


def test_one_report_answers_two(runtime,on,hermes,bots,monkeypatch,wakes,nahida):
    given(runtime,on,hermes,bots,monkeypatch,nahida);ask('And how long does it take?')
    with monkeypatch.context() as m:
        at_work(runtime,on,hermes,bots,monkeypatch,nahida,m,'A1','A2');wakes.clear()
        assert itself('A1')['ok'] and itself('A2')['ok'];finish(runtime,'All folders, in 11 seconds.');assert not said(wakes)
    assert all('in 11 seconds' in to_furina(on,ref)[0] for ref in ('A1','A2'))


@pytest.mark.parametrize('case',['same','number','news'])
def test_the_answer_said_again_wakes_nobody(runtime,on,hermes,bots,monkeypatch,wakes,nahida,case):
    """Raiden's lane sent A84's result, then closed with all of it once more: his Bot Chat read 460,000 tokens to hear it."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    report='**12,495 run**, 4 failed, 2 skipped. The build folder is kept, and the simulator is off again. '+'The four failed on main as well. '*9
    more={'same':'','number':' A second run of them had 7 failed.','news':' The disk of that Mac is nearly full, so nothing else can be built there until someone clears it.'*4}[case]
    with monkeypatch.context() as m:
        at_work(runtime,on,hermes,bots,monkeypatch,nahida,m);wakes.clear()
        r=itself(text=report);assert r['ok'] and 'one line' in r['note']
        finish(runtime,'## Report\n\n| Run | Failed |\n|---|---|\n| 12,495 | 4 |\n\n'+report+more)
        assert len(said(wakes))==(case=='news') and nahida.get('W1').status=='done' and more.strip() in nahida.get('W1').last_result
        line=[x for x in work.digest(NAHIDA_CHAT).split('\n') if 'answered by W1 itself' in x]
        if case!='news':assert len(line)==1 and 'build folder' not in line[0] and ('7 failed' in line[0])==(case=='number')
    answer,=to_furina(on);assert '12,495 run' in answer


@pytest.mark.parametrize('case',['follow_up','own_send','own_start','other_open','card','long_words','before_the_update'])
def test_what_else_its_bot_must_hear_still_wakes_it(runtime,on,hermes,bots,monkeypatch,wakes,nahida,case):
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    if case=='other_open':ask('Then run the login test.')
    with monkeypatch.context() as m:
        at_work(runtime,on,hermes,bots,monkeypatch,nahida,m,*(('A2','A1') if case=='other_open' else ()))
        if case in ('own_send','follow_up'):
            with monkeypatch.context() as u:
                if case=='own_send':u.setattr(work,'_quoted_words',lambda *a:' The user wrote: «tidy the logs»')
                assert call('work_send',{'ref':'W1','text':'Also tidy the logs.'},NAHIDA_CHAT)['ok']
            assert nahida.get('W1').requested_by.get('ask')==('A1' if case=='follow_up' else None)
        if case in ('own_start','before_the_update'):
            with nahida._db() as con:
                a=rt.get(con,'W1');a.pop('told');rt.save(con,a,'working','test')
        if case=='before_the_update':nahida.set_meta('ask-work:A1','{"work":"W1","at":1}')
        if case=='card':card(nahida,False)
        wakes.clear();assert itself(text='All 40 folders.')['ok']
        finish(runtime,'The logs are tidy too. '*(40 if case=='long_words' else 1))
        if case=='follow_up':assert not said(wakes) and 'The logs are tidy too.' in work.digest(NAHIDA_CHAT);return  # the request's own, so read with her next turn
        text,=said(wakes);assert 'The logs are tidy too.' in text and 'needs judgment' not in text and ('It answered A1' in text)==(case!='own_send')
        assert 'work_reply' not in text or case=='other_open'
        if case=='other_open':return
    ask('And the free space?')  # she's heard everything now: the next answer needs nothing of her again
    if case=='card':return
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A2');time.sleep(.01);work.turn_started(LANE);wakes.clear()
        assert itself('A2')['ok'];finish(runtime,'73 GB.')
        # Work of the user's that came mid-turn may still have been waiting behind it: that one is told of once more, never lost.
        assert len(said(wakes))==(case=='own_send')


@pytest.mark.parametrize('case',['not_given','far','fields','off','left_alone','job','answered','gone'])
def test_what_it_may_not_answer(runtime,on,hermes,bots,monkeypatch,wakes,nahida,case):
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    if case=='not_given':ask('Is the Mac on?')
    with monkeypatch.context() as m:
        at_work(runtime,on,hermes,bots,monkeypatch,nahida,m)
        ref,more='A1',{'text':'Yes.'}
        if case=='not_given':ref='A2'
        if case=='far':m.setattr(work.work_links,'parse_far',lambda bot:('link','furina'))
        if case=='fields':more={'text':'Yes.','open':True}
        if case=='off':(bots['nahida']/'conduit'/'worker-ask-v1').write_text('off')
        if case=='left_alone':nahida.update('W1',left_alone_at=time.time())
        if case=='job':job_on(runtime)
        if case=='answered':nahida.update('A1',status='done')
        if case=='gone':nahida.update('A1',closed_at=time.time())
        r=itself(ref,**more);assert not r['ok'],r
    assert not to_furina(on) and not to_furina(on,'A2') and on.get('A1').status=='waiting' and not nahida.meta_keys('ask-by:')


@pytest.mark.parametrize('case',['failed','blocked','needs_input','silent','job','user','too_long'])
def test_a_closing_message_that_isnt_the_result_stays_home(runtime,on,hermes,bots,monkeypatch,wakes,nahida,case):
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        at_work(runtime,on,hermes,bots,monkeypatch,nahida,m);wakes.clear();assert itself()['ok']
        if case=='job':job_on(runtime)
        if case=='user':m.setattr(work,'_notice_user_words',lambda *a,**kw:True)
        finish(runtime,{'silent':'[SILENT]','too_long':'x '*9000}.get(case,'The Mac is off.'),case if case in ('blocked','needs_input') else None,failed=case=='failed')
        assert nahida.get('A1').status=='running' and not nahida.meta_keys('ask-by:')
        if case not in ('job','user'):assert said(wakes)  # its bot hears, as ever
        # Said again in a later turn, once it is.
        if case=='job':
            with nahida._db() as con:assert not rt.get(con,'W1').get('answers') or rt.state(nahida,'W1')=='waiting'
    assert not to_furina(on) and on.get('A1').status=='waiting'


@pytest.mark.parametrize('far',[False,True])
@pytest.mark.parametrize('how',['start','send'])
def test_both_are_told_who_answers(runtime,on,hermes,bots,monkeypatch,wakes,nahida,how,far):
    assign(on,hermes)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida')
        if how=='send':lane(nahida,runtime)
        if far:m.setattr(work.work_links,'parse_far',lambda bot:('link','furina'))
        wakes.clear()
    ask()
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida')
        if far:m.setattr(work.work_links,'parse_far',lambda bot:('link','furina'))
        r=call(*(('work_start',{'title':'Timing','instructions':'Run it.','ask':'A1'}) if how=='start' else ('work_send',{'ref':'W1','text':'Run it.','ask':'A1'})),NAHIDA_CHAT);assert r['ok'],r
        sent=nahida._read("SELECT text FROM outbox WHERE ref='W1' AND kind=? ORDER BY created_at DESC LIMIT 1",(how,))[0]['text']
        assert ('and you answer it yourself' in sent)==(not far) and ('you hear only if it can' in r['note'])==(not far)
        assert work.work_worker_ask.all_direct(bots['nahida'],{'- A1: Furina asks you'})==(not far)
    assert 'the workstream that already knows this job' in said(wakes)[0]
    if not far:assert 'It answers that bot itself' in said(wakes)[0] and '"from": "W7"' not in said(wakes)[0]


def test_a_look_called_off_while_it_runs_arms_no_other(home,monkeypatch):
    armed=[]
    class Timer:
        def __init__(self,wait,run):self.run=run
        def start(self):armed.append(self)
        def cancel(self):pass
    monkeypatch.setattr(stall.threading,'Timer',Timer);monkeypatch.setattr(stall.rt,'enabled',lambda home:True);monkeypatch.setattr(stall.rt,'_stopped',False)
    stall.cancel();looks=[lambda:30,lambda:stall.cancel() or 30]
    monkeypatch.setattr(stall,'check',lambda home:looks.pop(0)())
    stall.watch(home,1);armed[-1].run();assert len(armed)==2  # it looks again
    armed[-1].run();assert len(armed)==2 and not stall._timers  # called off meanwhile


def asked_and_dropped(runtime,on,hermes,bots,monkeypatch,nahida):
    """Furina's request, given to Nahida's workstream, which stops without a report anyone passes on."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');send(hermes,'A1');work.turn_started(LANE);finish(runtime,'Hm.')


def mine(wakes):return [t for s,t in wakes if s==BOT_CHAT and "hasn't answered your ask" in t]


@pytest.fixture
def clock(monkeypatch):
    start=time.time();at=[0];monkeypatch.setattr(stall.time,'time',lambda:start+at[0]);return at


def test_the_bot_that_asked_hears_its_request_went_quiet(runtime,on,home,hermes,bots,monkeypatch,wakes,told,nahida,clock):
    """Notifier issue 2104: delegated work stayed open for hours and the bot that asked never looked."""
    asked_and_dropped(runtime,on,hermes,bots,monkeypatch,nahida);wakes.clear()
    assert 0<stall.check(home)<=stall.QUIET_S;work.flush_wakes();assert not mine(wakes)
    clock[0]=stall.QUIET_S+60
    stall.check(home);stall.check(home);work.flush_wakes()
    text,=mine(wakes);assert 'A1: Nahida' in text and "don't send the work again" in text and 'work_tell' in text and "it's A1 there" in text and not told
    clock[0]+=stall.STUCK_S+60
    stall.check(home);stall.check(home);work.flush_wakes()
    assert len(mine(wakes))==1 and [t[1:] for t in told]==[("Nahida hasn't answered a request",'A1 is still open, and nothing has come of it.',True)]


def stands(m,bots,text):
    as_bot(m,bots,'nahida');r=call('work_reply',{'ref':'A1','text':text,'open':True},NAHIDA_CHAT);assert r['ok'],r


def test_a_new_sign_of_life_starts_the_wait_again_and_longer(runtime,on,home,hermes,bots,monkeypatch,wakes,told,nahida,clock):
    asked_and_dropped(runtime,on,hermes,bots,monkeypatch,nahida)
    look=lambda:(stall.check(home),work.flush_wakes(),len(mine(wakes)))[2]
    clock[0]=stall.QUIET_S-60
    with monkeypatch.context() as m:stands(m,bots,'Waiting on the disk.')
    clock[0]+=120;assert look()==0
    clock[0]+=stall.QUIET_S;assert look()==1
    clock[0]+=60
    with monkeypatch.context() as m:stands(m,bots,'Disk is back.')
    clock[0]+=stall.QUIET_S+60;assert look()==1  # two bots that only talk about it don't keep each other up
    clock[0]+=stall.QUIET_S*3;assert look()==2 and not told


def test_still_working_counts_after_it_was_read(runtime,on,home,hermes,bots,monkeypatch,wakes,told,nahida,clock):
    asked_and_dropped(runtime,on,hermes,bots,monkeypatch,nahida);clock[0]=stall.QUIET_S+60;stall.check(home);work.flush_wakes();assert len(mine(wakes))==1
    clock[0]+=60;monkeypatch.setattr(store_mod.time,'time',stall.time.time);assert on.routine_progress(on.get('A1').ask_id,'nahida')
    on.routine_seen(on.routine_pending());assert not on.routine_pending()
    clock[0]+=stall.STUCK_S;stall.check(home);work.flush_wakes();assert not told and len(mine(wakes))==1


def test_a_notification_that_wasnt_taken_goes_at_the_next_look(runtime,on,home,hermes,bots,monkeypatch,wakes,told,nahida,clock):
    asked_and_dropped(runtime,on,hermes,bots,monkeypatch,nahida);clock[0]=stall.QUIET_S+60;stall.check(home);work.flush_wakes()
    kept=[];routes=__import__('conduit_push.work_routes',fromlist=['x'])
    monkeypatch.setattr(routes,'alert',lambda *a,**k:kept.append(a) or ('not-queued' if len(kept)==1 else 'accepted'))
    clock[0]+=stall.STUCK_S+60
    for _ in range(3):stall.check(home)
    assert len(kept)==2


def test_word_on_another_request_is_no_sign_of_life(runtime,on,home,hermes,bots,monkeypatch,wakes,told,nahida,clock):
    asked_and_dropped(runtime,on,hermes,bots,monkeypatch,nahida);ask('And the free space?')
    clock[0]=stall.QUIET_S-60
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');assert call('work_reply',{'ref':'A2','text':'Soon.','open':True},NAHIDA_CHAT)['ok']
    clock[0]+=120;stall.check(home);work.flush_wakes();text,=mine(wakes);assert '- A1: ' in text and '- A2: ' not in text


@pytest.mark.parametrize('case',['running','needs_you','talking','answered','closed','left_alone','told','off'])
def test_a_sent_request_that_needs_no_look(runtime,on,home,hermes,bots,monkeypatch,wakes,told,nahida,clock,case):
    asked_and_dropped(runtime,on,hermes,bots,monkeypatch,nahida)
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida')
        if case in ('running','needs_you'):nahida.update('W1',status=case)
        if case=='answered':assert call('work_reply',{'ref':'A1','text':'Done.'},NAHIDA_CHAT)['ok']
    if case=='closed':assert call('work_close',{'ref':'A1'})['ok']
    if case=='left_alone':on.update('A1',reply_to={'to':'work','ref':'W1'});on.update('W1',left_alone_at=time.time())
    if case=='off':(home/'conduit'/'assignment-v1').write_text('off')
    if case=='talking':monkeypatch.setattr(work,'_coordinator_busy',lambda h,chat:chat==NAHIDA_CHAT)
    if case=='told':nahida.set_meta(stall.TOLD+'A1','1')
    work.flush_wakes();wakes.clear();clock[0]=stall.QUIET_S+60
    looks=stall.check(home);work.flush_wakes()
    assert len(mine(wakes))==(case=='told') and (looks is None)==(case in ('answered','closed','off'))
    clock[0]+=stall.STUCK_S+60;stall.check(home);assert not told  # told: the user heard it from Nahida's side


@pytest.mark.parametrize('case',['far','unsure','unread','moved_on','unreadable junk','unreadable [null, 1]','unreadable [1, "x"]'])
def test_where_it_cant_be_told_it_gets_hours(runtime,on,home,hermes,bots,monkeypatch,wakes,told,nahida,clock,case):
    case,_,junk=case.partition(' ')
    if case=='unsure':
        assign(on,hermes)
        with monkeypatch.context() as m:as_bot(m,bots,'nahida');lane(nahida,runtime);nahida.update('W1',status='running')  # work of its own
        ask()
    else:(asked_and_dropped if case=='moved_on' else given)(runtime,on,hermes,bots,monkeypatch,nahida)
    if case=='far':monkeypatch.setattr(work.work_links,'parse_far',lambda bot:('link',bot))
    if case=='moved_on':nahida.update('W1',status='running',requested_by={'by':'coordinator','ask':'A9'})
    if case=='unreadable':
        monkeypatch.setattr(stall,'idle_since',lambda *a:1/0);on.set_meta(stall.QUIET+'A1',junk)
    if case=='unread':nahida.outbox_add('A1','line_ask',NAHIDA_CHAT,'- A1: ...')
    wakes.clear();clock[0]=stall.QUIET_S*2;assert stall.check(home)>0;work.flush_wakes();assert not mine(wakes)
    clock[0]=stall.VAGUE_S+60;stall.check(home);work.flush_wakes()
    text,=mine(wakes);assert {'far':"can't be seen from here",'unsure':"hasn't said which",'unread':"hasn't read it yet",'moved_on':'gone on to other work','unreadable':"can't be read from here"}[case] in text and not told
    clock[0]+=stall.STUCK_S+60;stall.check(home);assert not told
    clock[0]+=stall.VAGUE_S;stall.check(home);assert len(told)==1


def test_an_unreadable_side_keeps_what_was_heard_of_it(runtime,on,home,hermes,bots,monkeypatch,wakes,told,nahida,clock):
    given(runtime,on,hermes,bots,monkeypatch,nahida);monkeypatch.setattr(stall,'idle_since',lambda *a:1/0);wakes.clear()
    clock[0]=stall.VAGUE_S-60;on.ask_heard(on.get('A1').ask_id)
    clock[0]=stall.VAGUE_S+60;stall.check(home);work.flush_wakes();assert not mine(wakes)  # it said where it stands just before
    clock[0]=stall.VAGUE_S*2;stall.check(home);work.flush_wakes();assert len(mine(wakes))==1
    nahida.set_meta(stall.TOLD+'A1','1')
    clock[0]+=stall.VAGUE_S+60;stall.check(home);assert not told  # the user heard it from Nahida's side


def test_an_answer_that_cant_be_brought_over_is_not_silence(runtime,on,home,hermes,bots,monkeypatch,wakes,told,nahida,clock):
    given(runtime,on,hermes,bots,monkeypatch,nahida);nahida.update('A1',status='done',last_result='Done');wakes.clear()
    monkeypatch.setattr(stall,'settle',lambda *a:1/0)
    for clock[0] in (stall.VAGUE_S+60,stall.VAGUE_S*3):
        assert stall.check(home)==stall.QUIET_S;work.flush_wakes();assert not mine(wakes) and not told


@pytest.mark.parametrize('how',['done','failed','stopped'])
def test_an_answer_that_never_got_here_is_brought_over_once(runtime,on,home,hermes,bots,monkeypatch,wakes,told,nahida,clock,how):
    """Her side was written, then Hermes stopped: the request waited here for good though the work was done."""
    asked_and_dropped(runtime,on,hermes,bots,monkeypatch,nahida);wakes.clear()
    nahida.update('A1',status=how,**({'last_result':'11 seconds.'} if how=='done' else {'error':'The Mac is off'}))
    stall.check(home);work.flush_wakes();assert on.get('A1').status=='waiting'  # may still be on its way
    clock[0]=stall.AGAIN_S+30
    for _ in range(2):stall.check(home);work.flush_wakes()
    assert on.get('A1').status==how and not mine(wakes) and not told and stall.check(home) is None
    if how=='done':answer,=to_furina(on);assert '11 seconds.' in answer  # into the workstream that asked, as any answer
    else:text,=[t for s,t in wakes if s==BOT_CHAT];assert 'check before you ask again' in text


def test_several_left_open_are_one_notification(runtime,on,home,hermes,bots,monkeypatch,wakes,told,nahida,clock):
    assign(on,hermes);ask();ask('And the free space?')
    with nahida._db() as con:con.execute("DELETE FROM work WHERE kind='ask_in'")
    wakes.clear();clock[0]=stall.QUIET_S+60;stall.check(home);work.flush_wakes()
    text,=mine(wakes);assert text.count('has no record of it')==2
    clock[0]+=stall.STUCK_S+60;stall.check(home);stall.check(home)
    (_,title,body,_),=told;assert title=='2 requests to other bots have no answer' and 'A1' in body and 'A2' in body


def test_sending_a_request_arms_a_look_for_the_answer(runtime,on,home,hermes,bots,monkeypatch,wakes,nahida):
    assign(on,hermes);armed=[];monkeypatch.setattr(stall,'watch',lambda h,*a:armed.append(h));ask()
    assert home in armed and bots['nahida'] in armed


def test_turning_coordination_back_on_arms_a_look(on,home,monkeypatch):
    armed=[];monkeypatch.setattr(stall,'watch',lambda h,*a:armed.append(h))
    work.app_set_settings(home,{'coordination':'ask'});assert armed==[home]


class Cut(BaseException):
    """Hermes stops here."""


def cut(*a,**k):raise Cut


def restart(m,home,on):
    m.setattr(work,'_PROCESS_STARTED',time.time()+1);work._replay(home,on);stall.bring_over(home,on);work.flush_wakes()


@pytest.fixture(params=['managed','plain'])
def cut_answer(request,runtime,on,home,hermes,bots,monkeypatch,wakes,nahida):
    """Nahida's answer is saved on both sides, and Hermes stops before it's on its way (notifier issue 2107)."""
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    if request.param=='plain':
        for h in (home,bots['nahida']):(h/'conduit'/'passive-v1').write_text('off')
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');m.setattr(work,'_deliver_answer',cut)
        with pytest.raises(Cut):call('work_reply',{'ref':'A1','text':'11 seconds.'},NAHIDA_CHAT)
    assert on.get('A1').status=='done' and nahida.get('A1').status=='done' and not to_furina(on);wakes.clear()


def got(on,wakes):return [t for t in to_furina(on)+[t for s,t in wakes if s==BOT_CHAT] if '11 seconds.' in t]


def test_an_answer_a_restart_cut_off_arrives_once(cut_answer,on,home,monkeypatch,wakes):
    for _ in range(2):restart(monkeypatch,home,on)
    assert len(to_furina(on))==1 and len(got(on,wakes))==1  # into the workstream that asked


@pytest.mark.parametrize('status',['interrupted','stopped'])
def test_a_stopped_workstream_isnt_started_for_it(cut_answer,on,home,monkeypatch,wakes,status):
    on.update('W1',status=status);restart(monkeypatch,home,on)
    assert not to_furina(on) and len(got(on,wakes))==1


def test_an_answer_nobody_wants_any_more_isnt_sent(cut_answer,on,home,monkeypatch,wakes):
    on.update('A1',closed_at=time.time());restart(monkeypatch,home,on)
    assert not got(on,wakes) and not on.outbox_pending()


def test_an_answer_cut_off_in_the_other_bots_process_arrives_without_a_restart_here(runtime,on,home,hermes,bots,monkeypatch,wakes,nahida,clock):
    given(runtime,on,hermes,bots,monkeypatch,nahida)
    work._ask_answered(on,on.get('A1'),'11 seconds.');wakes.clear()
    assert stall.check(home)==stall.AGAIN_S and not got(on,wakes)  # may still be on its way
    clock[0]=stall.AGAIN_S+30
    for _ in range(2):assert stall.check(home) is None;work.flush_wakes()
    assert len(got(on,wakes))==1


def test_two_copies_send_a_kept_answer_once(cut_answer,on,home,wakes):
    row,=[r for r in on.outbox_pending() if r['kind']==store_mod.ANSWER_DUE]
    for _ in range(2):work.deliver_due(home,on,row)
    work.flush_wakes();assert len(got(on,wakes))==1


def test_an_answer_its_workstream_refuses_is_never_between_two_writes(cut_answer,on,home,monkeypatch,wakes):
    with monkeypatch.context() as m:
        m.setattr(work.work_broker.Broker,'send',lambda *a,**k:1/0);m.setattr(work,'_queue_wake',cut)
        with pytest.raises(Cut):restart(m,home,on)
    restart(monkeypatch,home,on)  # W1 could take it now, but it was on its way to the Bot Chat
    assert not to_furina(on) and len([t for s,t in wakes if s==BOT_CHAT and '11 seconds.' in t])==1


def test_two_copies_at_once_leave_the_workstream_running(cut_answer,on,home,monkeypatch,wakes):
    row,=[r for r in on.outbox_pending() if r['kind']==store_mod.ANSWER_DUE];on.update('W1',status='done')
    add=store_mod.Store.outbox_add;other=[]
    def late(self,ref,kind,*a,**k):  # the other copy sends it just before this one writes
        if not other and kind=='answer':other.append(add(self,ref,kind,on.get('W1').session_id,'x answered A1, the ask ','',due=row['id']))
        return add(self,ref,kind,*a,**k)
    monkeypatch.setattr(store_mod.Store,'outbox_add',late);work.deliver_due(home,on,row);work.flush_wakes()
    assert bool(other)==(not work.work_passive.enabled(home) or on.coordination()=='auto')
    if other:assert on.get('W1').status=='running' and not got(on,wakes)
    else:assert len(got(on,wakes))==1  # a done one goes to the Bot Chat here


def test_an_answer_that_cant_be_written_down_is_sent_all_the_same(cut_answer,on,home,monkeypatch,wakes):
    on.update('W1',status='interrupted')
    with monkeypatch.context() as m:
        add=store_mod.Store.outbox_add;m.setattr(store_mod.Store,'outbox_add',lambda *a,due='',**k:1/0 if due else add(*a,**k));restart(m,home,on)
    assert len(got(on,wakes))==1


@pytest.mark.parametrize('how',['done','stopped'])
def test_an_answer_written_only_over_there_arrives_after_a_restart(runtime,on,home,hermes,bots,monkeypatch,wakes,nahida,how):
    given(runtime,on,hermes,bots,monkeypatch,nahida);wakes.clear()
    for h in (home,bots['nahida']):(h/'conduit'/'passive-v1').write_text('off')  # no later look without the runtime
    nahida.update('A1',status=how,last_result='11 seconds.' if how=='done' else '')
    for _ in range(2):restart(monkeypatch,home,on)
    assert on.get('A1').status==how and len(got(on,wakes) if how=='done' else [t for s,t in wakes if 'closed without an answer' in t])==1


def test_a_request_closed_as_hermes_stopped_is_still_told(runtime,on,home,hermes,bots,monkeypatch,wakes,nahida):
    given(runtime,on,hermes,bots,monkeypatch,nahida);wakes.clear()
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');m.setattr(work,'_queue_wake',cut)
        with pytest.raises(Cut):call('work_close',{'ref':'A1'},NAHIDA_CHAT)
    assert on.get('A1').status=='stopped' and not wakes
    with on._db() as con:con.execute("UPDATE outbox SET created_at=created_at-86400 WHERE outcome=''")  # down overnight
    restart(monkeypatch,home,on)
    assert len([t for s,t in wakes if s==BOT_CHAT and 'closed your ask' in t])==1
