"""How much a bot can take on (Eric, 2026-12-26: "I depend on seeing how many workstreams are actually working"). The number the
apps show is the one a start is refused by, and it's right only if a card says what its work really does. Four cards that
morning didn't: W89 (a restart took its job, nobody was told), W99 (renamed), W100 (Hermes lost a notice), W103 (it wrote a
sentence while its jobs ran). Each is paired with what must stay as it was."""
import json
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,call,assign,launch,end,admit,snapshot,submitted_to,WORKER,BOT_CHAT  # noqa: F401
from test_restart_waits import OLD,died,new_hermes,recover,note
from test_finished_cards import queued,alerts
from test_work import start

JOB='proc_ecf85864accf';NEXT='proc_36f8fbee1067'
store=work.work_store


@pytest.fixture
def woken(monkeypatch):
    """Turns its Bot Chat was given."""
    kept=[];monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:kept.append(text) or 'queued');return kept


@pytest.fixture(autouse=True)
def registry(runtime,monkeypatch):
    """Hermes' registry and the watchers that tell of its jobs, as the gateway holds them."""
    reg=sys.modules['terminal_backends.process_registry'].process_registry
    reg._running=runtime.jobs;reg._finished={};reg.pending_watchers=[]
    watchers=set();monkeypatch.setitem(sys.modules,'gateway.run_api',SimpleNamespace(_ACTIVE_RUNNER=SimpleNamespace(_live_process_watchers=watchers)))
    with sqlite3.connect(runtime.db) as db:
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,role,content,tool_name,tool_call_id,tool_calls,display_kind,timestamp,active DEFAULT 1,compacted DEFAULT 0)')
    return SimpleNamespace(reg=reg,watchers=watchers)


def set_(on,**changes):
    with on._db() as con:a=rt.get(con,'W1');a.update(changes);rt.put(con,a)


def block(on,reason='needs-reconciliation',**changes):
    """The card as an older plugin, or a refused wait, left it."""
    set_(on,**changes)
    with on._db() as con:rt.save(con,rt.get(con,'W1'),'blocked',reason)
    on.update('W1',status='waiting')


def starts(on):
    """How many starts the bot is really allowed."""
    n=0
    while on.add('workstream',title='x',running_limit=on.max_running()) is not None:n+=1
    return n


def lines(on):
    with on._db(write=False) as con:return [t for t, in con.execute("SELECT text FROM outbox WHERE kind='line' ORDER BY created_at")]


# The count

@pytest.mark.parametrize('status,state,job,doing',[
    ('running','working',None,'working'),('running','working','live','working'),('starting',None,None,'working'),
    ('running','waiting','live','waiting'),('running','recovering','live','waiting'),('needs_you','working',None,'needs_you'),
    # Its turn is over, but its job starts it again, whatever its card says.
    ('waiting','blocked','live','waiting'),('ready','needs_input','live','waiting'),('failed','blocked','live','waiting'),
    ('interrupted','working','live','waiting'),('done','completed','live','waiting'),
    # Nothing starts these again by itself.
    ('waiting','blocked','told',''),('waiting','blocked',None,''),('ready','needs_input','told',''),('done','completed',None,''),
    ('failed','blocked',None,''),('interrupted','working',None,''),('stopped','stopped','live',''),('done','resolved','live',''),
    # It can't be told: never shown as free.
    ('waiting','uncertain',None,'unclear'),('ready','uncertain',None,'unclear'),('failed','uncertain',None,'unclear'),
    ('waiting','no jobs kept',None,'unclear'),('waiting','damaged job',None,'unclear'),('failed','damaged job',None,'unclear'),('waiting','damaged',None,'unclear'),('waiting','missing',None,'unclear'),
    ('ready','damaged',None,'unclear'),('running','damaged',None,'working'),('done','damaged',None,'')])
def test_what_holds_a_slot(on,status,state,job,doing):
    on.set_max_running(3);on.add('workstream',title='x');on.update('W1',status=status)
    a=dict(ref='W1',state='blocked' if state=='uncertain' else state,jobs={JOB:{'seen':job=='told'}} if job else {},**({'uncertain':True} if state=='uncertain' else {}))
    if state=='no jobs kept':del a['jobs']
    if state=='damaged job':a['jobs']={JOB:'damaged'}
    if state and state!='missing':on.set_meta(rt.PREFIX+'W1','{"state": "blo' if state=='damaged' else json.dumps(a))
    assert on.slots()==({'W1':doing} if doing else {})
    now=on.capacity();assert now['held']==now['working']+now['waiting']+now['needs_you']+now['unclear']==on.running_count()==int(bool(doing))
    assert now['limit']==3 and starts(on)==now['free']==3-now['held'] and on.capacity()['free']==0


