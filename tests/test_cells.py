"""Each call inside a code cell is a step of its own: none is mistaken for another of the same tool."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from importlib import import_module
from threading import Barrier, Event
import pytest
from test_assignment_runtime import runtime, home, on, bots, hermes, assign, work, rt, WORKER

cells=import_module(work.__package__+'.work_cells')


def cell(on,call,run,task='task'):
    ids=dict(session_id=WORKER,turn_id='turn',task_id=task,tool_call_id=call,tool_name='execute_code')
    work.step_started(WORKER,'execute_code',{},turn_id='turn',tool_call_id=call)
    def invoke():
        run()
        return dict(status='success')
    cells.observe(ids,invoke)
    work.step_ended(WORKER,'execute_code',tool_call_id=call,status='ok')


def child(fn,path='/a',name='read_file',task='task'):
    return cells.observe(dict(session_id=WORKER,turn_id='turn',task_id=task,tool_call_id='',
                              tool_name=name,args=dict(path=path)),fn)


def ok():return dict(content='line',total_lines=1)


def inside(on):return [(x['tool'],x['outcome'],bool(x['ended_at'])) for x in on.steps('W1') if x['tool_call_id'].startswith('cell-child:')]


def test_two_at_once_each_keep_their_own_outcome(runtime,home,on,hermes):
    assign(on,hermes)
    both=Barrier(2,timeout=4);second=Event();seen=[]
    def first():
        seen.append('first');both.wait();assert second.wait(4);return dict(error='missing')
    def later():
        seen.append('other');both.wait();return ok()
    def run():
        with ThreadPoolExecutor(2) as pool:
            one=pool.submit(copy_context().run,child,first)
            two=pool.submit(copy_context().run,child,later,'/b')
            assert two.result()==ok();second.set();assert one.result()['error']
    cell(on,'outer',run)
    assert sorted(seen)==['first','other']
    assert sorted(inside(on))==[('read_file','error',True),('read_file','ok',True)]


@pytest.mark.parametrize('answer,said',[(dict(exit_code=1),'error'),(dict(exit_code=0),'ok'),('{"success": false}','error'),(dict(timed_out=True),'unknown'),
                                        (dict(status='denied'),'unknown'),('not JSON','unknown'),(None,'unknown')])
def test_a_step_ends_as_its_own_answer_says(runtime,home,on,hermes,answer,said):
    assign(on,hermes)
    cell(on,'outer',lambda:child(lambda:answer,name='terminal'))
    assert inside(on)==[('terminal',said,True)]


def test_one_that_raised_stays_open_and_isnt_run_again(runtime,home,on,hermes):
    assign(on,hermes);ran=[]
    def broken():
        ran.append(1);raise RuntimeError('lost')
    def run():
        with pytest.raises(RuntimeError):child(broken)
    cell(on,'outer',run)
    assert ran==[1] and inside(on)==[('read_file','',False)]


def test_another_tasks_call_and_one_after_the_cell_run_without_a_step(runtime,home,on,hermes):
    assign(on,hermes);kept=[]
    def run():
        child(ok,task='other');kept.append(copy_context())
    cell(on,'outer',run)
    assert kept[0].run(child,ok)==ok()
    assert not inside(on)


def test_a_record_that_cant_be_kept_never_stops_the_work(runtime,home,on,hermes,monkeypatch):
    assign(on,hermes);got=[]
    def broken(*_):raise OSError('database is locked')
    monkeypatch.setattr(cells,'_begin',broken)
    cell(on,'outer',lambda:got.append(child(ok)))
    assert got==[ok()]


def test_duplicate_outer_post(runtime,home,on,hermes,monkeypatch):
    assign(on,hermes)
    for call in ('one','two'):work.step_started(WORKER,'execute_code',{},tool_call_id=call)
    for _ in range(2):work.step_ended(WORKER,'execute_code',tool_call_id='one',status='ok')
    assert [x['tool_call_id'] for x in on.steps('W1',open_only=True)]==['two']
