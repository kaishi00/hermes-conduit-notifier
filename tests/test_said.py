"""The user's go-ahead from a workstream's chat, for the bot that takes the step, and which workstream there gets it (W34, 2026-12-23)."""
import json,sqlite3,time
import pytest
from test_split import (chat,runtime,on,home,hermes,bots,wakes,work,rt,call,WORKER,BOT_CHAT,THEIRS,NOT_THEIRS,WANT,PASS,ANSWER,JOB,SUMMARY,wrapped)
from test_two_bots import nahida,lane,LANE
from test_work import as_bot,NAHIDA_CHAT,store_mod,submitted_to

QUESTION='The iPhone version is merged.\n\n1. Do you want new builds of both apps once the follow-up is merged?\n2. Can Raiden start a fresh chat per job?'
YES='Yes do a new build on both, yes to the second as well'
HOLD='Hold the builds until tomorrow.'


def ask(said=None,text='New builds of both apps, please.',**more):return call('work_ask',{'bot':'Nahida','text':text,**({'said':said} if said else {}),**more},WORKER)


def theirs(st,ref='A1'):return st.get(ref).requested_by


def told(wakes):work.flush_wakes();return [t for s,t in wakes if s==NAHIDA_CHAT]


def approve(chat):
    chat.add(QUESTION,role='assistant');chat.add('[SILENT]',role='assistant')
    with sqlite3.connect(chat.db) as db:db.execute("UPDATE session_admissions SET status='terminal',outcome='completed'")
    chat.opens(YES)
    with sqlite3.connect(chat.db) as db:db.execute("DELETE FROM messages WHERE role='assistant' AND content='Done.'")


def reads(text):
    """The user's words as the iPhone and computer apps read them from a passed-on message."""
    quoted=text.rindex("\n\nThe user's message that ");assert text.endswith('»');return text[text.index('«',quoted)+1:-1],text[:quoted]


def test_a_go_ahead_given_here_reaches_the_bot_that_takes_the_step(chat,on,hermes,bots,monkeypatch,wakes,nahida):
    approve(chat);chat.job();chat.job()  # merged hours later, in a turn they didn't start
    r=ask('do a new build on both');assert r['ok'],r
    line,=told(wakes)
    assert f'«{YES}»' in line and QUESTION.split('\n\n')[1] in line and '[SILENT]' not in line and "W1's chat" in line and "the user speaking" in line
    kept=theirs(nahida);assert kept['user_words']==YES and kept['user_said']['work']=='W1' and QUESTION==kept['user_said']['asked']
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida')
        assert call('work_start',{'title':'Builds','instructions':'Cut both.','ask':'A1'},NAHIDA_CHAT)['ok']
        brief=submitted_to(hermes,LANE)[0]['text'];words,rest=reads(brief[:brief.index('»\n\n')+1])
        assert words==YES and QUESTION in rest and "W1, Furina's workstream" in rest and 'Cut both.' in rest


def test_it_reaches_the_workstream_already_on_it(chat,runtime,on,hermes,bots,monkeypatch,wakes,nahida):
    with monkeypatch.context() as m:as_bot(m,bots,'nahida');lane(nahida,runtime)
    approve(chat);assert ask(YES)['ok'];work.flush_wakes()
    with monkeypatch.context() as m:
        as_bot(m,bots,'nahida');hermes.calls.clear();assert call('work_send',{'ref':'W1','text':'Cut both.','ask':'A1'},NAHIDA_CHAT)['ok']
        text=[x['text'] for x in submitted_to(hermes,LANE)][0]
    text=text.split('\n\n[')[0]  # who answers, after it
    words,rest=reads(text);assert words==YES and QUESTION in rest and 'Cut both.' in rest


@pytest.mark.parametrize('row',THEIRS)
def test_however_they_said_it(chat,on,nahida,row):
    THEIRS[row](chat)
    if 'condense' not in row:chat.job()
    r=ask('redo the settings  screen, as its own thing');assert r['ok'],r
    assert theirs(nahida)['user_words'].split('\n\n')[0]==WANT and not any(x in json.dumps(theirs(nahida)) for x in ('passes on','CONTEXT COMPACTION'))


