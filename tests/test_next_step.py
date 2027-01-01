"""A step the Bot Chat takes once a workstream is finished (work_start's and work_send's ``then``).

A result is only stored in the Bot Chat, on purpose: no turn retells it. Nothing else started one either, so work that was
to go on after a review sat there until something unrelated woke the bot (notifier issue 2139)."""
import time

import pytest
from test_assignment_runtime import admit,end,launch,runtime  # noqa: F401 (fixtures)
from test_work import BOT_CHAT,WORKER,bots,call,hermes,home,on,plugin,start,submitted_to,work  # noqa: F401 (fixtures)

rt=work.work_runtime
STEP='Send W2 the fixes the review asks for.'


@pytest.fixture
def wakes(runtime,monkeypatch):
    out=[]
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda _,sid,text:out.append((sid,text)) or 'queued')
    return out


def review(hermes,**args):
    result=start('Review','Review the change.',**args)
    assert result['ok'],result
    work.turn_started(WORKER)
    hermes.calls.clear()
    return result


def follow_up(on,**args):
    """A send its worker has read, and the turn it starts."""
    sent=call('work_send',{'ref':'W1',**args})
    assert sent['ok'],sent
    with on._db() as con:con.execute("UPDATE outbox SET delivered_at=? WHERE ref='W1' AND kind='send'",(time.time(),))
    work.turn_started(WORKER)
    return sent


def test_a_finished_review_wakes_the_bot_chat_for_the_step_it_planned(runtime,on,hermes,wakes):
    started=review(hermes,then=STEP)
    assert STEP in started['note']
    end(runtime,'Two fixes needed.','completed')
    note,=runtime.messages[BOT_CHAT]
    assert 'Two fixes needed.' in note['content']  # stored whole, once, as before
    (chat,text),=wakes
    assert chat==BOT_CHAT and STEP in text and 'W1' in text and 'Facts only' not in text
    assert on.get('W1').closed_at and not on.outbox_pending() and not rt.planned(on,'W1')


def test_a_result_nothing_follows_still_starts_no_turn(runtime,on,hermes,wakes):
    started=review(hermes)
    assert 'without starting a turn' in started['note'] and 'comes back to you' not in started['note']
    end(runtime,'All good.','completed')
    assert len(runtime.messages[BOT_CHAT])==1 and not wakes


def test_the_step_waits_for_the_work_and_is_taken_once(runtime,on,hermes,wakes):
    review(hermes,then=STEP)
    job=launch(runtime,'proc_992dba986f95',61)
    end(runtime)
    assert not wakes and rt.planned(on,'W1')==STEP
    admit(runtime,job)
    work.turn_started(WORKER)
    end(runtime,'Reviewed.','completed')
    assert len(wakes)==1
    follow_up(on,text='One more look.')
    end(runtime,'Looked again.','completed')
    assert len(runtime.messages[BOT_CHAT])==2 and len(wakes)==1


def test_work_that_needs_judgment_keeps_the_step(runtime,on,hermes,wakes):
    review(hermes,then=STEP)
    end(runtime,'The build is broken.','blocked')
    (_,text),=wakes
    assert STEP not in text and rt.planned(on,'W1')==STEP


def test_a_follow_up_can_carry_a_step(runtime,on,hermes,wakes):
    review(hermes)
    end(runtime,'Two fixes needed.','completed')
    sent=follow_up(on,text='Review the fixes too.',then=STEP)
    assert STEP in sent['note']
    end(runtime,'Clean.','completed')
    assert [STEP in text for _,text in wakes]==[True]


def test_a_step_is_set_or_taken_back_without_sending_anything(runtime,on,hermes,wakes):
    review(hermes)
    assert call('work_send',{'ref':'W1','then':STEP})['ok']
    assert rt.planned(on,'W1')==STEP and not submitted_to(hermes,WORKER)
    assert call('work_send',{'ref':'W1','then':''})['ok'] and not rt.planned(on,'W1')
    assert call('work_send',{'ref':'W1','then':'Publish it.'})['ok']
    end(runtime,'Done.','completed')
    assert len(wakes)==1 and 'Publish it.' in wakes[0][1]
    late=call('work_send',{'ref':'W1','then':STEP})
    assert not late['ok'] and late['error']=='not_running' and not rt.planned(on,'W1')
    assert call('work_send',{'ref':'W1'})['error']=='missing'


