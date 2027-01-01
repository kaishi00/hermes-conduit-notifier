"""Scoped work events. Ledger is authoritative; projections carry no permissions."""
import json,logging,re,time
from pathlib import Path
from . import work_runtime as rt, work_store, work_worker_ask

log=logging.getLogger(__name__)


def _alert(store,chat,key,title,body,anyway=False,named='',also=()):
    """One ordinary response-ready event, under the owning profile, no report text on lock screens. named: the chat's
    name, when it isn't Hermes' own title. also: other chats that, muted or on screen, keep it quiet."""
    import sys
    from . import work_broker, work_tool
    plugin=sys.modules[__package__]
    with plugin._in_home(store.home):
        if (Path(plugin.get_hermes_home()).resolve()!=store.home.resolve()
                or plugin._current_profile()!=work_broker.profile_of(store.home)):return 'not-current'
        if any(plugin._chat_muted(c) for c in (chat,*also)) or not plugin._source_notifies('local',chat):return 'quiet'
        # anyway: news from no chat on their screen, so being at the computer doesn't mean they've seen it.
        if not anyway and (any(plugin._desktop_watched(c,None) or plugin._conduit_watched(c,None) for c in (chat,*also))
                or plugin._computer_in_use()):return 'quiet'
        event=plugin.push_event('response.ready',identifier=plugin.event_id('response',key,chat),
                session_id=chat,profile=plugin._current_profile(),profile_name=plugin._bot_name(),
                title=title,title_label='response.ready',session_title=named or plugin._session_title(chat),body=body)
        return 'accepted' if plugin.enqueue(event) else 'not-queued'


alert=_alert


def notify_owner(store,chat,item,ref):
    """Finished: the notification is the workstream's own. It opens the chat with the whole report, where a reply goes
    straight to it (Eric, 2026-12-23). Quiet while the user is in the Bot Chat, where the result just landed."""
    from . import work_tool
    w=store.get(ref)
    if work_tool._bot_chat_of(store.home)!=chat or not w or not w.session_id:return 'not-current'
    return _alert(store,w.session_id,item,'Work complete','Finished. The report is in this chat.',named=w.title,also=(chat,))


def notify_send_limit(store, work, claimed_at):
    """Open the owner's workstream, without its title, the refused text or any report."""
    import sys
    from . import work_tool
    plugin = sys.modules[__package__]
    chat = work_tool._bot_chat_of(store.home)
    if (not chat or not work_tool._watched(work) or not work.session_id
            or work.session_id == chat or any(plugin._guest_sandbox({"session_id": sid}, private_chat=True,
                                                                    home=store.home) is not None
                                               for sid in (chat, work.session_id))):
        return 'not-current'
    return _alert(store, work.session_id, f'auto-limit:{work.ref}:{claimed_at}', 'Automatic update blocked',
                  'An automatic update hit the hourly limit and wasn’t sent. Open the workstream to review.',
                  named='Workstream', also=(chat,))


def notify_reply(store,w,began,asked=False):
    """The user talked with this workstream and left before it answered, or it asked them something: straight to its chat,
    not through the coordinator."""
    title,body=('Question for you','Waiting for your answer.') if asked else ('New reply','Replied to you.')
    return _alert(store,w.session_id,f'reply:{w.ref}:{began}',title,body,named=w.title)


def reading(home,sid,began):
    """Whether the user has this chat on screen as its turn ends. Anything unclear counts as away."""
    import sys
    try:
        plugin=sys.modules[__package__];started=time.monotonic()-(time.time()-began)
        with plugin._in_home(home):return bool(plugin._conduit_watched(sid,started) or plugin._desktop_watched(sid,started))
    except Exception:return False


