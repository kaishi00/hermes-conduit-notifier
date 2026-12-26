"""Healthy waits that read as blocked (2026-12-24: 24 of 30 alerts to one Bot Chat). A blocked assignment gets no recovery, so
its next lost notice stays lost. Each is paired with the case that must stay blocked."""
import sqlite3,sys,time
import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,call,assign,launch,end,admit,snapshot,WORKER  # noqa: F401

NAMES=['proc_%012x'%n for n in range(1,40)]


@pytest.fixture(autouse=True)
def hermes_has(runtime,monkeypatch):
    """The coordinator can be woken, and Hermes' registry lists its processes as the real one does."""
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *_:'queued')
    reg=sys.modules['terminal_backends.process_registry'].process_registry;reg._running=runtime.jobs;reg._finished={}
    with sqlite3.connect(runtime.db) as db:
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,role,content,tool_name,tool_call_id,display_kind,timestamp,active DEFAULT 1,compacted DEFAULT 0)')
    return reg


def edit(on,**changes):
    with on._db() as con:
        a=rt.get(con,'W1');a.update(changes);rt.save(con,a,a['state'],'test')


def turn(on):
    on.update('W1',status='running');work.turn_started(WORKER)


def lose(runtime,on,monkeypatch,job):
    """It ended and Hermes never told the chat: the wait's own timer has to find out."""
    job.exited=True;job.exit_code=0
    with monkeypatch.context() as m:
        m.setattr(rt,'GRACE',0);m.setattr(work.work_broker,'_gateway_runs_here',lambda:True)
        rt.reconcile(on,'W1',snapshot(on)['id'])


def alerts(on):
    """Every line on its way to its Bot Chat about it, whichever way it was sent."""
    with on._db(write=False) as con:return [t for t, in con.execute("SELECT text FROM outbox WHERE kind='line' AND instr(text,'W1')>0 ORDER BY created_at")]


# The four hours

def test_a_new_turn_starts_the_four_hours_again(runtime,on,hermes,monkeypatch):
    assign(on,hermes);first=launch(runtime,NAMES[0],61);end(runtime,'[SILENT]',None)
    edit(on,until=time.time()-1);rt.reconcile(on,'W1',snapshot(on)['id']);assert snapshot(on)['state']=='blocked'
    admit(runtime,first);turn(on);second=launch(runtime,NAMES[1],62)
    assert call('work_progress',{'assignment':'waiting'},WORKER)['ok']
    end(runtime,'[SILENT]',None);assert snapshot(on)['state']=='waiting'
    lose(runtime,on,monkeypatch,second);assert runtime.queue==[NAMES[1]]
    admit(runtime,second)
    for _ in range(3):rt.reconcile(on,'W1',snapshot(on)['id'])
    assert runtime.queue==[NAMES[1]]  # sent again once


def test_four_hours_without_one_alert_once(runtime,on,hermes):
    assign(on,hermes);launch(runtime,NAMES[0],61);end(runtime,'[SILENT]',None)
    assert rt.LIMIT-5<snapshot(on)['until']-time.time()<=rt.LIMIT
    edit(on,until=time.time()-1)
    for _ in range(3):rt.reconcile(on,'W1',snapshot(on)['id'])
    assert snapshot(on)['state']=='blocked' and sum('deadline reached' in t for t in alerts(on))==1


@pytest.mark.parametrize('early',[False,True])
def test_a_turn_longer_than_that_can_still_wait(runtime,on,hermes,early):
    assign(on,hermes);launch(runtime,NAMES[0],61)
    if early:assert call('work_progress',{'assignment':'waiting'},WORKER)['ok']  # said early, hours before the turn ends
    edit(on,until=time.time()-1);end(runtime,'[SILENT]',None);a=snapshot(on);assert a['state']=='waiting' and a['until']>time.time()+rt.LIMIT-60


