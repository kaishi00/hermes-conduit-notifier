"""What the Work list costs. The apps read it every few seconds, in the process that answers chats: each of its SQLite
calls and looks at the disk can wait 5 ms for the interpreter while Hermes is busy, so a list that made thousands of
them held up a workstream someone was opening (Eric, 2026-12-25)."""
from importlib import import_module
import sqlite3
import threading
import time

import pytest
from test_assignment_runtime import runtime,home,on,bots,hermes,work,WORKER
from test_attribution import ANSWER,FACT,WRAP,answered,rows_table,submitted

cards=import_module(work.__package__+'.work_attribution')
stores,passive=work.work_store,work.work_passive


def marked(db):
    """Hermes' own mark of a chat's transcript, moved by a rewrite in place."""
    db.execute('ALTER TABLE sessions ADD COLUMN transcript_revision INTEGER NOT NULL DEFAULT 0')


@pytest.fixture
def read(monkeypatch):
    """The workstreams whose chat was read, one entry a time."""
    monkeypatch.setattr(cards,'_kept',{});seen=[];real=cards._rows
    monkeypatch.setattr(cards,'_rows',lambda store,w,db:seen.append(w.ref) or real(store,w,db))
    return seen


def notes(home):
    return [r['row_id'] for r in work.app_list(home)['work'][0].get('note_rows',[])]


def test_a_chat_is_read_again_only_once_it_changed(runtime,home,on,hermes,read):
    at=answered(on,hermes)
    with sqlite3.connect(runtime.db) as db:marked(db);put=rows_table(db);put(1,WRAP%ANSWER,at=at)
    assert notes(home)==[1] and notes(home)==[1] and read==['W1']
    changes=[
        ('a message',lambda db:rows(db,2,'go on'),[1]),
        ('one rewritten in place',lambda db:(db.execute("UPDATE messages SET content='gone' WHERE id=1"),db.execute('UPDATE sessions SET transcript_revision=1 WHERE id=?',(WORKER,))),[]),
        ('and back',lambda db:(db.execute('UPDATE messages SET content=? WHERE id=1',(WRAP%ANSWER,)),db.execute('UPDATE sessions SET transcript_revision=2 WHERE id=?',(WORKER,))),[1]),
        ('one taken back',lambda db:db.execute('UPDATE messages SET active=0 WHERE id=1'),[]),
    ]
    def rows(db,n,text):db.execute("INSERT INTO messages(id,session_id,role,content,timestamp,message_uid,active,compacted) VALUES(?,?,'user',?,?,?,1,0)",(n,WORKER,text,at,f'v{n}'))
    for n,(what,change,found) in enumerate(changes,2):
        with sqlite3.connect(runtime.db) as db:change(db)
        assert notes(home)==found,what
        assert notes(home)==found and read==['W1']*n,what


def test_a_message_counts_once_its_turn_or_its_send_is_known(runtime,home,on,hermes,read):
    at=answered(on,hermes)
    with sqlite3.connect(runtime.db) as db:
        marked(db);put=rows_table(db);meta=submitted(db);db.execute("UPDATE session_admissions SET status='queued'")
        put(1,ANSWER,None,meta,at=at)
    assert notes(home)==[]
    with sqlite3.connect(runtime.db) as db:db.execute("UPDATE session_admissions SET status='started'")
    assert notes(home)==[1]
    with on._db() as con:con.execute("UPDATE outbox SET outcome='refused' WHERE kind='answer'")
    assert notes(home)==[] and len(read)==3


def test_what_another_workstream_told_it_is_looked_for_at_once(runtime,home,on,hermes,read):
    answered(on,hermes);fact=import_module(work.__package__+'.work_coord').PEER_FACT+FACT
    with sqlite3.connect(runtime.db) as db:marked(db);rows_table(db)(1,WRAP%fact,at=time.time()+1)
    assert notes(home)==notes(home)==[] and read==['W1']
    on.event_add('W1','inform','worker',FACT)
    assert notes(home)==notes(home)==[1] and read==['W1','W1']


