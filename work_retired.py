"""Only retire a wait obligation, never certify a successful effect."""
from contextlib import closing
import json
import sqlite3
from . import work_runtime as rt
from .work_intent import stands


def cancellation(db,con,a,name,entry,until):
    sid=a['session']
    launch,=con.execute("SELECT * FROM steps WHERE ref=? AND session_id=? AND tool_call_id=? AND tool='terminal' AND outcome='ok'",(a['ref'],sid,entry['call']))
    if not a['created']<=launch['started_at']<=entry['started']<=launch['ended_at']<until:return None
    started,=db.execute("SELECT id,content FROM messages WHERE session_id=? AND role='tool' AND tool_name='terminal' AND tool_call_id=? ORDER BY id LIMIT 1",(sid,entry['call']))
    data=json.loads(started['content'])
    if (data.get('session_id')!=name or data.get('notify_on_complete') is not True or data.get('exit_code')!=0
            or type(data.get('pid')) is not int or data.get('error')):return None
    killed,=db.execute(f"""SELECT min(id) AS id,tool_call_id,content,timestamp FROM messages WHERE session_id=? AND role='tool'
        AND tool_name='process_manage' AND id>? AND instr(content,?)>0 AND timestamp<=? AND {stands(db,call=True)}
        AND json_valid(content) AND json_extract(content,'$.status')='killed' GROUP BY tool_call_id""",(sid,started['id'],name,until))
    result=json.loads(killed['content'])
    if (result.get('session_id')!=name or result.get('termination_source')!='process.kill'
            or result.get('completion_reason')!='killed' or result.get('error') or not killed['tool_call_id']):return None
    step,=con.execute("SELECT * FROM steps WHERE ref=? AND session_id=? AND tool_call_id=?",(a['ref'],sid,killed['tool_call_id']))
    if (step['tool']!='process_manage' or step['outcome']!='ok'
            or not launch['ended_at']<step['started_at']<=step['ended_at']<until):return None
    calls,=db.execute("SELECT tool_calls FROM messages WHERE session_id=? AND role='assistant' AND id>? AND id<? AND instr(tool_calls,?)>0",(sid,started['id'],killed['id'],killed['tool_call_id']))
    call,=[x['function'] for x in json.loads(calls[0]) if x.get('id')==killed['tool_call_id']]
    args=json.loads(call['arguments']);target={'action':'kill','session_id':name}
    if not ((call['name']=='tool_call' and args=={'calls':[{'name':'process_manage','arguments':target}]})
            or (call['name']=='process_manage' and args==target)):return None
    return dict(launch=started['id'],kill=killed['id'],pid=data['pid'])


def proof(home,con,a,w,began):
    if (not w or w.status not in ('running','interrupted') or w.session_id!=a['session'] or w.closed_at or w.reopened_at or a['state'] not in ('working','blocked')
            or w.coordinator!=a['chat'] or began>=a['until'] or a.get('uncertain')
            or rt.token(w.goal,w.title,w.cwd,w.repo)!=a['scope']):return {}
    sid=a['session']
    send=con.execute("""SELECT o.* FROM outbox o JOIN events e ON e.ref=o.ref AND e.source='outbox:'||o.id
          WHERE o.ref=? AND o.kind='send' AND o.target=? AND o.own=0 AND (e.who='coordinator' OR e.who GLOB 'W[0-9]*') AND e.kind='sent'
          AND o.created_at>=? AND o.accepted_at BETWEEN o.created_at AND ? AND o.outcome IN ('queued','accepted')
          ORDER BY o.created_at DESC LIMIT 1""",(a['ref'],sid,a['created'],began)).fetchone()
    if not send:return {}
    candidates={k:j for k,j in a['jobs'].items() if not j['seen'] and not j.get('failure') and j['started']<send['created_at']}
    if not candidates:return {}
    with closing(sqlite3.connect((home/'state.db').as_uri()+'?mode=ro',uri=True,timeout=.3)) as db:
        db.row_factory=sqlite3.Row
        msg,=db.execute(f"SELECT min(id) AS id,display_metadata,{stands(db)} AS kept FROM messages WHERE session_id=? AND role='user' AND content=? AND timestamp BETWEEN ? AND ? GROUP BY timestamp",(sid,send['text'],send['created_at'],began))
        req=json.loads(msg['display_metadata'])['submission_id']
        if not rt.re.fullmatch('conduit-plugin-[a-f0-9]{32}',req):return {}
        adm,=db.execute("SELECT payload_json,status,outcome FROM session_admissions WHERE target_session_id=? AND request_id=?",(sid,req))
        if json.loads(adm[0])!={'text':send['text']} or not (adm[1]=='started' or (msg['kept'] and adm[1]=='terminal' and adm[2]=='completed')):return {}
        matches={}
        for name,entry in candidates.items():
            try:
                receipt=cancellation(db,con,a,name,entry,send['created_at'])
                if receipt:matches[name]=dict(receipt,handoff=msg['id'],generation=a['id'])
            except (ValueError,AttributeError,IndexError,KeyError,TypeError):continue
        return matches


