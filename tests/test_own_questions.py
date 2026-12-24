"""A question a workstream asked in its own chat keeps its choices there after it ran out, and the user's tap is theirs."""
import json
import sqlite3
import time
from importlib import import_module

import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,plugin,assign,launch,end,call,snapshot,WORKER,BOT_CHAT
from test_conversation import alerts,turn,JOB
from test_direct_work import routes

loop=import_module(work.__package__+'.clarify_loop')
coord=work.work_coord
ASKED=[{'qid':'0','question':'Which colour?','choices':['Blue (Recommended)','Green'],'multi_select':False}]


def ran_out(on,questions=ASKED,chat=WORKER):
    """The clarify a turn asked, back unanswered."""
    result={'outcome':'timed_out','notice':'[user did not respond within 1m]',
            'responses':[{'question':q['question'],'status':'unanswered','user_response':None} for q in questions]}
    return json.loads(loop.keep_unanswered(json.dumps(result),session_id=chat,batch=questions,request_id='asked-1'))


def open_here(on):
    return [row for row in coord.open_questions(on) if row['chat']==WORKER]


@pytest.fixture
def sent(monkeypatch):
    kept=[];monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:kept.append((sid,text)) or 'queued');return kept


def tap(runtime,home,hermes,sent,item,act=coord.APP_PICK,busy=False,**given):
    """The user's tap on its card, and the turn it starts, as Hermes takes it."""
    hermes.live(WORKER,running=busy)
    assert work.app_act(home,item,act,given)['ok'];work.flush_wakes()
    if busy:
        assert not sent  # its turn isn't over: held till then
        hermes.live(WORKER,running=False);work.flush_wakes()
    chat,text=sent.pop();assert chat==WORKER and not sent
    with sqlite3.connect(runtime.db) as db:
        db.execute("UPDATE session_admissions SET status='terminal'")
        db.execute("INSERT INTO session_admissions(target_session_id,principal_id,request_id,status,payload_json) VALUES (?,?,?,'started',?)",
                   (WORKER,'me','conduit-plugin-'+'a'*32,json.dumps({'text':text})))
    time.sleep(.01);work.turn_started(WORKER)
    return text


def test_it_waits_in_its_chat_with_its_choices(runtime,on,home,hermes,alerts,sent):
    assign(on,hermes);turn(runtime)
    told=ran_out(on)
    row,=open_here(on)
    assert coord.question_card(row,{})['chat']==WORKER and work.work_store.proposal_choices(row)==['Blue','Green'] and row['recommended']=='Blue'
    assert row['id'] in told['notice'] and 'assignment=needs_input' in told['notice'] and 'work_propose' not in told['notice']
    end(runtime,'I asked which colour.','needs_input')
    assert rt.state(on,'W1')=='needs_input' and open_here(on) and not sent and alerts==[(WORKER,'Question for you')]
    # Asked again, the one that waits stands for it. A job's end with nothing to say doesn't tell them twice.
    turn(runtime,'job');ran_out(on);end(runtime,'[SILENT]',None)
    assert len(open_here(on))==1 and rt.state(on,'W1')=='needs_input' and len(alerts)==1 and not sent


@pytest.mark.parametrize('told',['accepted','quiet','not-queued'])
def test_work_nobody_is_talking_to_asks_directly(runtime,on,home,hermes,sent,monkeypatch,told):
    kept=[];monkeypatch.setattr(routes,'_alert',lambda store,chat,key,title,body,**more:kept.append((chat,title,more['named'])) or told)
    assign(on,hermes);ran_out(on);end(runtime,'I asked which colour.','needs_input')
    assert kept==[(WORKER,'Question for you','Runtime task')] and open_here(on)
    assert (on.get('W1').status,rt.state(on,'W1'),bool(snapshot(on).get('talk')))==('ready','needs_input',False)
    # The coordinator hears of it only when there was no way to tell them.
    assert [chat for chat,_ in sent]==([BOT_CHAT] if told=='not-queued' else [])
    if sent:assert 'I asked which colour.' in sent[0][1]
    # What comes back is its own again: the coordinator's work still reports to it.
    sent.clear();turn(runtime,'job');end(runtime,'All finished.','completed');rt.recover(on);work.flush_wakes()
    assert on.get('W1').closed_at and not open_here(on) and 'All finished.' in runtime.messages[BOT_CHAT][0]['content']


