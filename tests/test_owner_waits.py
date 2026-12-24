"""W60/61 owner-wait regressions. No process command is ever submitted."""
import json
import sqlite3
import pytest
from test_assignment_runtime import (runtime,on,home,hermes,bots,work,rt,assign,launch,admit,snapshot,end,call,WORKER,BOT_CHAT)


def test_wait_survives_seen_only_refresh(runtime,on,hermes,monkeypatch):
    assign(on,hermes);launch(runtime,'proc_ef6aa8037473',60)
    original=work.work_worker_ask.denial
    def seen(*args,**kw):
        on.update('W1',seen_at=on.get('W1').seen_at+1)
        return original(*args,**kw)
    monkeypatch.setattr(work.work_worker_ask,'denial',seen)
    end(runtime,'Still working.')
    assert snapshot(on)['state']=='waiting'


@pytest.mark.parametrize('mode',['other','missing','refused'])
def test_unconsumed_failure_is_not_retired(runtime,on,hermes,monkeypatch,mode):
    assign(on,hermes);j=launch(runtime,'proc_cf867cfcbde1',42)
    end(runtime,'Still working.')
    if mode!='missing':
        admit(runtime,j)
        with sqlite3.connect(runtime.db) as db:
            if mode=='other':db.execute("UPDATE session_admissions SET principal_id='other'")
            else:db.execute("UPDATE session_admissions SET outcome='failed'")
    j.exited=True;j.exit_code=2
    wakes=[];monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:wakes.append(text) or 'queued')
    a=snapshot(on)
    for _ in range(2):rt.reconcile(on,'W1',a['id']);work.flush_wakes()
    assert len(wakes)==1 and 'exit 2' in wakes[0] and j.id in wakes[0]
    assert not snapshot(on)['jobs'][j.id]['seen'] and not runtime.queue


@pytest.mark.parametrize('mode',['child','guest','host','wrong_job','stopped','wrong_chat'])
def test_wait_fences(runtime,home,on,hermes,monkeypatch,mode):
    import sys
    assign(on,hermes);j=launch(runtime,'proc_ef6aa8037473',60)
    if mode=='child':monkeypatch.setattr(work,'_is_child',lambda _:True)
    if mode=='guest':monkeypatch.setattr(sys.modules[work.__package__],'_guest_sandbox',lambda *a,**k:object())
    if mode=='host':on.update('W1',host='not-current')
    if mode=='wrong_job':j.parent_session_id='someone-else'
    if mode=='stopped':rt.stop(on,'W1')
    if mode=='wrong_chat':monkeypatch.setattr(work,'_bot_chat_of',lambda *_:'other')
    assert not call('work_progress',{'assignment':'waiting'},WORKER)['ok']
    assert not snapshot(on)['intent']
    assert any(x['text']=='intent-denied' for x in on.ledger(kinds=('runtime',)))

@pytest.mark.parametrize('mode',['valid','wrong-principal','other-profile','child','stale','false-surface','unclaimed','room','wrong-owner'])
def test_gui_needs_exact_local_admission(runtime,on,home,hermes,mode):
    assign(on,hermes);launch(runtime,'proc_ef6aa8037473',67)
    with sqlite3.connect(runtime.db) as db:
        db.execute("ALTER TABLE session_admissions ADD COLUMN intent TEXT DEFAULT 'queue'")
        for name in ['created_source','user_id','chat_type','chat_id','parent_session_id','session_key']:
            db.execute('ALTER TABLE sessions ADD COLUMN '+name+' TEXT')
        db.execute("UPDATE sessions SET user_id='owner',chat_type='dm',chat_id=id,session_key='agent:herta:local:dm:'||id")
        db.execute("UPDATE sessions SET source='gui',created_source='desktop' WHERE id=?",(WORKER,))
        db.execute("INSERT INTO session_admissions VALUES (NULL,?,'owner','initial','started',NULL,'{}','queue')",(WORKER,))
        if mode=='wrong-principal':db.execute("UPDATE session_admissions SET principal_id='other'")
        if mode=='other-profile':db.execute("UPDATE sessions SET session_key='agent:other:local:dm:'||id WHERE id=?",(WORKER,))
        if mode=='child':db.execute("UPDATE sessions SET parent_session_id='child' WHERE id=?",(WORKER,))
        if mode=='stale':db.execute("UPDATE session_admissions SET status='terminal',outcome='completed'")
        if mode=='false-surface':db.execute("UPDATE sessions SET created_source='messenger'")
        if mode=='unclaimed':db.execute("DELETE FROM session_admissions")
        if mode=='room':db.execute("UPDATE sessions SET chat_type='room' WHERE id=?",(WORKER,))
        if mode=='wrong-owner':db.execute("UPDATE sessions SET user_id='other' WHERE id=?",(BOT_CHAT,))
    assert call('work_progress',{'assignment':'waiting'},WORKER)['ok']==(mode=='valid')
