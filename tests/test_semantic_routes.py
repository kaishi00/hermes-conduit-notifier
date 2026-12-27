"""One pass over semantic routing: provider answer -> decision -> inbox or wake -> recipient's next context -> sender lookup.
Provider and transport are local fixtures. Nothing here leaves the machine."""
import json
import sys
import time
from contextlib import nullcontext
from importlib import import_module
from types import ModuleType, SimpleNamespace as NS

import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,assign,launch,end,call,WORKER,BOT_CHAT

routes=import_module(work.__package__+'.work_routes')
model=import_module(work.__package__+'.work_decision')
intent=import_module(work.__package__+'.work_intent')
SHA='3158e0779add50282a6fa69e16e4eb2a26a9a623'
FACT=f'Upgraded the shared Python runtime to {SHA} in /opt/shared/toolchains/environments/runtime/lib/python; the old test command no longer starts'


def peer(on,name,goal,**fields):
    with on._db() as con:
        row=dict(con.execute("SELECT * FROM work WHERE ref='W1'").fetchone())
        row.update(ref=name,goal=goal,title='Peer '+name,session_id='session-of-'+name,idempotency_key='key-'+name,progress='{}',**fields)
        con.execute('INSERT INTO work ('+','.join(row)+') values ('+','.join('?' for _ in row)+')',tuple(row.values()))
    w=on.get(name);rt.attach(on,w);return w


def pairs(on):
    return {e['source']:(e['text'],json.loads(e['detail'])) for e in on.events('W1',kinds=('impact_batch',))}


def hermes_models(monkeypatch,create=None,slot_key=None):
    aux=ModuleType('agent.auxiliary_client');aux.asked=[]
    def resolve(provider,model,**kw):
        aux.asked.append((provider,model,kw))
        return NS(api_key='fixture',with_options=lambda **_:NS(chat=NS(completions=NS(create=create)))),model
    aux.resolve_provider_client=resolve
    aux._resolve_task_provider_model=lambda task:(None,None,None,slot_key,None)
    monkeypatch.setitem(sys.modules,'agent.auxiliary_client',aux)
    return aux


def picked(home,**slot):
    (home/'config.yaml').write_text(json.dumps({'auxiliary':{'conduit_work_watch':slot}}))


@pytest.fixture
def desk(runtime,on,home,hermes,monkeypatch):
    """W2 uses the shared runtime without naming any file. W3 has nothing to do with it."""
    assign(on,hermes)
    peer(on,'W2','Run the iOS regression suite and report failures')
    peer(on,'W3','Choose a restaurant for Friday lunch')
    on.set_meta('impact_route','jev')
    monkeypatch.setattr(work.work_watch,'_profile_scope',lambda *_:nullcontext())
    hermes_models(monkeypatch)
    monkeypatch.setattr(work.work_watch,'noticed',lambda *a,**k:None)
    d=NS(on=on,home=home,runtime=runtime,asked=[],sent=[],wakes=[],used=1,say={'iOS':('INFORM',.8)},during=None,reply=None)
    def request(url,key,body=None):
        assert key=='fixture'
        if body is None:return {'usage':{k:{'status':'ok','percent':d.used} for k in ('rolling','weekly','monthly')}}
        d.asked.append(body);cases=json.loads(body['state'])
        if d.during:d.during()
        if d.reply is not None:return d.reply
        answers={}
        for slot,q in body['questions'].items():
            assert q['type']=='choice' and tuple(q['criteria'])==model.ROUTES and slot in q['instructions']
            pick,p=next((v for k,v in d.say.items() if k in cases[slot]['peer_objective']),('IGNORE',.97))
            rest=(1-p)/3
            answers[slot]=dict(type='choice',choice=pick,confidence=p,probabilities={x:p if x==pick else rest for x in model.ROUTES})
        return {'model':'jev-1.16.0','answers':answers,'usage':{'input_tokens':700,'output_tokens':60}}
    monkeypatch.setattr(model,'_request',request)
    monkeypatch.setattr(work.work_broker.Broker,'send',lambda self,sid,text,how,**kw:(d.sent.append((sid,text,how,kw)) or 'steered',sid))
    monkeypatch.setattr(work,'_queue_wake',lambda home,chat,line,*a,**k:d.wakes.append((chat,line)))
    def report(text=FACT,kind='changed'):
        assert call('work_progress',{kind:text},WORKER)['ok']
        new=on.events('W1',kinds=('found','changed'))[-1:]
        routes.batch(on,new,1);routes.batch(on,new,1)  # a re-read never judges or delivers twice
        return new[0]
    d.report=report
    d.context=lambda ref:intent.note(home,'session-of-'+ref,[]) or ''
    return d