def outcome(con,a,w,body):
    """For a result the user just read in its chat: what the Bot Chat keeps instead of a second copy."""
    from . import work_tool as t
    first=next((x for x in (re.sub(r'[*_`#>]+','',p) for p in body.split('\n\n')) if x.strip()),'')
    lines=['The user read the full result in its chat. Outcome: '+t._cut(' '.join(first.split()),280)]
    for text, in con.execute("SELECT text FROM (SELECT id,text FROM events WHERE ref=? AND kind='decided' AND at>=? ORDER BY id DESC LIMIT 3) ORDER BY id",
                             (w.ref,a.get('since',a['created'])-60)):  # words are saved just before the turn they start
        lines.append('Decided there: '+t._cut(text,160))
    return '\n'.join(lines)+f'\nwork_read {w.ref} has the full text.'


COORD='Coordinate goals, priority, scope and conflicts. Use work_send to amend existing work. Workers own verification and final delivery. The user also directs workstreams in their own chats: their newest words win wherever said, so never steer one back to an older plan. Use group_result for a combined assignment. A result is put in this chat without starting a turn for you: when you go on from it yourself, give that step in then. Do not repeat effects or turn internal recovery into an owner decision. Holds and action approvals still apply. Keep Studio, screen and private prompts in their own chat.'


def count(store,kind,**fields):
    try:
        if rt.enabled(store.home):store.event_add('', 'meter','plugin',kind,detail=json.dumps(fields))
    except Exception:pass


def usage(store,role,provider,data):
    total=data.get('prompt_tokens',data.get('input_tokens'))
    details=data.get('prompt_tokens_details') or data.get('input_tokens_details') or {}
    cached=details.get('cached_tokens',data.get('cache_read_input_tokens',data.get('cached_tokens')))
    if 'cache_read_input_tokens' in data and 'prompt_tokens' not in data:fresh=total
    else:fresh=total-cached if type(total)==type(cached)==int and total>=cached else None
    count(store,'call',role=role,provider=str(provider or 'unknown')[:64],input=total,fresh=fresh,cached=cached,output=data.get('completion_tokens',data.get('output_tokens')))


def api(home,sid,kw):
    if not sid or not rt.enabled(home):return
    from . import work_tool as t
    store=work_store.Store(home)
    role='coordinator' if t.is_bot_chat(sid,home) else ('worker' if t._workstream(sid,home)[1] else '')
    if role:usage(store,role,kw.get('provider') or (kw.get('response') or {}).get('upstream_provider'),kw.get('usage') or {})


def digest(store,sid,history,told):
    from . import work_questions,work_tool as t
    if not isinstance(history,list):history=[]
    recent='\n'.join(str(m.get('api_content') or m.get('content') or '') for m in history if isinstance(m,dict) and m.get('role')=='user' and not m.get('_compressed_summary'))
    policy=store.policy(raise_unreadable=True)
    contract=f'Bot workstreams. Policy: {policy}. '+COORD
    parts=[] if contract in recent or told(contract) else [contract]
    itself=work_worker_ask.answered(store,time.time()-43200)
    # A replayed marker acknowledges context, not handling. Use only actual
    # stored injections, never a claimed cursor to dismiss a pending action.
    for w in store.list(limit=80,by_change=True,calls=False):
        if w.requested_by.get("by") == "pulse" and w.requested_by.get("bot_chat") == sid:
            row = f"Pulse task {w.ref} ({w.status}, for the user, no action required): {w.title}"
            if row not in recent and (w.active or w.updated_at >= time.time() - 86400):
                parts.append(row)
            continue
        if w.coordinator!=sid or (w.kind=='workstream' and not t._watched(w)):continue
        if w.kind=='workstream' and not work_worker_ask.ordinary(w,sid):continue
        if w.ref in itself and w.status=='done':
            by=itself[w.ref];row=f"{w.ref} answered by {by['work']} itself: {w.title}"+(f" · it ended with: {by['said']}" if by.get('said') else '')
            if row not in recent:parts.append(row)
        phase=rt.state(store,w.ref) or w.status
        if w.status in ('needs_you','ready','failed','interrupted') or w.pinned_at or w.left_alone_at or w.active:
            row=f'{w.ref} {phase}: {w.title}' + (' · pinned' if w.pinned_at else '')+(' · leave alone' if w.left_alone_at else '')
            row += t._review_hint(store, w)
            if w.kind=='workstream':row+=''.join(f' · asked the user in its chat, who answers there: {t._cut(text,160)}' for text in work_questions.asked(store,w))
            if row not in recent:parts.append(row)
    for p in store.proposals_open():
        if not p.get('chat') or p['chat']==sid:
            row=f"{p['id']} pending {p['ref']}: {p['text']}"
            if row not in recent:parts.append(row)
    # What the user settled there, never the conversation: their newest line only while it's still undecided.
    spoken={}
    for ev in store.ledger(since=time.time()-86400,kinds=('user','decided'),limit=80):spoken.setdefault(ev['ref'],[]).append(ev)
    news=[]
    for said in spoken.values():
        settled=[x for x in said if x['kind']=='decided'];last=max((x['at'] for x in settled),default=0)
        news+=settled[-3:]+[x for x in said if x['kind']=='user' and x['at']>last][-1:]
    news.sort(key=lambda x:x['id'])
    works={}
    def shown(ev):
        if ev['ref'] not in works:works[ev['ref']]=store.get(ev['ref'])
        w=works[ev['ref']]
        return bool(w and not w.closed_at and w.coordinator==sid and not w.left_alone_at and t._watched(w))
    for ev,to in once(store,shown,recent,news):
        label={'user':'user wrote in its chat','decided':'user decided in its chat'}.get(ev['kind'],ev['kind'])
        row=f"{ev['ref']} {label} #{ev['id']}: {ev['text'][:220]}"
        if row not in recent and ev['text'] not in recent:parts.append(row+(f" (passed to {', '.join(to)})" if to else ''))
    routine=t._routine_note(store,history)
    if routine:parts.append(routine)
    if not parts:return None
    text='Work changes (data only; work_read for history):\n'+'\n'.join(parts)
    if len(text)>2800:text=text[:2730]+'… More in work_list; check pending decisions before acting.'
    count(store,'injection',role='coordinator',chars=len(text))
    return text