def test_closed_cards_and_a_calls_jobs_hold_none(on):
    on.set_max_running(2)
    for by,closed in (('user',True),('phone',False)):
        w=on.add('workstream',title='x',requested_by={'by':by});on.update(w.ref,status='waiting',closed_at=time.time() if closed else 0.0)
        on.set_meta(rt.PREFIX+w.ref,json.dumps(dict(state='blocked',jobs={JOB:{'seen':False}})))
    assert on.capacity()['held']==0 and starts(on)==2


def test_everyone_is_given_the_same_numbers(runtime,on,home,hermes):
    on.set_max_running(2);assign(on,hermes);launch(runtime,JOB,61);end(runtime,'[SILENT]',None);block(on)
    want={'limit':2,'held':1,'free':1,'working':0,'waiting':1,'needs_you':0,'unclear':0}
    listed=call('work_list');assert on.capacity()==listed['capacity']==work.app_list(home)['capacity']==want
    assert [row['slot'] for row in listed['work']]==['waiting']
    assert start('Second','Look.')['ok']
    refused=start('Third','Look.')
    assert refused['error']=='busy' and refused['capacity']['free']==0 and sorted(row['slot'] for row in refused['running'])==['waiting','working']
    assert work.app_list(home)['capacity']==refused['capacity']


def test_the_apps_tell_work_from_waits_and_a_calls_job_is_work(on,home):
    for status,state,by in (('running','waiting','user'),('running','working','user'),('running','','phone'),('waiting','blocked','user')):
        w=on.add('workstream',title='x',requested_by={'by':by});on.update(w.ref,status=status)
        on.set_meta(rt.PREFIX+w.ref,json.dumps(dict(ref=w.ref,state=state,jobs={JOB:{'seen':False}} if state in ('waiting','blocked') else {})))
    out=work.app_list(home);assert (out['counts']['working'],out['counts']['at_work'])==(3,2)  # an older app's count is as it was
    assert (out['capacity']['held'],out['capacity']['working'],out['capacity']['waiting'])==(3,1,2)


def test_a_bot_with_no_work_yet_shows_every_slot(tmp_path):
    fresh=tmp_path/'new';fresh.mkdir()
    assert store.Store(fresh).capacity()==dict(limit=4,held=0,free=4,working=0,waiting=0,needs_you=0,unclear=0)


def test_starts_and_jobs_that_end_at_once_never_pass_the_limit(on):
    """Six cards wait on a job, in every guise. Their jobs end while twenty starts race for what's left."""
    on.set_max_running(9);over=[];won=[];errors=[];cards=[]
    for i,(status,state) in enumerate([('running','waiting'),('waiting','blocked'),('ready','needs_input'),('failed','blocked'),('interrupted','working'),('waiting','blocked')]):
        w=on.add('workstream',title=f'c{i}');on.update(w.ref,status=status);cards.append(w.ref)
        on.set_meta(rt.PREFIX+w.ref,json.dumps(dict(ref=w.ref,state=state,jobs={JOB:{'seen':False}})))
    free=on.capacity()['free'];go=threading.Barrier(27)
    def run(what):
        def body():
            try:go.wait();what();over.append(on.running_count())
            except Exception as error:errors.append(error)
        return threading.Thread(target=body)
    def begin():
        if on.add('workstream',title='new',running_limit=on.max_running()) is not None:won.append(1)
    def goes_on(ref):
        # As a turn that Hermes started does it, which nothing can refuse, and as recovery and a send do.
        if cards.index(ref)%2:assert on.reopen(ref,running_limit=on.max_running())
        else:on.update(ref,status='running')
    threads=[run(begin) for _ in range(20)]+[run(lambda r=ref:goes_on(r)) for ref in cards]
    for t in threads:t.start()
    go.wait()
    for t in threads:t.join()
    assert not errors and max(over)<=9 and len(won)==free==3
    assert on.capacity()=={'limit':9,'held':9,'free':0,'working':8,'waiting':1,'needs_you':0,'unclear':0}


def test_over_the_limit_what_has_a_slot_goes_on_and_nothing_new_starts(on):
    on.set_max_running(1)
    for _ in range(2):on.update(on.add('workstream',title='x').ref,status='waiting')
    for ref in ('W1','W2'):on.set_meta(rt.PREFIX+ref,json.dumps(dict(ref=ref,state='blocked',jobs={JOB:{'seen':False}})))
    idle=on.add('workstream',title='idle').ref;on.update(idle,status='done')
    assert on.capacity()['free']==0 and starts(on)==0
    assert not on.reopen(idle,running_limit=1) and not on.reopen('W1',running_limit=1,nudge=True)
    assert on.reopen('W1',running_limit=1) and on.reopen('W2',running_limit=1)


