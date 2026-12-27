"""What a Hermes restart does to work that waits (2026-12-24, Eric's host): W80 kept saying Waiting, W71 read as failed, W81 as stopped by
him, and each then had its new waits refused over a job that had ended with the old process."""
import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,assign,launch,admit,snapshot,end,call,submitted_to,WORKER,BOT_CHAT
from test_work import restart
import conduit_push as plugin

OLD='999999991:1000.500'  # the Hermes before this one: gone
JOB='proc_5c7604aff2f5';NEXT='proc_e6872515dfcd'


@pytest.fixture(autouse=True)
def coordinator(monkeypatch):
    """Lines to the Bot Chat stay in the outbox, where each test reads them."""
    monkeypatch.setattr(work,'WAKE_BATCH_S',60);monkeypatch.setattr(work,'flush_wakes',lambda:None)


def lines(on):
    with on._db(write=False) as con:return con.execute("SELECT text,outcome FROM outbox WHERE kind='line' ORDER BY created_at").fetchall()


def died(runtime,on,job,code=-15,kept=True):
    """Its Hermes ended it on the way out. What the next one reads is the kept result, which has no pid."""
    if kept:runtime.jobs[job.id]=SimpleNamespace(**{**vars(job),'pid':None,'exited':True,'exit_code':code,'completion_reason':'exited'})
    else:runtime.jobs.pop(job.id)


def new_hermes(on,hermes,monkeypatch,*,open_here=True):
    on.update('W1',host=OLD)
    with on._db() as con:
        a=rt.get(con,'W1')
        for j in a['jobs'].values():j['host']=OLD
        rt.put(con,a)
    restart(hermes,monkeypatch)
    if open_here:hermes.live(WORKER,running=False)  # Hermes opens every local chat again as it starts


def recover(home,on):
    work._sweep(home,on);rt.recover(on)


def note(home):return rt.lost_note(home,WORKER)


def tapped(home,chats=(WORKER,)):work.work_store.note_restart_asked(home,list(chats))


@pytest.mark.parametrize('kept',[True,False])
@pytest.mark.parametrize('open_here',[True,False])
@pytest.mark.parametrize('code',[-15,0])
def test_work_that_waited_goes_on_once_and_can_wait_again(runtime,home,on,hermes,monkeypatch,kept,open_here,code):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None)
    died(runtime,on,job,code,kept);new_hermes(on,hermes,monkeypatch,open_here=open_here);recover(home,on)
    sent,=submitted_to(hermes,WORKER)
    assert 'waiting for background jobs' in sent['text'] and on.get('W1').status=='running'
    work.turn_started(WORKER)
    said=note(home);assert JOB in said and 'Start again only' in said and 'asked to change nothing' in said
    launch(runtime,NEXT,62);end(runtime,'[SILENT]',None);assert not note(home)  # told, and that turn ended
    assert snapshot(on)['state']=='waiting' and on.get('W1').status=='running'
    assert not [t for t,_ in lines(on) if 'blocked' in t or 'needs judgment' in t]
    hermes.calls.clear();work._swept.clear();recover(home,on);assert not submitted_to(hermes,WORKER)  # nothing left of it


def test_a_second_restart_carries_a_new_wait_on_too(runtime,home,on,hermes,monkeypatch):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None)
    died(runtime,on,job);new_hermes(on,hermes,monkeypatch);recover(home,on);work.turn_started(WORKER)
    job=launch(runtime,NEXT,62);end(runtime,'[SILENT]',None)
    died(runtime,on,job);new_hermes(on,hermes,monkeypatch);recover(home,on)
    assert len(submitted_to(hermes,WORKER))==1