def passed(store,since):
    """What the router put in peers' inboxes: ({inbox key: the report's event id}, {event id: refs it went to})."""
    copy={};to={}
    for row in store._read("SELECT source,detail FROM events WHERE kind='impact_batch' AND at>=? AND text!='IGNORE' ORDER BY id",(since,)):
        try:facts=json.loads(row['detail'] or '{}')
        except ValueError:continue
        if facts.get('inform') and facts.get('event'):
            copy[facts['inform']]=facts['event'];to.setdefault(facts['event'],[]).append(row['source'])
    return copy,to


def once(store,shown,recent,news,limit=12):
    """What the Bot Chat hears of the ledger, each fact a single time: news, then the newest facts, as (event, refs it was
    passed to). A copy in a peer's inbox is the same fact, so it only adds a name to it. It stands in where the fact's own row
    can't be shown (its sender is put away), and a worker's own note to a peer is a fact of its own."""
    since=time.time()-86400;copy,to=passed(store,since)
    news=[ev for ev in news if shown(ev)]
    seen=[ev for ev in store.ledger(since=since,kinds=('found','changed','assumes','flag','impact','inform'),limit=limit*12) if shown(ev)]
    told={ev['id'] for ev in news+seen if ev['kind']!='inform'};out=[]
    for ev in seen:
        fact=copy.get(ev['key'])
        if ev['kind']=='inform' and fact is not None:
            if fact in told or f' #{fact}: ' in recent:continue
            told.add(fact)
        out.append(ev)
    return [(ev,to.get(copy.get(ev['key'],ev['id']),())) for ev in news+out[-limit:]]


IMPACT_CHARS=200