def test_shared_runtime_reaches_the_peer_that_uses_it(desk):
    ev=desk.report()
    assert len(desk.asked)==1 and not desk.sent and not desk.wakes
    state=desk.asked[0]['state']
    assert SHA not in state and '/opt/shared' not in state and 'lib/python' in state and 'session-of' not in state and 'W2' not in state
    got=pairs(desk.on)
    assert got['W2'][0]=='INFORM' and got['W2'][1]['p']==.8 and got['W3'][0]=='IGNORE'
    assert SHA not in str(got) and 'Upgraded' not in str(got)
    rows=call('work_read',{'ref':'W1'},WORKER)['events'][-1]['peers']
    assert {x['to']:(x['route'],x.get('received')) for x in rows}=={'W2':('INFORM',False),'W3':('IGNORE',None)}
    assert 'W1: '+FACT in desk.context('W2')
    assert 'Upgraded' not in desk.context('W3')
    rows=call('work_read',{'ref':'W1'},WORKER)['events'][-1]['peers']
    assert [x['received'] for x in rows if x['to']=='W2']==[True]
    assert not desk.wakes and not desk.runtime.messages[BOT_CHAT]


def test_routes(desk):
    # No target name, assumption, keyword or short text is needed for a wake.
    desk.say={'iOS':('WAKE_WORKER',.62)};desk.report('Took the build machine offline for maintenance. '+'Detail. '*40,kind='found')
    assert [(x[0],x[2],x[3]) for x in desk.sent]==[('session-of-W2','add',{'yolo':False})] and not desk.wakes
    assert pairs(desk.on)['W2'][1]['sent']=='steered'
    # A hint to the coordinator is not a hold: raised after the sender declared its wait, the wait still settles.
    launch(desk.runtime,'proc_34d0c20fb422',7);assert call('work_progress',{'assignment':'waiting'},WORKER)['ok']
    desk.say={'iOS':('COORDINATE',.7)};desk.report('Removed the device lab the plan reserved')
    assert len(desk.wakes)==1 and desk.wakes[0][0]==BOT_CHAT and 'Removed the device lab' in desk.wakes[0][1] and len(desk.sent)==1
    assert 'conflict' not in (intent.note(desk.home,WORKER,[]) or '')
    end(desk.runtime,'[SILENT]',None)
    assert rt.state(desk.on,'W1')=='waiting'


def test_a_fact_sent_into_a_peers_chat_is_kept_as_sent(desk):
    """The ledger drops it after two weeks; its row in that chat stays, and a memory provider would take it for the user's (#1957)."""
    memory=import_module(work.__package__+'.room_memory')
    desk.say={'iOS':('WAKE_WORKER',.9)};desk.report('Took the build machine offline',kind='found')
    (chat,text,*_),=desk.sent
    kept,=desk.on.outbox_rows('W2','peer');assert (kept['target'],kept['text'],kept['outcome'])==(chat,text,'accepted')
    assert not desk.on.outbox_pending()  # nothing for a restart to send again
    with desk.on._db() as con:con.execute('DELETE FROM events')
    manager=NS(**{memory.HOME:str(desk.home),memory.SESSION:(chat,)})
    assert text in memory._sent_here(manager).worker
    # It's data, not direction: what W2 said about waiting or being done still stands.
    with desk.on._db() as con:
        w=desk.on.get('W2');before=rt.frontier(con,w)
    desk.on.outbox_add('W2','peer',chat,text+' Again.')
    with desk.on._db() as con:assert rt.frontier(con,w)==before
    desk.on.outbox_add('W2','send',chat,'Stop.')
    with desk.on._db() as con:assert rt.frontier(con,w)!=before
    # One that only waits for the peer's next turn was never a message there.
    desk.say={'iOS':('INFORM',.9)};desk.report('Moved the device lab');assert len(desk.on.outbox_rows('W2','peer'))==2