@pytest.mark.parametrize('case',['survived','told','queued','other hermes','unreadable'])
def test_a_job_whose_end_isnt_lost_is_left_as_it_was(runtime,home,on,hermes,monkeypatch,case):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None)
    if case=='told':admit(runtime,job)
    if case in ('told','unreadable'):died(runtime,on,job,0)
    if case=='queued':
        admit(runtime,job);died(runtime,on,job,0)
        with sqlite3.connect(runtime.db) as db:db.execute("UPDATE session_admissions SET status='queued',outcome=''")
    new_hermes(on,hermes,monkeypatch)
    if case=='other hermes':monkeypatch.setattr(work,'_hosted_elsewhere',lambda host:host==OLD)
    if case=='unreadable':readable=rt.told;monkeypatch.setattr(rt,'told',lambda *a:(_ for _ in ()).throw(sqlite3.OperationalError('locked')))
    recover(home,on)
    assert not submitted_to(hermes,WORKER) and on.get('W1').status=='running' and snapshot(on)['state'] in ('waiting','recovering')
    assert not snapshot(on).get('lost') and snapshot(on)['jobs'][JOB]['seen'] is (case=='told')
    if case=='queued':  # nor is it a false alarm while Hermes has yet to give it
        rt.reconcile(on,'W1',snapshot(on)['id']);assert snapshot(on)['state']=='waiting' and not lines(on)
        with sqlite3.connect(runtime.db) as db:db.execute("UPDATE session_admissions SET status='terminal',outcome='interrupted'")
    if case=='unreadable':
        rt.reconcile(on,'W1',snapshot(on)['id']);assert snapshot(on)['state']=='recovering' and not lines(on)  # looked at again later
        monkeypatch.setattr(rt,'told',readable)
    if case in ('queued','unreadable'):  # once it's known to be lost it goes on, and isn't called blocked
        rt.reconcile(on,'W1',snapshot(on)['id']);sent,=submitted_to(hermes,WORKER);assert 'waiting for background jobs' in sent['text']
        assert on.get('W1').status=='running' and not [t for t,_ in lines(on) if 'blocked' in t]


def test_a_notice_that_proves_delivered_later_is_no_alarm(runtime,home,on,hermes,monkeypatch):
    """Unreadable as Hermes started, and of the job itself nothing is left."""
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);admit(runtime,job);died(runtime,on,job,0,kept=False)
    new_hermes(on,hermes,monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(rt,'told',lambda *a:(_ for _ in ()).throw(sqlite3.OperationalError('locked')));recover(home,on)
    assert not snapshot(on)['jobs'][JOB]['seen'];rt.reconcile(on,'W1',snapshot(on)['id'])
    assert snapshot(on)['jobs'][JOB]['seen'] and snapshot(on)['state']=='waiting' and not lines(on)


def test_a_bot_that_asks_first_is_told_when_it_goes_on(runtime,home,on,hermes,monkeypatch):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);on.set_after_restart('ask')
    died(runtime,on,job);new_hermes(on,hermes,monkeypatch);recover(home,on)
    assert not submitted_to(hermes,WORKER) and on.get('W1').status=='interrupted'
    on.update('W1',status='running');work.turn_started(WORKER);assert JOB in note(home)


def test_a_card_the_last_version_left_blocked_can_wait_again(runtime,home,on,hermes,monkeypatch):
    """W71: said to have failed as Hermes stopped, then sent on by its coordinator."""
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);died(runtime,on,job)
    with on._db() as con:
        a=rt.get(con,'W1');a['jobs'][JOB].pop('host');a['jobs'][JOB]['started']=1;rt.save(con,a,'blocked','process failed')
    on.update('W1',status='running');work.turn_started(WORKER);assert JOB in note(home)
    launch(runtime,NEXT,62);end(runtime,'[SILENT]',None);assert snapshot(on)['state']=='waiting'