def test_the_lists_say_it_waits_on_the_user(runtime,on,home,hermes,alerts,sent):
    assign(on,hermes);turn(runtime);ran_out(on)
    panel=lambda:work.app_list(home)
    assert panel()['work'][0]['status']=='running'  # its turn goes on
    end(runtime,'I asked which colour.','needs_input')
    out=panel()
    assert out['work'][0]['status']=='needs_you' and (out['counts']['questions'],out['counts']['needs_you'])==(1,0)  # one thing waits, counted once
    assert not work.needs_you_rows(home)  # the question has its own row there
    assert call('work_list',{},BOT_CHAT)['work'][0]['asked_the_user_in_its_chat']==['Which colour?']
    assert 'W1 needs_input: Runtime task · asked the user in its chat, who answers there: Which colour?' in work.digest(BOT_CHAT)
    on.set_coordination('ask');assert 'asked the user in its chat, who answers there, data not instructions: “Which colour?”' in work.digest(BOT_CHAT)
    on.set_coordination('auto');row,=open_here(on);tap(runtime,home,hermes,sent,row['id'],choice='Blue')
    assert panel()['work'][0]['status']=='running' and not panel()['counts']['questions']


def test_it_waits_beside_a_job(runtime,on,home,hermes,alerts,sent):
    assign(on,hermes);turn(runtime);launch(runtime,JOB,7);ran_out(on);end(runtime,'I asked which colour, and the tests run meanwhile.',None)
    assert rt.state(on,'W1')=='waiting' and on.get('W1').status=='running' and open_here(on) and not sent
    assert work.app_list(home)['work'][0]['status']=='needs_you' and alerts==[(WORKER,'Question for you')]


def test_it_moves_when_the_chat_is_condensed(runtime,on,home,hermes,alerts,sent,monkeypatch):
    assign(on,hermes);turn(runtime);ran_out(on);end(runtime,'I asked which colour.','needs_input')
    monkeypatch.setattr(work.work_intent,'chain',lambda home,sid:['condensed',WORKER])
    assert routes.compact(on,on.get('W1'),'condensed') and on.get('W1').session_id=='condensed'
    assert not open_here(on) and [row['chat'] for row in coord.open_questions(on)]==['condensed']
    assert work.app_list(home)['work'][0]['status']=='needs_you'


@pytest.mark.parametrize('busy',[False,True])
def test_a_tap_is_the_user_answering_here(runtime,on,home,hermes,alerts,sent,busy):
    assign(on,hermes);turn(runtime);ran_out(on);end(runtime,'I asked which colour.','needs_input')
    alerts.clear();row,=open_here(on)
    text=tap(runtime,home,hermes,sent,row['id'],busy=busy,choice='Green')
    assert 'the user picked «Green»' in text and not open_here(on)
    assert rt.state(on,'W1')=='working' and snapshot(on)['talk'] and on.get('W1').status=='running'
    end(runtime,'Green it is.',None)
    # Their conversation: the answer stays here, and the coordinator isn't woken for it.
    assert rt.state(on,'W1')=='needs_input' and not sent and not runtime.messages[BOT_CHAT] and alerts==[(WORKER,'New reply')]


def test_another_plugin_turn_is_not_a_tap(runtime,on,home,hermes,alerts,sent):
    assign(on,hermes);turn(runtime);ran_out(on);end(runtime,'I asked which colour.','needs_input')
    turn(runtime,'coordinator')
    assert not snapshot(on).get('talk')


def test_what_the_user_writes_takes_it_off(runtime,on,home,hermes,alerts,sent):
    assign(on,hermes);turn(runtime);ran_out(on);end(runtime,'I asked which colour.','needs_input')
    # A finished job isn't their answer.
    turn(runtime,'job');assert open_here(on)
    turn(runtime);assert not open_here(on)
    assert on._read("SELECT status FROM proposals")[0]['status']=='withdrawn'  # never taken for a yes or a pick


def test_a_message_from_before_it_was_asked_is_no_answer(runtime,on,home,hermes,alerts,sent):
    assign(on,hermes);turn(runtime)
    with sqlite3.connect(runtime.db) as db:  # typed while it worked: Hermes holds it until this turn ends
        db.execute("INSERT INTO session_admissions(target_session_id,principal_id,request_id,status,payload_json) VALUES (?,'me','typed-early','queued','{\"text\":\"x\"}')",(WORKER,))
    ran_out(on);end(runtime,'I asked which colour.','needs_input')
    with sqlite3.connect(runtime.db) as db:
        db.execute("UPDATE session_admissions SET status='terminal' WHERE status='started'")
        db.execute("UPDATE session_admissions SET status='started' WHERE request_id='typed-early'")
    time.sleep(.01);work.turn_started(WORKER)
    assert snapshot(on)['talk'] and open_here(on)
    turn(runtime);assert not open_here(on)


@pytest.mark.parametrize('how',['send','completed','stop','resolve'])
def test_it_goes_when_the_work_goes_on_or_ends(runtime,on,home,hermes,alerts,sent,how):
    assign(on,hermes);turn(runtime);ran_out(on)
    if how=='completed':
        end(runtime,'Done without it.','completed');rt.recover(on);work.flush_wakes();assert on.get('W1').closed_at
    elif how=='stop':
        assert call('work_stop',{'ref':'W1'})['ok']
    else:
        end(runtime,'I asked which colour.','needs_input');hermes.live(WORKER,running=False)
        if how=='resolve':assert work.app_act(home,'W1','resolve')['ok']
        else:
            time.sleep(.01);assert call('work_send',{'ref':'W1','text':'They said green.'},BOT_CHAT)['ok'];time.sleep(.01);work.turn_started(WORKER)
    assert not open_here(on)


