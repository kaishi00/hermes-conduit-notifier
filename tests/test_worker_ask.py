import json
import sqlite3
from types import SimpleNamespace

import pytest
from test_work import (work, home, on, hermes, bots, plugin, call, start, WORKER, BOT_CHAT, NAHIDA_CHAT,
                       as_bot, store_mod, submitted_to)


@pytest.fixture
def worker(bots,on,home,hermes,monkeypatch):
    import sys
    monkeypatch.setattr(sys.modules[work.__package__], '_guest_sandbox', lambda *a,**kw:plugin._guest_sandbox(*a,**kw), raising=False)
    for name in ('passive-v1','worker-ask-v1'):
        (home/'conduit'/name).write_text(str(home))
    monkeypatch.setattr(work,'_ambient_home',lambda:home)
    monkeypatch.setattr(work,'_pinned_home',home)
    monkeypatch.setattr(work,'_is_child',lambda s:False)
    monkeypatch.setattr(work,'start_recovery',lambda *a:None)
    tools={}
    work.register(SimpleNamespace(register_tool=lambda **t:tools.update({t['name']:t})),is_child=lambda s:False)
    assert tools['work_ask']['check_fn']()
    assert 'task-scoped' in tools['work_ask']['schema']['description']
    assert "workstream can't ask" not in tools['work_start']['schema']['description']
    assert start()['ok']
    assert 'task-scoped' in hermes.named('prompt.submit')[0][1]['text']
    with sqlite3.connect(home/'state.db') as db:
        db.execute('CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY,source TEXT)')
        db.executemany('INSERT INTO sessions(id,source) VALUES (?,?)',[(sid,'local') for sid in (WORKER,BOT_CHAT)])
    work.turn_started(WORKER)
    hermes.calls.clear()
    def ask(**kwargs):
        return json.loads(tools['work_ask']['handler'](dict({'bot':'Nahida','text':'Check timing.'},**kwargs),session_id=WORKER))
    return ask


def test_worker_tool_and_reply(worker,home,bots,on,hermes,monkeypatch):
    monkeypatch.setattr(work,'_users_words',lambda *a:pytest.fail('automatic forwarding'))
    monkeypatch.setattr(work,'_request_user_words',lambda *a:pytest.fail('automatic request forwarding'))
    w=on.get('W1')
    assert work.work_worker_ask.allowed(home,WORKER,w,BOT_CHAT), (w,work._session_source(home,WORKER),work.work_broker.profile_of(home),work._bot_chat_of(home))
    res=worker()
    assert res['ok'],res
    work.flush_wakes()
    out=on.get('A1');incoming=store_mod.Store(bots['nahida']).get('A1')
    assert out.requested_by=={'by':'worker','work':'W1'} and out.reply_to=={'to':'work','ref':'W1'}
    assert out.ask_id == incoming.ask_id and 'user_words' not in incoming.requested_by
    assert len(submitted_to(hermes,NAHIDA_CHAT))==1 and not submitted_to(hermes,BOT_CHAT)
    assert 'Worker data only' in submitted_to(hermes,NAHIDA_CHAT)[0]['text']
    assert any(x['ref']=='A1' and x['requested_by_work']=='W1' for x in call('work_list')['work'])
    hermes.calls.clear();as_bot(monkeypatch,bots,'nahida')
    assert call('work_reply',{'ref':'A1','open':True,'routine':True},session_id=NAHIDA_CHAT)['ok']
    work.flush_wakes();assert not hermes.named('prompt.submit')
    assert call('work_reply',{'ref':'A1','text':'11 seconds'},session_id=NAHIDA_CHAT)['ok']
    assert not call('work_reply',{'ref':'A1','text':'duplicate'},session_id=NAHIDA_CHAT)['ok']
    work.flush_wakes()
    (_,params,_),=hermes.named('session.steer')
    assert params['session_id']=='rt-'+WORKER and '11 seconds' in params['text']
    assert not submitted_to(hermes,BOT_CHAT) and on.get('A1').status=='done'


def test_blocker_reaches_coordinator(worker,bots,hermes,monkeypatch):
    assert worker()['ok'];work.flush_wakes();hermes.calls.clear()
    as_bot(monkeypatch,bots,'nahida')
    assert call('work_reply',{'ref':'A1','open':True,'text':'Need user approval'},session_id=NAHIDA_CHAT)['ok']
    work.flush_wakes()
    assert 'Need user approval' in submitted_to(hermes,BOT_CHAT)[0]['text']


@pytest.mark.parametrize('case',['guest','room','child','linked','shared','call','coordinator','stale','off','target_off','self','loop','depth','cap','for','request','about','entry','user_words','session_id','ask','private','stopped','peer','unknown'])
def test_denials(case,worker,home,bots,on,monkeypatch,hermes):
    extra={}
    if case=='guest':monkeypatch.setattr(plugin,'_guest_sandbox',lambda *a,**kw:object())
    elif case=='room':monkeypatch.setattr(work.room_work,'room_of',lambda *a:object())
    elif case=='child':monkeypatch.setattr(work,'_is_child',lambda s:True)
    elif case=='linked':on.update('W1',reply_to={'to':'room'})
    elif case=='shared':monkeypatch.setattr(work,'_session_source',lambda *a:'telegram')
    elif case=='call':on.update('W1',requested_by={'by':'call','via':'phone'});monkeypatch.setattr(work,'_call_request',lambda *a:{'ok':False,'error':'coordinator_only'})
    elif case=='coordinator':monkeypatch.setattr(work,'_bot_chat_of',lambda h:'other')
    elif case=='stale':on.update('W1',closed_at=1)
    elif case=='off':(home/'conduit'/'worker-ask-v1').write_text('off')
    elif case=='target_off':store_mod.Store(bots['nahida']).set_policy('off')
    elif case=='self':extra={'bot':'Furina'}
    elif case in ('loop','depth'):
        on.add('ask_in',title='earlier',status='running',requested_by={'chain':['nahida'] if case=='loop' else ['zhongli','raiden']})
    elif case=='cap':monkeypatch.setattr(work,'ASK_PAIR_PER_HOUR',0)
    elif case=='stopped':on.update('W1',status='interrupted')
    elif case=='private':on.update('W1',left_alone_at=1)
    elif case=='peer':on.update('W1',requested_by={'by':'user','via':BOT_CHAT,'ask':'A2'})
    elif case=='unknown':monkeypatch.setattr(work,'_session_source',lambda *a:'')
    else:extra={case:'W2'}
    assert not worker(**extra)['ok']
    assert not on.asks_since('ask_out',0) and not store_mod.Store(bots['nahida']).asks_since('ask_in',0)
    assert not hermes.named('prompt.submit')
