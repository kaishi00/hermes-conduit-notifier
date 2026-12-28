"""A request from another bot that nobody is working on (Raiden's A63, 2026-12-22: queued as "next" in a workstream whose
turn then ended). Its Bot Chat is woken for it once; if it still sits idle, the user is told, once. No model reads anything.
The bot that asked looks after its side too (notifier issue 2104): an answer that never got to it is brought over, and it's woken
when its request went quiet over there. Nothing is ever asked again by itself: the work may have been done."""
import json,logging,threading,time

from . import work_runtime as rt, work_store

log=logging.getLogger(__name__)
IDLE_S=300    # idle this long before the bot is woken for it
REPORTED_S=60  # its work has reported, and the bot said nothing back
STUCK_S=900   # still idle this long after that before the user is told
JOB_S=3600    # its own background job is still going: left alone this long at most
AGAIN_S=60    # the Bot Chat is mid-turn: look again
QUIET_S=1800  # nothing on it over there this long before the bot that asked is woken: after the other bot had its own chance
VAGUE_S=14400  # the same where it can't be told: on the user's other Hermes, or a busy bot that never said what works on it
AGAIN_X=4     # each further wake for one request waits this many times longer, so two bots don't keep each other up
GIVEN='ask-work:';WOKE='ask-woke:';TOLD='ask-told:';QUIET='ask-quiet:'
_lock=threading.Lock()
_timers={}  # home: (timer, when it fires)
_round=0  # goes up when every look is called off, so one that's under way then doesn't arm another


def given(store,ask,ref,since=0,more=False):
    """Which workstream a request went to. A workstream's own row names only the latest. ``since``: the words that gave it went
    out between then and now. ``more``: only a follow-up on it."""
    if not ask or not rt.enabled(store.home):return
    kept=json.loads(store.get_meta(GIVEN+ask) or '{}');now=time.time()
    if kept.get('work')!=ref:kept={}
    sent=(kept.get('sent') or [])+([[since,now]] if since else [])
    store.set_meta(GIVEN+ask,json.dumps({'work':ref,'at':kept['at'] if more and kept else now,**({'sent':sent[-20:]} if sent else {})}))


def asks(store):
    return [w for w in store.list(active_only=True,limit=500) if w.kind=='ask_in' and not w.closed_at]


def sent_out(store):
    """The requests this bot sent that it still waits on."""
    return [w for w in store.list(active_only=True,limit=500) if w.kind=='ask_out' and w.status=='waiting' and not w.closed_at]


def on_hold(store,ask):
    """Whether it was sent for a workstream the user keeps the bot out of."""
    needs=store.get((ask.reply_to or {}).get('ref')) if (ask.reply_to or {}).get('to')=='work' else None
    return bool(needs and needs.left_alone_at)


def lane(store,ask):
    kept=store.get_meta(GIVEN+ask.ref)
    if kept:return store.get(json.loads(kept)['work'])
    return next((w for w in store.list(include_closed=True,limit=500) if w.kind=='workstream' and (w.requested_by or {}).get('ask')==ask.ref),None)


KNOWS=(" {lane} did the last request for {who}'s {ref}. More of the same job goes there too (work_send with ask set to {ask}), so nothing is "
       "learned twice. A different job goes to the workstream that already knows it, or to a new one.")
NEW=(" None of your open workstreams has done anything for {who}'s {ref} yet. If one already knows this very job, send it there; otherwise "
     "start a new one (work_start with ask set to {ask}), also when it's the same kind of work or the same machine.")


def knows(store,there,asked,theirs,needs,who):
    """For the bot that hands out this request: which of its workstreams did this work's last one, or that none has. Every request
    went into one chat (Raiden's W62, 93 in three days) until each step in it re-read half a million tokens."""
    to=(asked.executor or {}).get('bot');lanes=[]
    for old in store.asks_since('ask_out',0):  # newest first
        if old.ref==asked.ref or (old.reply_to or {}).get('ref')!=needs.ref or (old.executor or {}).get('bot')!=to:continue
        row=there.by_ask(old.ask_id,'ask_in');w=lane(there,row) if row else None
        if w is not None:lanes.append(w);break
    w=lanes[0] if lanes and not lanes[0].closed_at else None
    return (KNOWS.format(lane=w.ref,who=who,ref=needs.ref,ask=theirs.ref) if w else NEW.format(who=who,ref=needs.ref,ask=theirs.ref))