def test_auto_send_limit_race_keeps_a_queued_step(runtime, on, hermes, wakes, monkeypatch):
    review(hermes, then=STEP)
    monkeypatch.setattr(work, 'WAKE_BUSY_RETRY_S', 60)
    monkeypatch.setattr(work, '_coordinator_busy', lambda *a: True)
    end(runtime, 'Two fixes needed.', 'completed')
    due, = rt.steps_due(on)
    for _ in range(4):
        on.outbox_done(on.outbox_add('W1', 'send', WORKER, 'previous', own=True), 'accepted')
    monkeypatch.setattr(work.work_coord, 'self_started', lambda *a: True)
    original = work.work_intent.newer_here

    def lower(*args):
        on.set_meta('auto_send_limit', '4')  # another client while the message is being prepared
        return original(*args)

    monkeypatch.setattr(work.work_intent, 'newer_here', lower)
    out = call('work_send', {'ref': 'W1', 'text': 'One more review', 'then': ''})
    assert out['error'] == 'too_many', out
    assert rt.steps_due(on) == [due] and not wakes


def test_auto_send_limit_excludes_plan_only_and_invalid_calls(runtime, on, hermes, wakes, monkeypatch):
    review(hermes)
    for _ in range(8):
        on.outbox_done(on.outbox_add('W1', 'send', WORKER, 'previous', own=True), 'accepted')
    monkeypatch.setattr(work.work_coord, 'self_started', lambda *a: True)
    assert call('work_send', {'ref': 'W1', 'then': STEP})['ok']
    assert call('work_send', {'ref': 'W1'})['error'] == 'missing'
    assert rt.planned(on, 'W1') == STEP and not on.get_meta('auto_send_alert:W1')


def test_a_refused_send_leaves_the_step_as_it_was(runtime,on,hermes,wakes,monkeypatch):
    review(hermes,then=STEP)
    def refuse(*a,**k):raise work.work_broker.BrokerError('no')
    monkeypatch.setattr(work.work_broker.Broker,'send',refuse)
    assert not call('work_send',{'ref':'W1','text':'More.','then':'Something else.'})['ok']
    assert rt.planned(on,'W1')==STEP


def test_stopped_work_leaves_its_step_behind(runtime,on,hermes,wakes):
    review(hermes,then=STEP)
    assert call('work_stop',{'ref':'W1'})['ok']
    assert call('work_send',{'ref':'W1','text':'Start over.'})['ok'] and not rt.planned(on,'W1')


def test_a_busy_bot_chat_hears_it_after_its_turn_and_never_before_the_result(runtime,on,hermes,wakes,monkeypatch):
    review(hermes,then=STEP)
    busy=[True,False,False,False]  # free again between the result's look and the step's
    monkeypatch.setattr(work,'_coordinator_busy',lambda *a:busy.pop(0) if busy else False)
    monkeypatch.setattr(work,'WAKE_BUSY_RETRY_S',60)
    end(runtime,'Two fixes needed.','completed')
    work.flush_wakes()
    note,=runtime.messages[BOT_CHAT]
    assert len(wakes)==1 and STEP in wakes[0][1] and not on.outbox_pending()


def test_a_restart_before_the_wake_still_wakes_it(runtime,on,home,hermes,wakes,monkeypatch):
    review(hermes,then=STEP)
    monkeypatch.setattr(work,'_is_shutting_down',lambda:True)
    end(runtime,'Two fixes needed.','completed')
    assert not wakes and len(on.outbox_pending())==2
    monkeypatch.setattr(work,'_is_shutting_down',lambda:False)
    monkeypatch.setattr(work,'_PROCESS_STARTED',time.time()+1)
    monkeypatch.setattr(work,'_hosted_elsewhere',lambda host:False)
    work._replay(home,on)
    work.flush_wakes()
    assert len(runtime.messages[BOT_CHAT])==1 and len(wakes)==1 and STEP in wakes[0][1]