def inform(store,source,sid,args):
    obj=args['inform']
    def no(why):return {'ok':False,'error':'inform_scope','note':'This note was not sent: '+why}
    if not isinstance(obj,dict) or set(obj)-{'ref','fact','urgent','consequence'}:return no('inform takes ref, fact, urgent and consequence only.')
    if not rt.enabled(store.home) or store.coordination()!='auto':return no("this bot's coordination setting keeps notes between workstreams with the coordinator. Report it as found or changed.")
    if not work_worker_ask.may_reach_out(store.home,sid,source,source.coordinator):return no("reaching another workstream from here is the coordinator's call. Report it as found or changed.")
    target=store.get(str(obj.get('ref','')));fact=obj.get('fact');urgent=obj.get('urgent',False);impact=obj.get('consequence','')
    if target and (target.ref==source.ref or target.session_id==sid):return no('ref must be another workstream, not this one.')
    if not work_worker_ask.ordinary(target,source.coordinator):return no("ref isn't an open workstream that takes notes. Don't send it again.")
    fact,impact=(x.strip() if isinstance(x,str) else x for x in (fact,impact))
    if not isinstance(fact,str) or not 0<len(fact)<=work_store.EVENT_CHARS:return no(f'fact must be 1 to {work_store.EVENT_CHARS} characters.')
    if type(urgent)!=bool:return no('urgent is true or false.')
    if urgent and not (isinstance(impact,str) and 0<len(impact)<=IMPACT_CHARS):return no(f'urgent needs a consequence of 1 to {IMPACT_CHARS} characters.')
    sent=forward(store,source,target,fact,impact if urgent else '')
    why={'changed':'one of the two workstreams changed meanwhile.','inactive':"that workstream can't take a note right now.",
         'busy':'that workstream already got the most notes one workstream may send it in an hour.'}.get(sent.get('error'))
    return {**sent,**no(why),'error':sent['error']} if why else sent


def same(before,now):
    """One assignment, whatever else its row recorded meanwhile. A busy worker's row moves constantly."""
    return bool(before and now) and all(getattr(before,k)==getattr(now,k) for k in
        ('ref','session_id','created_at','reopened_at','coordinator','host','left_alone_at'))


# A valid wait whose receipt our own ledger couldn't match. Not a worker's blocker, failure, expiry or hold.
_BOOKKEEPING=('job-receipt-missing','dependency-receipt-missing','needs-reconciliation')


def phase(con,w):
    """'running', 'live' (waiting on its own job), 'parked' (valid wait we mislabelled), 'idle' (between the user's messages) or '' for anything a peer fact must not reach."""
    from . import work_tool as t
    if (not work_worker_ask.ordinary(w,w.coordinator if w else '') or w.host!=work_store.host_stamp() or w.error
            or t._call_of(w) or t._from_call(w) or w.progress.get('screen') or w.progress.get('ready')):return ''
    a=rt.get(con,w.ref)
    if not a or not rt.current(con,a) or rt.held(con,w):return ''
    if w.status=='running' and a['state'] in ('working','waiting'):return 'running' if a['state']=='working' else 'live'
    if w.status=='done' and a['state']=='needs_input' and a.get('replied'):return 'idle'
    if (w.status not in ('running','waiting') or a['state']!='blocked' or a.get('uncertain') or time.time()>=a['until']
            or not any(not j['seen'] and not j.get('failure') for j in a['jobs'].values())):return ''
    for text,detail in con.execute("SELECT text,detail FROM events WHERE ref=? AND kind='runtime' ORDER BY id DESC LIMIT 40",(w.ref,)):
        facts=json.loads(detail or '{}')
        if 'state' in facts:
            return 'parked' if (text in _BOOKKEEPING and facts['state']=='blocked' and facts.get('generation')==a['id']) else ''
    return ''


def may_send(con,w):
    """An open worker, or one whose verified final ended this same assignment. A stopped or withdrawn one may not."""
    from . import work_tool as t
    if phase(con,w):return True
    a=rt.get(con,w.ref) if w else None
    return bool(a and a.get('item') and a['state'] in ('completed','resolved') and w.status=='done' and not w.error
                and not w.left_alone_at and w.host==work_store.host_stamp() and not t._call_of(w) and not t._from_call(w)
                and (a['session'],a['created'],a['reopened'],a['chat'])==(w.session_id,w.created_at,w.reopened_at,w.coordinator))


def eligible(store,w,sender=False):
    if not w:return False
    with store._db(write=False) as con:return bool((may_send if sender else phase)(con,w))


# A fact added to a turn under way is cheap. Starting one for a worker at rest costs a whole turn, and its own job
# wakes it with its inbox anyway, so a provider must be surer than even.
REST=.75