def left(store,work,but=''):
    """Other open requests given to this workstream, for the report that it finished one of them."""
    if not rt.enabled(store.home):return []
    but=(but,) if isinstance(but,str) else but
    lanes=[(a.ref,lane(store,a)) for a in asks(store) if a.ref not in but]
    return [ref for ref,w in lanes if w and w.ref==work.ref]


def moved_on(store,w,ask):
    """Whether this workstream was given the request and then other work, which its last report is about."""
    kept=lane(store,ask) if rt.enabled(store.home) else None
    return bool(kept and kept.ref==w.ref and (w.requested_by or {}).get('ask')!=ask.ref)


def busy(store,w):
    return (w.status in ('starting','running','needs_you','ready') and not w.closed_at
            or rt.state(store,w.ref) in ('working','waiting','recovering','needs_input') and not w.closed_at)


def idle_since(store,ask):
    """When work on it stopped; None while something is on it. That work's own turn end looks again."""
    if any(r['kind']=='line_ask' and r['ref']==ask.ref for r in store.outbox_pending()):return time.time()  # its Bot Chat hasn't read it yet
    w=lane(store,ask)
    if w is None:
        if any(busy(store,x) for x in store.list(active_only=True,limit=500) if x.kind=='workstream'):return None  # maybe on it
        return ask.updated_at
    if busy(store,w):return None
    if any(w.ref in work_store.proposal_refs(p) for p in store.proposals_open()):return None  # waits on the user's answer
    with store._db(write=False) as con:
        sent=con.execute("SELECT max(created_at) FROM outbox WHERE ref=? AND kind IN ('send','user_send','answer')",(w.ref,)).fetchone()[0]
    return max(w.updated_at,w.closed_at or 0,ask.updated_at,sent or 0)


def on_job(store,w,ending=False):
    """Whether a background job it started is still going, or its notice is on the way: Hermes wakes it for that. Asked of
    the job itself: Raiden's W62 said so only in words, and was chased mid-run (2026-12-22). ``ending``: asked as its turn
    ends, when a notice that turn itself answered is no longer on the way."""
    if not w or w.closed_at or w.status in ('failed','interrupted','stopped'):return False
    with store._db(write=False) as con:a=rt.get(con,w.ref)
    for name,j in ((a or {}).get('jobs') or {}).items():
        if j.get('seen'):continue
        try:
            if rt.inspect_job(store.home,a,name,j,finishing=ending)[1] in ('running','pending'):return True
        except Exception:continue  # not provably going: the usual times apply
    return False


def unsaid(store,w):
    """Since when it has waited on its own job without saying it waits (rt.yielded); None otherwise."""
    if not w or w.closed_at:return None
    with store._db(write=False) as con:a=rt.get(con,w.ref)
    kept=(a or {}).get('unsaid') or {}
    return kept['at'] if kept and a['state'] in ('waiting','recovering') and kept['turn']==a['turn']==w.turn_at else None


def reportable(store,w):
    """Whether its last words can go on as its report: its turn is over, and nothing it started for it is still going, or it
    said it's done. Raiden was told W62 had "no report yet" while its finished one sat there (2026-12-22)."""
    if not w or not w.last_result:return False
    from . import work_tool as t
    if w.status in t._REPORTED:return True
    if w.status!='waiting' or rt.state(store,w.ref)!='blocked':return False
    with store._db(write=False) as con:
        a=rt.get(con,w.ref)
        if a.get('intent')=='completed':return True
        try:
            if rt.pending_asks(con,a,waiting_home=store.home):return False
        except ValueError:pass  # can't be told here: its bot, which reads it first, judges
    return not on_job(store,w)


def reported(store,ask,w):
    """Whether the work it went to has ended a turn on it, with a report to answer from."""
    if not reportable(store,w) or w.error or w.status in ('failed','interrupted','stopped'):return False
    kept=store.get_meta(GIVEN+ask.ref)
    return w.turn_at>=(json.loads(kept)['at'] if kept else ask.created_at) and (w.requested_by or {}).get('ask')==ask.ref


