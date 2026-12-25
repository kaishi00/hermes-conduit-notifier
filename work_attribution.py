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


# Where a note of Conduit's may begin inside a row that Hermes joined from several.
_HEAD=re.compile(r'^(?:.+, who coordinates this work, passes on:$|.+ (?:answered|is still on) A\d+, the ask .+ for this work[.,]|Urgent peer fact, )',re.M)


def _places(text,body):
    """Where ``text`` stands in ``body`` on lines of its own; inside a line it's a quote."""
    found=[];at=body.find(text)
    while at>=0:
        end=at+len(text)
        if (not at or body[at-1]=='\n') and (end==len(body) or body[end]=='\n'):found.append((at,end))
        at=body.find(text,at+1)
    return found


def _parts(body,kinds,unsure=()):
    """What a row joined from several is made of, in order: ``[(kind, text)]``, ``user`` for words no record of sending
    covers. Hermes puts one line break between two messages added to a turn at once. None when no note is in it, or when
    whose one of them is can't be told: it's there twice, or it's one of the ``unsure`` texts, sent but not provably so."""
    if not _HEAD.search(body):return None
    found=[]
    for text in sorted({*kinds,*unsure},key=len,reverse=True):
        places=[(at,end) for at,end in _places(text,body) if not any(at<e and s<end for s,e,_ in found)]
        if not places:continue
        if len(places)>1 or text not in kinds:return None
        found.append((*places[0],kinds[text]['kind']))
    if not found:return None
    parts=[];at=0
    for start,end,kind in sorted(found):
        if start>at:parts.append(('user',body[at:start-1]))
        parts.append((kind,body[start:end]));at=end+1
    if at<=len(body):parts.append(('user',body[at:]))
    return parts


def rows(store, work):
    """Which rows of this workstream's chat Conduit wrote, each proved by one exact record of sending it: a row the
    user typed, pasted or can't be told from theirs is left out. IDs, kinds and sizes only. A row Hermes joined from
    several messages is ``joined``, with the kind and size of each of its ``parts``."""
    if work.kind!='workstream' or not work.session_id:return []
    from .work_coord import PEER_FACT
    try:
        with store._db(write=False) as con:
            sent=[dict(row) for row in con.execute("""SELECT kind,text,target,created_at,outcome FROM outbox
                WHERE ref=? AND kind IN ('start','send','answer','user_send','peer')""",(work.ref,))]
            kept={row['text'] for row in sent if row['kind']=='peer'}
            sent+=[dict(kind='peer',text=PEER_FACT+row['text'],target=work.session_id,created_at=row['at'],outcome='accepted')
                   for row in con.execute("SELECT text,at FROM events WHERE ref=? AND kind='inform'",(work.ref,)) if PEER_FACT+row['text'] not in kept]
        counts=Counter(row['text'].strip() for row in sent)
        kinds={row['text'].strip():row for row in sent if row['kind']!='user_send' and counts[row['text'].strip()]==1
               and row['outcome'] in ('accepted','queued') and (row['kind']=='start' or row['target']==work.session_id)
               and _shape(row['kind'],row['text'])}
        if not kinds:return []
        unsure={text for text in counts if text not in kinds and _HEAD.match(text)}
        with closing(sqlite3.connect((store.home/'state.db').as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
            has={column[1] for column in db.execute('PRAGMA table_info(messages)')}
            # Condensing a chat stores its rows again under the same uid, and a copy can come without its metadata. One uid
            # is one message, however often it's stored; words that were sent or typed again have a uid of their own.
            uid="NULLIF(message_uid,'')" if 'message_uid' in has else 'NULL'
            # A store from before one of these has no copies of that sort: its rows count as drawn.
            live='active' if 'active' in has else '1';kept='compacted' if 'compacted' in has else '0'
            hits={};bare=set()
            for rowid,text,shown,raw,at,one in db.execute(f"""SELECT m.id,m.content,m.display_kind,m.display_metadata,m.timestamp,{uid} FROM messages m
                    JOIN (SELECT MIN(CASE WHEN display_kind='steer' OR display_metadata LIKE '%conduit-plugin-%' THEN id END) AS first,
                                 MAX(id) AS last FROM messages
                          WHERE session_id=? AND role='user'
                          GROUP BY COALESCE({uid},id) HAVING first IS NOT NULL ORDER BY last DESC LIMIT 512) g ON m.id=g.first ORDER BY g.last DESC""",(work.session_id,)):
                wrapped=_STEER.match(text) if shown=='steer' else None
                body=(wrapped[1] if wrapped else text).strip()
                if body not in kinds:
                    parts=_parts(body,kinds,unsure) if wrapped else None
                    if wrapped and not parts and _HEAD.search(body):
                        for words in kinds:  # nobody's for sure here, so not theirs elsewhere either
                            if _places(words,body):hits[words]=None
                    if parts:
                        # Each note is still one message: the same words in another row leave both unclaimed.
                        for kind,words in parts:
                            if kind!='user':
                                bare.add(words);hits[words]=None if words in hits else (rowid,None,at,body,one,text,parts)
                    continue
                req=None
                if shown!='steer':
                    meta=json.loads(raw);req=meta.get('submission_id')
                    if not re.fullmatch(r'conduit-plugin-[a-f0-9]{32}',req or '') or not meta.get('gateway_input_owner'):continue
                else:bare.add(body)
                # The same words twice: one could be the user's own paste, so neither is claimed.
                hits[body]=None if body in hits else (rowid,req,at,text if not wrapped else body,one,text,None)
            if bare:
                # Only its words say who sent a steer, so the same ones in a message with no mark leave it unclaimed too,
                # also inside a paste of a whole joined row, or in a steer whose own mark was lost.
                for text,one in db.execute(f"SELECT content,{uid} FROM messages WHERE session_id=? AND role='user' AND display_kind IS NULL",(work.session_id,)):
                    wrapped=_STEER.match(text) if isinstance(text,str) else None
                    body=(wrapped[1] if wrapped else text).strip() if isinstance(text,str) else ''
                    if body not in bare and not _HEAD.search(body):continue
                    for words in bare:
                        if hits.get(words) and (not one or one!=hits[words][4]) and _places(words,body):hits[words]=None
            result=[];older=[];seen=set()
            for body,hit in hits.items():
                if not hit:continue
                rowid,req,at,text,one,stored,parts=hit;row=kinds[body]
                if parts:
                    if rowid in seen:continue
                    seen.add(rowid)
                    # One of its notes that can't be claimed leaves the whole row as it is.
                    if any(not hits.get(words) or at<kinds[words]['created_at'] for kind,words in parts if kind!='user'):continue
                elif at<row['created_at']:continue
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
                size=lambda words:len(words.encode('utf8'))
                proof=[dict(row_id=n,kind='joined' if parts else row['kind'],bytes=size(text if text!=stored else words)) for n,words,_,_ in copies]
                if parts:
                    for entry in proof:entry['parts']=[dict(kind=kind,bytes=size(words)) for kind,words in parts]
                result+=proof[:1];older+=proof[1:]
        newest=lambda x:-x['row_id']
        result=sorted(result,key=newest)[:KEEP]
        return sorted(result+sorted(older,key=newest)[:KEEP-len(result)],key=newest)
    except (ValueError,TypeError,AttributeError,sqlite3.Error,OSError):return []
