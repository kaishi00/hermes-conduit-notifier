"""What happens to a workstream's assignment when something around it goes wrong or moves: a stop Hermes refuses, a chat condensed
into a new session, a report that went the ordinary way, a read that failed halfway."""
import json
import sqlite3
import time
from importlib import import_module
from types import SimpleNamespace as NS

import pytest
from test_assignment_runtime import (runtime,on,home,hermes,bots,work,rt,assign,launch,end,admit,call,snapshot,submitted_to,
                                     WORKER,BOT_CHAT)
from test_conversation import alerts,turn
from test_direct_work import owner_turn,says,settle
from test_own_questions import open_here,ran_out,sent
from test_semantic_routes import desk,model,pairs,picked,routes,FACT
from test_split import chat,split,wrapped,WANT
from test_two_bots import wakes

JOB='proc_5d0c1f7a92be'
cells=import_module(work.__package__+'.work_cells')
prereqs=import_module(work.__package__+'.work_prereqs')
watch=work.work_watch


def filed(on,ref='W1'):
    """Its verified result went to the Bot Chat and the row was put away."""
    with on._db() as con:
        a=rt.get(con,ref);a['item']='result-x';rt.save(con,a,'completed','result-pending')
        con.execute("UPDATE work SET status='done',closed_at=? WHERE ref=?",(time.time(),ref))


# A stop Hermes refuses

def refuse(monkeypatch):
    def stop(*_):raise work.work_broker.BrokerError('busy elsewhere')
    monkeypatch.setattr(work.work_broker.Broker,'stop',stop)


def test_a_refused_stop_leaves_running_work_able_to_finish(runtime,on,hermes,monkeypatch):
    assign(on,hermes);refuse(monkeypatch)
    assert not call('work_stop',{'ref':'W1'})['ok']
    assert on.get('W1').status=='running' and snapshot(on)['state']=='working'
    end(runtime,'The answer is 42.','completed')
    assert snapshot(on)['state']=='completed'


def test_a_refused_stop_leaves_a_wait_waiting(runtime,on,home,hermes,monkeypatch):
    assign(on,hermes);launch(runtime,JOB,61);end(runtime);refuse(monkeypatch)
    before=snapshot(on);assert before['state']=='waiting'
    assert not call('work_stop',{'ref':'W1'})['ok']
    assert snapshot(on)==before and (str(home),'W1') in rt._alarms


def test_a_refused_stop_puts_a_held_reply_and_its_timer_back(on,home,monkeypatch):
    key=(str(home),'W1');fired=[]
    old=work.threading.Timer(3600,fired.append,args=(1,))
    monkeypatch.setattr(work,'_held',{});monkeypatch.setattr(work,'_held_timers',{})
    work._hold_again(home,'W1',('Waiting for the build.',5.0),old)
    try:assert work._held[key]==('Waiting for the build.',5.0) and work._held_timers[key].is_alive() and work._held_timers[key].args==(1,)
    finally:work._held_timers[key].cancel()
    work._hold_again(home,'W1',('An older one',1.0),None)
    assert work._held[key][0]=='Waiting for the build.'  # what came since stays


# A chat condensed into a new session

@pytest.mark.parametrize('waiting',[True,False])
def test_a_job_started_before_the_chat_moved_is_still_its_own(runtime,on,home,hermes,monkeypatch,waiting):
    assign(on,hermes);job=launch(runtime,JOB,61)
    if waiting:end(runtime)
    monkeypatch.setattr(work.work_intent,'chain',lambda home,sid:['condensed',WORKER])
    assert routes.compact(on,on.get('W1'),'condensed')
    a=snapshot(on);assert a['session']=='condensed' and a['state']==('waiting' if waiting else 'working')
    assert rt.inspect_job(home,a,JOB,a['jobs'][JOB])[1]=='running'
    with on._db(write=False) as con:assert rt.current(con,a)
    admit(runtime,job)  # Hermes files its notice under the chat that started it
    assert rt.inspect_job(home,a,JOB,a['jobs'][JOB])[1]=='delivered'
    job.parent_session_id='someone-else'
    with pytest.raises(ValueError):rt.inspect_job(home,a,JOB,a['jobs'][JOB])


