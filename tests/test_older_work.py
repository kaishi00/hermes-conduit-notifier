"""Work from before its Bot Chat was condensed into a new session (Raiden's W58, 2026-12-24): reused for a desktop release, it read
Done while the build it was watching still ran."""
import sqlite3
import time

import pytest

from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,assign,launch,snapshot,WORKER,BOT_CHAT

OLD='20260101_090000_older1';JOB='proc_0123456789ab'
SAID='[SILENT] The build is running; I go on when it ends.'


def older(runtime,on,hermes,how='compression'):
    """W1 as an older plugin left it, its Bot Chat condensed since: no record, and the id the chat had then."""
    assign(on,hermes)
    with on._db() as con:
        con.execute('DELETE FROM meta WHERE key=?',(rt.PREFIX+'W1',))
        con.execute("UPDATE work SET coordinator=?,requested_by=json_set(requested_by,'$.via',?),reply_to=json_set(reply_to,'$.session',?),status='done'",(OLD,OLD,OLD))
    route='agent:main:local:dm:'
    with sqlite3.connect(runtime.db) as db:
        for c in ('user_id','chat_type','chat_id','session_key','parent_session_id','end_reason','model_config'):db.execute(f'ALTER TABLE sessions ADD COLUMN {c} TEXT')
        db.execute("INSERT INTO sessions(id,source,end_reason) VALUES (?,'local',?)",(OLD,how))
        db.execute("UPDATE sessions SET user_id='uid:0',chat_type='dm',chat_id=?,session_key=? WHERE id IN (?,?)",(OLD,route+OLD,OLD,BOT_CHAT))
        db.execute("UPDATE sessions SET parent_session_id=? WHERE id=?",(OLD,BOT_CHAT))
        db.execute("UPDATE sessions SET user_id='uid:0',chat_type='dm',chat_id=id,session_key=?||id WHERE id=?",(route,WORKER))
    time.sleep(.01)


def names(on):
    w=on.get('W1');return {w.coordinator,w.requested_by['via'],w.reply_to['session']}


def says(text):
    work.turn_ended(WORKER,text);work.turn_finished(WORKER,failed=False,interrupted=False)


def test_reused_older_work_waits_for_its_job(runtime,on,hermes):
    rt.registry()._running={};older(runtime,on,hermes);work.turn_started(WORKER)
    assert names(on)=={BOT_CHAT} and rt.state(on,'W1')=='working'
    launch(runtime,JOB,61);says(SAID)
    assert on.get('W1').status=='running' and rt.state(on,'W1')=='waiting' and not on.outbox_rows('W1','line')


@pytest.mark.parametrize('case',['a new chat','another owner','no such chat','closed','a call'])
def test_work_of_a_chat_that_isnt_proven_the_same_is_left(runtime,on,hermes,case):
    older(runtime,on,hermes,'new_session' if case=='a new chat' else 'compression')
    with sqlite3.connect(runtime.db) as db:
        if case=='another owner':db.execute("UPDATE sessions SET user_id='guest:1' WHERE id=?",(OLD,))
        if case=='no such chat':db.execute('DELETE FROM sessions WHERE id=?',(OLD,))
    if case=='closed':on.update('W1',closed_at=time.time())
    if case=='a call':
        with on._db() as con:con.execute("UPDATE work SET requested_by=json_set(requested_by,'$.by','call')")
    before=on.get('W1');rt.follow_chat(on,before)
    assert names(on)=={OLD} and on.get('W1')==before


def test_nobody_elses_work_moves_with_it(runtime,on,hermes):
    older(runtime,on,hermes);other=on.add('workstream',title='Other',goal='g',coordinator=OLD,session_id='s2',requested_by={'by':'user','via':OLD},reply_to={'to':'coordinator','session':OLD})
    work.turn_started(WORKER);assert names(on)=={BOT_CHAT} and on.get(other.ref).coordinator==OLD