# A sentence while its job runs (W103)

def test_a_report_beside_a_running_job_waits_and_is_still_heard(runtime,on,hermes,woken):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'Found a security gap; the fix is building.',None)
    assert snapshot(on)['state']=='waiting' and on.get('W1').status=='running' and on.capacity()['waiting']==1
    row,=call('work_list')['work'];assert 'security gap' in row['result']  # there to read, though its card runs
    line,=woken;assert 'security gap' in line and 'goes on by itself' in line and 'needs judgment' not in line and 'finished' not in line
    assert 'security gap' in on.get('W1').last_result and not on.get('W1').closed_at
    rt.reconcile(on,'W1',snapshot(on)['id']);assert len(woken)==1  # nothing more until its job ends
    admit(runtime,job);work.turn_started(WORKER);assert snapshot(on)['state']=='working' and len(woken)==1
    assert 'result' not in call('work_list')['work'][0]  # at work again: that was the last turn's


@pytest.mark.parametrize('case',['no job','told','failed job','failed turn','said blocked','unreadable job'])
def test_words_that_start_nothing_again_still_ask_its_bot(runtime,on,hermes,woken,case):
    assign(on,hermes)
    if case!='no job':job=launch(runtime,JOB,61)
    if case=='told':admit(runtime,job)
    if case=='failed job':job.exited=True;job.exit_code=1
    if case=='unreadable job':job.parent_session_id='other'
    end(runtime,'Both are merged.','blocked' if case=='said blocked' else None,failed=case=='failed turn')
    assert snapshot(on)['state']=='blocked' and len(woken)==1 and on.get('W1').status in ('waiting','failed')


# A new title (W99)

def rename(on,title='Accessibility pass'):
    assert call('work_send',{'ref':'W1','text':'Go on with the pass.','title':title})['ok'] and on.get('W1').title==title


@pytest.mark.parametrize('late',[False,True])
def test_a_new_title_is_no_other_work(runtime,on,hermes,late):
    """Sent with the words that start its turn, the title lands once that turn has begun."""
    assign(on,hermes);launch(runtime,JOB,61)
    if late:on.update('W1',title='Accessibility pass')
    else:end(runtime,'[SILENT]',None);rename(on);work.turn_started(WORKER);on.update('W1',title='And another')
    end(runtime,'[SILENT]',None);assert snapshot(on)['state']=='waiting'


@pytest.mark.parametrize('change',[dict(goal='Something else.'),dict(cwd='/elsewhere'),dict(repo='/other/repo')])
@pytest.mark.parametrize('said',['[SILENT]','The build runs.'])
def test_other_work_under_the_card_still_blocks_a_wait(runtime,on,hermes,woken,change,said):
    assign(on,hermes);launch(runtime,JOB,61);on.update('W1',title='Accessibility pass',**change)
    end(runtime,said,None);assert snapshot(on)['state']=='blocked'


@pytest.mark.parametrize('case,state',[('renamed','waiting'),('made unique','waiting'),('other work','blocked'),('no chat','blocked')])
def test_a_card_an_older_plugin_renamed(runtime,on,hermes,woken,case,state):
    assign(on,hermes);launch(runtime,JOB,61);w=on.get('W1')
    with on._db() as con:a=rt.get(con,'W1');del a['task'];rt.put(con,a)
    on.update('W1',title='Accessibility pass',**({'cwd':'/elsewhere'} if case=='other work' else {}))
    with sqlite3.connect(runtime.db) as db:
        db.execute('ALTER TABLE sessions ADD COLUMN title')
        if case!='no chat':db.execute('UPDATE sessions SET title=? WHERE id=?',(w.title+(' · 16f99d5dd893' if case=='made unique' else ''),WORKER))
    end(runtime,'[SILENT]',None);assert snapshot(on)['state']==state


def test_an_older_plugin_can_be_put_back(runtime,on,hermes):
    assign(on,hermes);w=on.get('W1');assert snapshot(on)['scope']==rt.token(w.goal,w.title,w.cwd,w.repo)


# A notice Hermes lost (W100)

def drop(runtime,job):
    """Hermes forgot it as another job started, and its watcher found nothing and left."""
    job.exited=True;job.exit_code=0;runtime.jobs.pop(job.id)