def test_a_moved_chats_job_is_sent_again_where_hermes_files_it(runtime,on,home,hermes,monkeypatch):
    import asyncio,contextlib,threading
    from test_assignment_runtime import REAL_RESUME
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime)
    monkeypatch.setattr(work.work_intent,'chain',lambda home,sid:['condensed',WORKER])
    assert routes.compact(on,on.get('W1'),'condensed');a=snapshot(on)
    assert a['chats']==[WORKER]
    job.session_key='agent:herta:local:dm:'+WORKER;job.watcher_platform='local';job.watcher_chat_id=WORKER
    for k in ('user_id','user_name','thread_id','message_id'):setattr(job,'watcher_'+k,'')
    seen=[]
    @contextlib.asynccontextmanager
    async def opened():yield
    async def scoped(runner,event,why):seen.append(event['parent_session_id']);return opened()
    async def deliver(text,event):seen.append((text,event['chat_id'],event['parent_session_id']));return True
    loop=asyncio.new_event_loop();thread=threading.Thread(target=loop.run_forever,daemon=True);up=threading.Event();loop.call_soon(up.set);thread.start();assert up.wait(5)
    runner=NS(_gateway_loop=loop,_running=True,_live_process_watchers=(),_build_process_completion_event=lambda watcher,job,name:watcher,_deliver_completion_notification=deliver)
    fake=lambda name,**kw:monkeypatch.setitem(__import__('sys').modules,name,NS(**kw))
    fake('gateway.run_api',_ACTIVE_RUNNER=runner);fake('gateway.run_notifications',completion_event_scope_or_refuse=scoped)
    fake('gateway.session_finite',held_for_finite_turn=lambda name:False)
    fake('gateway.session_authorities',active_authority=lambda r:NS(persistence=NS(scope=NS(hermes_home_key=str(home)))))
    fake('agent.completion_notices.rendering',format_process_notification=lambda event:'finished')
    monkeypatch.setattr(rt,'inspect_job',lambda *a,**k:(job,'missing'));monkeypatch.setattr(rt,'current',lambda *a:True)
    try:assert REAL_RESUME(on,a,JOB,job)=='owner-recovery'
    finally:loop.call_soon_threadsafe(loop.stop);thread.join(5)
    assert seen==[WORKER,('finished',WORKER,WORKER)]


# A result that went the ordinary way

@pytest.mark.parametrize('outcome,again',[('queued',True),('accepted',True),('refused',True),('stored',True),('',False)])
def test_only_a_result_still_to_be_delivered_holds_the_next_one_back(runtime,on,hermes,outcome,again):
    assign(on,hermes);first=snapshot(on)['id']
    on.outbox_add('W1','line',BOT_CHAT,'- W1 finished');item=on.outbox_rows('W1','line')[0]['id']
    with on._db() as con:
        a=rt.get(con,'W1');a['item']=item;rt.save(con,a,'completed','result-pending')
        con.execute('UPDATE outbox SET outcome=? WHERE id=?',(outcome,item))
        con.execute("UPDATE work SET status='running',reopened_at=? WHERE ref='W1'",(time.time(),))
    time.sleep(.01);work.turn_started(WORKER)
    assert (snapshot(on)['state']=='working' and snapshot(on)['id']!=first)==again


# Findings and the watch

def test_a_finding_from_work_that_already_filed_its_result_still_goes(desk):
    assert call('work_progress',{'changed':FACT},WORKER)['ok'];filed(desk.on)
    assert watch.check(desk.home) is None
    assert pairs(desk.on)['W2'][0]=='INFORM' and FACT in desk.context('W2')


def test_a_read_that_failed_halfway_is_read_again(desk,monkeypatch):
    assert call('work_progress',{'changed':FACT},WORKER)['ok']
    real=routes.decide
    def broken(*a):raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(routes,'decide',broken)
    with pytest.raises(sqlite3.OperationalError):watch.check(desk.home)
    monkeypatch.setattr(routes,'decide',real);watch.check(desk.home)
    assert pairs(desk.on)['W2'][0]=='INFORM' and pairs(desk.on)['W3'][0]=='IGNORE'
    n=len(desk.asked);watch.check(desk.home);assert len(desk.asked)==n


