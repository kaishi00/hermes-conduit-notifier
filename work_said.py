"""A go-ahead the user gave in a workstream's own chat, for the bot that takes the step (W34, 2026-12-23).

They approve a release where they work, and a bot that isn't in that chat does it, maybe hours later. The workstream copies the
words that cover the step into its request. They go along as the user's only when the gateway's or Hermes' own record has them
writing or picking them there, never on the workstream's word. What they were answering goes too, or "yes to both" says nothing,
and so does everything they wrote there since: a later "hold it" can't be left out."""
import json
import logging
import re
import sqlite3
import time
from contextlib import closing
from typing import NamedTuple

from . import work_coord, work_intent, work_split, work_store

DAYS=3
MOST_SINCE=10    # more than this from them since, and it's asked again
SAID_CHARS=600   # what the workstream may copy: the part that covers the step
ASKED_CHARS=1200
FIELD={'type':'string','description':"From a workstream's own chat, when a step here needs the user's go-ahead (publishing, deploying, deleting) and "
       "they gave it in this chat: those words of theirs, copied exactly. They're checked against the chat's record and go along as the user's."}
NOT_THEIRS=(f"Nothing was sent. The last {DAYS} days of this chat have no message or answer from the user with those words. Copy them exactly as "
            "they wrote or picked them. If they never said it here, ask them here first, or leave said out when no step needs their go-ahead.")
MUCH_SINCE=("Nothing was sent. They've written a lot here since they said that, so it may no longer be what they want. Ask them once more, "
            "and use that answer.")
TOO_LONG=f"Nothing was sent. said takes up to {SAID_CHARS} characters: copy only the part that covers the step."
UNREAD="Couldn't check what the user wrote here just now, so nothing was sent. Try once more; if it still fails, tell them so."
COORDINATOR="Nothing was sent. said is for a workstream's own chat. From here the user's message you're answering goes along by itself: leave it out."
LINE=(" The user's own words on this, which Conduit found in {ref}'s chat itself, not {ref}'s account of them: on {when} they wrote{more} "
      "(this is the user speaking, and counts as their go-ahead where it covers a step): «{words}»{asked}")
ASKED=" They were answering this from {ref}, whose words these are and not the user's: “{asked}”"
WORK_ASKED="\n\n{ref}, {asker}'s workstream, had asked the user this (its words, not theirs):\n“{asked}”"
# The apps read the user's words from this opening to the last ».
WORK=("\n\nThe user's message that covers this, as they wrote it in the chat of {asker}'s {ref} on {when}{more} (this is the user speaking; "
      "{asker}'s and {bot}'s own words are theirs):\n«{words}»")
MORE=' this, then the rest of it since'
SINCE=', and all they wrote there since'


class Said(NamedTuple):
    ref: str     # the workstream whose chat they said it in
    at: float
    words: str   # theirs: the message that covers the step, then all since
    more: bool   # whether some of it came since
    asked: str   # what that message answered, in the workstream's words

    def kept(self):return dict(work=self.ref,at=self.at,more=self.more,asked=self.asked)


def _when(at):return time.strftime('%-d %b at %H:%M',time.localtime(at))