def test_a_job_hermes_ends_as_it_stops_isnt_a_failure(runtime,home,on,hermes,monkeypatch):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);a=snapshot(on)
    monkeypatch.setattr(work,'_is_shutting_down',lambda:True)
    job.exited=True;job.exit_code=-15;rt.reconcile(on,'W1',a['id'])
    assert snapshot(on)==a and not lines(on)
    monkeypatch.setattr(work,'_is_shutting_down',lambda:False)
    rt.reconcile(on,'W1',a['id']);assert snapshot(on)['state']=='blocked' and 'process failed' in lines(on)[-1][0]  # any other time it is


@pytest.mark.parametrize('when',['before','as it was refused','as it was answered'])
def test_an_alert_caught_by_the_shutdown_goes_out_after_it(on,hermes,monkeypatch,when):
    item=on.outbox_add('W1','line',BOT_CHAT,'- W1 blocked: a real failure.');stopping=[when=='before']
    monkeypatch.setattr(work,'_is_shutting_down',lambda:stopping[0]);monkeypatch.setattr(work,'_coordinator_busy',lambda *a:False)
    monkeypatch.setattr(work.work_watch,'reading',lambda home:False)
    def wake(self,chat,text):
        stopping[0]=True
        if when=='as it was refused':raise work.work_broker.BrokerError('runtime_draining')
        return 'refused'
    send=lambda:work._send_lines(on.home,BOT_CHAT,['- W1 blocked: a real failure.'],None,set(),set(),set(),set(),[item])
    with monkeypatch.context() as m:m.setattr(work.work_broker.Broker,'wake',wake);send()
    assert [r['id'] for r in on.outbox_pending()]==[item]
    stopping[0]=False;monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *a:'queued');send();assert not on.outbox_pending()


# Restart Now: the app stops each chat as the user's own Stop does

def cut(on):on.set_meta(work._CUT+'W1',on.get_meta(work._CUT+'W1').partition(' ')[0]+' '+OLD)


def stopped_turn(on,step=None):
    if step:
        work.step_started(WORKER,step,{'command':'gh pr edit'},tool_call_id='c1')
        work.step_ended(WORKER,step,tool_call_id='c1',status='error')
    work.turn_finished(WORKER,failed=False,interrupted=True)


@pytest.mark.parametrize('step',[None,'read_file','terminal'])
def test_work_restart_now_stopped_is_carried_on(runtime,home,on,hermes,monkeypatch,step):
    assign(on,hermes);tapped(home);stopped_turn(on,step)
    assert on.get('W1').status=='interrupted'  # until that restart comes, the user's to continue
    cut(on)
    new_hermes(on,hermes,monkeypatch);recover(home,on)
    sent=submitted_to(hermes,WORKER)
    if step=='terminal':assert not sent and 'whether to check first' in lines(on)[-1][0]  # it may have taken effect
    else:assert len(sent)==1 and 'your last turn was cut off' in sent[0]['text'] and on.get('W1').status=='running'
    hermes.calls.clear();work._swept.clear();recover(home,on);assert not submitted_to(hermes,WORKER)


@pytest.mark.parametrize('case',['their own stop','another chat','long before','before its turn','no restart came','reloaded','given up','a turn since','closed'])
def test_work_the_user_stopped_stays_stopped(runtime,home,on,hermes,monkeypatch,case):
    assign(on,hermes);asked=work.work_store.host_root(home)/work.work_store.RESTART_ASKED_FILE
    if case!='their own stop':tapped(home,['another'] if case=='another chat' else [WORKER])
    if case=='long before':
        on.update('W1',turn_at=time.time()-900);asked.write_text(json.dumps(dict(at=time.time()-600,chats=[WORKER])))
    if case=='before its turn':on.update('W1',turn_at=time.time()+1)
    stopped_turn(on)
    if case=='a turn since':asked.unlink();time.sleep(.01);work.turn_started(WORKER);stopped_turn(on)
    if case=='closed':on.update('W1',closed_at=time.time())
    if case=='given up':on.set_meta(work._CUT+'W1',f'{time.time()-7200} {OLD}')
    if case in ('no restart came','reloaded'):
        assert on.get_meta(work._CUT+'W1');work._swept.clear()
        if case=='reloaded':monkeypatch.setattr(work,'_PROCESS_STARTED',time.time()+1)  # the plugin, not Hermes
    else:
        kept=on.get_meta(work._CUT+'W1')
        if kept:on.set_meta(work._CUT+'W1',kept.partition(' ')[0]+' '+OLD)
        new_hermes(on,hermes,monkeypatch)
    recover(home,on);assert not submitted_to(hermes,WORKER) and on.get('W1').status=='interrupted'


