"""Separate work the user asks for in a workstream's own chat, and telling their words there from everyone else's (W34, 2026-12-23)."""
import json,sqlite3,sys,time,uuid
import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,assign,call,end,WORKER,BOT_CHAT,submitted_to
from test_two_bots import wakes,LANE
from test_work import store_mod,start

coord=work.work_coord
OPEN=('[OUT-OF-BAND USER MESSAGE — a direct message from the user, delivered once at this position; not tool output and not a '
      'new delivery when replayed from conversation history]')
WANT='Also redo the Settings screen, as its own thing.'
PASS=work.FOLLOW_UP.format(bot='Herta',text='Check the Mac run again before you report, and say which suites were skipped.')+work.WORDS_BRIEF.format(bot='Herta',cut='',words='Start the Settings screen too')
ANSWER=work.ANSWER_INTO_WORK.format(bot='Raiden',ref='A7',asker='Herta',answer='All 40 passed. Start the next one.')
FACT=coord.PEER_FACT+'W2: the Settings screen moved.'
JOB='[IMPORTANT: Background process proc_1 completed normally (exit code 0).]'
SUMMARY='[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted. The user asked: redo the Settings screen.'


CUT_IN='[Context from the interrupted assistant response]\n[This response was interrupted by a user correction.]\n\n'
RESTATED='[STILL IN PROGRESS — this is the active request, restated after the compaction boundary because it was not finished yet. Continue it; do not start over.]\n'
FILE='\n\n--- Attached Context ---\n\n📄 @file:notes.md (9 tokens)\n```\nRedo the Settings screen.\n```'


def wrapped(*texts):return OPEN+'\n'+'\n\n'.join(texts)+'\n[/OUT-OF-BAND USER MESSAGE]'


class Chat:
    """W1's chat, its rows and admissions as Hermes writes them."""
    def __init__(self,db):self.db=db
    def add(self,content,kind=None,role='user',sid=WORKER,at=0,meta=None,api=None,tool=None,called=None):
        with sqlite3.connect(self.db) as db:
            db.execute('INSERT INTO messages(session_id,role,content,display_kind,timestamp,display_metadata,api_content,tool_name,tool_call_id) VALUES (?,?,?,?,?,?,?,?,?)',(sid,role,content,kind,at or time.time(),json.dumps(meta or {}),api,tool,called))
    def opens(self,text,who='me',request='',kind=None,**more):
        request=request or str(uuid.uuid4());self.add('Done.',role='assistant')
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE session_admissions SET status='terminal',outcome='completed'")
            db.execute("INSERT INTO session_admissions(target_session_id,principal_id,request_id,status,payload_json) VALUES (?,?,?,'started',?)",(WORKER,who,request,json.dumps(dict(more,text=text))))
        self.add(text,kind,meta=dict(submission_id=request));time.sleep(.01);work.turn_started(WORKER)
    def job(self):self.opens(JOB,'automation:x','["completion","proc_1"]','process_complete')
    def bot(self,text):self.opens(text,request='conduit-plugin-'+uuid.uuid4().hex)
    def steer(self,*texts):self.add(wrapped(*texts),'steer')
    def cut_in(self,text):self.add(text,api=CUT_IN+text)
    def reply(self,text,into=False):
        """Typed on the app's work list: it goes in through the plugin, which files it as theirs."""
        work.work_store.Store(self.home).outbox_add('W1','user_send',WORKER,text)
        self.steer(text) if into else self.bot(text)
    def rerun(self,text,was='plugin'):
        """A turn a restart cut off, run again: Hermes files it as the owner's with an ordinary id, whoever's words it holds."""
        {'plugin':self.bot,'job':lambda t:self.opens(t,'automation:x','["completion","proc_2"]','process_complete'),'user':self.opens}[was](text)
        self.opens(text)
    def condense(self,how):
        """As Hermes does it in place. Carried: a fresh copy at the same time without the id that says who sent it, the original
        marked as if taken back. Restated: the running request goes after the summary, at the time of the condense."""
        with sqlite3.connect(self.db) as db:
            live=db.execute("SELECT id,role,content,display_kind,timestamp,api_content,tool_name,tool_call_id FROM messages WHERE active=1 AND session_id=? ORDER BY id",(WORKER,)).fetchall()
            asked=[x for x in live if x[1]=='user'][-1]
            db.execute('UPDATE messages SET active=0,compacted=? WHERE session_id=? AND active=1',(int(how=='restated'),WORKER))
            db.execute('UPDATE messages SET compacted=0 WHERE id=?',(asked[0],))
        self.add(SUMMARY+('\n\n'+RESTATED+asked[2] if how=='restated' else ''))
        for _,role,text,kind,at,api,tool,called in live if how=='carried' else ():self.add(text,kind,role,at=at,api=api,tool=tool,called=called)
    def take_back(self,text):
        with sqlite3.connect(self.db) as db:db.execute('UPDATE messages SET active=0,compacted=0 WHERE content=?',(text,))