def read_itself(runtime,name,code=0,**result):
    with sqlite3.connect(runtime.db) as db:
        db.execute("INSERT INTO messages(session_id,role,content,tool_name,tool_call_id,timestamp) VALUES (?,'tool',?,'process_manage','c9',?)",(WORKER,json.dumps(dict(status='exited',exit_code=code,**result)),time.time()))
        db.execute("INSERT INTO messages(session_id,role,content,tool_calls,timestamp) VALUES (?,'assistant','',?,?)",(WORKER,json.dumps([dict(id='c9',function=dict(name='process_manage',arguments=json.dumps(dict(action='wait',session_id=name))))]),time.time()))


def test_a_waiting_owner_is_told_once_of_a_job_hermes_lost(runtime,on,home,hermes,woken):
    assign(on,hermes);job=launch(runtime,JOB,61);launch(runtime,NEXT,62);end(runtime,'[SILENT]',None);hermes.calls.clear();drop(runtime,job)
    rt.reconcile(on,'W1',snapshot(on)['id'])
    sent,=submitted_to(hermes,WORKER);assert 'Hermes lost the notice' in sent['text'] and 'restart' not in sent['text'] and on.get('W1').status=='running'
    work.turn_started(WORKER);said=note(home);assert JOB in said and NEXT not in said and 'Start again only' in said
    end(runtime,'[SILENT]',None);assert snapshot(on)['state']=='waiting' and not note(home)
    hermes.calls.clear();rt.reconcile(on,'W1',snapshot(on)['id']);assert not submitted_to(hermes,WORKER)
    assert not woken and not lines(on)  # as a notice that came: its bot isn't woken for it


@pytest.mark.parametrize('blocked',[False,True])
def test_nothing_takes_the_slot_of_a_card_while_it_is_brought_back(runtime,on,hermes,monkeypatch,blocked):
    """A start that comes in at each write of its recovery finds the bot full."""
    on.set_max_running(1);assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None)
    if blocked:block(on)
    drop(runtime,job);hermes.calls.clear();tried=[];real=on.__class__.update
    def update(self,*a,**k):
        done=real(self,*a,**k)
        tried.append(self.add('workstream',title='new',running_limit=1));return done
    monkeypatch.setattr(on.__class__,'update',update)
    rt.reconcile(on,'W1',snapshot(on)['id'])
    assert len(submitted_to(hermes,WORKER))==1 and tried and not any(tried) and on.get('W1').status=='running'


@pytest.mark.parametrize('case',['running','told','queued','watched','to be watched','read by id','read by its call','unreadable'])
def test_a_job_that_isnt_lost_starts_nothing(runtime,on,hermes,registry,woken,case):
    assign(on,hermes);job=launch(runtime,JOB,61);launch(runtime,NEXT,62);end(runtime,'[SILENT]',None);hermes.calls.clear()
    if case in ('told','queued'):admit(runtime,job)
    if case=='queued':
        with sqlite3.connect(runtime.db) as db:db.execute("UPDATE session_admissions SET status='queued',outcome=''")
    if case!='running':drop(runtime,job)
    if case=='watched':registry.watchers.add(JOB)
    if case=='to be watched':registry.reg.pending_watchers.append({'session_id':JOB})
    if case=='read by id':read_itself(runtime,JOB,session_id=JOB)
    if case=='read by its call':read_itself(runtime,JOB,command='make')
    if case=='unreadable':del registry.reg._finished
    assert (rt.dropped(JOB,snapshot(on)['jobs'][JOB]))==(case in ('told','queued','read by id','read by its call'))
    rt.reconcile(on,'W1',snapshot(on)['id']);assert not submitted_to(hermes,WORKER)
    if case in ('running','told','queued','read by id','read by its call'):
        assert snapshot(on)['state']=='waiting' and not woken and snapshot(on)['jobs'][JOB]['seen']==(case not in ('running','queued'))


def test_reading_another_jobs_exit_is_no_proof(runtime,on,hermes):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);hermes.calls.clear();drop(runtime,job)
    read_itself(runtime,NEXT,command='make');rt.reconcile(on,'W1',snapshot(on)['id']);assert len(submitted_to(hermes,WORKER))==1


def test_a_failure_it_saw_itself_is_still_told_once_the_record_is_gone(runtime,on,home,hermes):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);hermes.calls.clear();drop(runtime,job)
    read_itself(runtime,JOB,code=1,session_id=JOB);rt.reconcile(on,'W1',snapshot(on)['id'])
    assert len(submitted_to(hermes,WORKER))==1;work.turn_started(WORKER);assert JOB in note(home)


