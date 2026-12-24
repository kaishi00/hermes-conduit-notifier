"""A chat condensed mid-turn still shows what reached it (W34, 2026-12-23): finished jobs weren't "heard" any more, so the worker
couldn't wait on the next one, and its bot was woken over a job that had ended well."""
import json,sqlite3,time
import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,call,launch,end,snapshot,WORKER
from test_two_bots import wakes
from test_split import chat,ANSWER,PASS

ONE,TWO='proc_81273f06c916','proc_fd29972a63ad'
CONDENSED=[(),('carried',),('restated',),('carried','carried'),('carried','restated')]


def delivered(on):
    with on._db() as con:con.execute("UPDATE outbox SET accepted_at=1,delivered_at=1,outcome='accepted' WHERE ref='W1'")


def run(chat,runtime,name,pid=7):
    job=launch(runtime,name,pid);job.completion_reason='exited';job.command='test'
    chat.add(json.dumps(dict(output='Background process started',session_id=name,pid=pid,exit_code=0,error=None,notify_on_complete=True)),role='tool',tool='terminal',called=name)
    return job


def finish(chat,job,retained=False,said=True):
    """It ends and its notice starts the next turn. ``retained``: Hermes keeps only its result by now, without the pid."""
    job.exited=True;job.exit_code=0;key=json.dumps(['completion',job.id,job.started_at],separators=(',',':'))
    text=f'[IMPORTANT: Background process {job.id} completed normally (exit code 0).]'
    chat.opens(text if said else 'x','automation:route',key,'process_complete',local_automation_v1=dict(route='route',target=WORKER,owner=WORKER,identity=key,identities=[key],resumes_parent=True,display_kind='process_complete'))
    if retained:job.pid=None


@pytest.mark.parametrize('retained',[False,True])
@pytest.mark.parametrize('how',CONDENSED)
def test_a_finished_job_stays_heard(chat,runtime,on,wakes,how,retained):
    job=run(chat,runtime,ONE);finish(chat,job,retained)
    for one in how:chat.condense(one)
    run(chat,runtime,TWO,8);r=call('work_progress',{'assignment':'waiting'},WORKER);assert r['ok'],r
    end(runtime,'[SILENT]',None);assert rt.state(on,'W1')=='waiting' and snapshot(on)['jobs'][ONE]['seen'] and not wakes


@pytest.mark.parametrize('retained',[False,True])
@pytest.mark.parametrize('how',CONDENSED)
def test_its_final_report_isnt_held_for_one(chat,runtime,on,wakes,how,retained):
    job=run(chat,runtime,ONE);finish(chat,job,retained)
    for one in how:chat.condense(one)
    delivered(on);end(runtime,'All 40 passed.','completed');assert rt.state(on,'W1')=='completed'


@pytest.mark.parametrize('how',CONDENSED)
def test_one_that_never_reached_it_still_counts_against_it(chat,runtime,on,how):
    job=run(chat,runtime,ONE);finish(chat,job,True)
    with __import__('sqlite3').connect(chat.db) as db:db.execute("DELETE FROM messages WHERE display_kind='process_complete' AND content LIKE ?",(f'%{ONE}%',))
    chat.steer('And the footer')
    for one in how:chat.condense(one)
    run(chat,runtime,TWO,8);assert not call('work_progress',{'assignment':'waiting'},WORKER)['ok']


@pytest.mark.parametrize('how',CONDENSED)
def test_a_job_it_watched_itself_stays_read(chat,runtime,on,monkeypatch,wakes,how):
    job=run(chat,runtime,ONE);job.exited=True;job.exit_code=0;monkeypatch.setattr(rt.registry(),'is_completion_consumed',lambda name:name==ONE)
    chat.add(json.dumps(dict(status='exited',command='test',exit_code=0,completion_reason='exited',output='ok')),role='tool',tool='process_manage',called='c9')
    for one in how:chat.condense(one)
    with on._db() as con:assert rt.read_by_owner(on.home,rt.get(con,'W1'),ONE,rt.get(con,'W1')['jobs'][ONE],job)


