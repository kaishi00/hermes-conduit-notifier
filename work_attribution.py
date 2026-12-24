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
            hits={}
            for rowid,text,shown,raw,at in db.execute("""SELECT id,content,display_kind,display_metadata,timestamp FROM messages
                    WHERE session_id=? AND role='user' AND (display_kind='steer' OR display_metadata LIKE '%conduit-plugin-%')
                    ORDER BY id DESC LIMIT 512""",(work.session_id,)):
                wrapped=_STEER.match(text) if shown=='steer' else None
                body=(wrapped[1] if wrapped else text).strip()
                if body not in kinds:continue
                req=None
                if shown!='steer':
                    meta=json.loads(raw);req=meta.get('submission_id')
                    if not re.fullmatch(r'conduit-plugin-[a-f0-9]{32}',req or '') or not meta.get('gateway_input_owner'):continue
                # The same words twice: one could be the user's own paste, so neither is claimed.
                hits[body]=None if body in hits else (rowid,req,at,text if not wrapped else body)
            result=[]
            for body,hit in hits.items():
                if not hit:continue
                rowid,req,at,text=hit;row=kinds[body]
                if at<row['created_at']:continue
                if req:
                    payloads=db.execute("SELECT payload_json FROM session_admissions WHERE target_session_id=? AND request_id=? AND status IN ('started','terminal')",(work.session_id,req)).fetchall()
                    if len(payloads)!=1 or json.loads(payloads[0][0]).get('text')!=text:continue
                result.append(dict(row_id=rowid,kind=row['kind'],bytes=len(text.encode('utf8'))))
        return sorted(result,key=lambda x:-x['row_id'])[:KEEP]
    except (ValueError,TypeError,AttributeError,sqlite3.Error,OSError):return []