def test_the_work_panel_shows_what_was_passed_on(desk):
    items=lambda:work.app_list(desk.home)['coordination']['items']
    ev=desk.report()
    item,=items()  # the one it ignored isn't listed
    assert (item['kind'],item['from'],item['ref'],item['by'],item['state'],item['text'])==('passed','W1','W2','model','waiting',FACT)
    assert item['title'] and item['from_title'] and item['why']==[]
    desk.context('W2')
    assert items()[0]['state']=='delivered'
    desk.say={'iOS':('WAKE_WORKER',.9)};desk.report('Took the build machine offline',kind='found')
    assert (items()[0]['state'],items()[0]['by'])==('delivered','model')
    desk.say={'iOS':('COORDINATE',.9)};desk.report('Removed the device lab the plan reserved')
    flag=items()[0]
    assert (flag['kind'],flag['ref'],flag['with'],flag['text'])==('flag','W1',['W2'],'Removed the device lab the plan reserved')
    # One a workstream passed on itself, where nothing says yet whether it was read.
    assert call('work_progress',{'inform':{'ref':'W2','fact':'The lab moves on Friday'}},WORKER)['ok']
    own=items()[0]
    assert (own['kind'],own['by'],own['state'],own['why'],own['text'])==('passed','worker','',[],'The lab moves on Friday')
    assert json.dumps(items())


@pytest.mark.parametrize('pick',['WAKE_WORKER','COORDINATE','IGNORE'])
def test_uncertain_is_a_quiet_note(desk,pick):
    desk.say={'iOS':(pick,.41)};desk.report()
    route,facts=pairs(desk.on)['W2']
    assert (route,facts['said'],facts['why'],facts['sent'])==('INFORM',pick,'uncertain','inbox')
    assert FACT in desk.context('W2') and not desk.sent and not desk.wakes


@pytest.mark.parametrize('mode,why,asked',[('down','provider-unavailable',1),('garbled','provider-malformed',1),('other-model','provider-malformed',1),
                                           ('spent','plan-used-up',0),('budget','read-budget',0),('private','',0),('off','',0)])
def test_nothing_judged(desk,monkeypatch,mode,why,asked):
    if mode=='down':monkeypatch.setattr(model,'_request',lambda u,k,body=None,ask=model._request:ask(u,k) if body is None else desk.asked.append(1))
    if mode=='garbled':desk.reply={'model':'jev-1.16','answers':{'p0':{'type':'choice','choice':'EVERYONE'},'p1':None}}
    if mode=='other-model':desk.reply={'model':'someone-else','answers':{'p0':{'type':'choice','choice':'WAKE_WORKER'}}}
    if mode=='spent':desk.used=95
    if mode=='budget':monkeypatch.setattr(type(desk.on),'reserve_watch_read',lambda *a:None)
    if mode=='off':desk.on.set_meta('impact_route','off')
    desk.report('The password is hunter2, runtime changed' if mode=='private' else FACT)
    assert len(desk.asked)==asked and not desk.sent and not desk.wakes and not desk.on.events('W2',kinds=('inform',))
    got=pairs(desk.on)
    assert {x[1]['why'] for x in got.values()}==({why} if why else set())


def test_helper_takes_the_same_routes(desk,monkeypatch):
    desk.on.set_meta('impact_route','on');picked(desk.home,provider='local',model='test')
    def create(**kw):
        cases=json.loads(kw['messages'][1]['content'])
        return NS(usage=None,choices=[NS(message=NS(content='```json\n'+json.dumps({k:'WAKE_WORKER' if 'iOS' in v['peer_objective'] else 'IGNORE' for k,v in cases.items()})+'\n```'))])
    hermes_models(monkeypatch,create)
    desk.report()
    got=pairs(desk.on)
    assert got['W2'][0]=='WAKE_WORKER' and 'p' not in got['W2'][1] and got['W3'][0]=='IGNORE' and len(desk.sent)==1 and not desk.asked


def test_jev_from_the_picker_and_the_old_setting_ask_the_same(desk):
    old=model.pick(desk.home,'jev')
    picked(desk.home,provider='opencode-go',model='jev-1.14')
    new=model.pick(desk.home)
    assert (old.role,old.model,new.role,new.model)==('systemone','jev-1.16','systemone','jev-1.14') and old.url==new.url
    assert new.url.startswith('https://opencode.ai/') and new.key=='fixture'


