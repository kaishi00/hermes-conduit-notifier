"""W66 shape only. No process, broker, or provider calls outside fixtures."""
import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,launch,snapshot,end,call,WORKER,BOT_CHAT,assign


def progress(**kw):
    return call('work_progress',kw,WORKER)


def test_combined_wait(runtime,on,hermes,monkeypatch):
    assign(on,hermes)
    launch(runtime,'proc_34d0c20fb422',174269)
    noticed=[]
    monkeypatch.setattr(work.work_watch,'noticed',lambda *a,**k:noticed.append(1))
    steps=[dict(step=str(i),state=s) for i,s in enumerate(('done','done','done','doing','todo'))]
    args=dict(assignment='waiting',steps=steps,changed='x'*277)
    assert progress(**args)['new_reports']==1
    assert progress(**args)['new_reports']==0
    assert progress(changed=args['changed'],steps=steps)['ok']
    assert len(noticed)==1 and len(on.events('W1',kinds=('changed',)))==1
    assert on.get('W1').progress['steps']==steps
    end(runtime,'[SILENT]',None)
    assert snapshot(on)['state']=='waiting' and not on.outbox_pending() and not runtime.messages[BOT_CHAT]


def test_invalid_or_denied(runtime,on,hermes,monkeypatch):
    assign(on,hermes)
    args=dict(assignment='waiting',changed='not committed')
    for extra in (dict(steps=[{'step':'xx','state':'invalid'}]),dict(found=1),dict(direction_topic='abc'),dict(ready=True),dict(exit_only='bad')):
        assert progress(**args,**extra)['error']=='invalid_progress'
    assert progress(**args)['error']=='assignment_scope'
    assert progress(**args,exit_only=['unknown'])['error']=='assignment_scope'
    on.proposal_add(['W1'],'Owner decision')
    assert progress(assignment='completed',found='refused',steps=[])['error']=='assignment_scope'
    assert not snapshot(on)['intent'] and not on.events('W1',kinds=('found','changed'))
    assert not on.get('W1').progress.get('steps')
    assert len([e for e in on.ledger(kinds=('runtime',)) if e['text']=='progress-invalid-v22'])==5


@pytest.mark.parametrize('intent,expected',[('working','working'),('blocked','blocked'),('needs_input','needs_input'),('completed','completed')])
def test_others(runtime,on,hermes,monkeypatch,intent,expected):
    assign(on,hermes)
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *_:'queued')
    args={'ready':True} if intent=='needs_input' else {}
    assert progress(assignment=intent,steps=[dict(step='Read',state='done')],assumes='a',found='b',**args)['ok']
    if intent!='working':end(runtime,'Owner report',None)
    assert snapshot(on)['state']==expected
    assert len(on.events('W1',kinds=('assumes','found')))==2
    assert bool(on.get('W1').closed_at)==(intent=='completed')
