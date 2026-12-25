"""Presentation-only receipts. Never edit transcript rows or trust a copied header."""
import json
import re
import sqlite3
from contextlib import closing
from collections import Counter


# Hermes wraps words added to a running turn (session_rules/turns.py). The row keeps no sender, so the exact words do.
_STEER=re.compile(r'\s*\[OUT-OF-BAND USER MESSAGE[^\]\n]*\]\n(.*)\n\[/OUT-OF-BAND USER MESSAGE\]\s*\Z',re.S)
KEEP=129  # what the apps accept


def _shape(kind,text):
    """Whether ``text`` is what the plugin writes for this kind, so a card can read it."""
    first=text.partition('\n')[0]
    if kind=='start':return text.startswith("You're working on a task for ")
    if kind=='send':return first.endswith(', who coordinates this work, passes on:')
    if kind=='answer':return bool(re.match(r'.+ (?:answered|is still on) A\d+, the ask .+ for this work[.,]',first))
    return kind=='peer'


def rows(store, work):
    """Which rows of this workstream's chat Conduit wrote, each proved by one exact record of sending it: a row the
    user typed, pasted or can't be told from theirs is left out. IDs, kinds and sizes only."""
    if work.kind!='workstream' or not work.session_id:return []
    from .work_coord import PEER_FACT
    try:
        with store._db(write=False) as con:
            sent=[dict(row) for row in con.execute("""SELECT kind,text,target,created_at,outcome FROM outbox
                WHERE ref=? AND kind IN ('start','send','answer','user_send')""",(work.ref,))]
            sent+=[dict(kind='peer',text=PEER_FACT+row['text'],target=work.session_id,created_at=row['at'],outcome='accepted')
                   for row in con.execute("SELECT text,at FROM events WHERE ref=? AND kind='inform'",(work.ref,))]
        counts=Counter(row['text'].strip() for row in sent)
        kinds={row['text'].strip():row for row in sent if row['kind']!='user_send' and counts[row['text'].strip()]==1
               and row['outcome'] in ('accepted','queued') and (row['kind']=='start' or row['target']==work.session_id)
               and _shape(row['kind'],row['text'])}
        if not kinds:return []
        with closing(sqlite3.connect((store.home/'state.db').as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
            has={column[1] for column in db.execute('PRAGMA table_info(messages)')}
            # Condensing a chat stores its rows again under the same uid, and a copy can come without its metadata. One uid
            # is one message, however often it's stored; words that were sent or typed again have a uid of their own.
            uid="NULLIF(message_uid,'')" if 'message_uid' in has else 'NULL'
            hits={}
            for rowid,text,shown,raw,at,one in db.execute(f"""SELECT MIN(id),content,display_kind,display_metadata,timestamp,{uid} FROM messages
                    WHERE session_id=? AND role='user' AND (display_kind='steer' OR display_metadata LIKE '%conduit-plugin-%')
                    GROUP BY COALESCE({uid},id) ORDER BY 1 DESC LIMIT 512""",(work.session_id,)):
                wrapped=_STEER.match(text) if shown=='steer' else None
                body=(wrapped[1] if wrapped else text).strip()
                if body not in kinds:continue
                req=None
                if shown!='steer':
                    meta=json.loads(raw);req=meta.get('submission_id')
                    if not re.fullmatch(r'conduit-plugin-[a-f0-9]{32}',req or '') or not meta.get('gateway_input_owner'):continue
                # The same words twice: one could be the user's own paste, so neither is claimed.
                hits[body]=None if body in hits else (rowid,req,at,text if not wrapped else body,one,text)
            result=[];older=[]
            for body,hit in hits.items():
                if not hit:continue
                rowid,req,at,text,one,stored=hit;row=kinds[body]
                if at<row['created_at']:continue
                if req:
                    payloads=db.execute("SELECT payload_json FROM session_admissions WHERE target_session_id=? AND request_id=? AND status IN ('started','terminal')",(work.session_id,req)).fetchall()
                    if len(payloads)!=1 or json.loads(payloads[0][0]).get('text')!=text:continue
                ids=[rowid]
                if one:
                    # The copy Hermes shows first (its live one, else the newest); an app that read the chat before still has another.
                    ids=[r[0] for r in db.execute("""SELECT id FROM messages WHERE session_id=? AND message_uid=? AND role='user' AND content=?
                         AND timestamp=? AND (active=1 OR compacted=1) ORDER BY active DESC,id DESC""",(work.session_id,one,stored,at))]
                    if not ids:continue  # taken back
                proof=[dict(row_id=n,kind=row['kind'],bytes=len(text.encode('utf8'))) for n in ids]
                result+=proof[:1];older+=proof[1:]
        newest=lambda x:-x['row_id']
        result=sorted(result,key=newest)[:KEEP]
        return sorted(result+sorted(older,key=newest)[:KEEP-len(result)],key=newest)
    except (ValueError,TypeError,AttributeError,sqlite3.Error,OSError):return []