def test_a_fault_in_asking_is_named_as_one(desk,monkeypatch,caplog):
    def broken(*_):raise KeyError('Bearer sk-secret')
    monkeypatch.setattr(model,'choose',broken);desk.report()
    assert {x[1]['why'] for x in pairs(desk.on).values()}=={'provider-error'}
    assert 'KeyError' in caplog.text and 'sk-secret' not in caplog.text


def test_turned_off_while_the_model_answers_sends_nothing(desk):
    desk.say={'iOS':('WAKE_WORKER',.9)};desk.during=lambda:work.app_set_settings(desk.home,{'managed_work':'off'})
    desk.report()
    assert pairs(desk.on)['W2']==('suppressed',pairs(desk.on)['W2'][1]) and pairs(desk.on)['W2'][1]['why']=='turned-off'
    assert not desk.sent and not desk.wakes


def test_reopened_work_hears_a_finding_again(desk):
    on=desk.on;tell=lambda:routes.forward(on,on.get('W1'),on.get('W2'),'The lab moved')
    assert tell()['route']=='INFORM' and tell().get('duplicate')
    with on._db() as con:
        now=time.time();con.execute("UPDATE work SET reopened_at=? WHERE ref='W2'",(now,))
        a=rt.get(con,'W2');a['reopened']=now;rt.save(con,a,'working','test')
    assert not tell().get('duplicate') and len(on.events('W2',kinds=('inform',)))==2


# Code cells

def in_a_cell(run,name='terminal'):
    ids=dict(session_id=WORKER,turn_id='turn',task_id='task')
    def body():return cells.observe(dict(ids,tool_call_id='',tool_name=name,args={}),run)
    return cells.observe(dict(ids,tool_call_id='outer',tool_name='execute_code'),body)


def test_a_job_started_inside_a_cell_can_be_waited_for(runtime,on,home,hermes):
    assign(on,hermes)
    def run():
        runtime.jobs[JOB]=NS(id=JOB,pid=61,started_at=time.time(),owner_task_id='owner',session_key='route',parent_session_id=WORKER,
                             notify_on_complete=True,exited=False,exit_code=None,detached=False)
        return json.dumps(dict(exit_code=0,pid=61,session_id=JOB,notify_on_complete=True))
    in_a_cell(run)
    assert set(snapshot(on)['jobs'])=={JOB}
    end(runtime);assert snapshot(on)['state']=='waiting'


def started_in_a_cell(runtime):
    runtime.jobs[JOB]=NS(id=JOB,pid=61,started_at=time.time(),owner_task_id='owner',session_key='route',parent_session_id=WORKER,
                         notify_on_complete=True,exited=False,exit_code=None,detached=False)
    return json.dumps(dict(exit_code=0,pid=61,session_id=JOB,notify_on_complete=True))


def test_a_job_counts_when_only_its_step_couldnt_be_recorded(runtime,on,hermes,monkeypatch):
    assign(on,hermes)
    def broken(*_):raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(cells,'_begin',broken)
    in_a_cell(lambda:started_in_a_cell(runtime))
    assert set(snapshot(on)['jobs'])=={JOB}
    end(runtime);assert snapshot(on)['state']=='waiting'


def test_a_finished_job_from_a_cell_is_known_by_its_kept_record(runtime,on,home,hermes):
    assign(on,hermes);in_a_cell(lambda:started_in_a_cell(runtime))
    a=snapshot(on);job=runtime.jobs[JOB]
    key=json.dumps(['completion',JOB,job.started_at],separators=(',',':'));text='[IMPORTANT: it finished]'
    meta=dict(owner=WORKER,target=WORKER,identity=key,route='route',resumes_parent=True,display_kind='process_complete')
    with sqlite3.connect(runtime.db) as db:
        db.execute('INSERT INTO session_admissions VALUES (NULL,?,?,?,?,?,?)',
                   (WORKER,'automation:route',key,'terminal','completed',json.dumps(dict(text=text,local_automation_v1=meta))))
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,role,content,tool_name,tool_call_id,display_kind,timestamp,active DEFAULT 1,compacted DEFAULT 0)')
        db.execute("INSERT INTO messages(session_id,role,content,display_kind,timestamp) VALUES (?,'user',?,'process_complete',?)",(WORKER,text,time.time()))
    job.pid=None;job.exited=True;job.exit_code=0;job.completion_reason='exited'
    assert rt._consumed_snapshot(home,a,JOB,a['jobs'][JOB],job)
    a['jobs'][JOB]['pid']=62
    with pytest.raises(ValueError):rt._consumed_snapshot(home,a,JOB,a['jobs'][JOB],job)