@pytest.mark.parametrize('row',NOT_THEIRS)
def test_nobody_elses_words_pass_for_theirs(chat,on,wakes,nahida,row):
    chat.add('Start the next one. Say which suites were skipped. Continue it.',role='assistant');NOT_THEIRS[row](chat)
    for said in ('Start the next one','say which suites were skipped','the Settings screen','completed normally','Continue'):
        r=ask(said);assert r['error']=='not_theirs' and not r['ok'],(said,r)
    assert not on.asks_since('ask_out',0) and not told(wakes)


def test_a_later_hold_goes_along(chat,on,nahida):
    approve(chat);chat.steer(HOLD);chat.job();assert ask('do a new build on both')['ok']
    kept=theirs(nahida);assert kept['user_words']==YES+'\n\n'+HOLD and kept['user_said']['more']


def test_a_long_day_shortens_what_came_since_and_drops_nothing(chat,on,nahida):
    approve(chat)
    for i in range(6):chat.opens(f'{i}: '+'and another thing '*60)
    chat.opens(HOLD);assert ask('do a new build on both')['ok']
    kept=theirs(nahida);parts=kept['user_words'].split('\n\n')
    assert parts[0]==YES and parts[-1]==HOLD and [p[:2] for p in parts[1:-1]]==[f'{i}:' for i in range(6)] and len(kept['user_words'])<=work.USER_WORDS_CHARS
    assert 'user_words_cut' not in kept
    for i in range(6):chat.opens(f'more {i}')
    r=ask('do a new build on both');assert r['error']=='said_long_ago' and len(on.asks_since('ask_out',0))==1


def test_the_part_that_covers_it_survives_a_long_message(chat,on,nahida):
    chat.opens('First some background. '*120+'Publish 1.2.4 when it is ready. '+'And more background. '*120);chat.steer(HOLD)
    assert ask('publish 1.2.4 when it is ready')['ok']
    words=theirs(nahida)['user_words'];assert 'Publish 1.2.4 when it is ready.' in words and words.endswith(HOLD) and len(words)<=work.USER_WORDS_CHARS


def clarify(chat,*rows,**more):chat.add(json.dumps(dict(responses=[dict(question=q,status=s,user_response=a) for q,s,a in rows])),role='tool',tool='clarify',called='c1',**more)


def test_an_answer_they_picked_counts(chat,on,nahida):
    clarify(chat,('Publish 1.2.4?','answered','Publish it'),('Which bots?','answered',['Raiden','Rei']));chat.job()
    assert ask('Publish it')['ok'] and theirs(nahida)['user_words']=='Publish it\n\nRaiden; Rei' and theirs(nahida)['user_said']['asked']=='Publish 1.2.4?'


@pytest.mark.parametrize('case',['unanswered','another-tool','the-choices'])
def test_a_question_they_didnt_answer_doesnt(chat,on,nahida,case):
    if case=='another-tool':chat.add(json.dumps(dict(responses=[dict(question='Publish?',status='answered',user_response='Publish it')])),role='tool',tool='terminal',called='c1')
    else:clarify(chat,('Publish 1.2.4? Publish it, or wait?','unanswered' if case=='unanswered' else 'answered','Publish it' if case=='unanswered' else 'Wait'))
    assert ask('Publish it')['error']=='not_theirs' and not on.asks_since('ask_out',0)


@pytest.mark.parametrize('status,answer,said',[('answered','Publish it','Publish it'),('approved','','Yes'),('declined','','No'),('dismissed','','Yes'),('open','','Yes')])
def test_a_question_that_waited_for_them_counts_once_answered(chat,on,nahida,status,answer,said):
    with on._db() as con:
        con.execute("INSERT INTO proposals(id,ref,text,status,answer,created_at,answered_at,chat) VALUES ('P1','W1','Publish 1.2.4?',?,?,?,?,?)",(status,answer,time.time()-9,time.time()-5,WORKER))
        con.execute("INSERT INTO proposals(id,ref,text,status,answer,created_at,answered_at,chat) VALUES ('P2','W1','Erase it?','answered','Erase it',?,?,'')",(time.time()-9,time.time()-5))
    r=ask(said);assert r['ok']==(status in ('answered','approved','declined')),r
    if r['ok']:assert theirs(nahida)['user_said']['asked']=='Publish 1.2.4?'
    assert ask('Erase it')['error']=='not_theirs'  # answered in another chat