@pytest.mark.parametrize('ago,state',[(60,'waiting'),(rt.LIMIT+60,'blocked')])
def test_a_wait_from_before_the_update_gets_its_own_four_hours(runtime,on,hermes,ago,state):
    assign(on,hermes);launch(runtime,NAMES[0],61);end(runtime,'[SILENT]',None)
    on.update('W1',turn_at=time.time()-ago);edit(on,turn=on.get('W1').turn_at,until=time.time()-1)
    rt.recover(on);rt.reconcile(on,'W1',snapshot(on)['id']);assert snapshot(on)['state']==state


# The list of jobs

def test_ended_jobs_make_room(runtime,on,hermes,monkeypatch):
    assign(on,hermes)
    for n,name in enumerate(NAMES[:rt.JOBS]):admit(runtime,launch(runtime,name,100+n))
    end(runtime,'[SILENT]',None);turn(on)
    last=launch(runtime,NAMES[rt.JOBS],200);end(runtime,'[SILENT]',None)
    assert snapshot(on)['state']=='waiting' and set(snapshot(on)['jobs'])=={last.id}
    lose(runtime,on,monkeypatch,last);assert runtime.queue==[last.id]


def test_jobs_still_out_dont(runtime,on,hermes):
    assign(on,hermes)
    for n,name in enumerate(NAMES[:rt.JOBS+1]):launch(runtime,name,100+n)
    a=snapshot(on);assert len(a['jobs'])==rt.JOBS and a['uncertain']
    end(runtime,'[SILENT]',None);assert snapshot(on)['state']=='blocked'


@pytest.mark.parametrize('how',['told','read','stopped'])
def test_the_job_that_takes_an_ended_ones_place_is_tracked(runtime,on,hermes,monkeypatch,how):
    """All 32 are out, one ends, and its own turn starts the next before that turn is settled."""
    assign(on,hermes)
    jobs=[launch(runtime,name,100+n) for n,name in enumerate(NAMES[:rt.JOBS])];end(runtime,'[SILENT]',None)
    first=jobs[0];first.exited=True;first.exit_code=0
    if how=='told':admit(runtime,first)
    if how=='read':monkeypatch.setattr(rt,'read_by_owner',lambda home,a,name,*_:name==first.id and 'read')
    if how=='stopped':first.exit_code=143;first.completion_reason='killed';first.termination_source='process.kill'
    turn(on);new=launch(runtime,NAMES[rt.JOBS],200)
    a=snapshot(on);assert 'uncertain' not in a and set(a['jobs'])=={j.id for j in jobs[1:]}|{new.id}
    end(runtime,'[SILENT]',None);assert snapshot(on)['state']=='waiting'


def test_a_retained_prerequisite_keeps_its_place(runtime,on,hermes):
    assign(on,hermes)
    for n,name in enumerate(NAMES[:rt.JOBS]):launch(runtime,name,100+n)
    a=snapshot(on);kept=a['jobs'][NAMES[0]]
    for j in a['jobs'].values():j['seen']=True
    edit(on,jobs=a['jobs'],deferred={NAMES[0]:dict(identity=kept['identity'],exit_code=0)})
    launch(runtime,NAMES[rt.JOBS],200);assert set(snapshot(on)['jobs'])=={NAMES[0],NAMES[rt.JOBS]}


# A start that couldn't be recorded

def next_wait(runtime,on):
    end(runtime,'Said where it stands.',None);turn(on);launch(runtime,NAMES[1],62);end(runtime,'[SILENT]',None)
    return snapshot(on)['state']


def test_an_unrecorded_start_is_forgotten_once_all_is_accounted_for(runtime,on,hermes):
    assign(on,hermes);edit(on,uncertain=True)
    assert next_wait(runtime,on)=='waiting' and 'uncertain' not in snapshot(on)