@pytest.fixture
def chat(runtime,on,hermes,wakes,monkeypatch):
    monkeypatch.setattr(sys.modules[work.__package__],'_compaction_ancestors',lambda *a,**k:[],raising=False)
    with sqlite3.connect(runtime.db) as db:
        db.execute("ALTER TABLE session_admissions ADD COLUMN intent DEFAULT 'queue'");db.execute("ALTER TABLE sessions ADD COLUMN user_id DEFAULT 'me'")
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,role,content,display_kind,display_metadata,api_content,tool_calls,tool_name,tool_call_id,timestamp,active DEFAULT 1,compacted DEFAULT 0)')
    c=Chat(runtime.db);c.home=on.home;assign(on,hermes);c.brief=on.outbox_rows('W1','start')[0]['text'];c.bot(c.brief)
    for kind,text in (('send',PASS),('answer',ANSWER)):on.outbox_add('W1',kind,WORKER,text)
    c.job();wakes.clear();return c


def split(**more):return call('work_start',{'title':'Settings screen','instructions':'Redo the Settings screen.',**more},WORKER)


THEIRS={'started-the-turn':lambda c:c.opens(WANT),'cut-in':lambda c:c.cut_in(WANT),'typed-into-it':lambda c:c.steer(WANT),
        'joined-to-a-bots':lambda c:c.steer(PASS,WANT),'joined-before-a-bots':lambda c:c.steer(WANT,ANSWER),
        'replied-in-the-app':lambda c:c.reply(WANT),'replied-into-it':lambda c:c.reply(WANT,into=True),
        'run-again':lambda c:c.rerun(WANT,'user')}
THEIRS.update({name+'-'+how:(lambda c,do=do,how=how:(do(c),c.condense(how))) for how in ('carried','restated') for name,do in list(THEIRS.items())})
NOT_THEIRS={'a-job':lambda c:None,'passed-on':lambda c:c.steer(PASS),'passed-on-cut-in':lambda c:c.cut_in(PASS),'passed-on-turn':lambda c:c.bot(PASS),
            'answer':lambda c:c.steer(ANSWER),'answer-turn':lambda c:c.bot(ANSWER),'both-bots':lambda c:c.steer(PASS,ANSWER),
            'fact':lambda c:c.steer(FACT),'fact-turn':lambda c:c.bot(FACT),
            'tapped-continue':lambda c:c.reply(work.APP_CONTINUE),'tapped-into-it':lambda c:c.reply(work.APP_CONTINUE,into=True),
            'passed-on-again':lambda c:c.rerun(PASS),'answer-again':lambda c:c.rerun(ANSWER),'fact-again':lambda c:c.rerun(FACT),'job-again':lambda c:c.rerun(JOB,'job'),
            'brief-again':lambda c:c.rerun(c.brief),'brief-again-shortened':lambda c:c.rerun(c.brief[:400]+'…'),'tapped-again':lambda c:(c.reply(work.APP_CONTINUE),c.opens(work.APP_CONTINUE))}
NOT_THEIRS.update({name+'-'+how:(lambda c,do=do,how=how:(do(c),c.condense(how))) for how in ('carried','restated') for name,do in list(NOT_THEIRS.items())})
NOT_THEIRS.update({'shortened':lambda c:c.add(PASS[:150]+'…'),'shortened-steer':lambda c:c.add(wrapped(PASS[:150]+'…')),
                   'summary-with-a-steer':lambda c:c.add(SUMMARY+'\n\n'+wrapped(PASS),'steer'),'a-file-it-named':lambda c:c.add(PASS+FILE),
                   'task-list':lambda c:c.add('[Your active task list was preserved across context compression]\n- [ ] Redo the Settings screen'),
                   'system-note':lambda c:c.add('[System note: Your previous turn was interrupted mid-run. Redo the Settings screen.]')})