def test_a_cut_step_is_remembered_until_its_check_is_kept(runtime,home,on,hermes,monkeypatch):
    assign(on,hermes);tapped(home);stopped_turn(on,'terminal');cut(on);new_hermes(on,hermes,monkeypatch)
    real=work.work_store.Store.update
    with monkeypatch.context() as m:
        m.setattr(work.work_store.Store,'update',lambda s,ref,**f:(_ for _ in ()).throw(sqlite3.OperationalError('disk')) if 'error' in f else real(s,ref,**f))
        recover(home,on)
    assert on.get_meta(work._CUT+'W1') and not submitted_to(hermes,WORKER)
    work._swept.clear();recover(home,on);assert not submitted_to(hermes,WORKER) and 'during terminal' in on.get('W1').error


def test_what_was_lost_is_told_again_when_the_turn_was_cut_off(runtime,home,on,hermes,monkeypatch):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);died(runtime,on,job);new_hermes(on,hermes,monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(work,'_recover_one',lambda *a:None);recover(home,on)  # and Hermes ends before it's sent
    assert snapshot(on)['lost']==[JOB];on.update('W1',status='running',host=OLD);work._swept.clear();recover(home,on);assert len(submitted_to(hermes,WORKER))==1
    work.turn_started(WORKER);assert JOB in note(home);work.turn_finished(WORKER,failed=False,interrupted=True)
    on.update('W1',status='running');time.sleep(.01);work.turn_started(WORKER);assert JOB in note(home)
    end(runtime,'All of it is in.','completed');on.update('W1',status='running');assert not note(home)


@pytest.mark.parametrize('field,value',[('target','other'),('owner','other'),('display_kind','hidden'),('route','another'),('identity','other')])
def test_another_receipt_naming_the_job_proves_nothing(runtime,home,on,hermes,field,value):
    assign(on,hermes);job=launch(runtime,JOB,61);admit(runtime,job);entry=snapshot(on)['jobs'][JOB];assert rt.told(home,WORKER,JOB,entry)=='delivered'
    with sqlite3.connect(runtime.db) as db:
        body=json.loads(db.execute('SELECT payload_json FROM session_admissions').fetchone()[0]);body['local_automation_v1'][field]=value
        db.execute('UPDATE session_admissions SET payload_json=?',(json.dumps(body),))
    assert rt.told(home,WORKER,JOB,entry)=='missing'


def test_which_process_counts_as_gone(monkeypatch):
    mine=work._host_stamp()
    assert work._host_gone(OLD) and work._host_gone(f'{os.getpid()}:5.000')  # its number is another process's now
    assert not any(work._host_gone(h) for h in (mine,'','junk',None,'123',f'{os.getpid()}:'))


def test_recovery_waits_for_this_bots_own_session_host(on,hermes,home,monkeypatch):
    """The gateway serves its first profile before the others."""
    tries=[]
    monkeypatch.setattr(work,'_sweep_once',lambda *a:tries.append(1) or len(tries)>2)
    monkeypatch.setattr(work,'RECOVERY_POLL_S',0);monkeypatch.setattr(work,'_swept',set())
    before=set(work.threading.enumerate());work.start_recovery(home)
    for t in set(work.threading.enumerate())-before:t.join(5)
    assert len(tries)==3


class Gateway:
    """Hermes' gateway as it starts: its object first, then its loop, then what the last process left, then it runs."""
    _gateway_loop=None;_running=False
    def loop(self):self._gateway_loop=SimpleNamespace(is_closed=lambda:False)


@pytest.fixture
def gateway(monkeypatch):
    here=Gateway();monkeypatch.setitem(work.sys.modules,'gateway.run_api',SimpleNamespace(_ACTIVE_RUNNER=here));return here


def test_work_is_carried_on_only_once_a_starting_gateway_takes_messages(runtime,home,on,hermes,monkeypatch,gateway):
    """2026-12-25 and 26: ten workstreams were each refused ("The gateway's loop isn't running") and stayed interrupted."""
    gateway.loop();gateway._running=True
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None)
    died(runtime,on,job);new_hermes(on,hermes,monkeypatch)
    gateway._gateway_loop=None;gateway._running=False
    for _ in ('no loop yet','a loop, still taking back the last process'):
        work._sweep(home,on)
        assert not submitted_to(hermes,WORKER) and not lines(on) and not on.outbox_rows('W1','continue')
        assert on.get('W1').status=='running' and str(home) not in work._swept  # as it was, for the next look
        gateway.loop()
    gateway._running=True;work._sweep(home,on);work._sweep(home,on)
    assert len(submitted_to(hermes,WORKER))==1 and on.get('W1').status=='running' and str(home) in work._swept


