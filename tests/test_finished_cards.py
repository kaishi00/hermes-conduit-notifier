"""Finished work whose card kept saying Waiting (2026-12-24: Herta's W70, W71, W74 and W79). Done is what the workstream declared and
then answered; put away is only for a declaration nothing came after. Each is paired with what must stay with its bot to judge."""
import sqlite3,time
import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,plugin,call,assign,launch,end,admit,snapshot,WORKER,BOT_CHAT  # noqa: F401
from test_stuck_waits import hermes_has,turn,alerts,NAMES  # noqa: F401


def step(name='late',status='ok',ended=True):
    work.step_started(WORKER,'terminal',{'command':'df'},tool_call_id=name)
    if ended:work.step_ended(WORKER,'terminal',tool_call_id=name,status=status,result={'exit_code':0 if status=='ok' else 1})


def declare():assert call('work_progress',{'assignment':'completed'},WORKER)['ok']


def why(on):return [r['text'] for r in on.events('W1',kinds=('runtime',)) if '"state"' in str(r['detail'])or isinstance(r['detail'],dict) and 'state' in r['detail']][-1]


def gate(on):
    import json
    with on._db(write=False) as con:row=con.execute("SELECT detail FROM events WHERE text='scope-changed' ORDER BY id DESC LIMIT 1").fetchone()
    return json.loads(row[0])['gate']


def queued(runtime,job):
    """It ended well while the turn wrote, and Hermes holds its notice for the next one."""
    admit(runtime,job)
    with sqlite3.connect(runtime.db) as db:db.execute("UPDATE session_admissions SET status='queued',outcome=NULL")


# A tool call after it said it was done (W70, W71)

@pytest.mark.parametrize('status',['ok','error'])
def test_a_tool_call_after_saying_done_is_still_done(runtime,on,hermes,status):
    assign(on,hermes);declare();step(status=status);end(runtime,'Merged, and the notes are kept.',None)
    w=on.get('W1');assert (w.status,w.closed_at,snapshot(on)['state'])==('done',0,'completed')  # done, not put away
    line,=alerts(on);assert 'finished' in line and 'Merged' in line and 'needs judgment' not in line


def test_with_nothing_after_it_is_put_away_as_before(runtime,on,hermes):
    assign(on,hermes);end(runtime,'Merged.','completed');w=on.get('W1');assert w.status=='done' and w.closed_at and w.resolved_by=='bot'


@pytest.mark.parametrize('what,named',[('open step','open-step'),('direction','direction'),('unsent','undelivered-send'),('unverified',None),('took it back',None)])
def test_what_came_after_can_still_undo_it(runtime,on,hermes,what,named):
    assign(on,hermes);declare();step()
    if what=='open step':step('open',ended=False)
    if what=='direction':on.event_add('W1','flag','bot','Check the other branch too.')
    if what=='unsent':on.outbox_add('W1','send',WORKER,'One more thing.')
    if what=='unverified':
        with on._db() as con:a=rt.get(con,'W1');a['uncertain']=True;rt.save(con,a,a['state'],'test')
    if what=='took it back':assert call('work_progress',{'assignment':'blocked'},WORKER)['ok']
    end(runtime,'Merged.',None);assert on.get('W1').status=='waiting' and snapshot(on)['state']=='blocked'
    if named:assert gate(on)==named


def test_steps_alone_never_make_it_done(runtime,on,hermes):
    assign(on,hermes);assert call('work_progress',{'steps':[{'step':'Merge','state':'done'}]},WORKER)['ok'];step()
    end(runtime,'Merged.',None);assert on.get('W1').status=='waiting'


# Done while a job's notice is queued behind that very turn (W74, W79)

def test_done_before_its_last_notice_is_done(runtime,on,hermes):
    assign(on,hermes);job=launch(runtime,NAMES[0],61);queued(runtime,job);end(runtime,'Merged, and the watcher is fixed.','completed')
    assert on.get('W1').status=='done' and snapshot(on)['state']=='completed' and why(on)=='finished-notice-due'
    told=alerts(on);assert len(told)==1 and 'finished' in told[0]
    admit(runtime,job);work.turn_started(WORKER);end(runtime,'[SILENT]',None);w=on.get('W1')
    assert (w.status,w.closed_at,w.last_result)==('done',0,'Merged, and the watcher is fixed.') and alerts(on)==told


def test_what_the_notice_brought_still_reaches_its_bot(runtime,on,hermes):
    assign(on,hermes);job=launch(runtime,NAMES[0],61);queued(runtime,job);end(runtime,'Merged.','completed')
    admit(runtime,job);work.turn_started(WORKER);end(runtime,'The watcher says the build failed.',None)
    assert on.get('W1').status=='waiting' and 'the build failed' in alerts(on)[-1]


@pytest.mark.parametrize('how',['running','failed','not told yet'])
def test_done_with_a_job_still_out_is_not(runtime,on,hermes,how):
    assign(on,hermes);job=launch(runtime,NAMES[0],61)
    if how!='running':job.exited=True;job.exit_code=0
    if how=='failed':queued(runtime,job);job.exit_code=1
    end(runtime,'Merged.','completed');assert on.get('W1').status=='waiting' and snapshot(on)['state']=='blocked'


def test_a_notice_it_has_read_leaves_nothing_to_wait_for(runtime,on,hermes):
    assign(on,hermes);job=launch(runtime,NAMES[0],61);end(runtime,'[SILENT]',None);admit(runtime,job);turn(on)
    assert not call('work_progress',{'assignment':'waiting'},WORKER)['ok']
    end(runtime,'[SILENT]',None);assert why(on)=='needs-reconciliation'  # it never said it was done


# Cards an older plugin left

def left(runtime,on,hermes,monkeypatch):
    assign(on,hermes);declare();step()
    with monkeypatch.context() as m:
        m.setattr(rt,'unsafe',lambda *_a,**_k:'later-step');end(runtime,'Merged, and the notes are kept.',None)
    assert on.get('W1').status=='waiting' and why(on)=='scope-changed'


def test_an_older_card_reads_done_after_the_update(runtime,on,hermes,monkeypatch):
    left(runtime,on,hermes,monkeypatch);told=alerts(on)
    for _ in range(2):rt.recover(on)
    work.flush_wakes();w=on.get('W1');assert (w.status,w.closed_at,snapshot(on)['state'])==('done',0,'completed') and alerts(on)==told


@pytest.mark.parametrize('since',['direction','question','a newer answer','closed','another reason','never said so','a job out'])
def test_one_that_isnt_certain_is_left_as_it_is(runtime,on,hermes,monkeypatch,since):
    left(runtime,on,hermes,monkeypatch);w=on.get('W1')
    if since=='direction':on.event_add('W1','flag','bot','Check the other branch too.')
    if since=='question':on.proposal_add(['W1'],'Publish it?')
    if since=='a newer answer':runtime.messages[WORKER].append(dict(role='user',id=99,timestamp=time.time(),content='And the docs?'))
    if since=='closed':on.update('W1',closed_at=time.time())
    with on._db() as con:
        a=rt.get(con,'W1')
        if since=='another reason':rt.save(con,a,'blocked','job-receipt-missing')
        if since=='never said so':a['intent']='waiting';rt.save(con,a,'blocked','scope-changed')
        if since=='a job out':a['jobs']={NAMES[0]:dict(started=1,seen=False,identity='x',call='c')};con.execute("UPDATE meta SET value=? WHERE key=?",(__import__('json').dumps(a),rt.PREFIX+'W1'))
    rt.recover(on);assert on.get('W1').status==w.status=='waiting' and snapshot(on)['state']=='blocked'