def test_openai_shape_by_hand(desk,monkeypatch):
    """OpenAI names each question in a list, and may refuse one. The key goes to that endpoint only."""
    desk.on.set_meta('impact_route','on')
    picked(desk.home,provider='custom',model='gpt-6-luna',base_url='https://api.openai.com/v1/decisions')
    hermes_models(monkeypatch,slot_key='sk-hand');seen=[]
    def request(url,key,body=None):
        seen.append((url,key,body));cases=json.loads(body['input'])
        def answer(q):
            assert q['type']=='choice' and [c['value'] for c in q['choices']]==list(model.ROUTES) and all(c['description'] for c in q['choices'])
            if 'iOS' not in cases[q['name']]['peer_objective']:return {'type':'refusal','name':q['name']}
            return {'type':'choice','name':q['name'],'choice':'INFORM','probabilities':[{'value':'INFORM','probability':.9},{'value':'IGNORE','probability':.1}]}
        return {'model':'gpt-6-luna-2026-11-01','answers':[answer(q) for q in body['questions']]}
    monkeypatch.setattr(model,'_request',request)
    desk.report()
    assert [(u,k) for u,k,_ in seen]==[('https://api.openai.com/v1/decisions','sk-hand')] and 'criteria' not in json.dumps(seen[0][2])
    got=pairs(desk.on)
    assert got['W2'][0]=='INFORM' and got['W2'][1]['p']==.9
    assert got['W3'][0]=='suppressed' and got['W3'][1]['why']=='provider-malformed'


@pytest.mark.parametrize('url,shape',[('https://api.typesafe.ai/v1/systemone','systemone'),('https://api.openai.com/v1/decisions/','decisions'),
                                      ('https://openrouter.ai/api/alpha/decisions','systemone'),('http://192.168.1.9:8000/v1/chat/completions','chat'),
                                      ('http://localhost:11434/v1','chat')])
def test_the_endpoint_says_the_shape(url,shape):
    assert model.shape(url)==shape and model._allowed(url)


@pytest.mark.parametrize('slot,why',[(dict(provider='custom',model='m',base_url='http://api.example.com/v1/decisions'),'endpoint-not-allowed'),
                                     (dict(provider='custom',model='m',base_url='https://me:pw@api.example.com/v1/decisions'),'endpoint-not-allowed'),
                                     (dict(provider='custom',model='m',base_url='http://169.254.169.254/v1/decisions'),'endpoint-not-allowed'),
                                     (dict(provider='custom',model='m',base_url='file:///etc/passwd'),'endpoint-not-allowed')])
def test_nothing_usable_is_said_and_never_falls_back(desk,slot,why):
    """Not to the bot's own model, and not to Jev."""
    desk.on.set_meta('impact_route','on');picked(desk.home,**slot)
    assert model.trial(desk.home)=={'works':False,'why':why,'format':'','model':''}
    desk.report()
    assert {x[1]['why'] for x in pairs(desk.on).values()}=={why} and not desk.asked


@pytest.mark.parametrize('slot',[{},dict(provider='auto',model=''),dict(provider='main',model='x')])
def test_with_nothing_picked_the_helper_hermes_chooses_reads_along(desk,monkeypatch,slot):
    """What Automatic did before there was a choice: on without being turned on, and in the same hourly budget."""
    desk.on.set_meta('impact_route','');picked(desk.home,**slot);reads=[]
    class Llm:
        say='INFORM'
        def complete_structured(self,**kw):
            reads.append(kw);cases=json.loads(kw['input'][0]['text'])
            return NS(parsed={k:self.say if 'iOS' in v['peer_objective'] else 'IGNORE' for k,v in cases.items()},usage=NS(input_tokens=5,output_tokens=1,total_tokens=6))
    monkeypatch.setattr(work.work_watch,'_ctx',NS(llm=Llm()));monkeypatch.setattr(work.work_watch,'_task',True)
    shown=work.app_settings(desk.home)
    assert shown['impact_route']=='on' and shown['decision_model']=={'provider':'','model':'','endpoint':'','format':'','has_key':False,'automatic':True}
    desk.report()
    assert len(reads)==1 and not desk.asked and reads[0]['task']==model.TASK
    assert sorted(x[0] for x in pairs(desk.on).values())==['IGNORE','INFORM'] and FACT in desk.context('W2')
    assert model.trial(desk.home)=={'works':True,'why':'','format':'helper','model':''}
    Llm.say='nonsense';desk.report('Took the build machine offline',kind='found')
    assert 'provider-malformed' in {x[1].get('why') for x in pairs(desk.on).values()}
    # Off stays off, and Coordination on anything but Automatic reads nothing.
    n=len(reads);work.app_set_settings(desk.home,{'impact_route':'off'});desk.report('Moved the lab');assert len(reads)==n
    desk.on.set_meta('impact_route','');desk.on.set_coordination('ask');desk.report('Moved it again');assert len(reads)==n