def test_a_hermes_without_the_mark_is_read_each_time(runtime,home,on,hermes,read):
    at=answered(on,hermes)
    with sqlite3.connect(runtime.db) as db:rows_table(db)(1,WRAP%ANSWER,at=at)
    assert notes(home)==notes(home)==[1] and read==['W1','W1']


def test_nothing_is_kept_of_a_chat_that_couldnt_be_read_nor_for_long(runtime,home,on,hermes,read,monkeypatch):
    at=answered(on,hermes)
    with sqlite3.connect(runtime.db) as db:marked(db);rows_table(db)(1,WRAP%ANSWER,at=at)
    good=cards._rows
    def locked(*a):raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(cards,'_rows',locked);assert notes(home)==[]
    monkeypatch.setattr(cards,'_rows',good);assert notes(home)==[1] and read==['W1']
    monkeypatch.setattr(cards,'KEPT_S',0);assert notes(home)==[1] and read==['W1','W1']


def test_the_list_says_what_each_row_says_alone(runtime,home,on,hermes,read):
    at=answered(on,hermes)
    with sqlite3.connect(runtime.db) as db:marked(db);rows_table(db)(1,WRAP%ANSWER,at=at)
    assert work.app_list(home)['work']==[work._app_row(on,on.get('W1'))]


def test_a_longer_list_opens_nothing_more(runtime,home,on,hermes,monkeypatch):
    answered(on,hermes)
    with sqlite3.connect(runtime.db) as db:marked(db);rows_table(db)
    opened,looked=[],[];connect,said=sqlite3.connect,passive._said
    monkeypatch.setattr(sqlite3,'connect',lambda path,*a,**kw:opened.append(str(path)) or connect(path,*a,**kw))
    monkeypatch.setattr(passive,'_said',lambda root,name:looked.append(name) or said(root,name))
    def cost():
        opened.clear();looked.clear();count=len(work.app_list(home)['work']);return count,len(opened),len(looked)
    one=cost()
    with on._db() as con:
        row=dict(con.execute("SELECT * FROM work WHERE ref='W1'").fetchone())
        for n in range(2,21):
            more=dict(row,ref=f'W{n}',session_id=f'chat-{n}',status='ready')
            con.execute(f"INSERT INTO work({','.join(more)}) VALUES({','.join('?'*len(more))})",list(more.values()))
    assert one[0]==1 and cost()==(20,*one[1:])


def test_reads_kept_together_see_one_moment_and_their_own_writes(on):
    on.set_meta('a','1')
    with on.reading():
        assert on.get_meta('a')=='1'
        other=threading.Thread(target=lambda:on.set_meta('a','2'));other.start();other.join()
        assert on.get_meta('a')=='1'  # another thread's write, after the first read
        on.set_meta('b','3')          # its own never waits on its reads, and shows
        assert (on.get_meta('a'),on.get_meta('b'))==('2','3')
        with on.reading():assert on.get_meta('b')=='3'
        assert on.get_meta('b')=='3'
    on.set_meta('a','4');assert on.get_meta('a')=='4'


def test_reads_kept_together_are_one_bots(bots):
    first,second=stores.Store(bots['hermes']),stores.Store(bots['nahida'])
    first.set_meta('a','1');second.set_meta('a','2')
    with first.reading():
        assert (first.get_meta('a'),second.get_meta('a'))==('1','2')
        with pytest.raises(sqlite3.OperationalError):
            with first._db(write=False) as con:con.execute("UPDATE meta SET value='9'")
        assert first.get_meta('a')=='1'
        other=threading.Thread(target=lambda:first.set_meta('a','3'));other.start();other.join()
        second.let_go();assert first.get_meta('a')=='1'  # another bot's wait leaves this one's reads be
        first.let_go();assert first.get_meta('a')=='3'


def test_a_switch_is_asked_once_a_list_and_afresh_by_the_next(home,on):
    passive.pick(home,'on')
    with passive.remembering():
        assert passive.enabled(home);passive.pick(home,'off');assert passive.enabled(home)
    assert not passive.enabled(home)