def forward(store,source,target,fact,impact='',wake=None,hint=False,chance=None):
    """Original fact into the peer's inbox, and only when it can't wait, into its chat now.
    ``hint``: a provider judged it, so an unconfirmed wake stays in the inbox instead of alerting."""
    from . import work_broker, work_coord, work_tool as t
    wake=bool(impact) if wake is None else wake
    key='fact:'+rt.token(source.ref,target.ref,target.created_at,target.reopened_at,fact,impact)
    with store._db() as con:
        now=[work_store._work(row) if row else None for row in
             (con.execute('SELECT * FROM work WHERE ref=?',(x.ref,)).fetchone() for x in (source,target))]
        if not same(source,now[0]) or not same(target,now[1]) or source.coordinator!=target.coordinator:return {'ok':False,'error':'changed'}
        if con.execute('SELECT 1 FROM events WHERE key=?',(key,)).fetchone():return {'ok':True,'duplicate':True,'key':key}
        modes=[may_send(con,now[0]),phase(con,now[1])]
        if not all(modes):return {'ok':False,'error':'inactive'}
        # For each pair, as the name says. One count for all a sender's peers let a report to many of them use up the hour,
        # and what a peer needed next was dropped.
        hour=time.time()-3600
        if con.execute("SELECT count(*) FROM events WHERE kind='inform' AND ref=? AND source=? AND at>?",(target.ref,source.ref,hour)).fetchone()[0]>=t.ASK_PAIR_PER_HOUR:return {'ok':False,'error':'busy'}
        # A turn costs more than a note: how many a sender may cause stays limited over all its peers.
        begins=work_coord.PEER_FACT+source.ref+': '
        woke=con.execute("SELECT count(*) FROM outbox WHERE kind='peer' AND created_at>? AND substr(text,1,?)=?",(hour,len(begins),begins)).fetchone()[0]
        text=f'{source.ref}: {fact}'+(' — '+impact if impact else '')
        con.execute("INSERT INTO events(ref,kind,who,source,text,at,key) VALUES (?,'inform','worker',?,?,?,?)",(target.ref,source.ref,text,time.time(),key))
    if not wake:return {'ok':True,'route':'INFORM','key':key}
    if hint and modes[1]!='running' and chance is not None and chance<REST:return {'ok':True,'route':'INFORM','key':key,'why':'at-rest'}
    if modes[1]=='idle':return {'ok':True,'route':'INFORM','key':key,'why':'between-messages'}
    if woke>=t.ASK_PAIR_PER_HOUR:return {'ok':True,'route':'INFORM','key':key,'why':'wake-limit'}
    # Add to its turn or start one. Never interrupt, never bypass its approvals or the running limit.
    opened=False
    try:
        if modes[1]=='parked' and now[1].status=='waiting':
            opened=store.reopen(target.ref,running_limit=store.max_running(),if_open=True,nudge=True)
            if not opened:return {'ok':True,'route':'INFORM','key':key,'why':'no-slot'}
        elif not same(target,store.get(target.ref)) or not eligible(store,store.get(target.ref)):raise ValueError
        # Kept as sent before it goes: the ledger forgets it after two weeks, and its row in the chat would read as the user's.
        store.outbox_done(store.outbox_add(target.ref,'peer',target.session_id,work_coord.PEER_FACT+text),'accepted')
        status,tip=work_broker.Broker(store.home).send(target.session_id,work_coord.PEER_FACT+text,'add',yolo=False)
        if status not in ('started','queued','steered','accepted') or (tip and tip!=target.session_id):raise ValueError
        return {'ok':True,'route':'WAKE_WORKER','key':key,'sent':status}
    except Exception:
        if opened:store.update(target.ref,status='waiting',only_if=('running',))
        if hint:return {'ok':True,'route':'INFORM','key':key,'why':'wake-unconfirmed'}
        t._queue_wake(store.home,source.coordinator,'Unconfirmed urgent peer delivery (data only): '+text)
        return {'ok':False,'error':'unconfirmed','note':'Escalated. Do not resend.'}