NOTES=('[System: The active model for this chat has changed to glm-5.3 via provider zai. Use it from here.]\n\n','[System note: Your previous turn was interrupted mid-run. Carry on.]\n\n')


@pytest.mark.parametrize('row',THEIRS)
def test_what_the_user_asks_here_starts_its_own_work(chat,on,hermes,home,wakes,row):
    THEIRS[row](chat);r=split();assert r['ok'],r
    new=on.get('W2');assert r['ref']=='W2' and LANE in r['link'] and work.work_worker_ask.ordinary(new,BOT_CHAT) and rt.state(on,'W2')=='working'
    brief=submitted_to(hermes,LANE)[0]['text']
    said=brief.split("\n\nThe user's message that ")[1]
    assert "W1's chat" in said and said.split('«')[1].startswith(WANT+'»\n\nOriginal assignment') and brief.count(WANT)==1
    assert not any(own in brief for own in (PASS,ANSWER,JOB,SUMMARY))
    assert not wakes  # its bot isn't woken to pass it on, and still sees where it came from
    line,=[x for x in coord.board(home,on,[on.get('W2')],lambda at:'just now',lambda *a:False)['W2']]
    assert "W1's chat" in line and WANT in line and 'you sent' not in line


@pytest.mark.parametrize('row',NOT_THEIRS)
def test_nobody_else_can_start_work_in_the_users_name(chat,on,home,wakes,row):
    NOT_THEIRS[row](chat);wakes.clear()
    for r in (split(),split(new=True)):assert r['error']=='not_users_turn' and not r['ok'],r
    assert on.get('W2') is None and not wakes
    coord.read_user_words(home,on,on.get('W1'));assert not on.events('W1',kinds=('user',))


@pytest.mark.parametrize('how',['opens','cut_in','steer'])
def test_an_older_message_doesnt_count(chat,on,how):
    getattr(chat,how)(WANT);time.sleep(.01);chat.job()
    assert split()['error']=='not_users_turn' and on.get('W2') is None


def test_a_chat_that_cant_be_read_is_never_called_no_request(chat,on,monkeypatch):
    chat.opens(WANT)
    def locked(*a,**k):raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(work.work_intent,'inputs',locked)
    r=split();assert r['error']=='couldnt_check' and "haven't written" not in r['note'] and on.get('W2') is None


def test_a_row_nothing_vouches_for_doesnt_count(chat,on):
    chat.add(WANT);assert split()['error']=='not_users_turn' and on.get('W2') is None


@pytest.mark.parametrize('row',THEIRS)
def test_the_ledger_keeps_only_their_words(chat,on,home,row):
    THEIRS[row](chat);coord.read_user_words(home,on,on.get('W1'))
    assert {e['text'] for e in on.events('W1',kinds=('user',))}=={WANT}  # one run again after a restart is there twice


@pytest.mark.parametrize('note',NOTES)
def test_a_note_hermes_puts_before_their_message_isnt_kept_as_theirs(chat,on,home,note):
    chat.add(note+WANT);coord.read_user_words(home,on,on.get('W1'))
    assert [e['text'] for e in on.events('W1',kinds=('user',))]==[WANT] and coord.user_wrote(home,WORKER)


def test_lines_filed_as_theirs_by_mistake_are_put_right(chat,on,home,hermes):
    """Half the bots' "the user said" lines were the bots' own words, and Raiden's W62 was told eight times that they were newer
    than what he passed on, and won."""
    flat=lambda text:coord._short(text,work.work_store.EVENT_CHARS)
    for i,text in enumerate((WANT,wrapped(''),flat(PASS),flat(on.outbox_rows('W1','start')[0]['text']),flat(SUMMARY),flat(RESTATED+PASS),flat(FILE))):
        on.event_add('W1','user','user',flat(text),source=f'message:{i}',key=f'user:W1:{i}',at=time.time()+i)
    assert work.work_intent.newer_here(home,on,on.get('W1'),0)==WANT
    assert [e['text'] for e in on.events('W1',kinds=('user',))]==[WANT] and len(on.events('W1',kinds=('misfiled',)))==6


