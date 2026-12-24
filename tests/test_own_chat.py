"""Whose chat it is, for Bot Chats older than the local label (Raiden's, Nahida's: 2026-12-22). The label alone proves nothing."""
import sqlite3
import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work

ask=work.work_worker_ask
NOW,OLD='20261206_114427_48c810','20261108_125423_902987'
GOOD=dict(source='desktop',user_id='uid:0',chat_type='dm',chat_id=NOW,session_key='agent:furina:local:dm:'+NOW)


MOVED={'chat_id':OLD,'session_key':'agent:furina:local:dm:'+OLD,'parent_session_id':OLD}


def row(home,before=None,**changed):
    home.mkdir(parents=True,exist_ok=True);(home/'state.db').unlink(missing_ok=True)
    with sqlite3.connect(home/'state.db') as db:
        db.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT,user_id TEXT,chat_type TEXT,chat_id TEXT,session_key TEXT,'
                   'parent_session_id TEXT,started_at REAL,ended_at REAL,end_reason TEXT,model_config TEXT)')
        put=lambda **r:db.execute(f"INSERT INTO sessions({','.join(r)}) VALUES ({','.join('?'*len(r))})",list(r.values()))
        put(**{**GOOD,'id':OLD,'started_at':1,'ended_at':6,'end_reason':'compression','chat_id':OLD,'session_key':'agent:furina:local:dm:'+OLD,**(before or {})})  # saved ended just after the next began
        put(**{**GOOD,'id':NOW,'started_at':5,**changed})


@pytest.mark.parametrize('changed',[{},{'source':'tui'},{'source':'local'},
    MOVED],ids=['desktop','tui','local','compacted'])
def test_the_owners_own_chat(home,changed):
    row(home,**changed);assert ask.own_chat(home,NOW) and ask.own_route(home,NOW)==('agent:furina:local:dm:','uid:0')


@pytest.mark.parametrize('changed',[{'user_id':None},{'user_id':''},{'user_id':'automation:x'},{'chat_type':'group'},{'chat_type':None},
    {'session_key':None},{'session_key':'agent:furina:telegram:dm:'+NOW},{'session_key':'agent:furina:local:dm:'+OLD},
    {'chat_id':OLD,'session_key':'agent:furina:local:dm:'+OLD},{'source':'telegram'},{'source':'webui'},{'source':'a2a'}],ids=str)
def test_a_label_without_proof_is_refused(home,changed):
    row(home,**changed);assert not ask.own_chat(home,NOW) and ask.own_route(home,NOW) is None


@pytest.mark.parametrize('before',[{'end_reason':'reset'},{'end_reason':None},{'user_id':'other'},{'session_key':'agent:furina:telegram:dm:'+OLD},{'source':'tool'}],ids=str)
def test_a_break_in_the_chain_is_refused(home,before):
    row(home,before,**MOVED);assert not ask.own_chat(home,NOW) and ask.filed_under(home,NOW)==NOW


def test_a_branch_is_not_the_same_chat(home):
    row(home,**MOVED,model_config='{"_branched_from":"'+OLD+'"}');assert not ask.own_chat(home,NOW)


def test_turns_are_filed_under_the_first_session(home):
    row(home,**MOVED);assert ask.lineage(home,NOW)==[NOW,OLD] and ask.filed_under(home,NOW)==OLD