def claim(store,key):
    """Once per request, whichever copy of the plugin gets here first."""
    with store._db() as con:
        return con.execute('INSERT OR IGNORE INTO meta(key,value) VALUES (?,?)',(key,str(time.time()))).rowcount==1


def heard(store,ask):
    """When the bot it was sent to last said where it stands (Store.ask_heard)."""
    return max(ask.created_at,float(store.get_meta(work_store.HEARD+ask.ask_id) or 0))


def settle(home,store,ask,row):
    """The other side is over and this one never heard, as when Hermes stopped between the two writes: what it kept is brought
    over, once, whoever gets here first."""
    from . import work_tool as t
    if row.status=='done' and row.last_result:
        now,due=t._ask_answered(store,ask,row.last_result)
        if now is not None:t._deliver_answer(home,store,now,t._ask_bot(ask),row.last_result,due)
    else:
        now=t._ask_over(home,store,ask,f"- {ask.ref}: your ask “{ask.title}” to {t._ask_bot(ask)} closed without an answer"
                        +(f": {row.error}" if row.error else "")+". Some of it may have been done, so check before you ask again.",
                        status='failed' if row.status=='failed' else 'stopped',error=row.error or 'closed without an answer')
    if now is not None:rt.log_route(store,'ask-settled',ask=ask.ref,status=now.status)


def bring_over(home,store):
    """After a restart, with or without the assignment runtime: each request the other side is over with and this one still waits
    on, settled now rather than at the next look, which only that runtime has."""
    from . import work_links, work_tool as t
    for ask in sent_out(store):
        try:
            bot=(ask.executor or {}).get('bot');there=None if work_links.parse_far(bot) else t._home_of(home,bot)
            row=work_store.Store(there).by_ask(ask.ask_id,'ask_in') if there is not None else None
            if row is not None and (row.closed_at or row.status not in work_store.ACTIVE):settle(home,store,ask,row)
        except Exception:log.warning("conduit_push: couldn't bring over the answer to a sent request",exc_info=True)


def send_kept(home,store,now):
    """Answers kept here but never sent on, a minute old or more, at the next look: the other bot's own process wrote them and stopped, so no restart
    of this one looks, or a write failed. Seconds until the next look, or None."""
    from . import work_tool as t
    wait=None
    for r in store.outbox_pending():
        if r['kind']!=work_store.ANSWER_DUE:continue
        if now-r['created_at']<AGAIN_S:wait=AGAIN_S;continue  # on its way
        try:t.deliver_due(home,store,r)
        except Exception:log.warning("conduit_push: couldn't send on a kept answer",exc_info=True);wait=AGAIN_S
    return wait


def silence(home,store,ask,now):
    """(since when nothing has come of a request this bot sent, how long that may last, whether the user was told of it over
    there, what's known). Only the seconds until the next look while something is on it; None once it's settled."""
    from . import work_links, work_tool as t
    bot=(ask.executor or {}).get('bot');said=heard(store,ask);who=t._ask_bot(ask)
    if work_links.parse_far(bot):
        return said,VAGUE_S,False,"nothing has been heard of it since (its work is on the user's other Hermes, so it can't be seen from here)"
    told=False
    try:
        there=t._home_of(home,bot);theirs=work_store.Store(there) if there is not None else None
        row=theirs.by_ask(ask.ask_id,'ask_in') if theirs else None
        if row is None:return said,QUIET_S,False,f"{who} has no record of it now, so no answer will come by itself"
        over=bool(row.closed_at) or row.status not in work_store.ACTIVE
        if over and now-max(row.updated_at,row.closed_at or 0)<AGAIN_S:return AGAIN_S  # on its way
        if not over:
            told=bool(theirs.get_meta(TOLD+row.ref));chat=t._bot_chat_of(there)
            unread=[r['created_at'] for r in theirs.outbox_pending() if r['kind']=='line_ask' and r['ref']==row.ref]
            if unread:return max(said,min(unread)),VAGUE_S,told,f"{who}'s Bot Chat hasn't read it yet"
            if chat and t._coordinator_busy(there,chat):return IDLE_S
            w=lane(theirs,row)
            if w and moved_on(theirs,w,row):  # what it does now, or did last, says nothing about this one
                return max(said,json.loads(theirs.get_meta(GIVEN+row.ref))['at']),VAGUE_S,told,f"its {w.ref}, which was given it, has gone on to other work"
            since=idle_since(theirs,row)
            if since is None:
                if w is not None:return QUIET_S
                return max(said,row.updated_at),VAGUE_S,told,f"{who} hasn't said which of its work, if any, is on it"
            if on_job(theirs,w) and now-since<JOB_S:return QUIET_S
            return max(since,said),QUIET_S,told,f"nothing is working on it there now (it's {row.ref} there)"
    except Exception:  # its side can't be read just now: what this one was told of it still counts
        log.warning("conduit_push: couldn't see where a sent request stands",exc_info=True)
        return said,VAGUE_S,told,f"{who}'s work can't be read from here now"
    settle(home,store,ask,row);return None


