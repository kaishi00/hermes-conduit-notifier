"""Batched exit-only prerequisites. Never classify a command or its prose."""
from contextlib import closing
import json
import sqlite3
import time
from . import work_runtime as rt, work_store


SCHEMA={'type':'array','items':{'type':'string'},'maxItems':32,
        'description':'With assignment=waiting only. Exact notified process IDs whose zero exit needs NO output inspection or action while another job runs. Never for review/watch gates, commands hiding failures, evidence to inspect or uncertain work. All other results wake immediately.'}


def bind(a,names):
    if not isinstance(names,list) or len(names)>32 or not all(isinstance(k,str) and k in a['jobs'] and not a['jobs'][k]['seen'] for k in names):return False
    if len(names)!=len(set(names)):return False
    a['exit_only']={k:a['jobs'][k]['identity'] for k in names}
    return True


def phase(store,w):
    if w.closed_at or w.status not in ('running','starting') or not rt.enabled(store.home):return ''
    try:
        with store._db(write=False) as con:
            a=rt.get(con,w.ref)
            if a and rt.current(con,a) and a['session']==w.session_id and a['turn']==w.turn_at:
                return a['state']
    except Exception:pass
    return ''


def packet(home,sid,text):
    # One currently executing local process admission. Native folds include
    # every identity; no trusting a completion-looking string from a user.
    with closing(sqlite3.connect((home/'state.db').as_uri()+'?mode=ro',uri=True,timeout=.3)) as db:
        row,=db.execute("SELECT admission_id,request_id,principal_id,payload_json,intent FROM session_admissions WHERE target_session_id=? AND status='started'",(sid,))
        adm,rid,principal,raw,intent=row
        obj=json.loads(raw);i=obj['local_automation_v1']
        if (intent!='queue' or set(obj)!={'text','local_automation_v1'} or obj['text']!=text
                or set(i)-{'display_kind','display_text','identity','identities','owner','target','route','resumes_parent'}
                or i['owner']!=sid or i['target']!=sid or i['identity']!=rid or principal!='automation:'+i['route']
                or i['resumes_parent'] is not True or i['display_kind']!='process_complete'):return None
        ids=i.get('identities',[rid])
        if not isinstance(ids,list) or not 1<=len(ids)<=32 or len(ids)!=len(set(ids)) or rid not in ids:return None
        return adm,i['route'],ids


def choose(home,a,route,ids):
    selected=[];remaining=False
    for name,j in a['jobs'].items():
        key=json.dumps(['completion',name,j['started']],separators=(',',':'))
        if 'failure' in j and not j['seen']:return None
        if key not in ids and j['seen']:continue
        job,status=rt.inspect_job(home,a,name,j)
        if job.session_key!=route:return None
        if key in ids:
            if (status!='pending' or job.exited is not True or type(job.exit_code) is not int or job.exit_code!=0
                    or a['exit_only'].get(name)!=j['identity']):return None
            selected.append(name)
        elif status=='running':remaining=True
        elif status!='delivered':return None
    return selected if remaining and len(selected)==len(ids) else None


def defer(home,kwargs):
    sid=kwargs.get('session_id');text=kwargs.get('user_message');history=kwargs.get('conversation_history')
    if not (sid and isinstance(text,str) and text.startswith('[IMPORTANT:') and history and rt.enabled(home)):return False
    try:
        last=history[-1]
        if (last.get('role')!='user' or last.get('content')!=text or last.get('display_kind') not in (None,'process_complete')
                or last.get('attachments') or last.get('absorbed_message_uids') or kwargs.get('parent_session_id')):return False
        proof=packet(home,sid,text)
        if not proof:return False
        adm,route,ids=proof
        from . import work_tool as t
        owner,w=t._workstream(sid)
        if not w or owner!=home or not rt.work_worker_ask.allowed(home,sid,w,w.coordinator):return False
        store=work_store.Store(home)
        if not rt.coordinated(store) or t._shown_untold(store,w.ref) or t._call_on(home,w.coordinator):return False
        with store._db() as con:
            a=rt.get(con,w.ref)
            if (not a or not a.get('exit_only') or a['state'] not in ('waiting','recovering') or a['intent']
                    or time.time()>=a['until'] or rt.current(con,a)!=w or w.error or w.progress.get('ready') or w.progress.get('screen')
                    or a.get('uncertain') or a['scope']!=rt.token(w.goal,w.title,w.cwd,w.repo)
                    or a['frontier']!=rt.frontier(con,w) or rt.pending_asks(con,a)
                    or rt.held(con,w)):return False
            selected=choose(home,a,route,ids)
            if not selected or packet(home,sid,text)!=proof:return False
            if con.execute("SELECT 1 FROM events WHERE ref=? AND kind IN ('flag','failed','unconfirmed_overlap') AND at>=?",(w.ref,a['turn'])).fetchone():return False
            kept=a.setdefault('deferred',{})
            for k in selected:
                receipt=dict(admission=adm,digest=rt.token(text),identity=a['jobs'][k]['identity'],exit_code=0)
                if k in kept and kept[k]!=receipt:return False
                kept[k]=receipt
            rt.save(con,a,a['state'],'prerequisite-retained')
            rt.trace(con,w.ref,'worker-veto',admission=adm,processes=selected)
        return True
    except Exception:
        return False  # never suppress on unavailable identity, lock or proof


def context(home,sid):
    """What the turn is told of them. A registry that can't be read costs this note, never the turn's others."""
    try:return _context(home,sid)
    except Exception:
        rt.log.warning('assignment: prerequisites not presented',exc_info=True)
        return ''


def _context(home,sid):
    from . import work_tool as t
    if not sid or not rt.enabled(home):return ''
    owner,w=t._workstream(sid)
    if owner!=home or not w:return ''
    store=work_store.Store(home)
    with store._db(write=False) as con:
        a=rt.get(con,w.ref)
        if not a or not a.get('deferred') or a['state']!='working' or not rt.current(con,a):return ''
        jobs=[k for k,d in a['deferred'].items() if d['identity']==a['jobs'][k]['identity'] and d['exit_code']==0]
    with store._db() as con:
        if rt.get(con,w.ref)!=a or not rt.current(con,a):return ''
        a['presented']=a['turn']
        rt.save(con,a,'working','prerequisites-presented')
        return 'Retained exit-only prerequisites (already completed, do not rerun): '+', '.join(k+' exit 0' for k in jobs)+'. Not review clearance.'
