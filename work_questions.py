"""A question a workstream asked in its own chat that ran out there. It waits in that chat with its choices, as the Bot Chat's
do, until the user taps one or writes there, or the work goes on without it."""
import re
import sqlite3
import time
from contextlib import closing

from . import work_runtime as rt

#: meta, by question: how many messages its chat had been given when it was kept. One given before isn't its answer.
GIVEN='question-given:'
KEPT=("[the user didn't answer in time, so {what} in this chat with the choices, as {ids}. Do what doesn't depend on it, say in "
      "your reply what you asked, and end with assignment=needs_input. A tap on it or a message here starts you again; don't ask it "
      "again.]")


def chat_of(store,work):
    """The chat a question this workstream left unanswered waits in: its own, while its assignment runs. '' for none."""
    if work.closed_at or (work.reply_to or {}).get('room') or rt.state(store,work.ref) in ('','completed','resolved','stopped'):return ''
    return work.session_id


def _admitted(home,chat,what,more=''):
    with closing(sqlite3.connect((home/'state.db').as_uri()+'?mode=ro',uri=True,timeout=.25)) as db:
        return db.execute(f'SELECT {what} FROM session_admissions WHERE target_session_id=? {more} ORDER BY seq DESC LIMIT 1',(chat,)).fetchone()


def kept(store,chat,items):
    try:last=(_admitted(store.home,chat,'seq') or (0,))[0]
    except sqlite3.Error:last=0
    for item in items:store.set_meta(GIVEN+item,str(last))


def tapped(con,home,a):
    """Whether this turn brings the user's own answer to a question asked here: the very line their answer left for this chat."""
    try:row=_admitted(home,a['session'],"request_id,json_extract(payload_json,'$.text')","AND status='started' AND intent='queue'")
    except sqlite3.Error:return False
    return bool(row and re.fullmatch('conduit-plugin-[a-f0-9]{32}',row[0] or '')
                and any(line and line in (row[1] or '') for line, in con.execute(
                    "SELECT text FROM outbox WHERE kind='line_answer' AND target=? ORDER BY created_at DESC LIMIT 20",(a['session'],))))


def settle(con,home,a,typed):
    """The work goes on: what it asked before the user's message here, or before newer instructions, waits no more."""
    now=0
    if typed:
        try:now=(_admitted(home,a['session'],'seq',"AND status='started' AND intent='queue'") or (0,))[0]
        except sqlite3.Error:pass
    # Newer instructions count once they're here: not one that never arrived, nor one still queued behind this turn.
    try:
        with closing(sqlite3.connect((home/'state.db').as_uri()+'?mode=ro',uri=True,timeout=.25)) as db:
            queued={text for text, in db.execute("SELECT json_extract(payload_json,'$.text') FROM session_admissions "
                                                 "WHERE target_session_id=? AND status='queued'",(a['session'],))}
    except sqlite3.Error:queued=set()
    sent=max((at for at,text in con.execute("SELECT created_at,text FROM outbox WHERE ref=? AND target=? AND kind IN ('send','user_send') "
              "AND outcome NOT IN ('refused','cancelled','error','lost','expired','dropped')",(a['ref'],a['session'])) if text not in queued),default=0)
    for item,asked in con.execute("SELECT id,created_at FROM proposals WHERE status='open' AND chat=?",(a['session'],)).fetchall():
        given=con.execute('SELECT value FROM meta WHERE key=?',(GIVEN+item,)).fetchone()
        if sent>asked or now>int(given[0] if given else 0):
            con.execute("UPDATE proposals SET status='withdrawn',answered_at=? WHERE status='open' AND id=?",(time.time(),item))


def with_user(home,sid):
    """Whether the user is working with this workstream in its own chat: what it has them pick from shows there."""
    from . import work_store,work_tool
    w=work_tool._workstream(sid,home)[1]
    if w is None or not rt.enabled(home):return False
    with work_store.Store(home)._db(write=False) as con:
        a=rt.get(con,w.ref)
        return bool(a and a['state']=='working' and a.get('talk') and rt.current(con,a))


def waits(con,chat):
    """When the last question that still waits on the user in this chat was asked; 0 for none."""
    return con.execute("SELECT max(created_at) FROM proposals WHERE status='open' AND chat=?",(chat,)).fetchone()[0] or 0


def asked(store,w):
    """What an open workstream asked the user in its chat and still waits on, oldest first."""
    if w.closed_at or not w.session_id or not rt.enabled(store.home):return []
    return [row['text'] for row in store._read("SELECT text FROM proposals WHERE status='open' AND chat=? ORDER BY created_at",(w.session_id,))]