def chase(home,store,chat,now):
    """The requests this bot sent that went quiet: its Bot Chat is woken to see where each stands, again only after a new sign
    of life and each time later. The user is told once, when that changed nothing and the other bot's side hasn't told them."""
    from . import work_tool as t, work_routes
    waits=[];stuck=[]
    for ask in sent_out(store):
        try:found=silence(home,store,ask,now)
        except Exception:  # its answer couldn't be brought over: tried again, never taken for silence
            log.warning("conduit_push: couldn't settle a sent request",exc_info=True);found=QUIET_S
        if found is None:continue
        if not isinstance(found,tuple) or on_hold(store,ask):
            waits.append(QUIET_S if isinstance(found,tuple) else found);continue
        since,limit,told,known=found;who=t._ask_bot(ask)
        kept=store.get_meta(QUIET+ask.ref) or ''
        try:woke,times=json.loads(kept);woke,times=float(woke),int(times)
        except (ValueError,TypeError):woke,times=0,0  # none yet, or one that can't be read, which the next wake replaces
        fresh=since>woke
        if not fresh and (told or store.get_meta(TOLD+ask.ref)):
            waits.append(QUIET_S);continue  # it may move again
        due=since+limit*AGAIN_X**min(times,5) if fresh else woke+(VAGUE_S if limit==VAGUE_S else STUCK_S)
        if now<due:
            waits.append(min(QUIET_S,due-now));continue
        waits.append(STUCK_S)
        if fresh:
            with store._db() as con:  # once, whichever copy of the plugin gets here first
                con.execute("INSERT OR IGNORE INTO meta(key,value) VALUES (?,'')",(QUIET+ask.ref,))
                if not con.execute('UPDATE meta SET value=? WHERE key=? AND value=?',(json.dumps([now,times+1]),QUIET+ask.ref,kept)).rowcount:continue
            rt.log_route(store,'ask-quiet',ask=ask.ref,idle=round(now-since),times=times+1)
            t._queue_wake(home,chat,f"- {ask.ref}: {who} hasn't answered your ask “{ask.title}”, and {known}. It may have been done "
                          f"without an answer, so don't send the work again or do it yourself before you know: ask {who} where it stands "
                          f"(work_tell). If it's no longer needed, close it (work_close). Tell the user only if they have something to decide.")
        elif claim(store,TOLD+ask.ref):
            rt.log_route(store,'ask-unanswered',ask=ask.ref,idle=round(now-since))
            stuck.append((ask,who))
    if stuck:  # one notification, however many
        ask,who=stuck[0];refs=', '.join(a.ref for a,_ in stuck)
        sent=work_routes.alert(store,chat,'unanswered:'+ask.ref+':'+str(ask.created_at),
                          f"{who} hasn't answered a request" if len(stuck)==1 else f"{len(stuck)} requests to other bots have no answer",
                          f"{refs} {'is' if len(stuck)==1 else 'are'} still open, and nothing has come of {'it' if len(stuck)==1 else 'them'}.",anyway=True)
        if sent=='not-queued':  # nothing went out: the next look tries again
            with store._db() as con:con.executemany('DELETE FROM meta WHERE key=?',[(TOLD+a.ref,) for a,_ in stuck])
    return waits