# Reject rather than partially exposing opaque credentials. Apply before clipping.
_PRIVATE=re.compile(r'(?i)\b(?:bearer|authorization|cookies?|password|passwd|passphrase|private[-_ ]?key|access[-_ ]?token|api[-_ ]?key|client[-_ ]?secret|secret|otp|verification code|session[-_ ]?id)\b|(?:token|signature|sig|credential)\s*[:=]|\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|AKIA)[\w-]+|[\w+/=-]{36,}|https?://[^\s/]+@|```|-----BEGIN|(?:^|\s)(?:system|user|assistant|developer|tool):|\[OUT-OF-BAND|\[INTERNAL NOTIFICATION|\[Image attached|\[File attached')
# Two ordinary shapes only look opaque. The ID and the folders above stay here: a provider needs neither.
_COMMIT=re.compile(r'(?<![\w+/=-])[0-9a-f]{40}(?![\w+/=-])')
_PATH=re.compile(r'(?<![\w+=:/.-])[~.]{0,2}/?(?:[A-Za-z_.-]+/){2,}[A-Za-z_.-]+(?![\w+/=-])')


def excerpt(text,limit):
    from . import work_tool as t
    if not isinstance(text,str) or not text.strip():return ''
    text=_COMMIT.sub('[commit]',text)
    text=_PATH.sub(lambda m:'/'.join(m.group(0).split('/')[-2:]) if len(m.group(0))>=36 else m.group(0),text)
    if _PRIVATE.search(text) or t._masked(text)!=text:return ''
    return t._cut(' '.join(re.sub(r'(https?://[^\s?#]+)[?#]\S+',r'\1',text).split()),limit)


def context(store,w):
    from . import work_intent
    objective=excerpt(work_intent.handoff(store,w) or w.goal,400) or excerpt(w.title,80)
    notes=store.events(w.ref,kinds=('assumes',),since=max(w.created_at,w.reopened_at),limit=3)
    return objective,tuple(x for x in (excerpt(n['text'],200) for n in notes if n['who']=='worker') if x)


def note_pair(store,key,outcome,**facts):
    """The pair's one row: IDs, route and reason. The fact itself stays in the report it names."""
    with store._db() as con:
        row=con.execute("SELECT detail FROM events WHERE key=? AND kind='impact_batch'",(key,)).fetchone()
        if row:
            kept={**json.loads(row[0] or '{}'),**{k:v for k,v in facts.items() if v not in (None,'')}}
            con.execute("UPDATE events SET text=?,detail=? WHERE key=? AND kind='impact_batch'",(outcome,json.dumps(kept),key))


def switched_off(store,mode):
    from . import work_decision
    return (not rt.enabled(store.home) or work_decision.mode(store)!=mode or store.coordination()!='auto'
            or store.policy(raise_unreadable=True)=='off')


