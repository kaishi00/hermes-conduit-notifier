"""Separate work the user asks for in a workstream's own chat (W34, 2026-12-23).

The workstream starts it, or passes it to the one already on it, so they needn't say it again in the Bot Chat. Only what they
wrote there themselves this turn unlocks it (asked_now), and those words go along as theirs. The work is the Bot Chat's like
any other: its list, its limit, its report. The Bot Chat isn't woken to pass it on; its board says where it came from."""
import logging
import sqlite3
from contextlib import closing
from typing import NamedTuple

from . import work_coord, work_intent, work_runtime, work_store, work_worker_ask

TOOLS=('work_start','work_send')
FIELDS={'work_start':{'title','instructions','goal','task','prompt','cwd','worktree','new','model','reasoning_effort','group_result'},
        'work_send':{'ref','text','how'}}
WORDS_CHARS=4000
# What Hermes keeps beside a message that cut a reply off (agent/conversation_loop.py). Nothing else writes it.
CUT_IN='[Context from the interrupted assistant response]\n'
TOOL={'work_start':" From a workstream's own chat: only for work outside its task that the user asks for there. Give what they asked and the "
                   'background it needs in instructions; their message goes along by itself.',
      'work_send':" From a workstream's own chat: only to pass what the user asks for there to the workstream that's on it."}
READ=' If the user asks here for something one of them is on, pass it there with work_send.'
REST=("That's for the Bot Chat coordinating this work, so nothing was done. From here you can ask another bot (work_ask) and, when the "
      'user asks for it in this chat, start separate work or pass it on (work_start, work_send). For anything else, say in your '
      "report what's needed.")
UNREAD=("Couldn't check what the user wrote here just now, so nothing was started or sent. Try once more; if it still fails, tell them "
        "so, never that they didn't ask.")
NOT_THEIRS=("Nothing was started or sent. From a workstream, work_start and work_send only carry what the user asks for in this chat, "
            "and they haven't written here this turn. Say in your report what's needed, and {bot} decides.")
FULL=("{bot} is already running as many workstreams as its limit allows (the user sets it in Conduit: Edit Bot > Work), so nothing was "
      "started. Tell the user, and put what they asked for in your report, so {bot} starts it when there's room.")
QUOTE=("\n\nThe user's message that asked for this, as they wrote it in {ref}'s chat{cut} (this is the user speaking; the rest is "
       "{bot}'s):\n«{words}»")


class Origin(NamedTuple):
    ref: str    # the workstream whose chat they asked in
    said: str   # their newest words there
    quote: str  # their words this turn, quoted for whoever gets the work
    at: float   # when they wrote them

    @property
    def lead(self):return f'From {self.ref}, where the user asked for this: '


def may(home,sid,me):
    """Whether this workstream is the owner's own, on a bot set up for this. Without the private settings nothing changes."""
    return work_worker_ask.enabled(home) and work_runtime.enabled(home) and work_worker_ask.allowed(home,sid,me,me.coordinator)


def typed_in(db,sid,since,ours,standing):
    """What the user put into a running turn of this chat since then, as (when, words). Only such a message has this form; a row
    that merely looks like theirs isn't proof: Hermes writes a dozen kinds of its own."""
    for at,text,api in db.execute(f"""SELECT timestamp,content,api_content FROM messages WHERE session_id=? AND role='user' AND timestamp>=?
            AND (display_kind IS NULL OR display_kind='steer') AND {standing} ORDER BY id""",(sid,since)).fetchall():
        steered=work_coord.STEERED.fullmatch((text or '').strip())
        if not steered and not (api and api.startswith(CUT_IN) and api.endswith('\n\n'+text)):continue
        words=work_coord.own_words(text,ours,'steer' if steered else None)
        if words:yield at,words