def delivered(db,sid,name,started):
    if type(started) not in (float,int) or not started>0:return None
    key=json.dumps(['completion',name,started],separators=(',',':'))
    matches=[]
    for req,principal,payload in db.execute("""SELECT request_id,principal_id,payload_json FROM session_admissions
            WHERE target_session_id=? AND status='terminal' AND outcome='completed' AND instr(payload_json,?)>0""",(sid,name)):
        obj=json.loads(payload);meta=obj.get('local_automation_v1',{})
        if (not meta.get('route') or principal!='automation:'+meta['route'] or meta.get('identity')!=req
                or meta.get('owner')!=sid or meta.get('target')!=sid or meta.get('resumes_parent') is not True
                or meta.get('display_kind')!='process_complete' or not isinstance(meta.get('identities',[req]),list)
                or key not in meta.get('identities',[req])):continue
        matches.extend(db.execute(f"SELECT min(id) FROM messages WHERE role='user' AND {stands(db)} AND session_id=? AND display_kind='process_complete' AND content=? AND timestamp>=? GROUP BY timestamp",(sid,obj['text'],started)))
    return matches[0][0] if len(matches)==1 else None


def reconcile(home,con,a,w,began):
    # Only on the owner's next real turn; never mutate parked work on load.
    reg=rt.registry()
    if (not reg or not w or w.session_id!=a['session'] or w.status not in ('running','interrupted') or w.closed_at or w.reopened_at or began>=a['until'] or a.get('uncertain')
            or a['state'] not in ('working','blocked') or w.coordinator!=a['chat']
            or rt.token(w.goal,w.title,w.cwd,w.repo)!=a['scope'] or not any(not e['seen'] for e in a['jobs'].values())):return
    try:matches=proof(home,con,a,w,began)
    except (ValueError,AttributeError,IndexError,TypeError,KeyError,sqlite3.Error):matches={}
    for name,entry in a['jobs'].items():
        if entry['seen'] or entry.get('failure'):continue
        job=reg.get(name);receipt=matches.get(name)
        if job is not None:
            if (not receipt or job.exited is not True or job.parent_session_id!=a['session'] or job.pid!=receipt['pid']
                    or rt.identity(job)!=entry['identity'] or getattr(job,'completion_reason',None)!='killed'):continue
        if receipt:
            entry.update(seen=True,retired=receipt)
            rt.trace(con,a['ref'],'owner-cancel-reconciled',handle=name,**receipt)
        elif job is None:
            # Evicted registry entry: a consumed automation is transport proof
            # only, not a zero exit. Unknown exits still prevent direct finals.
            try:
                with closing(sqlite3.connect((home/'state.db').as_uri()+'?mode=ro',uri=True,timeout=.3)) as db:
                    mid=delivered(db,a['session'],name,entry['started'])
            except (ValueError,AttributeError,IndexError,TypeError,KeyError,sqlite3.Error):continue
            if mid:
                entry.update(seen=True,retired={'delivered':mid,'generation':a['id']})
                rt.trace(con,a['ref'],'owner-delivery-reconciled',handle=name,message=mid)


def duplicate(store,w,line):
    # Acknowledge only the exact same already delivered wait refusal, never
    # new worker prose, other alerts or a pending/refused delivery.
    try:
        with store._db() as con:
            a=rt.get(con,w.ref)
            if not a or a['state']!='blocked' or not rt.current(con,a) or w.closed_at:return False
            handle=denied_handle(con,a)
            if not handle or handle not in line:return False
            prior=con.execute("SELECT created_at FROM outbox WHERE kind='line' AND text=? AND target=? AND outcome IN ('accepted','queued') ORDER BY created_at DESC LIMIT 1",(line,a['chat'])).fetchone()
            if not prior or prior[0]<max(a['created'],w.reopened_at) or rt.time.time()-prior[0]>300:return False
            if not con.execute("SELECT 1 FROM outbox WHERE kind='wake' AND target=? AND created_at>=? AND accepted_at>0 AND outcome IN ('accepted','queued') AND instr(text,?)>0",(a['chat'],prior[0],line)).fetchone():return False
            if con.execute("SELECT 1 FROM events WHERE ref=? AND at>?  AND (kind NOT IN ('runtime','ended','status_repeat') OR (kind='runtime' AND text NOT IN ('owner-turn','intent-denied','evidence-unavailable','wait-handle-unconfirmed','wait-alert-repeat')) OR (kind='ended' AND text NOT IN ('Still working.','[SILENT]')))",(w.ref,prior[0])).fetchone():return False
            if con.execute("SELECT 1 FROM steps WHERE ref=? AND started_at>?",(w.ref,prior[0])).fetchone():return False
            if con.execute("SELECT 1 FROM proposals WHERE status='open' OR answered_at>?",(prior[0],)).fetchone():return False
            if con.execute("SELECT 1 FROM work WHERE kind='ask_out' AND updated_at>?",(prior[0],)).fetchone():return False
            rt.trace(con,w.ref,'wait-alert-repeat',generation=a['id'])
            return True
    except Exception:return False

def denied_handle(con,a):
    rows=con.execute("SELECT text,detail FROM events WHERE ref=? AND kind='runtime' AND at>=? AND text IN ('intent-denied','wait-handle-unconfirmed','wait-bound') ORDER BY id DESC LIMIT 2",(a['ref'],a['turn'])).fetchall()
    if [x[0] for x in rows]!=['intent-denied','wait-handle-unconfirmed']:return ''
    denial=json.loads(rows[0][1]);proof=json.loads(rows[1][1]);handle=proof.get('handle')
    if (denial.get('gate')=='job-identity' and denial.get('requested')=='waiting'
            and proof.get('generation')==a['id'] and handle in a['jobs'] and not a['jobs'][handle]['seen']):return handle
    return ''