@pytest.mark.parametrize('how,state',[('running','blocked'),('ended, not told','blocked'),('ended, told','waiting'),('ended, read','waiting'),
                                      ('stopped','waiting'),('killed by something else','blocked'),('its notice cancelled','blocked'),('its notice queued','blocked'),('ended, not to be told','waiting'),('another chat','waiting')])
def test_what_became_of_it(runtime,on,hermes,hermes_has,monkeypatch,how,state):
    assign(on,hermes);stray=launch(runtime,NAMES[0],61);edit(on,jobs={},uncertain=True)
    if how=='another chat':stray.parent_session_id='elsewhere'
    elif how=='ended, told' or how.startswith('its notice'):
        admit(runtime,stray)
        with sqlite3.connect(runtime.db) as db:
            if how=='its notice cancelled':db.execute("UPDATE session_admissions SET outcome='cancelled'")
            if how=='its notice queued':db.execute("UPDATE session_admissions SET status='queued',outcome=NULL")
    elif how!='running':
        stray.exited=True;stray.exit_code=0
        if how=='ended, read':monkeypatch.setattr(hermes_has,'is_completion_consumed',lambda name:name==stray.id)
        if how in ('stopped','killed by something else'):stray.completion_reason='killed';stray.termination_source='process.kill' if how=='stopped' else 'backend_lost'
        if how=='ended, not to be told':stray.notify_on_complete=False
    if stray.exited:hermes_has._finished={stray.id:runtime.jobs.pop(stray.id)}
    assert next_wait(runtime,on)==state


def test_one_from_before_the_chat_was_condensed_counts(runtime,on,hermes):
    assign(on,hermes);launch(runtime,NAMES[2],63);stray=launch(runtime,NAMES[0],61)
    jobs=snapshot(on)['jobs'];del jobs[NAMES[0]];jobs[NAMES[2]]['session']='before'
    stray.parent_session_id='before';edit(on,jobs=jobs,uncertain=True)
    assert not rt.accounted(on.home,snapshot(on))
    del jobs[NAMES[2]]['session'];edit(on,jobs=jobs,chats=['before']);assert not rt.accounted(on.home,snapshot(on))  # the entry that named it made room
    stray.completion_reason,stray.termination_source,stray.exited='killed','process.kill',True;assert rt.accounted(on.home,snapshot(on))


def test_a_registry_that_cant_be_read_forgets_nothing(runtime,on,hermes,hermes_has):
    assign(on,hermes);edit(on,uncertain=True);del hermes_has._running
    assert next_wait(runtime,on)=='blocked'


# The marker

@pytest.mark.parametrize('said',['[SILENT]','[SILENT] Only the checks are left.','Only the checks are left.\n\n[SILENT]','Only the checks are left.\n [SILENT] \n','Only the checks are left.\n[SILENT].','Only the checks are left.\n[SILENT]\n\n[SILENT]'])
def test_a_wait_is_one_wherever_the_marker_stands(runtime,on,hermes,said):
    assign(on,hermes);launch(runtime,NAMES[0],61);end(runtime,said,None)
    assert snapshot(on)['state']=='waiting' and not alerts(on) and '[SILENT]' not in on.get('W1').last_result


@pytest.mark.parametrize('said',['I answer [SILENT] when nothing changed.','I end with [SILENT]','`[SILENT]`\nis the marker.'])
def test_a_sentence_about_it_is_still_a_report(runtime,on,hermes,said):
    assign(on,hermes);launch(runtime,NAMES[0],61);end(runtime,said,None)
    line,=alerts(on)  # heard as a report, not kept as a silent wait
    assert snapshot(on)['state']=='waiting' and on.get('W1').last_result==said and 'reports, and goes on by itself' in line


def test_it_makes_no_wait_of_nothing(runtime,on,hermes):
    assign(on,hermes);end(runtime,'All done.\n\n[SILENT]',None)
    assert snapshot(on)['state']=='blocked' and on.get('W1').last_result=='All done.'
