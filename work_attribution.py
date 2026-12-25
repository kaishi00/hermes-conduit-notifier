"""Presentation-only receipts. Never edit transcript rows or trust a copied header."""
import json
import re
import sqlite3
from contextlib import closing
from collections import Counter

from .carried_display import WRAPPED as _STEER


# Hermes wraps words added to a running turn (session_rules/turns.py). The row keeps no sender, so the exact words do.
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
            # A store from before one of these has no copies of that sort: its rows count as drawn.
            live='active' if 'active' in has else '1';kept='compacted' if 'compacted' in has else '0'
            hits={};bare=set()
            for rowid,text,shown,raw,at,one in db.execute(f"""SELECT m.id,m.content,m.display_kind,m.display_metadata,m.timestamp,{uid} FROM messages m
                    JOIN (SELECT MIN(id) AS first,MAX(id) AS last FROM messages
                          WHERE session_id=? AND role='user' AND (display_kind='steer' OR display_metadata LIKE '%conduit-plugin-%')
                          GROUP BY COALESCE({uid},id) ORDER BY last DESC LIMIT 512) g ON m.id=g.first ORDER BY g.last DESC""",(work.session_id,)):
                wrapped=_STEER.match(text) if shown=='steer' else None
                body=(wrapped[1] if wrapped else text).strip()
                if body not in kinds:continue
                req=None
                if shown!='steer':
                    meta=json.loads(raw);req=meta.get('submission_id')
                    if not re.fullmatch(r'conduit-plugin-[a-f0-9]{32}',req or '') or not meta.get('gateway_input_owner'):continue
                else:bare.add(body)
                # The same words twice: one could be the user's own paste, so neither is claimed.
                hits[body]=None if body in hits else (rowid,req,at,text if not wrapped else body,one,text)
            if bare:
                # Only its words say who sent a steer, so the same ones in a message with no mark leave it unclaimed too.
                for text,one in db.execute(f"SELECT content,{uid} FROM messages WHERE session_id=? AND role='user' AND display_kind IS NULL",(work.session_id,)):
                    body=text.strip() if isinstance(text,str) else ''
                    if body in bare and hits.get(body) and (not one or one!=hits[body][4]):hits[body]=None
            result=[];older=[]
            for body,hit in hits.items():
                if not hit:continue
                rowid,req,at,text,one,stored=hit;row=kinds[body]
                if at<row['created_at']:continue
                if req:
                    payloads=db.execute("SELECT payload_json FROM session_admissions WHERE target_session_id=? AND request_id=? AND status IN ('started','terminal')",(work.session_id,req)).fetchall()
                    if len(payloads)!=1 or json.loads(payloads[0][0]).get('text')!=text:continue
                copies=[(rowid,stored,1,0)]
                if one:
                    # A history is rebuilt without a row's outer blank space, so that never tells two copies apart.
                    copies=[c for c in db.execute(f"""SELECT id,content,{live},{kept} FROM messages WHERE session_id=? AND message_uid=? AND role='user'
                            AND timestamp=? ORDER BY {live} DESC,id DESC""",(work.session_id,one,at)) if isinstance(c[1],str) and c[1].strip()==stored.strip()]
                    # The copy Hermes shows first (its live one, else the newest). An app that read the chat before still has
                    # another, the set-aside original too, as long as one copy stands: with none, the message was taken back.
                    copies=[c for c in copies if c[2] or c[3]]+[c for c in copies if not (c[2] or c[3])]
                    if not copies or not (copies[0][2] or copies[0][3]):continue
                proof=[dict(row_id=n,kind=row['kind'],bytes=len((text if text!=stored else words).encode('utf8'))) for n,words,_,_ in copies]
                result+=proof[:1];older+=proof[1:]
        newest=lambda x:-x['row_id']
        result=sorted(result,key=newest)[:KEEP]
        return sorted(result+sorted(older,key=newest)[:KEEP-len(result)],key=newest)
    except (ValueError,TypeError,AttributeError,sqlite3.Error,OSError):return []