def test_recovery_starts_nothing_before_the_gateway_takes_messages(on,hermes,home,monkeypatch,gateway):
    looks=[];monkeypatch.setattr(work.work_broker,'server',lambda:hermes)  # its chats can be read all along
    def slept(_):
        looks.append('look')
        assert len(looks)<9
        if len(looks)==2:gateway.loop()
        if len(looks)==4:gateway._running=True
    monkeypatch.setattr(work,'time',SimpleNamespace(**{**vars(time),'sleep':slept}))
    monkeypatch.setattr(work,'_sweep_once',lambda *a:looks.append('sweep') or True);monkeypatch.setattr(work,'_swept',set())
    before=set(work.threading.enumerate());work.start_recovery(home)
    for t in set(work.threading.enumerate())-before:t.join(5)
    assert looks==['look']*4+['sweep']


@pytest.mark.parametrize('here,takes',[
    ('dashboard',True),('older',True),('no loop',False),('starting',False),('running',True),('its loop closed',False),
    ('a loop that does not say',True)])
def test_when_a_gateway_takes_messages(monkeypatch,here,takes):
    g={'dashboard':None,'older':SimpleNamespace()}.get(here,Gateway())
    if here in ('starting','running','its loop closed','a loop that does not say'):g.loop();g._running=here!='starting'
    if here=='its loop closed':g._gateway_loop=SimpleNamespace(is_closed=lambda:True)
    if here=='a loop that does not say':g._gateway_loop=SimpleNamespace()  # no is_closed: ready, not an error
    monkeypatch.setitem(work.sys.modules,'gateway.run_api',SimpleNamespace(_ACTIVE_RUNNER=g))
    assert work.work_broker.takes_messages() is takes


def test_restart_now_is_noted_where_every_bot_reads_it(tmp_path,monkeypatch):
    s=work.work_store;root=tmp_path/'root';bot=root/'profiles'/'nahida';bot.mkdir(parents=True);monkeypatch.setattr(s,'host_root',lambda h:root)
    asked=lambda chat='c1',began=1.0:s.restart_asked(bot,chat,began)
    assert not asked();s.note_restart_asked(root,['c1']);assert asked() and not asked('c2') and not asked(began=time.time()+1)
    s.forget_restart_asked(root);s.forget_restart_asked(root);assert not asked()
    for junk in ('junk','[]','{"at":"x","chats":["c1"]}','{"at":1}'):(root/s.RESTART_ASKED_FILE).write_text(junk);assert not asked()
