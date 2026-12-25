"""Finished work and healthy waits whose card said its bot still had to check (2026-12-25: Raiden's build lane, and two of Herta's).
Each is paired with what must stay open."""
import json,sqlite3,time
import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,call,assign,launch,end,admit,snapshot,WORKER  # noqa: F401
from test_two_bots import wakes  # noqa: F401
from test_split import chat  # noqa: F401
from test_condensed import run,finish,delivered,ONE,TWO

intent=work.work_intent
KEY='["completion","{}",{}]'


# Several that ended together, told as one

def together(chat,*jobs,status='terminal',outcome='completed',folded='cancelled'):
    """As Hermes folds them (gateway.session_automation): each waiting notice cancelled, the last one naming every job."""
    for job in jobs:finish(chat,job,retained=True)
    keys=[json.dumps(['completion',j.id,j.started_at],separators=(',',':')) for j in jobs]
    text='[IMPORTANT: 2 background process results arrived while this session was busy.]\n\n'+'\n\n'.join(f'[IMPORTANT: Background process {j.id} completed normally (exit code 0).' for j in jobs)
    with sqlite3.connect(chat.db) as db:
        db.execute("DELETE FROM messages WHERE display_kind='process_complete' AND content LIKE '%completed normally%' AND (content LIKE ? OR content LIKE ?)",tuple(f'%{j.id}%' for j in jobs))
        for i,key in enumerate(keys):
            last=i==len(keys)-1
            row=db.execute('SELECT seq,payload_json FROM session_admissions WHERE request_id=?',(key,)).fetchone();p=json.loads(row[1])
            p['text']=text if last else '[folded into a later completion batch]'
            if last:p['local_automation_v1']['identities']=sorted(keys)
            else:p['local_automation_v1'].pop('identities')
            db.execute('UPDATE session_admissions SET status=?,outcome=?,payload_json=? WHERE seq=?',(status if last else 'terminal',outcome if last else folded,json.dumps(p),row[0]))
    if status!='queued' and outcome!='cancelled':chat.add(text,'process_complete')


def test_jobs_told_together_were_told(chat,runtime,on,wakes):
    first,last=run(chat,runtime,ONE),run(chat,runtime,TWO,8);together(chat,first,last)
    run(chat,runtime,'proc_333333333333',9);r=call('work_progress',{'assignment':'waiting'},WORKER);assert r['ok'],on.ledger(kinds=('runtime',))[-3:]
    end(runtime,'[SILENT]',None);jobs=snapshot(on)['jobs']
    assert rt.state(on,'W1')=='waiting' and jobs[ONE]['seen'] and jobs[TWO]['seen'] and not jobs['proc_333333333333']['seen'] and not wakes


def test_a_report_after_them_is_final(chat,runtime,on,wakes):
    together(chat,run(chat,runtime,ONE),run(chat,runtime,TWO,8));delivered(on)
    end(runtime,'Both passed.','completed');assert rt.state(on,'W1')=='completed'


def test_together_and_still_to_be_told_is_a_wait(chat,runtime,on,wakes):
    together(chat,run(chat,runtime,ONE),run(chat,runtime,TWO,8),status='queued',outcome=None)
    end(runtime,'[SILENT]',None);assert rt.state(on,'W1')=='waiting' and not snapshot(on)['jobs'][ONE]['seen']


def test_cancelled_with_none_that_names_it_is_still_untold(chat,runtime,on,wakes):
    together(chat,run(chat,runtime,ONE),run(chat,runtime,TWO,8),outcome='cancelled');delivered(on)
    end(runtime,'Both passed.','completed');assert rt.state(on,'W1')=='blocked'


# A step a restart cut off

@pytest.mark.parametrize('when,state',[('before it','completed'),('since','blocked')])
def test_a_step_of_a_hermes_that_ended_holds_nothing_back(runtime,on,hermes,monkeypatch,when,state):
    began=time.time();pid=work.work_store.host_stamp().partition(':')[0]
    for where,name in ((work.work_store,'host_stamp'),(work,'_host_stamp')):monkeypatch.setattr(where,name,lambda:f'{pid}:{began-10:.3f}')
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *_:'queued')
    assign(on,hermes);work.step_started(WORKER,'terminal',{'command':'df'},tool_call_id='cut')
    with on._db() as con:
        con.execute('UPDATE steps SET started_at=? WHERE tool_call_id=?',(began-(20 if when=='before it' else 5),'cut'))
        a=rt.get(con,'W1');a['since']=began-60;rt.put(con,a)
    end(runtime,'Merged.','completed');assert rt.state(on,'W1')==state


@pytest.mark.parametrize('since',['nothing','a step still out','new direction'])
def test_one_left_by_the_version_before_settles_at_the_next_start(runtime,on,hermes,monkeypatch,since):
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *_:'queued');pid=work.work_store.host_stamp().partition(':')[0]
    with monkeypatch.context() as m:
        for where,name in ((work.work_store,'host_stamp'),(work,'_host_stamp')):m.setattr(where,name,lambda:pid+':1.000')
        _left_open(runtime,on,hermes)
    on.update('W1',host=f'{pid}:{on.get("W1").turn_at-10:.3f}')  # the Hermes of that turn, gone by now
    if since=='a step still out':work.step_started(WORKER,'terminal',{'command':'df'},tool_call_id='new')
    if since=='new direction':on.event_add('W1','flag','bot','Check the other branch too.')
    rt.recover(on);assert (rt.state(on,'W1'),on.get('W1').status)==(('completed','done') if since=='nothing' else ('blocked','waiting'))