@pytest.mark.parametrize('blocked',[False,True])
def test_a_bot_that_asks_after_a_restart_isnt_asked_about_a_lost_notice(runtime,on,hermes,woken,blocked):
    """Nothing restarted. A notice that came would have started it without asking too."""
    on.set_after_restart('ask');assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None)
    if blocked:block(on)
    drop(runtime,job);hermes.calls.clear();rt.reconcile(on,'W1',snapshot(on)['id'])
    assert len(submitted_to(hermes,WORKER))==1 and on.get('W1').status=='running' and not woken


def test_words_beside_a_notice_lost_meanwhile_need_no_judgment(runtime,on,hermes,woken):
    assign(on,hermes);job=launch(runtime,JOB,61);drop(runtime,job);hermes.calls.clear();end(runtime,'Half of it is in.',None)
    assert snapshot(on)['state']=='waiting';line,=woken;assert 'Half of it' in line and 'needs judgment' not in line
    rt.reconcile(on,'W1',snapshot(on)['id']);assert len(submitted_to(hermes,WORKER))==1 and len(woken)==1


@pytest.mark.parametrize('reason,goes',[('job-receipt-missing',True),('needs-reconciliation',True),('job or dependency ownership uncertain',True),('recovery read limit reached',True),
    ('assignment deadline reached',False),('assignment settings changed',False),(f'process admission declined: {JOB}',False),('completion needs verification: x',False)])
def test_a_card_left_for_its_bot_on_purpose_stays(runtime,on,home,hermes,woken,reason,goes):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);block(on,reason);drop(runtime,job);hermes.calls.clear()
    rt.reconcile(on,'W1',snapshot(on)['id'])
    assert len(submitted_to(hermes,WORKER))==int(goes) and on.get('W1').status==('running' if goes else 'waiting')
    if not goes:
        assert on.capacity()['held']==0  # and its owner hears of the job once it works again
        on.update('W1',status='running');work.turn_started(WORKER);assert JOB in note(home)


def test_a_notice_hermes_refused_frees_the_slot_and_starts_nothing(runtime,on,home,hermes,woken):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);block(on);admit(runtime,job);hermes.calls.clear()
    with sqlite3.connect(runtime.db) as db:db.execute("UPDATE session_admissions SET outcome='refused'")
    rt.reconcile(on,'W1',snapshot(on)['id']);assert on.capacity()['held']==0==len(on.slots()) and not submitted_to(hermes,WORKER) and not woken
    assert not snapshot(on)['jobs'][JOB]['seen']  # nobody heard it, so it can't be passed over as done
    # Its owner's next turn is told, and neither that turn's wait nor its report is held back by it.
    on.update('W1',status='running');work.turn_started(WORKER);assert JOB in note(home)
    launch(runtime,NEXT,62);end(runtime,'[SILENT]',None);assert snapshot(on)['state']=='waiting' and on.capacity()['waiting']==1


@pytest.mark.parametrize('receipts',['read','locked','no table','unreadable'])
def test_a_refused_notice_holds_back_no_later_report_of_a_finished_card(runtime,on,home,hermes,woken,monkeypatch,receipts):
    assign(on,hermes);jobs=[launch(runtime,JOB,61),launch(runtime,NEXT,62)]
    for job in jobs:queued(runtime,job)
    end(runtime,'Merged, and both watchers are fixed.','completed')
    with sqlite3.connect(runtime.db) as db:db.execute("UPDATE session_admissions SET status='terminal',outcome='refused' WHERE instr(payload_json,?)>0",(NEXT,))
    rt.tend(on,'W1');admit(runtime,jobs[0])
    # The receipts are Hermes' own, on a busy host: not reading them can't undo the turn that starts.
    wrong={'locked':sqlite3.OperationalError('database is locked'),'no table':sqlite3.OperationalError('no such table: session_admissions'),
           'unreadable':ValueError('Expecting value')}.get(receipts)
    def told(*a):raise wrong
    with monkeypatch.context() as now:
        if wrong:now.setattr(rt,'told',told)
        work.turn_started(WORKER)
    assert snapshot(on)['state']=='working' and NEXT in note(home)
    end(runtime,'The second watcher found nothing.','completed');work.flush_wakes()
    assert on.get('W1').status=='done' and snapshot(on)['state']=='completed' and on.capacity()['held']==0
    assert not [t for t in woken if 'needs judgment' in t or 'blocked' in t]


