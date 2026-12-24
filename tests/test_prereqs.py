"""Only exact typed success batches with a remaining job can defer."""
import json
import sqlite3
from importlib import import_module
import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,assign,launch,snapshot,end,call,WORKER

p=import_module(work.__package__+'.work_prereqs')


@pytest.mark.parametrize('mode',['pure','mixed','last','user','stop','expired','output','flag','failed','unknown','decision','restart','changed','foreign','duplicate','identity','pending','stale','partial'])
def test_folds(runtime,home,on,hermes,mode):
    assign(on,hermes)
    jobs=[launch(runtime,'proc_'+h,30+n) for n,h in enumerate(('a3e4d0b7928d','44184d3706f9','0b9aa08dd4f6'))]
    assert not call('work_progress',dict(assignment='waiting',exit_only=['unknown']),WORKER)['ok']
    chosen=[j.id for j in jobs[:1 if mode=='output' else 2]]
    assert call('work_progress',dict(assignment='waiting',exit_only=chosen),WORKER)['ok']
    end(runtime,'[SILENT]',None)
    assert p.phase(on,on.get('W1'))=='waiting'
    two=jobs[:2]
    for job in two:job.exited=True;job.exit_code=0
    ids=[json.dumps(['completion',j.id,j.started_at],separators=(',',':')) for j in two]
    text='[IMPORTANT: folded]';meta=dict(owner=WORKER,target=WORKER,identity=ids[-1],identities=ids,route='route',resumes_parent=True,display_kind='process_complete')
    if mode=='mixed':ids.append('other')
    if mode=='duplicate':ids.append(ids[0])
    if mode=='foreign':meta['target']='other'
    if mode=='last':jobs[-1].exited=True;jobs[-1].exit_code=0
    if mode=='failed':jobs[0].exit_code=1
    if mode=='identity':jobs[0].pid+=1
    if mode=='unknown':jobs[0].exit_code=None
    if mode=='decision':on.proposal_add('W1','Continue?')
    if mode=='flag':on.event_add('W1','flag','watch','Conflict')
    if mode=='changed':on.update('W1',title='changed')
    if mode=='stop':rt.stop(on,'W1')
    if mode=='expired':
        with on._db() as con:
            a=rt.get(con,'W1');a['until']=0;rt.save(con,a,'waiting','expired')
    if mode=='restart':
        rt.shutdown();on.update('W1',status='interrupted');work._recover(home,on,None,['W1']);rt.recover(on)
    with sqlite3.connect(runtime.db) as db:
        db.execute('ALTER TABLE session_admissions ADD COLUMN admission_id')
        db.execute('ALTER TABLE session_admissions ADD COLUMN intent')
        db.execute('INSERT INTO session_admissions VALUES(NULL,?,?,?,?,?,?,?,?)',(WORKER,'user' if mode=='user' else 'automation:route',meta['identity'],'terminal' if mode=='stale' else 'started','',json.dumps(dict(local_automation_v1=meta,text=text)),'test','queue'))
    args=dict(session_id=WORKER,user_message=text,conversation_history=[dict(role='user',content=text)])
    if mode=='partial':args['conversation_history'][0]['content']+=' also user'
    if mode=='pending':jobs[1].exited=False;jobs[1].exit_code=None
    assert p.defer(home,args)==(mode in ('pure','restart'))
    if mode not in ('pure','restart'):
        assert not snapshot(on).get('deferred');return
    assert p.defer(home,args) and len(snapshot(on)['deferred'])==2
    tool=work;tool.turn_ended(WORKER,'[SILENT]');tool.turn_finished(WORKER,failed=False,interrupted=False)
    assert rt.state(on,'W1') in ('waiting','recovering')
    tool.turn_started(WORKER)
    assert p.phase(on,on.get('W1'))=='working'
    note=p.context(home,WORKER)
    assert all(k+' exit 0' in note for k in chosen)
    assert not p.defer(home,args)
