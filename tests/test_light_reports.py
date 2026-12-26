"""Telling the coordinator something never costs a worker a step of its own."""
import time

import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,assign,launch,end,call,snapshot,admit,submitted_to,WORKER,BOT_CHAT

JOB='proc_34d0c20fb422'


def why(on):
    return [e['text'] for e in on.events('W1',kinds=('runtime',),limit=60)]


@pytest.mark.parametrize('case',['job','ask'])
def test_a_silent_end_is_the_wait(runtime,on,home,hermes,monkeypatch,case):
    assign(on,hermes)
    if case=='job':launch(runtime,JOB,7)
    else:assert call('work_ask',{'bot':'Nahida','text':'Timing?'},WORKER)['ok']
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:'queued' if sid!=BOT_CHAT else pytest.fail('coordinator woken'))
    end(runtime,'[SILENT]',None)
    assert rt.state(on,'W1')=='waiting' and 'wait-inferred-v25' in why(on)
    assert not runtime.messages[BOT_CHAT]


@pytest.mark.parametrize('case',['nothing','settled','unverified','user-wrote','words','failed','said-blocked'])
def test_everything_else_is_still_checked(runtime,on,home,hermes,monkeypatch,case):
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *a:'queued')
    assign(on,hermes)
    if case!='nothing':job=launch(runtime,JOB,7)
    if case=='settled':admit(runtime,job)
    if case=='unverified':runtime.jobs[JOB].notify_on_complete=False;launch(runtime,'proc_0f2b8f0dc1aa',8).pid=9;runtime.jobs.clear()
    if case=='user-wrote':on.event_add('W1','user','user','Are you there?')
    end(runtime,'It is running.' if case=='words' else '[SILENT]','blocked' if case=='said-blocked' else None,failed=case=='failed')
    # Words beside a running job leave it waiting on that job, and its bot is told them (test_capacity_and_waits).
    assert (rt.state(on,'W1')=='waiting')==(case=='words') or case=='settled'
    if case not in ('settled',):assert 'wait-inferred-v25' not in why(on)


def test_the_instructions_agree():
    schema=work.SCHEMAS['work_progress']['description']
    assert 'Never make this call by itself' in schema and 'never spend a step' in rt.BRIEF
    assert 'when you learn it' not in work.work_coord.WORKER_BRIEF