def test_what_ran_in_a_cell_counts_as_evidence(runtime,on,hermes,monkeypatch):
    assign(on,hermes);seen=[]
    monkeypatch.setattr(import_module(work.__package__+'.work_decisions'),'observed',lambda home,w,tool,call,ok,result:seen.append((w.ref,tool,call,ok)))
    in_a_cell(lambda:dict(exit_code=0));in_a_cell(lambda:dict(exit_code=1))
    steps=[x['tool_call_id'] for x in on.steps('W1') if x['tool_call_id'].startswith('cell-child:')]
    assert sorted(seen)==sorted([('W1','terminal',steps[0],True),('W1','terminal',steps[1],False)])


def test_a_step_that_ends_after_its_turn_says_nothing_about_the_next(runtime,on,hermes,monkeypatch):
    assign(on,hermes);seen=[]
    monkeypatch.setattr(import_module(work.__package__+'.work_decisions'),'observed',lambda *a:seen.append(a))
    def late():
        with on._db() as con:
            a=rt.get(con,'W1');a['turn']+=1;rt.save(con,a,'working','test')
        return dict(exit_code=1)
    in_a_cell(late)
    assert not seen


def test_a_cell_runs_when_its_records_cant_be_read(runtime,on,hermes,monkeypatch):
    assign(on,hermes)
    def broken(*_,**__):raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(rt,'get',broken)
    assert in_a_cell(lambda:dict(exit_code=0))==dict(exit_code=0)


# Who asked, and what they settled

@pytest.mark.parametrize('proved',[True,False])
def test_a_new_desktop_chat_is_theirs_once_its_route_proves_it(chat,on,home,wakes,monkeypatch,proved):
    monkeypatch.setattr(work.work_worker_ask,'owner_surface',lambda *_:proved)
    monkeypatch.setattr(work.work_worker_ask,'allowed',lambda *_:True)
    with sqlite3.connect(chat.db) as db:db.execute("UPDATE sessions SET source='gui' WHERE id=?",(WORKER,))
    chat.opens(WANT)
    assert [x[2] for x in work.work_intent.inputs(home,WORKER)]==([WANT] if proved else [])
    assert split()['ok'] is proved


def test_a_message_they_took_back_starts_nothing(chat,on,wakes):
    chat.steer(WANT);chat.take_back(wrapped(WANT))
    assert not split()['ok']


def test_words_from_before_new_work_dont_settle_it(runtime,on,home,hermes,alerts):
    assign(on,hermes);says(on,'use the blue one');time.sleep(.01);turn(runtime,'job')
    assert settle('Blue')['ok']  # nothing was sent since they wrote
    end(runtime,'Done.',None);hermes.live(WORKER,running=False)
    assert call('work_send',{'ref':'W1','text':'Now pick a font.'},BOT_CHAT)['ok'];turn(runtime,'coordinator');turn(runtime,'job')
    refused=settle('Helvetica');assert snapshot(on)['state']=='working' and not refused['ok'] and 'nothing they wrote here' in refused['note'],refused
    says(on,'Helvetica then');assert settle('Helvetica')['ok']


# Told to answer only [SILENT], a model adds a line to it

NOTED='[SILENT] The build is running; more when it ends.'


def test_a_line_beside_silent_is_still_a_wait(runtime,on,home,hermes):
    assign(on,hermes);launch(runtime,JOB,61);end(runtime,NOTED,None)
    assert snapshot(on)['state']=='waiting' and on.get('W1').status=='running'  # as after a bare one
    assert on.get('W1').last_result=='The build is running; more when it ends.'
    assert not runtime.messages[BOT_CHAT]


def test_a_line_beside_silent_with_nothing_to_wait_for_is_told_without_it(runtime,on,hermes,monkeypatch):
    told=[];monkeypatch.setattr(work,'_report',lambda home,w,line,**k:told.append(line))
    assign(on,hermes);end(runtime,'[SILENT] — waiting for the tests.',None)
    assert snapshot(on)['state']!='waiting' and len(told)==1 and 'waiting for the tests.' in told[0] and '[SILENT]' not in told[0]