def _left_open(runtime,on,hermes):
    assign(on,hermes);began=on.get('W1').turn_at;work.step_started(WORKER,'terminal',{'command':'df'},tool_call_id='cut')
    with on._db() as con:
        con.execute('UPDATE steps SET started_at=? WHERE tool_call_id=?',(began-20,'cut'));a=rt.get(con,'W1');a['since']=began-60;rt.put(con,a)
    # Its Hermes' start reads as long before the step, so it's judged open, as the version before did.
    end(runtime,'Merged.','completed');assert (rt.state(on,'W1'),on.get('W1').status)==('blocked','waiting')


def test_it_does_while_its_own_hermes_may_still_run(runtime,on,hermes,monkeypatch):
    assign(on,hermes);began=time.time();work.step_started(WORKER,'terminal',{'command':'df'},tool_call_id='cut')
    with on._db() as con:con.execute('UPDATE steps SET started_at=? WHERE tool_call_id=?',(began-20,'cut'));a=rt.get(con,'W1');a['since']=began-60;rt.put(con,a)
    on.update('W1',host='8:1.000');monkeypatch.setattr(work.work_store,'host_stamp',lambda:f'9:{began-10:.3f}')
    with on._db(write=False) as con:assert rt.unsafe(on,con,rt.get(con,'W1'),on.get('W1'),after=True)=='open-step'


# One that never says it's done

def told(on,history):return intent.note(on.home,WORKER,history) or ''


def joins(on):
    w=on.get('W1')
    with on._db() as con:con.execute("DELETE FROM meta WHERE key=?",(rt.PREFIX+'W1',))
    rt.attach(on,w,since=w.turn_at)


def test_one_that_joins_is_reminded_though_it_was_told_before(runtime,on,hermes):
    assign(on,hermes);before=[dict(role='user',content=rt.BRIEF)]
    assert rt.ENDING not in told(on,before)  # it knows, and nothing went wrong
    joins(on);assert rt.ENDING in told(on,before)
    assert rt.BRIEF in told(on,[]) and rt.ENDING not in told(on,[])  # never both


def test_one_that_ended_without_saying_so_is_reminded_until_it_does(runtime,on,hermes,monkeypatch):
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *_:'queued')
    assign(on,hermes);before=[dict(role='user',content=rt.BRIEF)]
    end(runtime,'Build 7 is out.',None);assert rt.state(on,'W1')=='blocked' and on.get('W1').status=='waiting'  # a report alone is never proof
    on.update('W1',status='running');work.turn_started(WORKER);assert rt.ENDING in told(on,before)
    assert call('work_progress',{'assignment':'completed'},WORKER)['ok'] and rt.ENDING not in told(on,before)


def test_the_reminder_outlasts_working_and_a_wait(runtime,on,hermes):
    assign(on,hermes);before=[dict(role='user',content=rt.BRIEF)]
    with on._db() as con:a=rt.get(con,'W1');a['undeclared']=True;rt.put(con,a)
    assert call('work_progress',{'assignment':'working'},WORKER)['ok'] and rt.ENDING in told(on,before)
    job=launch(runtime,ONE,7);end(runtime,'[SILENT]',None);assert rt.state(on,'W1')=='waiting'
    admit(runtime,job);on.update('W1',status='running');work.turn_started(WORKER);assert rt.ENDING in told(on,before)
    assert call('work_progress',{'assignment':'needs_input'},WORKER)['ok'] and rt.ENDING not in told(on,before)


def test_a_card_from_the_version_before_is_reminded_at_its_first_turn(runtime,on,hermes,monkeypatch):
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *_:'queued')
    assign(on,hermes);end(runtime,'Build 7 is out.',None);assert rt.state(on,'W1')=='blocked'
    with on._db() as con:rt.put(con,{k:v for k,v in rt.get(con,'W1').items() if k not in ('unsaid','undeclared')})  # as that version kept it
    on.update('W1',status='running');work.turn_started(WORKER);assert rt.ENDING in told(on,[dict(role='user',content=rt.BRIEF)])


def test_one_blocked_for_another_reason_is_not(runtime,on,hermes,monkeypatch):
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *_:'queued')
    assign(on,hermes);end(runtime,'It broke.',None,failed=True);assert rt.state(on,'W1')=='blocked'
    on.update('W1',status='running',error='');work.turn_started(WORKER);assert rt.ENDING not in told(on,[dict(role='user',content=rt.BRIEF)])


def test_a_reminded_one_can_be_looked_at_while_it_waits(runtime,on,hermes):
    """The stall check keeps when a wait was said in the same record, and reads it back on every pass."""
    from importlib import import_module
    stall=import_module(work.__package__+'.work_stall')
    assign(on,hermes);joins(on);launch(runtime,ONE,7);end(runtime,'[SILENT]',None)
    w=on.get('W1');assert rt.state(on,'W1')=='waiting' and stall.on_job(on,w) and stall.unsaid(on,w) is None


@pytest.mark.parametrize('pinned',[False,True])
def test_its_bot_hears_how_to_put_it_away(runtime,on,hermes,monkeypatch,pinned):
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *_:'queued')
    assign(on,hermes);on.update('W1',pinned_at=time.time() if pinned else 0);end(runtime,'Build 7 is out.',None)
    with on._db(write=False) as con:line,=[t for t, in con.execute("SELECT text FROM outbox WHERE kind='line'")]
    assert 'needs judgment' in line and ('work_close W1' in line)!=pinned
    from test_work import BOT_CHAT
    assert call('work_close',{'ref':'W1'},BOT_CHAT)['ok']!=pinned and bool(on.get('W1').closed_at)!=pinned
