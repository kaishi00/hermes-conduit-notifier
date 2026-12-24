"""Opt-in wait reconciliation and evidence for speculative cross-work flags."""
import hashlib
import json
import re
import sqlite3
import sys
import time
from contextlib import closing

from . import work_passive, work_store


def process(home, work, handle):
    """Look up only the exact recorded launch, never PID existence or a model's status claim."""
    from . import work_intent, work_tool as t
    try:
        if not work_passive.enabled(home) or not handle or not work.session_id:
            return None, None
        module = sys.modules.get('terminal_backends.process_registry') or sys.modules.get('tools.process_registry')
        if module is None:
            return None, None
        job = module.process_registry.get(handle)
        now = time.time()
        if (not job or job.id != handle or job.parent_session_id != work.session_id or not job.owner_task_id
                or job.detached is not False or type(job.pid) is not int or job.pid <= 0
                or not work.created_at <= job.started_at <= now or work.reopened_at > job.started_at):
            return None, None
        with closing(sqlite3.connect((home/'state.db').as_uri()+'?mode=ro',uri=True,timeout=0.5)) as db:
            rows = db.execute(f"SELECT content,timestamp FROM (SELECT min(rowid),content,timestamp FROM messages WHERE session_id=? AND {work_intent.stands(db,call=True)} "
                              "AND role='tool' AND tool_name='terminal' AND tool_call_id!='' AND instr(content,?)>0 GROUP BY tool_call_id LIMIT 2)",
                              (work.session_id,handle)).fetchall()
        (raw, at), = rows
        data = json.loads(raw)
        if (data['session_id'] != handle or type(data['pid']) is not int or data['pid'] != job.pid
                or data.get('error') or data.get('exit_code') != 0 or data.get('notify_on_complete') is not True
                or not 0 <= at-job.started_at < 120):
            return None, None
        if job.exited is True and type(job.exit_code) is int:
            return None, job.exit_code
        remaining = t._PROCESS_LIMIT - (now-job.started_at)
        if not 0 < remaining <= t._PROCESS_LIMIT:
            return None, None
        owner = t._live_owner(handle, work.session_id)
        if owner and owner.started == job.started_at and owner.task == job.owner_task_id:
            return t._Rejoin(work.turn_at,owner,time.monotonic()+remaining), None
    except Exception:
        pass
    return None, None


def uncertainty(store, work, handle, began, line):
    """One outstanding verification question per unchanged job generation, not a failed job."""
    if not began or work.turn_at != began or not handle:
        return False
    with store._db() as con:
        row = con.execute('SELECT * FROM work WHERE ref=?',(work.ref,)).fetchone()
        if not row or work_store._work(row) != work or work.status != 'running' or work.closed_at:
            return False
        # Any new activity affecting authority, sequencing, or the result breaks dedup.
        changes = [con.execute(query, params).fetchone()[0] for query,params in (
            ("SELECT max(id) FROM events WHERE ref=? AND kind!='notification_check'", (work.ref,)),
            ('SELECT max(ended_at) FROM steps WHERE ref=?',(work.ref,)),
            ('SELECT max(max(created_at,answered_at)) FROM proposals',()),
            ("SELECT max(updated_at) FROM work WHERE kind!='workstream'",()))]
        stamp = hashlib.sha256(json.dumps([work.ref,work.session_id,work.reopened_at,work.progress,
                                           work.created_at,work.coordinator,handle,line,changes],sort_keys=True).encode()).hexdigest()
        key = 'notification-check:' + stamp
        item = 'check-' + stamp
        prior = con.execute("SELECT outcome FROM outbox WHERE id=? AND target=? AND text=?",(item,work.coordinator,line)).fetchone()
        if prior and prior[0] in ('accepted','queued',''):
            # A pending row survives a restart, and retains its original delivery attempt.
            send = False
        elif prior:
            return False
        else:
            con.execute("INSERT INTO events(ref,kind,who,source,text,at,key) VALUES (?,'notification_check','plugin',?,?,?,?)",
                        (work.ref,handle,line,time.time(),key))
            con.execute("INSERT INTO outbox(id,ref,kind,target,text,created_at,host) VALUES (?,?,'line',?,?,?,?)",
                        (item,work.ref,work.coordinator,line,time.time(),work_store.host_stamp()))
            send = True
        con.execute("UPDATE work SET status='interrupted',error='',updated_at=? WHERE ref=?",(time.time(),work.ref))
    if send:
        from . import work_tool
        work_tool._queue_wake(store.home,work.coordinator,line,item=item)
    return True


# Evidence comes from the two records, never the helper's invented explanation.
_IDS = re.compile(r'(?<![\w.])(?:W[1-9]\d*|proc_[a-f0-9]{12}|[a-f0-9]{12,40}|[\w.-]+/[\w.-]+#\d+|(?:[\w.-]+/)*[\w.-]+\.(?:py|swift|ts|tsx|rs|go|sql)|/v\d+/[\w/-]+)(?![\w.])')


def scope(store, works, new, opened, kinds):
    """Project helper inputs only when every source has explicit evidence. Otherwise keep discovery."""
    if not work_passive.enabled(store.home):
        return opened, None
    try:
        facts = {}
        for w in opened:
            history = store.events(w.ref,kinds=kinds,limit=8)
            facts[w.ref] = set(_IDS.findall('\n'.join([w.title,w.goal]+[row['text'] for row in history])))
        links = {}
        sources = {event['ref'] for event in new}
        for event in new:
            source = event['ref']
            ids = set(_IDS.findall(event['text']))
            if source not in facts:
                return opened,None
            for ref,tokens in facts.items():
                if ref == source:
                    continue
                shared = ids.intersection(tokens) - {source,ref}
                # A bare work number in a status report isn't a dependency.
                # In particular a guard waiting for W63 is not an assertion
                # about W63's review, tests or another worker's peer ask.
                direct=ref in ids and re.search(r'(?i)\b(?:block(?:s|ed|ing)?|depends?|requires?|conflicts?|breaks?|invalidates?|needs?|affects?|overlap|relies|prerequisite|recheck)\b',event['text'])
                if direct or shared:
                    links.setdefault(source,set()).add(ref)
        # Only a direct W-reference scopes the search. Shared paths alone
        # never prove there are no other consumers.
        if (not sources.issubset(links) or any(not set(_IDS.findall(event['text'])).intersection(links[event['ref']])
                                               for event in new)):
            return opened,links
        keep = sources.union(*links.values())
        return [w for w in opened if w.ref in keep],links
    except Exception:
        return opened,None


def supported(store, new, source, others, links, why):
    if links is None:
        return True
    if all(ref in links.get(source,set()) for ref in others):
        return True
    # Preserve uncertain dependencies with concrete quotes from both sides;
    # a generic assertion of overlap alone is not a reason to start a turn.
    snippets = [s.strip() for s in re.findall(r'[«“"]([^»”"\n]{8,120})[»”"]',why)]
    left = '\n'.join(x['text'] for x in new if x['ref']==source)
    for ref in others:
        if ref in links.get(source,set()):
            continue
        target = store.get(ref)
        if not target:
            return True
        right = '\n'.join([target.goal,target.title]+[x['text'] for x in store.events(ref,limit=8)])
        if not any(a in left and b in right and a!=b and
                   (set(_IDS.findall(a)) & set(_IDS.findall(b)) - {ref,source}
                    or re.search(r'(?i)\b(?:depends?|requires?|conflicts?|blocked|assumes?|prerequisite)\b',a+' '+b))
                   for a in snippets for b in snippets):
            return False
    return True