def test_a_model_hermes_answers_through_its_own_wrapper_tests_and_routes(desk,monkeypatch):
    """A ChatGPT plan's client has create() alone and counts its tokens in a plain object (#2051); upstream/test_decision_model.py asks the real ones."""
    desk.on.set_meta('impact_route','on');picked(desk.home,provider='openai-codex',model='gpt-6.2-sol');seen=[]
    def create(**kw):
        seen.append(kw);cases=json.loads(kw['messages'][-1]['content'])
        said={k:'INFORM' if 'iOS' in v['peer_objective'] else 'IGNORE' for k,v in cases.items()}
        return NS(choices=[NS(message=NS(content=json.dumps(said)))],usage=NS(prompt_tokens=70,completion_tokens=6,prompt_tokens_details=NS(cached_tokens=0)))
    wrapper=NS(api_key='fixture',chat=NS(completions=NS(create=create)))
    monkeypatch.setattr(sys.modules['agent.auxiliary_client'],'resolve_provider_client',lambda provider,model,**kw:(wrapper,model))
    assert model.trial(desk.home)=={'works':True,'why':'','format':'chat','model':'gpt-6.2-sol'}
    desk.report()
    assert {k:v[0] for k,v in pairs(desk.on).items()}=={'W2':'INFORM','W3':'IGNORE'} and FACT in desk.context('W2')
    assert len(seen)==2 and all(kw['timeout']==20 for kw in seen) and not desk.asked
    call_,=[json.loads(e['detail']) for e in desk.on.events('',kinds=('meter',)) if e['text']=='call']
    assert (call_['provider'],call_['input'],call_['output'])==('openai-codex',70,6)


@pytest.mark.parametrize('name,base,why',[('APITimeoutError',ConnectionError,'timed-out'),('TimeoutError',TimeoutError,'timed-out'),('APIConnectionError',ConnectionError,'not-reached')])
def test_the_test_says_a_slow_model_was_slow(desk,monkeypatch,name,base,why):
    """The provider SDKs raise a timeout of their own, which isn't Python's."""
    desk.on.set_meta('impact_route','on');picked(desk.home,provider='openai-codex',model='gpt-6.2-sol')
    def create(**kw):raise type(name,(base,),{})('slow')
    hermes_models(monkeypatch,create=create)
    assert model.trial(desk.home)['why']==why


def test_trial_sends_only_the_made_up_question(desk,monkeypatch):
    picked(desk.home,provider='opencode-go',model='jev-1.16')
    said=dict(type='choice',choice='WAKE_WORKER',probabilities={'WAKE_WORKER':.9})
    desk.reply={'model':'jev-1.16','answers':{'p0':said}}
    assert model.trial(desk.home)=={'works':True,'why':'','format':'systemone','model':'jev-1.16'}
    assert json.loads(desk.asked[0]['state'])==model.SAMPLE
    desk.reply={'hello':'world'}
    assert model.trial(desk.home)['why']=='answer-not-understood'
    def broken(*a,**k):raise RuntimeError('401 for key fixture')
    monkeypatch.setattr(model,'_request',broken)
    assert 'fixture' not in json.dumps(model.trial(desk.home)) and model.trial(desk.home)['why']=='not-reached'


def test_the_apps_see_that_a_key_is_kept_never_the_key(desk):
    assert work.app_settings(desk.home)['decision_model']['model']=='jev-1.16'  # kept from before it could be picked
    desk.on.set_meta('impact_route','on')
    picked(desk.home,provider='custom',model='m',base_url='https://api.openai.com/v1/decisions',api_key='sk-hand')
    shown=work.app_settings(desk.home)
    assert shown['decision_model']=={'provider':'custom','model':'m','endpoint':'https://api.openai.com/v1/decisions','format':'decisions','has_key':True,'automatic':False}
    assert 'sk-hand' not in json.dumps(shown)
    picked(desk.home,provider='opencode-go',model='jev-1.14')
    assert work.app_settings(desk.home)['decision_model']=={'provider':'opencode-go','model':'jev-1.14','endpoint':'','format':'systemone','has_key':False,'automatic':False}