def check(home):
    """Wakes or tells for what is due. Seconds until the next look, or None when nothing needs one."""
    from . import work_tool as t, work_routes
    store=work_store.Store(home)
    if not rt.enabled(home) or not rt.coordinated(store) or store.policy()=='off':return None
    now=time.time();again=send_kept(home,store,now)
    open_=asks(store)
    if not open_ and not sent_out(store):return again
    chat=t._bot_chat_of(home)
    if not chat:return again
    if t._coordinator_busy(home,chat):return AGAIN_S
    waits=chase(home,store,chat,now)+([again] if again else [])
    for ask in open_:
        if store.get_meta(TOLD+ask.ref):continue
        w=lane(store,ask);since=idle_since(store,ask);going=on_job(store,w)
        if since is None and going:since=unsaid(store,w)
        if since is None:continue
        who=t._ask_bot(ask);woke=float(store.get_meta(WOKE+ask.ref) or 0);has=reported(store,ask,w)
        if going and now-since<JOB_S:
            waits.append(min(IDLE_S,JOB_S-(now-since)));continue
        due=max(since,woke)+(STUCK_S if woke else REPORTED_S if has else IDLE_S)
        if now<due:
            waits.append(due-now);continue
        if not woke:
            waits.append(STUCK_S)
            if not claim(store,WOKE+ask.ref):continue
            where=f" {w.ref} had it and is idle now." if w else ""
            how=f"work_send to {w.ref}" if w and not w.closed_at else "work_start"
            rt.log_route(store,'ask-idle',ask=ask.ref,work=w.ref if w else '',idle=round(now-since))
            if going:line=(f"- {ask.ref}: a background job {w.ref} started for {who}'s request has been going for over an hour. Look at it "
                           f"(work_read {w.ref}); if {who} should know, say where it stands with work_reply and open.")
            elif has:line=(f'- {ask.ref}: {w.ref} has reported on {who}\'s request, and {who} has had no answer. Send it now: work_reply '
                         f'{{"ref": "{ask.ref}", "from": "{w.ref}"}} passes on its whole report. If the request isn\'t finished, '
                         f'work_send {w.ref} what\'s left with ask={ask.ref}.')
            else:line=(f"- {ask.ref}: {who}'s request is still open and nothing is working on it.{where} Start it now "
                       f"({how} with ask={ask.ref}), or answer with work_reply saying what's in the way.")
            t._queue_wake(home,chat,line,kind='ask',ref=ask.ref)
        elif claim(store,TOLD+ask.ref):
            rt.log_route(store,'ask-stuck',ask=ask.ref,work=w.ref if w else '',idle=round(now-since))
            work_routes.alert(store,chat,'stuck:'+ask.ref+':'+str(ask.created_at),f'A request from {who} is stuck',
                              f'{ask.ref} is open, but nothing is working on it.',anyway=True)
    return max(1,min(waits)) if waits else None


def watch(home,delay=None,of=None):
    """Looks once, later. Armed by a request coming in or going out, a workstream's turn ending and a restart: nothing polls between."""
    if not rt.enabled(home):return
    key=str(home)
    def run():
        with _lock:
            if _timers.get(key,(None,))[0] is not timer:return
            _timers.pop(key);mine=_round
        again=AGAIN_S
        try:
            from . import work_watch
            with work_watch._profile_scope(home):again=check(home)
        except Exception:log.warning('conduit_push: the open request check failed',exc_info=True)
        if again is not None:watch(home,again,mine)
    with _lock:
        wait=REPORTED_S+5 if delay is None else max(1,delay);at=time.monotonic()+wait
        if of is not None and of!=_round:return
        if rt._stopped or key in _timers and _timers[key][1]<=at:return  # one look covers every open request
        old=_timers.pop(key,None)
        if old:old[0].cancel()
        timer=threading.Timer(wait,run)
        timer.daemon=True;_timers[key]=(timer,at);timer.start()


def cancel():
    global _round
    with _lock:
        _round+=1
        while _timers:_timers.popitem()[1][0].cancel()
