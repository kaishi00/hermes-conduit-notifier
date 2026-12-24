from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,launch,snapshot,end,call,WORKER,BOT_CHAT
from test_work import start
from importlib import import_module
import pytest,json
routes=import_module(work.__package__+'.work_routes')


def begin():
    assert start('Research','Compare two recommendations.')['ok']
    work.turn_started(WORKER)


def test_report(runtime,on,home,hermes,monkeypatch):
    begin()
    assert call('work_progress',{'assignment':'working','steps':[{'step':'Evaluate','state':'done'}]},WORKER)['ok']
    text='Recommendation A, based on the comparison.'
    end(runtime,text,'completed'); rt.recover(on); work.flush_wakes()
    assert on.get('W1').closed_at and snapshot(on)['state']=='completed'
    assert len(runtime.messages[BOT_CHAT])==1 and text in runtime.messages[BOT_CHAT][0]['content']
    work.turn_started(WORKER)
    assert on.get('W1').closed_at
    assert not call('work_progress',{'assignment':'completed'},WORKER)['ok']


@pytest.mark.parametrize('mode',['unmarked','review','input','hold','internal','openstep','late'])
def test_boundaries(runtime,on,home,hermes,monkeypatch,mode):
    begin()
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *_:'queued')
    if mode=='review':assert call('work_progress',dict(ready=True),WORKER)['ok']
    if mode=='hold':
        on.proposal_add(['W1'],'Approve?')
        assert not call('work_progress',dict(assignment='completed'),WORKER)['ok']
    if mode=='openstep':work.step_started(WORKER,'terminal',{},tool_call_id='unknown')
    if mode=='late':
        assert call('work_progress',dict(assignment='completed'),WORKER)['ok']
        on.event_add('W1','user','user','Stop here')
    intent={'review':None,'input':'needs_input','internal':'blocked','openstep':'completed'}.get(mode)
    end(runtime,'Everything looks done.',intent)
    assert not on.get('W1').closed_at and not runtime.messages[BOT_CHAT]
    if mode in ('input','review','hold'):
        assert snapshot(on)['state']=='needs_input' and on.get('W1').status=='ready'
    else:
        assert snapshot(on)['state']=='blocked' and not work.waits_on_user(on.get('W1'))


def test_routes(runtime,on,home,hermes,monkeypatch):
    begin()
    assert work.app_settings(home)['impact_route']=='on'  # until it's turned off
    assert work.app_set_settings(home,{'impact_route':'on'})['impact_route']=='on'
    assert not work.app_set_settings(home,{'impact_route':'bad'})['ok']
    assert not call('work_progress',dict(inform={'ref':'W1','fact':'self'}),WORKER)['ok']
    assert not call('work_progress',dict(inform={'ref':'W2','fact':'unknown'}),WORKER)['ok']
    assert call('work_progress',dict(found='A new source'),WORKER)['ok']
    first=routes.digest(on,BOT_CHAT,[],lambda *args:False)
    assert 'A new source' in first
    assert not routes.digest(on,BOT_CHAT,[{'role':'user','api_content':first}],lambda *args:False)
    routes.usage(on,'worker','test',dict(prompt_tokens=12,cached_tokens=5,completion_tokens=1))
    assert json.loads(on.ledger(kinds=('meter',))[-1]['detail'])['fresh']==7


def test_question(runtime,on,home,hermes,monkeypatch):
    begin()
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *_:pytest.fail('redundant wake'))
    work.needs_you(WORKER,'Which one?',question=True)
    assert snapshot(on)['state']=='needs_input'
    work.wait_pushed(WORKER);work.flush_wakes()
    work.answered(WORKER)
    assert snapshot(on)['state']=='working' and on.get('W1').status=='running'

def test_inform_and_routes(runtime,on,home,hermes,monkeypatch):
    from dataclasses import replace
    model=import_module(work.__package__+'.work_decision')
    begin()
    w=on.get('W1')
    with on._db() as con:
        row=dict(con.execute('SELECT * FROM work WHERE ref=?',(w.ref,)).fetchone());row.update(ref='W2',session_id='peer-owner',idempotency_key='peer-key')
        con.execute('INSERT INTO work ('+','.join(row)+') values ('+','.join('?' for _ in row)+')',tuple(row.values()))
    target=on.get('W2');rt.attach(on,target)
    info=dict(inform=dict(ref='W2',fact='src/one.py interface change'))
    assert call('work_progress',info,WORKER)['route']=='INFORM'
    assert call('work_progress',info,WORKER)['duplicate']
    assert len(on.events('W2',kinds=('inform',)))==1
    assert not call('work_progress',dict(inform=dict(info['inform'],urgent=True)),WORKER)['ok']
    on.event_add('W2','assumes','worker','src/one.py artifact')
    on.event_add('W1','changed','worker','src/one.py implementation PRIVATE')
    workset={'W1':w,'W2':target};fresh=on.events('W1',kinds=('changed',))
    calls=[]
    on.set_meta('impact_route','helper')
    monkeypatch.setattr(model,'choose',lambda store:('helper','local','local',None))
    monkeypatch.setattr(model,'classify',lambda home,route,facts:(calls.append(facts) or {'p0':('INFORM',.9,.8)}, {}))
    routes.batch(on,fresh,workset,1);routes.batch(on,fresh,workset,1)
    assert len(calls)==1 and 'PRIVATE' in str(calls)
    assert 'PRIVATE' in on.events('W2',kinds=('inform',))[-1]['text']
    assert not runtime.messages[BOT_CHAT]
