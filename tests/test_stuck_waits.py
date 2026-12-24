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


def alerts(on):return [r['text'] for r in on.outbox_rows('W1','line')]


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
                                      ('stopped','waiting'),('ended, not to be told','waiting'),('another chat','waiting')])
def test_what_became_of_it(runtime,on,hermes,hermes_has,monkeypatch,how,state):
    assign(on,hermes);stray=launch(runtime,NAMES[0],61);edit(on,jobs={},uncertain=True)
    if how=='another chat':stray.parent_session_id='elsewhere'
    elif how=='ended, told':admit(runtime,stray)
    elif how!='running':
        stray.exited=True;stray.exit_code=0
        if how=='ended, read':monkeypatch.setattr(hermes_has,'is_completion_consumed',lambda name:name==stray.id)
        if how=='stopped':stray.completion_reason='killed'
        if how=='ended, not to be told':stray.notify_on_complete=False
    if stray.exited:hermes_has._finished={stray.id:runtime.jobs.pop(stray.id)}
    assert next_wait(runtime,on)==state


def test_one_from_before_the_chat_was_condensed_counts(runtime,on,hermes):
    assign(on,hermes);launch(runtime,NAMES[2],63);stray=launch(runtime,NAMES[0],61)
    jobs=snapshot(on)['jobs'];del jobs[NAMES[0]];jobs[NAMES[2]]['session']='before'
    stray.parent_session_id='before';edit(on,jobs=jobs,uncertain=True)
    assert not rt.accounted(on.home,snapshot(on))
    stray.completion_reason='killed';stray.exited=True;assert rt.accounted(on.home,snapshot(on))


def test_a_registry_that_cant_be_read_forgets_nothing(runtime,on,hermes,hermes_has):
    assign(on,hermes);edit(on,uncertain=True);del hermes_has._running
    assert next_wait(runtime,on)=='blocked'


# The marker

@pytest.mark.parametrize('said',['[SILENT]','[SILENT] Only the checks are left.','Only the checks are left.\n\n[SILENT]','Only the checks are left.\n [SILENT] \n'])
def test_a_wait_is_one_wherever_the_marker_stands(runtime,on,hermes,said):
    assign(on,hermes);launch(runtime,NAMES[0],61);end(runtime,said,None)
    assert snapshot(on)['state']=='waiting' and not alerts(on) and '[SILENT]' not in on.get('W1').last_result


@pytest.mark.parametrize('said',['I answer [SILENT] when nothing changed.','I end with [SILENT]','`[SILENT]`\nis the marker.'])
def test_a_sentence_about_it_is_still_a_report(runtime,on,hermes,said):
    assign(on,hermes);launch(runtime,NAMES[0],61);end(runtime,said,None)
    assert snapshot(on)['state']=='blocked' and on.get('W1').last_result==said


def test_it_makes_no_wait_of_nothing(runtime,on,hermes):
    assign(on,hermes);end(runtime,'All done.\n\n[SILENT]',None)
    assert snapshot(on)['state']=='blocked' and on.get('W1').last_result=='All done.'