def asked_now(home,store,me):
    """What the user wrote themselves this turn, newest first, as (when, words), each proved by how it got there: the gateway's
    record of who started the turn, or the form only a message put into a running turn has, less what the plugin put in that
    way. None when it can't be read."""
    found=[]
    try:
        ours=work_coord.sent_there(store,me)
        for _,_,text in work_intent.inputs(home,me.session_id,active=True):found.append((me.turn_at,text.strip()))
        # A reply typed on the app's work list comes in through the plugin, which keeps it as the user's.
        replies={x['text'].strip() for x in store.outbox_rows(me.ref,'user_send')}-{x.strip() for x in ours}
        with closing(sqlite3.connect((home/'state.db').as_uri()+'?mode=ro',uri=True,timeout=.5)) as db:
            # Whatever a condense since did with them: a turn still running wasn't taken back, and copies keep their time.
            began=db.execute("""SELECT json_extract(payload_json,'$.text') FROM session_admissions WHERE target_session_id=? AND status='started'
                AND request_id LIKE 'conduit-plugin-%' AND principal_id NOT LIKE 'automation:%'""",(me.session_id,)).fetchall() if replies else ()
            found+=[(me.turn_at,text.strip()) for text, in began if isinstance(text,str) and text.strip() in replies]
            kept=f'({work_intent.stands(db)} OR {work_intent.restated(db)})'  # one they took back asks for nothing
            for at,words in typed_in(db,me.session_id,me.turn_at,ours,kept):
                if words not in (x[1] for x in found):found.append((at,words))
    except Exception:
        logging.getLogger(__name__).warning("conduit_push: couldn't tell what the user asked in %s",me.ref,exc_info=True)
        return None
    return sorted(found,key=lambda x:x[0],reverse=True)


def origin(me,bot,found):
    """The user's own request in this workstream's turn, from what asked_now ``found``."""
    said=[text for _,text in found]
    kept,room=[],WORDS_CHARS
    for text in said:  # newest first: when they don't all fit, the one that asks stays
        if room<=0:break
        kept.append(text if len(text)<=room else text[:room-1].rstrip()+'…');room-=len(kept[-1])
    cut='' if kept==said else f', shortened to {WORDS_CHARS} characters'
    return Origin(me.ref,said[0],QUOTE.format(ref=me.ref,cut=cut,bot=bot,words='\n\n'.join(reversed(kept))),found[0][0])


def handle(home,sid,me,name,args):
    from . import work_tool as tool
    if not may(home,sid,me):
        return dict(ok=False,error='not_bot_chat',note=tool.IN_WORKSTREAM)
    extra=sorted(set(args)-FIELDS[name])
    if extra:return dict(ok=False,error='coordinator_only',note=f"Nothing was started or sent: {', '.join(extra)} can't be given from a workstream. Leave it out.")
    store=work_store.Store(home);bot=tool._bot_name(home);found=asked_now(home,store,me)
    if found is None:return dict(ok=False,error='couldnt_check',note=UNREAD)
    if not found:return dict(ok=False,error='not_users_turn',note=NOT_THEIRS.format(bot=bot))
    asked=origin(me,bot,found)
    broker=tool.work_broker.Broker(home)
    tool._sweep(home,store,broker)
    if name=='work_start':
        out=tool._start(home,store,broker,args,me.coordinator,origin=asked)
        if out.get('error')=='busy':out['note']=FULL.format(bot=bot)
        try:
            if out.get('ok'):store.event_add(out['ref'],'sent',me.ref,work_coord._short(asked.said,work_store.EVENT_CHARS),
                                             source='start:'+out['ref'],key='asked-in:'+out['ref'],detail='it started this')
        except sqlite3.Error:  # it's running: never told it failed, or it would be started again
            logging.getLogger(__name__).debug("conduit_push: couldn't keep where a workstream was asked for",exc_info=True)
        return out
    work=store.get(args.get('ref'))
    if work is None:return tool._no_such(args.get('ref'))
    if work.ref==me.ref:return dict(ok=False,ref=me.ref,error='here',note="That's this workstream, so nothing was sent. Do it here.")
    if work.kind!='workstream' or tool._from_call(work) or tool._call_of(work) or tool._in_room(work):
        return dict(ok=False,ref=work.ref,error='not_bot_chats',note=tool.ELSEWHERE_NOT_HERS.format(ref=work.ref))
    # Added to the step it's on, not cutting it off, and never taken as the answer to a question it asked them itself.
    how='after' if work.status=='needs_you' else args['how'] if args.get('how') in ('auto','add','after') else 'add'
    sent=tool._send(home,store,broker,work,{**args,'how':how},me.coordinator,origin=asked)
    if sent.get('ok'):sent['note']=sent.get('note','')+f" Tell the user in a line; its report goes to {bot}'s Bot Chat."
    return sent