def test_a_finished_report_never_carries_the_marker(runtime,on,hermes):
    assign(on,hermes);end(runtime,'[SILENT] The answer is 42.','completed')
    assert snapshot(on)['state']=='completed' and on.get('W1').last_result=='The answer is 42.'
    line=on.outbox_rows('W1','line')[-1]['text'];assert 'The answer is 42.' in line and '[SILENT]' not in line
    told=[m['content'] for m in runtime.messages[BOT_CHAT]];assert any('The answer is 42.' in x for x in told) and not any('[SILENT]' in x for x in told)


@pytest.mark.parametrize('said,shown',[('[SILENT] — waiting for the tests.','waiting for the tests.'),('[SILENT]\nDone.','Done.'),
    ('[SILENT]','[SILENT]'),('[SILENT] ','[SILENT]'),('[SILENT].','[SILENT]'),('[SILENT] —','[SILENT]'),('[SILENT] -','[SILENT]'),
    ('Done.\n[SILENT]','Done.'),('[SILENT]\nDone.\n[SILENT]','Done.'),('[SILENT]\n[SILENT]','[SILENT]'),('[SILENT]!','[SILENT]'),('[SILENT]\n—','[SILENT]'),('[SILENT]…','[SILENT]'),('Say [SILENT]','Say [SILENT]'),('Done.\n[SILENT]\n[SILENT]','Done.'),('Done.\n[SILENT]!','Done.'),('✅\n[SILENT]','✅'),('[SILENT] ✅','✅'),('[SILENT]… and done','and done'),('`[SILENT]` is the marker.','`[SILENT]` is the marker.'),('',''),
    ('[SILENT] - 5 left','5 left'),('[SILENT] -5 left','-5 left'),('[SILENT]\n- a\n- b','- a\n- b')])
def test_what_a_turn_wrote_without_silent(said,shown):assert rt.unmarked(said)==shown==rt.unmarked(shown)  # and stays so


@pytest.mark.parametrize('said',['[SILENT].','[SILENT] —'])
def test_silent_with_only_punctuation_is_a_wait(runtime,on,hermes,said):
    assign(on,hermes);launch(runtime,JOB,61);end(runtime,said,None)
    assert snapshot(on)['state']=='waiting' and '[SILENT]' not in on.get('W1').last_result and not runtime.messages[BOT_CHAT]


def test_a_result_kept_with_the_marker_before_the_update_still_arrives(runtime,on,home,hermes,monkeypatch):
    assign(on,hermes)
    with monkeypatch.context() as m:  # the version before, its Bot Chat in a turn
        m.setattr(rt,'unmarked',lambda body:body);m.setattr(work,'_coordinator_busy',lambda *_:True);m.setattr(work.work_broker.Broker,'wake',lambda *_:'queued')
        end(runtime,'[SILENT] The answer is 42.','completed')
    assert on.get('W1').last_result.startswith('[SILENT]') and not runtime.messages[BOT_CHAT]
    row=next(r for r in on.outbox_rows('W1','line') if r['id'].startswith('result-'))
    with on._db() as con:con.execute("UPDATE outbox SET outcome='' WHERE id=?",(row['id'],))
    assert rt.deliver(on,BOT_CHAT,row['id'],row['text'])=='stored'
    assert any('The answer is 42.' in m['content'] for m in runtime.messages[BOT_CHAT])


@pytest.mark.parametrize('stopped',[True,False])
def test_a_cut_off_turns_last_words_carry_no_marker(runtime,on,hermes,stopped):
    assign(on,hermes)
    if stopped:on.update('W1',status='stopped')
    work.turn_ended(WORKER,'[SILENT] Half done.');work.turn_finished(WORKER,failed=False,interrupted=True)
    assert on.get('W1').status==('stopped' if stopped else 'interrupted') and on.get('W1').last_result=='Half done.'