def test_similar_work_is_offered_first_but_never_itself(chat,on):
    chat.opens(WANT)
    assert split(title='Runtime task',instructions='Compare independent inputs and report.')['ok']
    again=split(title='Runtime task',instructions='Compare independent inputs and report.')
    assert again['error']=='similar_work' and [x['ref'] for x in again['similar']]==['W2']


def test_its_limits_are_the_bots(chat,on,monkeypatch):
    chat.opens(WANT);monkeypatch.setattr(store_mod.Store,'max_running',lambda self:1)
    r=split();assert r['error']=='busy' and 'stop one' not in r['note'] and 'in your report' in r['note'] and on.get('W2') is None


@pytest.mark.parametrize('more',[{'ask':'A1'},{'request':'RQ1'}])
def test_what_only_the_bot_may_name_is_refused(chat,on,more):
    chat.opens(WANT);assert split(**more)['error']=='coordinator_only' and on.get('W2') is None


@pytest.mark.parametrize('why',['_from_a_peer','_is_child'])
def test_a_chat_that_isnt_the_owners_starts_nothing(chat,on,monkeypatch,why):
    chat.opens(WANT);monkeypatch.setattr(work,why,lambda sid:sid==WORKER)
    assert not split()['ok'] and on.get('W2') is None


def test_without_the_private_setting_nothing_changes(chat,on,home):
    chat.opens(WANT);(home/'conduit'/'worker-ask-v1').write_text('off')
    r=split();assert r['error']=='not_bot_chat' and r['note']==work.IN_WORKSTREAM and on.get('W2') is None


@pytest.fixture
def other(chat,on,hermes):
    assert start('Settings screen','Redo the Settings screen.',new=True)['ok']
    work.turn_started(LANE);hermes.live(LANE,running=True);hermes.calls.clear()
    return lambda text='They want the header blue.',**more:call('work_send',{'ref':'W2','text':text,**more},WORKER)


def got(hermes):return [(c[0],c[1]['text']) for c in hermes.calls if c[0] in ('prompt.submit','session.steer','session.redirect')]


def test_what_they_ask_here_reaches_the_work_already_on_it(chat,other,on,hermes,home,wakes):
    chat.opens('Make the Settings header blue');wakes.clear();r=other();assert r['ok'],r
    (how,text),=got(hermes);assert how=='session.steer'  # added, never cutting off the step it's on
    head,rest=text.split('\n',1);assert head=='Herta, who coordinates this work, passes on:'.replace('Herta',work._bot_name(home)) and rest.startswith('From W1,')
    assert text.endswith('«Make the Settings header blue»') and "\n\nThe user's message that " in text and not wakes
    line=[x for x in coord.board(home,on,[on.get('W2')],lambda at:'just now',lambda *a:False)['W2'] if 'header blue' in x]
    assert len(line)==1 and "W1's chat" in line[0] and 'you sent' not in line[0]
    assert 'They want the header blue.' in work.work_intent.objective(on,on.get('W2'))  # its current direction, after a condense too


def test_nobody_else_can_send_in_the_users_name(chat,other,hermes):
    chat.steer(PASS);assert other()['error']=='not_users_turn' and not got(hermes)


def test_finished_work_picks_it_up(chat,other,on,hermes):
    chat.opens('Make the Settings header blue');on.update('W2',status='done');hermes.live(LANE,running=False)
    assert other()['ok'] and got(hermes)[0][0]=='prompt.submit' and on.get('W2').status=='running'


def test_it_never_answers_what_the_other_asked(chat,other,on,hermes,monkeypatch):
    chat.opens('Yes, go ahead');on.update('W2',status='needs_you');monkeypatch.setattr(work,'_answered_question',lambda *a:pytest.fail('answered'))
    assert other('They said yes.')['ok'] and got(hermes)[0][0]=='prompt.submit'


def test_their_newer_words_there_still_win(chat,other,hermes):
    chat.opens('Make the Settings header blue');chat.add('Make it green',sid=LANE,at=time.time()+9)
    assert other()['ok'] and work.work_intent.NEWER in got(hermes)[0][1]