@pytest.mark.parametrize('case',['nothing watches it','its watcher runs','Hermes says nothing','Hermes says nothing, later','an older record','forgotten'])
def test_a_failed_job_nobody_will_tell_of_frees_its_slot(runtime,on,home,hermes,woken,monkeypatch,registry,case):
    """Its bot was told it failed. Once no notice can come it starts nothing, so it can't keep a slot for good."""
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);job.exited=True;job.exit_code=2
    if case=='its watcher runs':registry.watchers.add(JOB)
    if case.startswith('Hermes says'):monkeypatch.delitem(sys.modules,'gateway.run_api')
    rt.reconcile(on,'W1',snapshot(on)['id']);work.flush_wakes();assert snapshot(on)['state']=='blocked' and len(woken)==1 and 'exit 2' in woken[0]
    if case=='forgotten':runtime.jobs.pop(JOB)
    if case.endswith('later'):
        a=snapshot(on);a['jobs'][JOB]['failure']['at']-=rt.UNTOLD+1;set_(on,jobs=a['jobs'])
    if case=='an older record':
        registry.watchers.add(JOB);a=snapshot(on);del a['jobs'][JOB]['failure']['at'];set_(on,jobs=a['jobs'])
    hermes.calls.clear();rt.tend(on,'W1')
    assert on.capacity()['held']==int(case in ('its watcher runs','Hermes says nothing','an older record'))
    a=snapshot(on);assert not submitted_to(hermes,WORKER) and len(woken)==1 and (not a['jobs'][JOB]['seen'] or JOB in a['lost'])  # its owner hasn't heard
    # A notice that comes after all is the owner's turn as ever.
    admit(runtime,job);job.exit_code=2;runtime.jobs[JOB]=job;on.update('W1',status='running');work.turn_started(WORKER)
    assert snapshot(on)['state']=='working' and on.capacity()['working']==1
    if case!='forgotten':assert JOB not in note(home)  # the turn it started isn't told that none will come


def test_each_notice_a_finished_card_is_still_due_keeps_its_slot(runtime,on,hermes,woken):
    """The first starts it again as new work; the second does so later, and its slot has to be there."""
    assign(on,hermes);jobs=[launch(runtime,JOB,61),launch(runtime,NEXT,62)]
    for job in jobs:queued(runtime,job)
    end(runtime,'Merged, and both watchers are fixed.','completed')
    assert on.get('W1').status=='done' and snapshot(on)['state']=='completed' and on.capacity()['waiting']==1;told=alerts(on);assert len(told)==1
    admit(runtime,jobs[0]);work.turn_started(WORKER);end(runtime,'[SILENT]',None)
    assert [n for n,j in snapshot(on)['jobs'].items() if not j['seen']]==[NEXT] and on.capacity()['waiting']==1
    admit(runtime,jobs[1]);work.turn_started(WORKER);end(runtime,'[SILENT]',None);w=on.get('W1')
    assert (w.status,w.last_result)==('done','Merged, and both watchers are fixed.') and alerts(on)==told and on.capacity()['held']==0


@pytest.mark.parametrize('state',['stopped','resolved'])
def test_what_was_stopped_or_put_away_leaves_no_job_behind(runtime,on,hermes,state):
    assign(on,hermes);launch(runtime,JOB,61);set_(on,state=state);on.update('W1',status='running',reopened_at=time.time(),turn_at=time.time())
    rt.begin(on,on.get('W1'),on.get('W1').turn_at);assert snapshot(on)['state']=='working' and not snapshot(on)['jobs']


def test_a_process_without_the_jobs_leaves_a_card_alone(runtime,on,hermes,monkeypatch):
    assign(on,hermes);launch(runtime,JOB,61);end(runtime,'[SILENT]',None);block(on);rt._alarms.clear()
    monkeypatch.setattr(rt,'registry',lambda:None);rt.tend(on,'W1');assert not rt._alarms and on.capacity()['held']==1


def test_a_job_lost_while_its_owner_works_doesnt_stop_the_next_wait(runtime,on,home,hermes,woken):
    assign(on,hermes);job=launch(runtime,JOB,61);launch(runtime,NEXT,62);drop(runtime,job);hermes.calls.clear()
    end(runtime,'[SILENT]',None);assert snapshot(on)['state']=='waiting' and not woken
    rt.reconcile(on,'W1',snapshot(on)['id']);assert len(submitted_to(hermes,WORKER))==1
    work.turn_started(WORKER);assert JOB in note(home)


