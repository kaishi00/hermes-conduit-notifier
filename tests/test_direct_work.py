"""The user works with a workstream in its own chat. The coordinator keeps the outcome, never the conversation."""
import json
import sqlite3
import sys
import time
from importlib import import_module

import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,plugin,assign,launch,end,call,snapshot,submitted_to,WORKER,BOT_CHAT
from test_semantic_routes import desk,peer,pairs

intent=import_module(work.__package__+'.work_intent')
routes=import_module(work.__package__+'.work_routes')


def says(on,text,at=None,ref='W1'):
    on.event_add(ref,'user','user',text,source='message:1',at=at or time.time())


def digest(on,history=()):
    return routes.digest(on,BOT_CHAT,list(history),lambda *a:False) or ''


def settle(text,**more):
    return call('work_progress',{'decided':text,**more},WORKER)


def test_a_decision_reaches_the_coordinator_without_the_conversation(runtime,on,home,hermes):
    assign(on,hermes)
    for x in ('What did you find?','I dislike the first one','ok, second design then'):says(on,x)
    assert 'second design then' in digest(on) and 'What did you find' not in digest(on)  # undecided: newest line only
    assert settle('Use the second design',direction_topic='site.design')['ok'] and settle('Use the second design',direction_topic='site.design')['ok']
    note=digest(on)
    assert note.count('Use the second design')==1 and 'user decided in its chat' in note
    assert 'second design then' not in note and 'dislike' not in note
    assert not digest(on,[{'role':'user','api_content':note}])
    assert not runtime.messages[BOT_CHAT]  # nobody was woken (the fixture fails on a wake)
    assert 'Use the second design' in call('work_read',{'ref':'W1'},BOT_CHAT)['goal']


def test_a_decision_needs_the_users_own_words(runtime,on,home,hermes):
    assign(on,hermes)
    assert not settle('The user wants a rewrite')['ok']
    refused=call('work_progress',{'assignment':'working','decided':'The user wants a rewrite','found':'x'},WORKER)
    assert refused['error']=='no_owner_words' and not on.events('W1',kinds=('decided','found'))
    says(on,'rewrite it')
    assert call('work_progress',{'assignment':'working','decided':'Rewrite it'},WORKER)['ok']


def sent(on,text,topic,spoken,seq):
    item=on.outbox_add('W1','send',WORKER,text,own=False);on.outbox_done(item,'accepted')
    on.event_add('W1','sent','coordinator',text,source='outbox:'+item,key='sent:'+item)
    on.set_meta('direction-send:'+item,json.dumps(dict(subject=topic,seq=seq)));on.set_meta('direction-at:'+item,str(spoken))


def test_the_newest_words_win_in_either_chat(runtime,on,home,hermes):
    assign(on,hermes);t=time.time()
    says(on,'use CSV',at=t+20);settle('Export as CSV',direction_topic='export.format')
    # Passed on now, but the user said it before writing here.
    sent(on,'Export as JSON','export.format',t+10,1)
    got=intent.handoff(on,on.get('W1'));assert 'CSV' in got and 'JSON' not in got
    sent(on,'Export as XML','export.format',t+30,2)
    got=intent.handoff(on,on.get('W1'));assert 'XML' in got and 'CSV' not in got
    assert 'XML' in routes.context(on,on.get('W1'))[0]


@pytest.mark.parametrize('case',['own','older','newer','quiet'])
def test_a_follow_up_never_overrides_newer_words(runtime,on,home,hermes,monkeypatch,case):
    assign(on,hermes);t=time.time()
    if case!='quiet':says(on,'Actually, use the second design',at=t)
    asked={'own':'','older':'Use the first design','newer':'Use the third design','quiet':''}[case]
    monkeypatch.setattr(work,'_users_words',lambda *a:asked)
    monkeypatch.setattr(work,'_users_message_at',lambda *a:{'older':t-60,'newer':t+60}.get(case,0.0))
    out=call('work_send',{'ref':'W1','text':'Continue with the original plan'},BOT_CHAT)
    assert out['ok'],out
    told=intent.NEWER.strip() in str(hermes.calls)
    assert told==(case in ('own','older')) and ('second design' in out['note'])==told