def test_an_alias_may_be_answered_by_its_own_release_only():
    same=model._same_model
    assert same('jev-1.16','jev-1.16.2') and same('typesafe/jev-1.16','jev-1.16') and same('gpt-6-luna','gpt-6-luna-2026-11-01') and same('m',None)
    assert not same('jev-1.1','jev-1.16') and not same('jev-1.16','someone-else')


def park(on,ref,reason='job-receipt-missing',seen=False):
    with on._db() as con:
        a=rt.get(con,ref);a['jobs']['proc_34d0c20fb422']=dict(identity='x',started=1,tries=0,next=0,seen=seen)
        rt.save(con,a,'blocked',reason)
    on.update(ref,status='waiting')


@pytest.mark.parametrize('case',['parked','no-slot','worker-blocker','no-wait-left','stopped','closed','kept-out','held','approval'])
def test_recipients(desk,monkeypatch,case):
    on=desk.on;desk.say={'iOS':('WAKE_WORKER',.9)}
    if case in ('parked','no-slot'):park(on,'W2')
    if case=='no-slot':on.set_max_running(1)
    if case=='worker-blocker':park(on,'W2','worker-blocker')
    if case=='no-wait-left':park(on,'W2',seen=True)
    if case=='stopped':rt.stop(on,'W2');on.update('W2',status='stopped')
    if case=='closed':on.update('W2',closed_at=time.time())
    if case=='kept-out':on.update('W2',left_alone_at=time.time())
    if case=='held':on.proposal_add(['W2'],'Approve?')
    if case=='approval':on.update('W2',status='needs_you');routes.live_input(desk.home,on.get('W2'),True)
    before=on.get('W2').status;desk.report()
    assert len(desk.sent)==int(case=='parked') and not desk.wakes
    assert len(on.events('W2',kinds=('inform',)))==int(case in ('parked','no-slot'))
    if case=='parked':assert on.get('W2').status=='running'
    else:assert on.get('W2').status==before
    if case=='no-slot':assert pairs(on)['W2'][1]['why']=='no-slot' and FACT in desk.context('W2')


@pytest.mark.parametrize('case',['busy','redirected','stopped','finished','sender-stopped'])
def test_changes_while_asking(desk,case):
    on=desk.on;desk.say={'iOS':('WAKE_WORKER',.9)}
    def during():
        if case=='busy':on.update('W2',progress={'steps':[{'step':'x','state':'doing'}]});on.update('W2',last_result='more')
        if case=='redirected':on.event_add('W2','assumes','worker','The suite now runs elsewhere')
        if case=='stopped':rt.stop(on,'W2');on.update('W2',status='stopped')
        if case=='sender-stopped':rt.stop(on,'W1');on.update('W1',status='stopped')
        if case=='finished':
            with on._db() as con:
                a=rt.get(con,'W1');a['item']='result-x';rt.save(con,a,'completed','result-pending')
            on.update('W1',status='done',closed_at=time.time())
    desk.during=during;desk.report()
    route,facts=pairs(on)['W2']
    assert (route,facts.get('why'))=={'busy':('WAKE_WORKER',None),'finished':('WAKE_WORKER',None),'redirected':('INFORM','peer-direction-changed'),
        'stopped':('suppressed','stopped-or-changed'),'sender-stopped':('suppressed','stopped-or-changed')}[case]
    assert len(desk.sent)==int(route=='WAKE_WORKER')


def test_unconfirmed_wake_stays_in_the_inbox_and_senders_are_limited(desk,monkeypatch):
    def refuse(*a,**k):raise work.work_broker.BrokerError('busy elsewhere')
    monkeypatch.setattr(work.work_broker.Broker,'send',refuse)
    desk.say={'iOS':('WAKE_WORKER',.9)}
    for i in range(work.ASK_PAIR_PER_HOUR+1):desk.report(f'Runtime step {i}')
    why=[json.loads(e['detail'])['why'] for e in desk.on.events('W1',kinds=('impact_batch',)) if e['source']=='W2']
    assert why==['wake-unconfirmed']*work.ASK_PAIR_PER_HOUR+['rate-limit'] and not desk.wakes