def test_a_card_the_lost_notice_left_blocked_goes_on(runtime,on,home,hermes,woken):
    """W100 itself: each wait after the lost notice was refused, and it sat there though another job still ran."""
    assign(on,hermes);job=launch(runtime,JOB,61);launch(runtime,NEXT,62);end(runtime,'[SILENT]',None);block(on,'job-receipt-missing');drop(runtime,job)
    hermes.calls.clear();rt.reconcile(on,'W1',snapshot(on)['id']);assert len(submitted_to(hermes,WORKER))==1
    work.turn_started(WORKER);assert JOB in note(home);end(runtime,'[SILENT]',None);assert snapshot(on)['state']=='waiting'


def test_a_finished_report_isnt_called_done_over_a_job_nobody_knows_of(runtime,on,hermes,woken):
    assign(on,hermes);job=launch(runtime,JOB,61);drop(runtime,job);end(runtime,'All merged.','completed')
    assert snapshot(on)['state']=='blocked' and not on.get('W1').closed_at and not runtime.messages[BOT_CHAT]


@pytest.mark.parametrize('tool,call,when,held',[('terminal',rt.CELL+'4880e71d',-60,False),('terminal',rt.CELL+'4880e71d',60,True),('terminal','toolu_1',-60,True)])
def test_a_call_an_earlier_turns_code_cell_never_closed(runtime,on,hermes,tool,call,when,held):
    """W100 too: with the lost notice settled, its final report would have been kept back by one of these."""
    assign(on,hermes);on.update('W1',host='1:1000.000')  # one Hermes all along
    with on._db() as con:con.execute("INSERT INTO steps(ref,session_id,tool_call_id,tool,started_at) VALUES ('W1',?,?,?,?)",(WORKER,call,tool,snapshot(on)['turn']+when))
    with on._db(write=False) as con:a=rt.get(con,'W1');a['created']-=120;assert rt.unsafe(on,con,a,rt.current(con,rt.get(con,'W1')),after=True)==('open-step' if held else '')


@pytest.mark.parametrize('when,sent',[(-60,1),(0,0)])
def test_a_restart_only_asks_about_a_cell_its_last_turn_was_in(runtime,on,home,hermes,monkeypatch,when,sent):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None)
    with on._db() as con:con.execute("INSERT INTO steps(ref,session_id,tool_call_id,tool,started_at) VALUES ('W1',?,?,'terminal',?)",(WORKER,rt.CELL+'4880e71d',on.get('W1').turn_at+when))
    died(runtime,on,job);new_hermes(on,hermes,monkeypatch);recover(home,on)
    assert len(submitted_to(hermes,WORKER))==sent and on.get('W1').status==('running' if sent else 'interrupted')


# What frees a slot

@pytest.mark.parametrize('how',['told','stopped','read','lost'])
@pytest.mark.parametrize('status,state,intent',[('ready','needs_input','needs_input'),('failed','blocked',''),('waiting','blocked','blocked'),('interrupted','working','')])
def test_a_card_that_needs_somebody_gives_its_slot_back_quietly(runtime,on,home,hermes,registry,monkeypatch,woken,how,status,state,intent):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);set_(on,state=state,intent=intent);on.update('W1',status=status)
    hermes.calls.clear();a=snapshot(on);rt.reconcile(on,'W1',a['id']);assert on.capacity()['waiting']==1  # its job still runs
    if how=='told':admit(runtime,job)
    if how=='stopped':job.exited=True;job.exit_code=-15;job.completion_reason='killed';job.termination_source='process.kill'
    if how=='read':job.exited=True;job.exit_code=0;monkeypatch.setattr(rt,'read_by_owner',lambda *a:7)
    if how=='lost':drop(runtime,job)
    rt.reconcile(on,'W1',a['id'])
    assert on.capacity()['held']==0 and on.get('W1').status==status and snapshot(on)['state']==state
    assert not submitted_to(hermes,WORKER) and not woken
    on.update('W1',status='running');work.turn_started(WORKER);assert (JOB in note(home))==(how=='lost')  # told when it next works


def test_a_card_is_looked_after_from_the_end_of_its_turn(runtime,on,hermes,woken):
    assign(on,hermes);launch(runtime,JOB,61);end(runtime,'Look at this.','needs_input')
    assert on.get('W1').status=='ready' and [k for k in rt._alarms if k[1]=='W1']


# A restart (W89)

def blocked_by_a_wait(runtime,on,hermes,monkeypatch,**changes):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);block(on,'job-receipt-missing',**changes)
    died(runtime,on,job);new_hermes(on,hermes,monkeypatch)
    return job