def _tail(text):
    """The end of a message, from where a line or sentence starts: a question comes last."""
    text=text.strip()
    if len(text)<=ASKED_CHARS:return text
    end=text[-ASKED_CHARS:];cut=re.search(r'\n+|(?<=[.!?]) ',end[:ASKED_CHARS//2])
    return '…'+end[cut.end() if cut else 0:].lstrip()


def wrote(home,store,me,since):
    """All the user wrote or picked in this workstream's chat since then, oldest first, as (when, words, what it answered)."""
    ours=work_coord.sent_there(store,me);ids=work_intent.chain(home,me.session_id);here=','.join('?'*len(ids))
    found=[(at,text,None) for at,text in work_intent.dated(home,me.session_id,since)]
    # Typed on the app's work list: it goes in through the plugin, which keeps it as theirs.
    found+=[(x['created_at'],x['text'].strip(),None) for x in store.outbox_rows(me.ref,'user_send')
            if x['created_at']>=since and x['outcome'] not in ('refused','error') and x['text'].strip() not in ours]
    # A question of its own that waited in this chat, and what they picked.
    with store._db(write=False) as con:
        for text,status,answer,at in con.execute("""SELECT text,status,answer,answered_at FROM proposals WHERE chat=? AND answered_at>=?
                AND status IN ('approved','declined','answered')""",(me.session_id,since)):
            found.append((at,(answer or '').strip() or {'approved':'Yes','declined':'No'}.get(status,''),text))
    with closing(sqlite3.connect((home/'state.db').as_uri()+'?mode=ro',uri=True,timeout=.5)) as db:
        kept=f'({work_intent.stands(db)} OR {work_intent.restated(db)})'
        for sid in ids:found+=[(at,text,None) for at,text in work_split.typed_in(db,sid,since,ours,kept)]
        calls=set()
        for call,at,text in db.execute(f"""SELECT tool_call_id,timestamp,content FROM messages WHERE session_id IN ({here}) AND role='tool'
                AND tool_name='clarify' AND timestamp>=? AND {work_intent.stands(db,call=True)} ORDER BY id""",(*ids,since)):
            if call in calls:continue  # a condensed copy: only the first is whole
            calls.add(call)
            try:rows=json.loads(text)['responses']
            except (KeyError,TypeError,ValueError):continue
            for x in rows if isinstance(rows,list) else ():
                picked=x.get('user_response') if isinstance(x,dict) and x.get('status')=='answered' else None
                if picked:found.append((at,'; '.join(map(str,picked)) if isinstance(picked,list) else str(picked),str(x.get('question') or '')))
        once={}
        for at,text,asked in sorted(found,key=lambda x:x[0]):
            if text:once.setdefault((round(at,2),text),(at,text,asked))
        def before(at):
            for text, in db.execute(f"""SELECT content FROM messages WHERE session_id IN ({here}) AND role='assistant' AND timestamp<?
                    AND trim(COALESCE(content,''))!='' ORDER BY timestamp DESC,id DESC LIMIT 20""",(*ids,at)):
                if text.strip() not in ('[SILENT]','Still working.'):return text
            return ''
        return [(at,text,_tail(before(at) if asked is None else asked)) for at,text,asked in once.values()]


def _fit(text,match,since):
    """The message that covers the step and everything after it, in what a request carries: shortened when it must be, never dropped."""
    from .work_tool import USER_WORDS_CHARS as room
    mine=room if not since else max(room*3//5,match.end()-match.start()+2)
    if len(text)>mine:
        start=max(0,min(match.start(),len(text)-mine+2)) if match.end()>mine-1 else 0
        text=('…' if start else '')+text[start:start+mine-2].strip()+('…' if start+mine-2<len(text) else '')
    if since:
        each=(room-len(text))//len(since)-2
        since=[x if len(x)<=each else x[:each-1].rstrip()+'…' for x in since]
    return '\n\n'.join([text,*since])


def find(home,store,me,words):
    """(the user's words as proved, None), or (None, why nothing is sent)."""
    words=words.strip().strip('«»“”"').strip()
    if len(words)>SAID_CHARS:return None,dict(ok=False,error='said',note=TOO_LONG)
    try:rows=wrote(home,store,me,time.time()-DAYS*86400)
    except Exception:
        logging.getLogger(__name__).warning("conduit_push: couldn't look up what the user said in %s",me.ref,exc_info=True)
        return None,dict(ok=False,error='couldnt_check',note=UNREAD)
    same=re.compile(r'(?<!\w)'+r'\s+'.join(map(re.escape,words.split()))+r'(?!\w)',re.I) if words else None
    hit=next(((i,m) for i in range(len(rows)-1,-1,-1) if (m:=same.search(rows[i][1]))),None) if same else None
    if hit is None:return None,dict(ok=False,error='not_theirs',note=NOT_THEIRS)
    i,match=hit;at,text,asked=rows[i];since=[x[1] for x in rows[i+1:]]
    if len(since)>MOST_SINCE:return None,dict(ok=False,error='said_long_ago',note=MUCH_SINCE)
    return Said(me.ref,at,_fit(text,match,since),bool(since),asked),None


def line(said):
    """For the Bot Chat the request goes to."""
    return LINE.format(ref=said.ref,when=_when(said.at),more=MORE if said.more else '',words=said.words,
                       asked=ASKED.format(ref=said.ref,asked=said.asked) if said.asked else '')


def brief(kept,words,asker,bot):
    """For the workstream that takes the request, from what the request kept."""
    ref=str(kept.get('work') or 'workstream');asked=str(kept.get('asked') or '')
    return ((WORK_ASKED.format(ref=ref,asker=asker,asked=asked) if asked else '')
            +WORK.format(asker=asker,bot=bot,ref=ref,when=_when(float(kept.get('at') or 0)),more=SINCE if kept.get('more') else '',words=words))
