"""A message that reaches a workstream while a foreground command runs makes Hermes move that command to the background. Its
result is a launch like any other, except that it has no exit code yet (issue 2069): the job used to go unrecorded, and a
finished report was marked blocked instead of shown."""
import importlib,json,sqlite3,time
from types import SimpleNamespace
import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,call,snapshot,end,WORKER
from test_condensed import delivered,finish
from test_two_bots import wakes
from test_split import chat
from test_work_evidence import launch as saved_launch
from test_work_event_wait import HANDLE,WAIT,begin,finish as waits
from test_work_rejoin import job
from test_work import WORKER_1

ONE='proc_81273f06c916'


def result(name=ONE,pid=7,**changes):
    return dict(dict(output='so far',exit_code=None,error=None,status='yielded_to_background',session_id=name,pid=pid,notify_on_complete=True,note='...'),**changes)


def yielded(chat,runtime,**changes):
    job=SimpleNamespace(id=ONE,pid=7,started_at=time.time(),owner_task_id='owner',session_key='route',parent_session_id=WORKER,command='test',
                        notify_on_complete=True,exited=False,exit_code=None,detached=False,completion_reason='exited')
    runtime.jobs[ONE]=job;got=json.dumps(result(**changes))
    work.step_started(WORKER,'terminal',{'command':'test'},tool_call_id=ONE)
    work.step_ended(WORKER,'terminal',tool_call_id=ONE,status='ok',result=got)
    chat.add(got,role='tool',tool='terminal',called=ONE)
    return job


def test_a_finished_report_is_shown(chat,runtime,on,wakes,monkeypatch):
    """The command ends in the same turn, and the worker reads its exit itself."""
    job=yielded(chat,runtime);assert set(snapshot(on)['jobs'])=={ONE} and not snapshot(on).get('uncertain')
    job.exited=True;job.exit_code=0;monkeypatch.setattr(rt.registry(),'is_completion_consumed',lambda name:name==ONE)
    chat.add(json.dumps(dict(status='exited',command='test',exit_code=0,completion_reason='exited',output='ok')),role='tool',tool='process_manage',called='c9')
    delivered(on);end(runtime,'All 40 passed.','completed');assert rt.state(on,'W1')=='completed'


@pytest.mark.parametrize('retained',[False,True])
def test_it_can_be_waited_for(chat,runtime,on,wakes,retained):
    """``retained``: Hermes keeps only its result by the time its notice is read, so the launch is read again."""
    job=yielded(chat,runtime);end(runtime,f'Waiting for {ONE}.');assert rt.state(on,'W1')=='waiting' and not wakes
    finish(chat,job,retained);on.update('W1',status='running');work.turn_started(WORKER)
    delivered(on);end(runtime,'All 40 passed.','completed');assert rt.state(on,'W1')=='completed'


@pytest.mark.parametrize('changes',[dict(status='running'),dict(status=None),dict(notify_on_complete=False),dict(error='lost'),dict(exit_code=1),dict(pid=9)])
def test_anything_less_is_still_unverified(chat,runtime,on,changes):
    yielded(chat,runtime,**changes);assert not snapshot(on)['jobs'] and snapshot(on)['uncertain']


def test_its_wait_can_be_returned_to(home,on,hermes,job):
    (home/'conduit'/'passive-v1').write_text(str(home))
    begin(on,hermes,**result(HANDLE));assert work._process_receipts[(str(on.home),'W1')][3].handle==HANDLE
    waits();assert on.get('W1').status=='running'


def test_a_saved_launch_is_found_again(home,on,hermes,job):
    (home/'conduit'/'passive-v1').write_text(str(home));saved_launch(home,on,hermes,job)
    with sqlite3.connect(home/'state.db') as db:db.execute('UPDATE messages SET content=?',(json.dumps(result(HANDLE,711)),))
    waits(WAIT);assert on.get('W1').status=='running'


def test_one_stopped_on_purpose_is_let_go():
    retired=importlib.import_module(work.__package__+'.work_retired')
    db,con=sqlite3.connect(':memory:'),sqlite3.connect(':memory:')
    db.row_factory=con.row_factory=sqlite3.Row
    con.execute('CREATE TABLE steps(ref,session_id,tool_call_id,tool,outcome,started_at,ended_at)')
    con.executemany('INSERT INTO steps VALUES (?,?,?,?,?,?,?)',[('W1','s','c1','terminal','ok',1,3),('W1','s','c2','process_manage','ok',4,5)])
    db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,role,tool_name,tool_call_id,tool_calls,content,timestamp,active DEFAULT 1)')
    add=lambda role,tool,called,calls,content,at:db.execute('INSERT INTO messages(session_id,role,tool_name,tool_call_id,tool_calls,content,timestamp) VALUES (?,?,?,?,?,?,?)',('s',role,tool,called,calls,content,at))
    add('tool','terminal','c1',None,json.dumps(result()),3)
    add('assistant',None,None,json.dumps([dict(id='c2',function=dict(name='process_manage',arguments=json.dumps(dict(action='kill',session_id=ONE))))]),'',4)
    add('tool','process_manage','c2',None,json.dumps(dict(status='killed',session_id=ONE,termination_source='process.kill',completion_reason='killed')),5)
    assert retired.cancellation(db,con,dict(ref='W1',session='s',created=0),ONE,dict(call='c1',started=2),9)==dict(launch=1,kill=3,pid=7)