def test_ask_me_first_still_holds_what_the_step_starts(runtime,on,hermes,wakes,monkeypatch):
    on.set_coordination('ask')
    review(hermes,then=STEP)
    end(runtime,'Two fixes needed.','completed')
    (_,text),=wakes
    monkeypatch.setattr(work.work_coord,'_turn_prompts',lambda *a,**k:[(text,None)])
    monkeypatch.setattr(work.work_coord,'user_wrote',lambda *a:False)
    refused=start('Release','Publish it.')
    assert refused['error']=='ask_first'


def test_the_old_way_is_as_it_was():
    for name in ('work_start','work_send'):
        assert 'then' not in work.SCHEMAS[name]['parameters']['properties']
    assert work.COMES_BACK in work.SCHEMAS['work_start']['description']


def test_the_new_way_offers_it_with_words_that_are_true(runtime,home,monkeypatch):
    monkeypatch.setattr(work,'_pinned_home',home)
    tools={}
    class Ctx:
        def register_tool(self,name,schema,**_):tools[name]=schema
    work._register_tools(Ctx())
    for name in ('work_start','work_send'):
        assert 'then' in tools[name]['parameters']['properties'],name
    assert work.COMES_BACK not in tools['work_start']['description'] and work.LANDS_HERE in tools['work_start']['description']
    assert tools['work_send']['parameters']['required']==['ref']


def test_only_the_bot_chat_plans_a_step_and_only_for_its_own_work(runtime,on,hermes,wakes,monkeypatch):
    review(hermes)
    with monkeypatch.context() as m:
        m.setattr(work,'is_bot_chat',lambda *a:False)
        sent=work._send(on.home,on,work.work_broker.Broker(on.home),on.get('W1'),{'text':'Look at this.','then':STEP},'another-chat')
    assert sent['ok'] and "wasn't kept" in sent['note'] and not rt.planned(on,'W1')
    on.update('W1',requested_by={'by':'user','via':'room','room':'r','session':'s'})
    assert not call('work_send',{'ref':'W1','then':STEP})['ok'] and not rt.planned(on,'W1')


def test_work_started_again_from_another_chat_leaves_its_step_behind(runtime,on,hermes,wakes):
    review(hermes,then=STEP)
    assert call('work_stop',{'ref':'W1'})['ok']
    assert work._send(on.home,on,work.work_broker.Broker(on.home),on.get('W1'),{'text':'Start over.'},'another-chat')['ok']
    assert not rt.planned(on,'W1')


@pytest.mark.parametrize('how',['resolved','taken back'])
def test_a_step_still_waiting_goes_with_its_result_or_when_taken_back(how,runtime,on,hermes,wakes,monkeypatch):
    review(hermes,then=STEP)
    monkeypatch.setattr(work,'WAKE_BUSY_RETRY_S',60)
    busy=[True]
    monkeypatch.setattr(work,'_coordinator_busy',lambda *a:busy[0])
    end(runtime,'Two fixes needed.','completed')
    assert not wakes
    if how=='resolved':on.update('W1',closed_at=time.time(),resolved_by='user')
    else:assert call('work_send',{'ref':'W1','then':''})['ok']
    busy[0]=False
    work.flush_wakes()
    assert not wakes and not on.outbox_pending()
    assert len(runtime.messages[BOT_CHAT])==(how!='resolved')


def test_a_step_follows_a_report_that_goes_the_ordinary_way(runtime,on,hermes,wakes,monkeypatch):
    review(hermes,then=STEP)
    assert call('work_progress',{'assignment':'completed'},WORKER)['ok']
    order=[]
    queue=work._queue_wake
    monkeypatch.setattr(work,'_queue_wake',lambda home,chat,line,*a,**k:order.append(STEP in line) or queue(home,chat,line,*a,**k))
    call('work_read',{'ref':'W1'},WORKER)
    work.step_started(WORKER,'terminal',{'command':'ls'},tool_call_id='late');work.step_ended(WORKER,'terminal',tool_call_id='late',status='ok',result={'exit_code':0})
    end(runtime,'Two fixes needed.',None)
    assert order==[False,True]
    (_,text),=wakes
    assert text.index('Two fixes needed.')<text.index(STEP)