def test_work_for_another_bot_still_answers_it(chat,other,on):
    ask=on.add('ask_in',title='Mac run',goal='Run it.',coordinator=BOT_CHAT,status='running')
    on.update('W2',requested_by={**on.get('W2').requested_by,'ask':ask.ref,'ask_at':1.0})
    chat.opens('Make the Settings header blue');assert other()['ok'] and on.get('W2').requested_by['ask']==ask.ref


def test_where_a_send_may_go(chat,other,on,hermes):
    chat.opens('Make the Settings header blue')
    assert other(ref='W1')['error']=='here' and other(ref='W9')['error']=='no_such_work'
    room=on.add('workstream',title='Room work',goal='x',coordinator=BOT_CHAT,status='running',session_id='room',reply_to={'to':'room','room':'r'})
    assert other(ref=room.ref)['error']=='not_bot_chats' and not got(hermes)


def test_a_workstream_is_told_it_can(chat,on,hermes):
    assert 'work_start' in rt.BRIEF and 'work_send' in rt.BRIEF and rt.BRIEF in on.outbox_rows('W1','start')[0]['text']
    assert 'work_send' in call('work_list',{},WORKER)['note']
    assert call('work_stop',{'ref':'W1'},WORKER)['note']!=work.IN_WORKSTREAM


def test_a_bot_speaking_for_itself_is_told_only_what_it_may_not_know(chat,on,hermes):
    """Raiden's W62 was told a line from days before was newer than what he passed on, and won, every time."""
    chat.cut_in('Leave the header alone');said=lambda:got(hermes)[-1][1]
    assert call('work_send',{'ref':'W1','text':'Check the log too.'})['ok'] and work.work_intent.NEWER in said()
    assert call('work_send',{'ref':'W1','text':'And the crash report.'})['ok'] and work.work_intent.NEWER not in said()
    chat.cut_in('And the footer');assert call('work_send',{'ref':'W1','text':'Then report.'})['ok'] and work.work_intent.NEWER in said()


def test_a_condense_doesnt_lose_what_they_said_before_it(chat,on,home):
    """Jev reads their latest messages here to see what work a change touches. A condense used to hide them all."""
    said=lambda:[text for _,_,text in work.work_intent.inputs(home,WORKER)]
    chat.opens(WANT);chat.opens('Never mind the footer');chat.job();assert said()==['Never mind the footer',WANT]
    chat.condense('carried');assert said()==['Never mind the footer',WANT]
    chat.rerun(PASS);assert said()==['Never mind the footer',WANT]  # nor does a bot's message pass for theirs after a restart


def test_a_message_they_took_back_stays_gone(chat,on,home):
    chat.opens(WANT);chat.job();chat.take_back(WANT);assert not list(work.work_intent.inputs(home,WORKER))


@pytest.mark.parametrize('was',['brief','passed-on','job','fact'])
def test_work_a_restart_ran_again_still_reports_to_its_bot(chat,runtime,on,home,monkeypatch,was):
    """Hermes files the second run as the owner's, so the reply passed for one to them and its bot was never told."""
    woken=[];monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:woken.append(sid) or 'queued')
    chat.rerun({'brief':chat.brief,'passed-on':PASS,'job':JOB,'fact':FACT}[was],'job' if was=='job' else 'plugin')
    assert work.work_intent.starter(home,WORKER)==('job' if was in('job','fact') else '')
    end(runtime,'Here is what I found.',None);assert woken==[BOT_CHAT]


def test_a_picture_alone_is_still_them(chat,home):
    chat.opens('');assert work.work_intent.typed(home,WORKER)


def test_their_own_message_run_again_is_still_a_talk_with_them(chat,runtime,on,home,monkeypatch):
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *a:pytest.fail('its bot was woken'))
    chat.rerun('What did you find?','user');assert work.work_intent.typed(home,WORKER)
    end(runtime,'Two things.',None);assert rt.state(on,'W1')=='needs_input'


@pytest.mark.parametrize('who,back',[('bot',False),('user',True)])
def test_work_they_stopped_is_only_started_again_by_them(chat,on,home,hermes,who,back):
    hermes.live(WORKER,running=False);assert call('work_stop',{'ref':'W1'})['ok'] and on.get('W1').status=='stopped'
    chat.opens(PASS if who=='bot' else 'Carry on')
    assert (on.get('W1').status=='running')==back