@pytest.mark.parametrize('where',['here','elsewhere','away'])
def test_a_result_read_here_is_not_repeated(runtime,on,home,hermes,monkeypatch,where):
    pkg=sys.modules[work.__package__]
    for name in ('_in_home','_conduit_watched','_desktop_watched'):monkeypatch.setattr(pkg,name,getattr(plugin,name),raising=False)
    monkeypatch.setattr(plugin,'get_hermes_home',lambda:home)  # the test Hermes has no per-profile override
    alerts=[];monkeypatch.setattr(routes,'notify_owner',lambda *a:alerts.append(a) or 'accepted')
    assign(on,hermes);says(on,'keep it short');settle('Keep the report short')
    screen=import_module(work.__package__+'.chat_on_screen')
    if where!='away':screen.hold(home,'windows',[WORKER if where=='here' else BOT_CHAT],60)
    body='**Done:** the export works.\n\nLong detail nobody needs twice.'
    end(runtime,body,'completed');rt.recover(on);work.flush_wakes()
    note,=runtime.messages[BOT_CHAT];text=note['content']
    assert on.get('W1').closed_at and on.get('W1').last_result==body
    assert ('Long detail' in text)==(where!='here') and len(alerts)==int(where!='here')
    if where=='here':assert 'Outcome: Done: the export works.' in text and 'Decided there: Keep the report short' in text


def owner_turn(runtime,principal='me',request='typed-1',status='started'):
    with sqlite3.connect(runtime.db) as db:
        cols={x[1] for x in db.execute('PRAGMA table_info(session_admissions)')}
        if 'intent' not in cols:
            db.execute("ALTER TABLE session_admissions ADD COLUMN intent DEFAULT 'queue'");db.execute("ALTER TABLE sessions ADD COLUMN user_id DEFAULT 'me'")
        db.execute("INSERT INTO session_admissions(target_session_id,principal_id,request_id,status,payload_json) VALUES (?,?,?,?,'{\"text\":\"x\"}')",(WORKER,principal,request,status))


@pytest.mark.parametrize('who',['user','job','plugin'])
def test_writing_in_finished_work_opens_it_again(runtime,on,home,hermes,who):
    assign(on,hermes);end(runtime,'First answer.','completed');rt.recover(on);work.flush_wakes()
    assert on.get('W1').closed_at;before=snapshot(on)['id']
    owner_turn(runtime,**{'user':{},'job':{'principal':'automation:x'},'plugin':{'request':'conduit-plugin-1'}}[who])
    says(on,'one more thing');work.turn_started(WORKER)
    assert bool(on.get('W1').closed_at)==(who!='user')
    if who!='user':return
    assert rt.state(on,'W1')=='working' and snapshot(on)['id']!=before
    assert settle('Add a chart too')['ok']
    end(runtime,'Second answer.','completed');rt.recover(on);work.flush_wakes()
    assert ['Second answer.' in x['content'] for x in runtime.messages[BOT_CHAT]]==[False,True] and on.get('W1').closed_at


@pytest.mark.parametrize('case',['clear','job','ask'])
def test_older_work_joins_when_nothing_is_outstanding(runtime,on,home,hermes,case):
    assign(on,hermes)
    with on._db() as con:con.execute("DELETE FROM meta WHERE key='assignment:v1:W1'")
    reg=sys.modules['terminal_backends.process_registry'].process_registry
    from types import SimpleNamespace as NS
    reg._running={'p':NS(parent_session_id=WORKER,exited=False)} if case=='job' else {}
    if case=='ask':assert call('work_ask',{'bot':'Nahida','text':'Timing?'},WORKER)['ok']
    work.turn_started(WORKER)
    assert rt.state(on,'W1')==('working' if case=='clear' else '')
    if case=='clear':
        end(runtime,'Finished.','completed');rt.recover(on);work.flush_wakes()
        assert 'Finished.' in runtime.messages[BOT_CHAT][0]['content']


def test_a_decision_is_weighed_against_other_work(desk):
    says(desk.on,'drop python 3.9');assert settle('Drop Python 3.9 support')['ok']
    routes.batch(desk.on,desk.on.events('W1',kinds=('decided',)),{},1)
    assert pairs(desk.on)['W2'][0]=='INFORM' and pairs(desk.on)['W3'][0]=='IGNORE'
    assert 'The user decided in its chat: Drop Python 3.9' in desk.context('W2')