@pytest.mark.parametrize('how',['answered','raised','slow to open'])
def test_a_refused_wake_is_tried_again(how,runtime,on,hermes,monkeypatch):
    review(hermes,then=STEP)
    tries=[]
    def wake(_,sid,text):
        tries.append(text)
        if len(tries)>1:return 'queued'
        if how!='answered':raise work.work_broker.BrokerError('no',timed_out=how!='raised')
        return 'permission_denied'
    monkeypatch.setattr(work.work_broker.Broker,'wake',wake)
    monkeypatch.setattr(work,'STEP_RETRY_S',.05)
    end(runtime,'Two fixes needed.','completed')
    until=time.monotonic()+5
    while len(tries)<2 and time.monotonic()<until:
        time.sleep(.05);work.flush_wakes()
    assert len(tries)==2 and STEP in tries[1] and not on.outbox_pending()


@pytest.mark.parametrize('how',['stop','resolve'])
def test_a_step_goes_with_work_the_user_stops_or_puts_away(how,runtime,on,hermes,wakes,monkeypatch):
    review(hermes,then=STEP)
    if how=='stop':assert call('work_stop',{'ref':'W1'})['ok']
    else:
        end(runtime,'The build is broken.','blocked')
        assert rt.planned(on,'W1')==STEP
        assert work.app_act(on.home,'W1','resolve')['ok']
    assert not rt.planned(on,'W1') and not rt.steps_due(on)


def test_a_start_that_cant_keep_a_step_says_so(runtime,on,hermes,wakes):
    on.set_coordination('off')
    assert "wasn't kept" in start('Review','Review it.',then=STEP)['note']


def test_a_step_is_words(runtime,on,hermes,wakes):
    review(hermes,then=STEP)
    for then in (123,[],0,False):
        assert call('work_send',{'ref':'W1','then':then})['error']=='then' and rt.planned(on,'W1')==STEP
    assert call('work_send',{'ref':'W1','then':None})['error']=='missing' and rt.planned(on,'W1')==STEP
    assert start('Other','Other thing.',then=['x'])['error']=='then' and on.get('W2') is None


@pytest.mark.parametrize('how',['answered','timed out'])
def test_a_wake_that_may_still_run_is_not_sent_again(how,runtime,on,hermes,monkeypatch):
    review(hermes,then=STEP)
    tries=[]
    def wake(_,sid,text):
        tries.append(text)
        if how=='answered':return 'unknown'
        error=work.work_broker.BrokerError('no',timed_out=True);error.submitted=True
        raise error
    monkeypatch.setattr(work.work_broker.Broker,'wake',wake)
    end(runtime,'Two fixes needed.','completed')
    work.flush_wakes()
    assert len(tries)==1 and not work._step_timers and not rt.steps_due(on)


def refused_step(runtime,hermes,monkeypatch):
    review(hermes,then=STEP)
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *a:'permission_denied')
    end(runtime,'Two fixes needed.','completed')
    work.flush_wakes()


def test_unloading_leaves_a_refused_step_to_the_next_copy(runtime,on,hermes,monkeypatch):
    refused_step(runtime,hermes,monkeypatch)
    timer,=work._step_timers
    work.stop()
    assert timer.finished.is_set() and not work._step_timers and rt.steps_due(on)


def test_an_old_step_is_tried_for_an_hour_from_its_first_refusal(runtime,on,hermes,monkeypatch):
    refused_step(runtime,hermes,monkeypatch)
    item=rt.steps_due(on)[0]['id']
    for timer in work._step_timers:timer.cancel()
    work._step_timers.clear()
    with on._db() as con:con.execute('UPDATE outbox SET created_at=1 WHERE id=?',(item,))
    assert work._steps_again(on.home,BOT_CHAT,[item])=={item} and len(work._step_timers)==1
    for timer in work._step_timers:timer.cancel()
    work._step_timers.clear()
    work._steps_refused[item]-=work.STEP_RETRY_MAX_S
    assert work._steps_again(on.home,BOT_CHAT,[item])=={item} and not work._step_timers


def test_stopping_finished_work_drops_a_step_still_waiting(runtime,on,hermes,monkeypatch):
    refused_step(runtime,hermes,monkeypatch)
    assert rt.steps_due(on) and call('work_stop',{'ref':'W1'})['ok']
    assert not rt.steps_due(on)


def test_a_blank_step_is_no_step(runtime,on,hermes,wakes):
    on.set_coordination('off')
    assert "wasn't kept" not in start('Review','Review it.',then='  ')['note']