def test_a_stopped_turn_that_only_said_silent_reports_nothing(runtime,on,hermes):
    assign(on,hermes);on.update('W1',status='stopped')
    work.turn_ended(WORKER,'[SILENT].');work.turn_finished(WORKER,failed=False,interrupted=False)
    assert on.get('W1').last_result=='' and not on.outbox_rows('W1','line')


# Questions, settings and the rest

@pytest.mark.parametrize('how',['refused','lost','expired','dropped','queued'])
def test_a_question_waits_on_while_newer_instructions_havent_arrived(runtime,on,home,hermes,alerts,sent,how):
    assign(on,hermes);turn(runtime);ran_out(on);end(runtime,'I asked which colour.','needs_input');time.sleep(.01)
    item=on.outbox_add('W1','send',WORKER,'They said green.');on.outbox_done(item,how)
    if how=='queued':
        with sqlite3.connect(runtime.db) as db:
            db.execute("INSERT INTO session_admissions(target_session_id,principal_id,request_id,status,payload_json) VALUES (?,'me','conduit-plugin-2','queued',?)",
                       (WORKER,json.dumps({'text':'They said green.'})))
    owner_turn(runtime,principal='automation:x',request='job-1');time.sleep(.01);work.turn_started(WORKER);assert open_here(on)
    if how=='queued':
        with sqlite3.connect(runtime.db) as db:
            db.execute("UPDATE session_admissions SET status=iif(request_id='conduit-plugin-2','started','terminal')")
        time.sleep(.01);work.turn_started(WORKER);assert not open_here(on)


@pytest.mark.parametrize('arrived',[True,False])
def test_an_old_send_is_settled_by_whether_it_arrived(runtime,on,home,hermes,monkeypatch,arrived):
    assign(on,hermes);item=on.outbox_add('W1','send',WORKER,'They said green.');now=time.time()
    monkeypatch.setattr(work,'_in_transcript',lambda home,sid,text:arrived and (sid,text)==(WORKER,'They said green.'))
    monkeypatch.setattr(work,'_PROCESS_STARTED',now+60)
    row=next(r for r in on.outbox_rows('W1','send') if r['id']==item)
    work._replay_one(home,on,None,dict(row,host=''),now+30)
    assert next(r for r in on.outbox_rows('W1','send') if r['id']==item)['outcome']==('accepted' if arrived else 'expired')


def test_with_asks_off_work_still_says_how_it_ends(runtime,on,home,hermes):
    (home/'conduit'/'worker-ask-v1').write_text('off');assign(on,hermes)
    assert not call('work_ask',{'bot':'Nahida','text':'Timing?'},WORKER)['ok']
    end(runtime,'The answer is 42.','completed');assert snapshot(on)['state']=='completed'


def test_an_unreadable_switch_is_off_and_can_be_set_again(home):
    (home/'conduit').mkdir(parents=True,exist_ok=True);(home/'conduit'/'passive-v1').write_bytes(b'\xff\xfe\x00on')
    shown=work.app_settings(home);assert shown['ok'] and shown['managed_work']=='off'
    assert work.app_set_settings(home,{'managed_work':'on'})['managed_work']=='on'


def test_turning_it_on_takes_its_other_settings_along(home):
    home.mkdir(parents=True,exist_ok=True);work.app_set_settings(home,{'managed_work':'off'})
    assert not work.app_set_settings(home,{'impact_route':'off'})['ok']
    shown=work.app_set_settings(home,{'managed_work':'on','impact_route':'off'})
    assert shown['ok'] and (shown['managed_work'],shown['impact_route'])==('on','off')


def test_an_endpoint_is_shown_without_a_login_or_key_in_it(desk):
    desk.on.set_meta('impact_route','on')
    picked(desk.home,provider='custom',model='m',base_url='https://me:pw@api.example.com:8443/v1/decisions?api_key=zzz&version=2&X-Token=yyy&sk-live-1&x=sk_live_2&y=short&api-version=2026-10-01&version='+'Zq9'*12)
    shown=work.app_settings(desk.home)['decision_model']
    assert shown['endpoint']=='https://api.example.com:8443/v1/decisions?version=2&api-version=2026-10-01' and shown['format']=='decisions'


def test_an_unreadable_registry_costs_only_its_own_note(home,monkeypatch):
    def broken(*_):raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(prereqs,'_context',broken)
    assert prereqs.context(home,WORKER)==''