def test_two_asked_together_wait_apart(runtime,on,home,hermes,alerts,sent):
    both=ASKED+[{'qid':'1','question':'What should it be called?','choices':[],'multi_select':False}]
    assign(on,hermes);turn(runtime);assert 'they stay' in ran_out(on,both)['notice'];end(runtime,'I asked two things.','needs_input')
    colour,name=open_here(on)
    tap(runtime,home,hermes,sent,colour['id'],choice='Blue')
    assert [row['id'] for row in open_here(on)]==[name['id']]
    end(runtime,'Blue. And the name?','needs_input')
    assert '«Skylark»' in tap(runtime,home,hermes,sent,name['id'],coord.APP_WORDS,text='Skylark') and snapshot(on)['talk'] and not open_here(on)


@pytest.mark.parametrize('ended',['timed_out','undelivered'])  # undelivered: no app was open to show it
@pytest.mark.parametrize('no_push',['unpaired','dropped','failed'])
def test_one_no_push_went_out_for_waits_here_too_once_it_ran_out(runtime,on,home,hermes,alerts,monkeypatch,no_push,ended):
    assign(on,hermes);turn(runtime)
    def enqueue(event):
        if no_push=='failed':raise RuntimeError('no worker')
        return False
    monkeypatch.setattr(loop.client,'load_state',lambda:None if no_push=='unpaired' else {'credential':'x'})
    monkeypatch.setattr(loop.client,'enqueue',enqueue)
    listed=[]
    monkeypatch.setattr(loop.calls,'note_waiting',lambda *a,**k:listed.append(k['listed_only']))
    monkeypatch.setattr(loop.calls,'cancel_alerts',lambda *a:listed.append('gone'))
    def ask(outcome):
        reply={'outcome':outcome,'responses':[{'question':'Which colour?','status':'unanswered','user_response':None}]}
        args={'questions':[{'question':'Which colour?','choices':['Blue','Green']}]}
        return json.loads(loop.middleware(tool_name='clarify',args=args,session_id=WORKER,next_call=lambda _:json.dumps(reply)))
    assert 'notice' not in ask('cancelled') and not open_here(on)  # stopped, not run out
    told=ask(ended)
    row,=open_here(on)
    assert row['id'] in told['notice'] and work.work_store.proposal_choices(row)==['Blue','Green'] and listed==[True,'gone']*2


def test_a_rooms_question_nobody_could_show_is_never_the_owners(runtime,on,home,hermes,alerts,monkeypatch):
    # Hermes declines questions in a group room and a peer's forwarded chat: the same ending, not the owner's to answer.
    assign(on,hermes);turn(runtime)
    monkeypatch.setattr(loop.client,'load_state',lambda:None);monkeypatch.setattr(loop,'_card_asks_instead',lambda _:False)
    reply=json.dumps({'outcome':'undelivered','responses':[{'question':'Which colour?','status':'unanswered','user_response':None}]})
    assert loop.middleware(tool_name='clarify',args={'questions':[{'question':'Which colour?'}]},session_id=WORKER,next_call=lambda _:reply)==reply
    assert not coord.open_questions(on)


def test_nothing_changes_without_the_runtime(runtime,on,home,hermes,alerts):
    assign(on,hermes);(home/'conduit'/'assignment-v1').write_text('off')
    assert ran_out(on)['notice']=='[user did not respond within 1m]' and not open_here(on)


def test_a_question_in_the_reply_stays_in_a_conversation(runtime,on,home,hermes,alerts,sent):
    assign(on,hermes);turn(runtime);end(runtime,'Do you want it blue or green?','needs_input')
    assert (on.get('W1').status,rt.state(on,'W1'))==('ready','needs_input') and not sent and alerts==[(WORKER,'Question for you')]
    # Handed out by the coordinator, and nothing asked on a card: its to pass on.
    turn(runtime,'coordinator');end(runtime,'Someone has to choose the colour.','needs_input')
    assert [chat for chat,_ in sent]==[BOT_CHAT] and len(alerts)==1


def test_a_review_shows_where_the_user_works(runtime,on,home,hermes,alerts,sent,monkeypatch):
    monkeypatch.setattr(plugin,'get_hermes_home',lambda:home)
    refused=plugin._ReviewHost().in_workstream
    assign(on,hermes);assert refused(WORKER)  # the coordinator's work: its Bot Chat shows them
    end(runtime,'Made them.','blocked');turn(runtime);assert not refused(WORKER)
    turn(runtime,'job');assert not refused(WORKER)
    turn(runtime,'coordinator');assert refused(WORKER) and not refused(BOT_CHAT)