@pytest.mark.parametrize('how',CONDENSED)
def test_a_notice_the_user_took_back_is_no_proof(chat,runtime,on,how):
    """Undone with its turn, then the chat went on: what's left marks it unread, however often it was condensed before."""
    job=run(chat,runtime,ONE);finish(chat,job,True)
    for one in how:chat.condense(one)
    chat.take_back(f'[IMPORTANT: Background process {ONE} completed normally (exit code 0).]');chat.opens('And the footer')
    run(chat,runtime,TWO,8);assert not call('work_progress',{'assignment':'waiting'},WORKER)['ok']


@pytest.mark.parametrize('how',CONDENSED)
def test_a_message_that_reached_it_stays_received(chat,on,home,how):
    chat.steer(PASS);chat.bot(ANSWER);chat.job()
    for one in how:chat.condense(one)
    for text in (PASS,ANSWER):assert work._in_transcript(home,WORKER,text)
    assert not work._in_transcript(home,WORKER,'Never sent')


def test_one_taken_back_isnt_received_because_an_older_one_says_the_same(chat,on,home):
    """'Continue' is said often."""
    chat.opens('continue');chat.job();chat.condense('carried');time.sleep(.01);chat.opens('continue');at=time.time()
    with __import__('sqlite3').connect(chat.db) as db:db.execute("UPDATE messages SET active=0 WHERE id=(SELECT max(id) FROM messages WHERE content='continue')")
    chat.job();assert [text for _,_,text in work.work_intent.inputs(home,WORKER)]==['continue']


@pytest.mark.parametrize('status,outcome,state',[('queued',None,'waiting'),('terminal','cancelled','blocked')])
def test_a_job_that_ends_as_the_turn_does_is_waited_for(chat,runtime,on,wakes,status,outcome,state):
    """Its notice is queued behind that very turn (W78, 2026-12-24)."""
    run(chat,runtime,ONE);job=run(chat,runtime,TWO,8);finish(chat,job,retained=True)
    with sqlite3.connect(chat.db) as db:
        db.execute('UPDATE session_admissions SET status=?,outcome=? WHERE instr(payload_json,?)>0',(status,outcome,TWO))
        db.execute("DELETE FROM messages WHERE display_kind='process_complete'")
    end(runtime,'[SILENT]',None);assert rt.state(on,'W1')==state,on.ledger(kinds=('runtime',))[-3:]


@pytest.mark.parametrize('how',CONDENSED)
@pytest.mark.parametrize('retained',[False,True])
@pytest.mark.parametrize('codes',[(70,255),(70,0),(0,1)])
def test_a_failure_it_was_told_of_holds_nothing_back(chat,runtime,on,wakes,codes,retained,how):
    """Raiden's W66, 2026-12-24: its report was filed and both jobs had ended, yet it stood waiting for one of them."""
    for name,pid,code in zip((ONE,TWO),(7,8),codes):
        job=run(chat,runtime,name,pid);end(runtime,'[SILENT]',None);assert rt.state(on,'W1')=='waiting'
        finish(chat,job,retained);job.exit_code=code;on.update('W1',status='running');work.turn_started(WORKER)
    for one in how:chat.condense(one)
    delivered(on);end(runtime,'The run failed: 2 of 40.','completed')
    assert rt.state(on,'W1')=='completed' and all(j['seen'] for j in snapshot(on)['jobs'].values())


@pytest.mark.parametrize('change',["status='terminal',outcome='cancelled'","principal_id='automation:other'"])
def test_a_failure_nobody_was_told_of_still_does(chat,runtime,on,wakes,change):
    job=run(chat,runtime,ONE);finish(chat,job,True);job.exit_code=70
    with sqlite3.connect(chat.db) as db:db.execute(f'UPDATE session_admissions SET {change} WHERE instr(payload_json,?)>0',(ONE,))
    delivered(on);end(runtime,'The run failed.','completed');assert rt.state(on,'W1')=='blocked'