def batch(store,new,last):
    """Judge each new report against each open peer once. Never read conversation rows."""
    from . import work_decision as model,work_tool as t
    mode=model.mode(store)
    if mode=='off' or switched_off(store,mode):return
    # Read fresh: the watch listed its work before the debounce, and leaves out quiet waits.
    active={};senders={}
    for key in store.meta_keys(rt.PREFIX):
        w=store.get(key[len(rt.PREFIX):])
        if not w or not t._watched(w):continue
        if eligible(store,w):active[w.ref]=senders[w.ref]=w
        elif eligible(store,w,True):senders[w.ref]=w
    contexts={};pairs=[]
    for ev in new:
        if ev['kind'] not in ('found','changed','decided') or ev['who']!='worker':continue
        src=senders.get(ev['ref']);why=''
        if not src:why='sender-inactive'
        elif ev['at']<(src.created_at if ev['kind']=='decided' else max(src.created_at,src.reopened_at)) or ev['source'] not in ('','session:'+src.session_id):why='stale-report'
        fact='' if why else excerpt(ev['text'],work_store.EVENT_CHARS)
        if not why and not fact:why='withheld-private'
        peers=[] if why else [w for w in active.values() if w.ref!=src.ref and w.coordinator==src.coordinator and w.session_id!=src.session_id]
        if not why and not peers:why='no-open-peer'
        if why:count(store,'suppressed',reason=why,event=ev['id'],work=ev['ref']);continue
        for peer in peers:
            key='impact:'+rt.token(src.ref,src.created_at,ev['id'],peer.ref,peer.created_at)
            if not store.event_add(src.ref,'impact_batch','plugin','pending',source=peer.ref,key=key,detail=json.dumps({'event':ev['id']})):
                # Settled by an earlier read, or left pending by one that failed.
                if not store._read("SELECT 1 FROM events WHERE key=? AND kind='impact_batch' AND text='pending'",(key,)):continue
            if peer.ref not in contexts:contexts[peer.ref]=context(store,peer)
            objective,assumptions=contexts[peer.ref]
            if not objective:note_pair(store,key,'suppressed',why='peer-context-private');continue
            packet={ev['kind']:fact,'peer_objective':objective}
            if assumptions:packet['peer_assumptions']=assumptions
            # Order only, for when the read budget runs out. Shared words never decide relevance.
            rank=len(t._task_words(fact)&t._task_words(objective,*assumptions))+20*(peer.ref in fact.split())
            pairs.append((rank,src,peer,ev,key,packet))
    pairs.sort(key=lambda x:-x[0])
    while pairs:
        group={'p'+str(i):pair for i,pair in enumerate(pairs[:model.LIMIT])}
        why,role='',''
        if switched_off(store,mode):why='turned-off'
        else:
            try:route=model.choose(store)
            except model.Unavailable as error:route,why=None,str(error)
            except Exception as error:  # the kind only: its text could quote the key
                log.warning('decision model: could not be asked (%s)',type(error).__name__)
                route,why=None,'provider-error'
            if not route:why=why or 'no-permitted-route'
        if not why:
            role=route[0]
            row=store.reserve_watch_read('semantic:'+rt.token([p[4] for p in group.values()]))
            if row is None:why='read-budget'
        if not why:
            tokens={}
            try:answers,tokens=model.classify(store.home,route,{slot:p[5] for slot,p in group.items()})
            except Exception:why='provider-unavailable'
            usage(store,role,route[1],tokens)
            spent=sum(tokens.get(k) or 0 for k in ('input_tokens','output_tokens','prompt_tokens','completion_tokens') if type(tokens.get(k)) is int)
            store.finish_watch_read(row,spent,False)
        if why:
            # Nothing was judged. Say so per pair, once, and stop: no second provider, no retry loop, no alert.
            for pair in pairs:note_pair(store,pair[4],'suppressed',why=why,by=role)
            count(store,'suppressed',reason=why,pairs=len(pairs));return
        for slot,(_,src,peer,ev,key,_) in group.items():
            answer=answers.get(slot)
            if not answer:note_pair(store,key,'suppressed',why='provider-malformed',by=role);continue
            decide(store,src,peer,ev,key,answer,contexts[peer.ref],role,mode,last)
        pairs=pairs[model.LIMIT:]


def words(ev):
    return ('The user decided in its chat: ' if ev['kind']=='decided' else '')+ev['text']