@pytest.mark.parametrize('case',['taken-back','restated-then-taken-back','old','stopped','bots-own','long','unreadable'])
def test_when_it_stays_unsent(chat,on,wakes,nahida,monkeypatch,case):
    approve(chat);said=YES
    if case=='restated-then-taken-back':
        chat.condense('restated')
        with sqlite3.connect(chat.db) as db:db.execute("UPDATE messages SET active=0,compacted=0 WHERE content LIKE '%STILL IN PROGRESS%'")
    chat.job()
    with sqlite3.connect(chat.db) as db:
        if case=='old':db.execute('UPDATE messages SET timestamp=timestamp-4*86400')
        if case=='stopped':db.execute("UPDATE session_admissions SET outcome='interrupted'")
    if case=='taken-back':chat.take_back(YES)
    if case=='bots-own':said='Can Raiden start a fresh chat per job?'
    if case=='long':said=YES*20
    if case=='unreadable':monkeypatch.setattr(work.work_intent,'inputs',lambda *a,**k:(_ for _ in ()).throw(sqlite3.OperationalError('database is locked')))
    r=ask(said);assert r['error']=={'long':'said','unreadable':'couldnt_check'}.get(case,'not_theirs') and not r['ok']
    assert not on.asks_since('ask_out',0) and not nahida.asks_since('ask_in',0) and not told(wakes)


def test_nothing_goes_along_unasked(chat,on,wakes,nahida):
    approve(chat);assert ask()['ok'];line,=told(wakes)
    assert YES not in line and 'user_words' not in theirs(nahida) and 'user_said' not in theirs(nahida) and 'not the user\'s words' in line


def test_the_bot_chat_has_its_own_way(chat,on,nahida):
    approve(chat);r=call('work_ask',{'bot':'Nahida','text':'Builds.','said':YES},BOT_CHAT);assert r['error']=='said' and not on.asks_since('ask_out',0)
    assert not call('work_tell',{'bot':'Nahida','text':'Merged.','said':YES},WORKER)['ok']


def test_a_job_goes_back_to_the_workstream_that_knows_it(chat,runtime,on,hermes,bots,monkeypatch,wakes,nahida):
    """93 requests in three days went into one chat of Raiden's, whoever they were for."""
    with monkeypatch.context() as m:as_bot(m,bots,'nahida');lane(nahida,runtime)
    assert ask(text='Run the timing test.')['ok'];line,=told(wakes)
    assert "None of your open workstreams has done anything for Furina's W1 yet" in line and 'ask set to A1' in line
    with monkeypatch.context() as m:as_bot(m,bots,'nahida');assert call('work_send',{'ref':'W1','text':'Run it','ask':'A1'},NAHIDA_CHAT)['ok']
    wakes.clear();assert ask(text='Once more on the new code.')['ok'];line,=told(wakes)
    assert "W1 did the last request for Furina's W1. More of the same job goes there too" in line and 'ask set to A2' in line
    # Another workstream's first request isn't that job, however alike.
    on.add('workstream',title='Sign-in',session_id='other-chat',coordinator=BOT_CHAT,status='running');wakes.clear()
    assert call('work_ask',{'bot':'Nahida','text':'Run the timing test.','for':'W2'},BOT_CHAT)['ok'];line,=told(wakes);assert "for Furina's W2 yet" in line
    nahida.update('W1',closed_at=time.time());wakes.clear();assert ask(text='And again.')['ok'];line,=told(wakes);assert 'None of your open workstreams' in line


def test_a_question_back_names_no_workstream(chat,on,wakes,nahida):
    assert call('work_ask',{'bot':'Nahida','text':'Which Mac?'},BOT_CHAT)['ok'];line,=told(wakes);assert 'workstreams has done' not in line and 'did the last request' not in line