def test_a_card_marked_blocked_goes_on_once_when_a_restart_took_its_job(runtime,on,home,hermes,monkeypatch,woken):
    blocked_by_a_wait(runtime,on,hermes,monkeypatch);recover(home,on)
    sent,=submitted_to(hermes,WORKER);assert 'waiting for background jobs' in sent['text'] and on.get('W1').status=='running'
    work.turn_started(WORKER);assert JOB in note(home)
    launch(runtime,NEXT,62);end(runtime,'[SILENT]',None);assert snapshot(on)['state']=='waiting' and not note(home)
    hermes.calls.clear();work._swept.clear();recover(home,on);work.flush_wakes();assert not submitted_to(hermes,WORKER)
    line,=woken;assert 'so it was continued' in line and 'blocked' not in line and 'needs judgment' not in line  # as for one that ran


def test_a_notice_that_comes_after_all_repeats_nothing(runtime,on,home,hermes,monkeypatch,woken):
    job=blocked_by_a_wait(runtime,on,hermes,monkeypatch);recover(home,on);work.turn_started(WORKER);assert JOB in note(home)
    launch(runtime,NEXT,62);end(runtime,'[SILENT]',None);hermes.calls.clear()
    for _ in range(2):admit(runtime,job);rt.reconcile(on,'W1',snapshot(on)['id'])
    assert not submitted_to(hermes,WORKER) and snapshot(on)['jobs'][JOB]['seen']


@pytest.mark.parametrize('case',['told','queued','other hermes','worker blocked','said done','needs review','open question','failed before'])
def test_a_restart_starts_nothing_else(runtime,on,home,hermes,monkeypatch,woken,case):
    changes={'worker blocked':dict(intent='blocked'),'said done':dict(intent='completed')}.get(case,{})
    job=blocked_by_a_wait(runtime,on,hermes,monkeypatch,**changes)
    if case in ('told','queued'):admit(runtime,job);job.pid=None
    if case=='queued':
        with sqlite3.connect(runtime.db) as db:db.execute("UPDATE session_admissions SET status='queued',outcome=''")
    if case=='other hermes':monkeypatch.setattr(work,'_hosted_elsewhere',lambda host:host==OLD)
    if case=='needs review':on.update('W1',progress={'ready':True})
    if case=='open question':on.proposal_add(['W1'],'Approve?')
    if case=='failed before':
        with on._db() as con:a=rt.get(con,'W1');a['jobs'][JOB]['failure']=dict(exit=1,turn=a['turn']);rt.put(con,a)
    recover(home,on)
    assert not submitted_to(hermes,WORKER) and on.get('W1').status=='waiting' and snapshot(on)['state']=='blocked' and not woken
    assert on.capacity()['held']==int(case in ('queued','other hermes'))  # those can still start it


def test_the_users_own_marks_stay(runtime,on,home,hermes,monkeypatch):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);block(on);on.update('W1',pinned_at=5.0,left_alone_at=6.0)
    died(runtime,on,job);new_hermes(on,hermes,monkeypatch);recover(home,on)
    w=on.get('W1');assert (w.pinned_at,w.left_alone_at,w.closed_at)==(5.0,6.0,0.0)


def test_a_bot_that_asks_first_still_asks_and_the_slot_is_free(runtime,on,home,hermes,monkeypatch):
    assign(on,hermes);job=launch(runtime,JOB,61);end(runtime,'[SILENT]',None);block(on);on.set_after_restart('ask')
    died(runtime,on,job);new_hermes(on,hermes,monkeypatch);recover(home,on)
    assert not submitted_to(hermes,WORKER) and on.get('W1').status=='interrupted' and any('asks first' in t for t in lines(on))
    rt.reconcile(on,'W1',snapshot(on)['id']);assert on.capacity()['held']==0
    on.update('W1',status='running');work.turn_started(WORKER);assert JOB in note(home)


def test_a_full_bot_gets_all_its_work_back(on):
    """Everything a restart cut off had a slot. Cards that go on by themselves don't take it from one that was mid-turn."""
    on.set_max_running(2)
    for ref,status in (('W1','interrupted'),('W2','waiting'),('W3','waiting')):on.add('workstream',title='x');on.update(ref,status=status)
    for ref in ('W2','W3'):on.set_meta(rt.PREFIX+ref,json.dumps(dict(ref=ref,state='blocked',jobs={JOB:{'seen':False}})))
    assert not on.reopen('W1',running_limit=2) and on.reopen('W1',running_limit=2,back=True)
    assert on.reopen('W2',running_limit=2,back=True) and on.reopen('W3',running_limit=2,back=True) and starts(on)==0