def decide(store,src,peer,ev,key,answer,judged,role,mode,last):
    from . import work_decision as model,work_tool as t
    said,chance,confidence=answer
    route,why=model.settle(said,chance)
    facts=dict(said=said,p=chance,confidence=confidence,by=role)
    if route=='IGNORE':note_pair(store,key,'IGNORE',**facts);return
    now=[store.get(x.ref) for x in (src,peer)]
    if switched_off(store,mode):note_pair(store,key,'suppressed',why='turned-off',**facts);return
    if not same(src,now[0]) or not same(peer,now[1]) or not eligible(store,now[0],True) or not eligible(store,now[1]):
        note_pair(store,key,'suppressed',why='stopped-or-changed',**facts);return
    if route!='INFORM' and context(store,now[1])!=judged:
        # Judged against an older direction: still worth a note, no longer worth an interruption.
        route,why='INFORM','peer-direction-changed'
    if route=='COORDINATE':
        kept=store.keep_watch_flag(src.ref,f"Possible conflict with {peer.ref} over {src.ref} report #{ev['id']}",src.ref,key+':flag',[peer.ref],last)
        if kept:t._queue_wake(store.home,src.coordinator,f'Conflict {src.ref} → {peer.ref} (facts only): '+words(ev))
        note_pair(store,key,'COORDINATE',why=why or ('' if kept else 'wake-budget'),sent='coordinator' if kept else 'coordinator-digest',**facts);return
    result=forward(store,now[0],now[1],words(ev),wake=route=='WAKE_WORKER',hint=True,chance=chance)
    if not result['ok']:note_pair(store,key,'suppressed',why='rate-limit' if result['error']=='busy' else result['error'],**facts);return
    note_pair(store,key,result.get('route') or 'INFORM',why='duplicate' if result.get('duplicate') else result.get('why') or why,
              inform=result['key'],sent=result.get('sent') or 'inbox',**facts)


def presented(store,events):
    """The peer's turn now carries these. Delivery into context, not proof that it acted."""
    fresh=[e['id'] for e in events if e['kind']=='inform' and not e['detail']]
    if not fresh:return
    try:
        with store._db() as con:
            con.executemany("UPDATE events SET detail=? WHERE id=? AND kind='inform' AND detail=''",
                            [(json.dumps({'seen':time.time()}),x) for x in fresh])
    except Exception:rt.log.warning('peer inbox receipt not kept',exc_info=True)


def recipients(store,ref):
    """For a sender's own work_read: who each report went to and whether it reached them. Wakes nobody."""
    out={}
    for row in store._read("""SELECT i.text route,i.source peer,i.detail detail,f.detail seen FROM events i LEFT JOIN events f
            ON f.kind='inform' AND f.key=json_extract(i.detail,'$.inform') WHERE i.kind='impact_batch' AND i.ref=? ORDER BY i.id DESC LIMIT 120""",(ref,)):
        try:facts=json.loads(row['detail'] or '{}')
        except ValueError:continue
        if not row['peer'] or 'event' not in facts:continue  # rows from before each pair was kept
        item={'to':row['peer'],'route':row['route']}
        for k in ('why','p','sent'):
            if facts.get(k) is not None:item[k]=facts[k]
        if facts.get('inform'):item['received']=bool(row['seen'])
        out.setdefault(facts['event'],[]).append(item)
    return out


def live_input(home,w,waiting):
    if not rt.enabled(home):return
    store=work_store.Store(home)
    with store._db() as con:
        a=rt.get(con,w.ref)
        if not a or not rt.current(con,a):return
        if waiting and a['state']=='working':
            a['input_live']=True
            rt.save(con,a,'needs_input','question-or-approval')
        elif not waiting and a.pop('input_live',False) and a['state']=='needs_input':
            a['intent']=''
            rt.save(con,a,'working','input-received')

def compact(store,w,sid):
    """The caller checked compression lineage. Refuse ambiguous siblings. A job stays with the chat that
    started it, where Hermes files its notice: only the assignment moves."""
    from . import work_intent
    if w.session_id not in work_intent.chain(store.home,sid)[1:]:return False
    with store._db() as con:
        a=rt.get(con,w.ref)
        if not con.execute('UPDATE work SET session_id=? WHERE ref=? AND session_id=? AND closed_at=0',(sid,w.ref,w.session_id)).rowcount:
            return bool(con.execute('SELECT 1 FROM work WHERE ref=? AND session_id=?',(w.ref,sid)).fetchone())
        con.execute("UPDATE proposals SET chat=? WHERE chat=? AND status='open'",(sid,w.session_id))  # what it asked waits where it goes on
        if a and a['session']==w.session_id and a['state'] in ('working','waiting','recovering','needs_input','blocked'):
            for job in a['jobs'].values():job.setdefault('session',a['session'])
            a['chats']=[*a.get('chats',[]),a['session']]  # a process of any of them is this work's
            a['session']=sid
            rt.save(con,a,a['state'],'compression-owner')
    return True