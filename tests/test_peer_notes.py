"""Peer notes that matter arrive, and one fact is told once. Provider and transport are local fixtures (test_semantic_routes)."""
import json
import time

import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,launch,end,call,WORKER,BOT_CHAT  # noqa: F401
from test_semantic_routes import desk,peer,pairs,routes,intent  # noqa: F401

PEERS=('W2','W4','W5','W6')


@pytest.fixture
def team(desk):
    """Four peers that share the build machine, and W3, which has nothing to do with it."""
    for ref in PEERS[1:]:peer(desk.on,ref,'Run the iOS suite '+ref)
    return desk


def told(desk,ref):
    return [e['text'] for e in desk.on.events(ref,kinds=('inform',))]


def board(desk,history=()):
    return routes.digest(desk.on,BOT_CHAT,list(history),lambda *a:False) or ''


def test_one_busy_report_does_not_use_up_what_other_peers_may_hear(team):
    """The hourly limit is for each pair. Counted per sender, three reports to four peers used it up and the fourth was dropped."""
    for i in range(4):team.report(f'Build machine step {i}')
    for ref in PEERS:assert len(told(team,ref))==4,ref
    assert not told(team,'W3')
    assert not [e for e in team.on.events('W1',kinds=('impact_batch',)) if e['text']=='suppressed']


def test_an_urgent_fact_still_gets_through_after_many_routine_ones(team):
    for i in range(3):team.report(f'Build machine step {i}')
    team.say={'iOS':('WAKE_WORKER',.93)};team.report('The host disk is full, stop writing',kind='found')
    assert {x[0] for x in team.sent}=={'session-of-'+ref for ref in PEERS}


def test_wakes_keep_their_hourly_limit_and_wait_in_the_inbox_past_it(team):
    team.say={'iOS':('WAKE_WORKER',.93)}
    for i in range(4):team.report(f'Build machine outage {i}')
    assert len(team.sent)==work.ASK_PAIR_PER_HOUR
    for ref in PEERS:assert len(told(team,ref))==4,ref
    late=[json.loads(e['detail']) for e in team.on.events('W1',kinds=('impact_batch',)) if json.loads(e['detail']).get('why')=='wake-limit']
    assert len(late)==6 and all(x['sent']=='inbox' for x in late) and not team.wakes


@pytest.mark.parametrize('rest',[{'steps':[{'step':'Build','state':'done'}]},{'found':'Something of its own'},
                                 {'changed':'A file','steps':[{'step':'Build','state':'doing'}]},{'assignment':'working'},{'ready':True}])
def test_a_note_to_one_peer_goes_with_the_rest_of_a_report(team,rest):
    """Refused, it was sent again as a finding, and every peer was asked about it."""
    fact='The card now leaves without a cancel. '+'Detail. '*39+'Detail.'
    out=call('work_progress',{**rest,'inform':{'ref':'W2','fact':fact}},WORKER)
    assert out['ok'] and out['inform']['route']=='INFORM',out
    assert told(team,'W2')==['W1: '+fact] and not told(team,'W4') and not team.asked and not team.sent
    for kind in ('found','changed'):
        assert [e['text'] for e in team.on.events('W1',kinds=(kind,))]==([rest[kind]] if kind in rest else [])
    if 'steps' in rest:assert team.on.get('W1').progress['steps'][0]['step']=='Build'
    if 'ready' in rest:assert team.on.get('W1').progress['ready']
    again=call('work_progress',{**rest,'inform':{'ref':'W2','fact':fact}},WORKER)
    assert again['inform']['duplicate'] and len(told(team,'W2'))==1


def test_a_note_goes_out_even_when_the_rest_is_refused_and_is_not_repeated(team):
    args={'assignment':'nonsense','inform':{'ref':'W2','fact':'The schema moved'}}
    out=call('work_progress',args,WORKER)
    assert not out['ok'] and out['error']=='invalid_progress' and out['inform']['ok']
    assert call('work_progress',args,WORKER)['inform']['duplicate'] and len(told(team,'W2'))==1


@pytest.mark.parametrize('case,say',[('long','600'),('self','another'),('unknown','open'),('muted','open'),('closed','open'),
                                     ('consequence','200'),('extra','ref'),('off','coordination')])
def test_a_refused_note_says_why_and_the_rest_is_kept(team,case,say):
    note={'ref':'W2','fact':'The schema moved'}
    if case=='long':note['fact']='x'*601
    if case=='self':note['ref']='W1'
    if case=='unknown':note['ref']='W77'
    if case=='consequence':note.update(urgent=True,consequence='x'*201)
    if case=='extra':note['session']='session-of-W4'
    if case=='muted':
        with team.on._db() as con:con.execute("UPDATE work SET left_alone_at=1 WHERE ref='W2'")
    if case=='closed':
        with team.on._db() as con:con.execute("UPDATE work SET closed_at=1 WHERE ref='W2'")
    if case=='off':team.on.set_coordination('ask')
    out=call('work_progress',{'found':'Kept anyway','inform':note},WORKER)
    assert out['ok'] and out['inform']['error']=='inform_scope' and say in out['inform']['note'],out
    assert not told(team,'W2') and not told(team,'W4') and not team.sent
    assert [e['text'] for e in team.on.events('W1',kinds=('found',))]==['Kept anyway']


def test_the_bot_chat_hears_a_fact_once_with_who_got_it(team):
    ev=team.report('Moved the device lab')
    said=board(team)
    assert said.count('Moved the device lab')==1 and f"W1 changed #{ev['id']}: Moved the device lab (passed to W2, W4, W5, W6)" in said
    # Neither the same fact nor its copies come back on the next turn, also when one more peer got it since.
    past=[{'role':'user','api_content':said}]
    assert 'Moved the device lab' not in board(team,past)
    peer(team.on,'W7','Run the iOS suite W7');routes.batch(team.on,[ev],1)
    assert told(team,'W7') and 'Moved the device lab' not in board(team,past)


def test_copies_no_longer_push_other_findings_out(team):
    for i in range(8):team.report(f'Finding number {i}.')
    said=board(team)
    for i in range(8):assert said.count(f'Finding number {i}.')==1,i


def test_a_note_with_no_report_behind_it_and_a_finished_senders_last_one_are_still_shown(team):
    assert call('work_progress',{'inform':{'ref':'W2','fact':'Only for you'}},WORKER)['ok']
    team.report('The last finding')
    assert 'W2 inform #' in board(team) and 'Only for you' in board(team)
    with team.on._db() as con:con.execute("UPDATE work SET closed_at=1 WHERE ref='W1'")
    said=board(team)
    assert said.count('The last finding')==1 and 'Only for you' in said  # its own row is gone with it: one copy stays


def test_every_waiting_note_reaches_the_peers_next_turns(team):
    """Only the newest eight were read, so whatever waited longest was never shown."""
    team.say={'suite W4':('INFORM',.9)}
    for i in range(3):team.report(f'Early finding {i}.')
    with team.on._db() as con:  # eight more, from other work
        for i in range(8):
            con.execute("INSERT INTO events(ref,kind,who,source,text,at,key) SELECT ref,kind,who,'W5','W5: Later note '||?||'.',at,'k'||? FROM events WHERE ref='W4' AND kind='inform' LIMIT 1",(i,i))
    got=team.context('W4')
    for i in range(3):assert f'Early finding {i}.' in got,i
    for i in range(8):assert f'Later note {i}.' in got,i
    assert all(e['detail'] for e in team.on.events('W4',kinds=('inform',)))


def test_a_long_backlog_comes_oldest_first_over_the_next_turns(team):
    with team.on._db() as con:
        for i in range(40):
            con.execute("INSERT INTO events(ref,kind,who,source,text,at,key) VALUES ('W4','inform','worker','W5',?,strftime('%s','now')+1,?)",(f'W5: Note {i}.',f'k{i}'))
    seen=[]
    for _ in range(4):seen.append(team.context('W4'))
    assert 'Note 0.' in seen[0] and 'Note 39.' in seen[0]
    for i in range(40):assert any(f'Note {i}.' in x for x in seen),i


def test_a_decision_and_its_copies_are_one_line(team):
    team.on.event_add('W1','decided','worker','Use the new build machine',source='session:'+WORKER)
    routes.batch(team.on,team.on.events('W1',kinds=('decided',))[-1:],1)
    assert told(team,'W4')==['W1: The user decided in its chat: Use the new build machine']
    assert board(team).count('Use the new build machine')==1
    assert 'Use the new build machine (passed to W2, W4, W5, W6)' in board(team)


def test_a_fact_the_bot_chat_heard_does_not_come_back_as_a_copy_when_its_sender_is_put_away(team):
    team.report('Moved the device lab');past=[{'role':'user','api_content':board(team)}]
    with team.on._db() as con:con.execute("UPDATE work SET closed_at=1 WHERE ref='W1'")
    assert 'Moved the device lab' not in board(team,past)


def test_who_got_a_fact_is_still_said_once_a_recipient_or_the_sender_is_put_away(team):
    team.report('Moved the device lab')
    with team.on._db() as con:con.execute("UPDATE work SET closed_at=1 WHERE ref='W2'")
    assert 'Moved the device lab (passed to W2, W4, W5, W6)' in board(team)
    with team.on._db() as con:con.execute("UPDATE work SET closed_at=1 WHERE ref='W1'")
    said=board(team)
    assert said.count('Moved the device lab')==1 and 'Moved the device lab (passed to W2, W4, W5, W6)' in said


def test_notes_from_before_a_reopening_or_already_shown_do_not_hold_up_waiting_ones(team):
    began=time.time()
    with team.on._db() as con:
        con.execute("UPDATE work SET reopened_at=? WHERE ref='W4'",(began,))
        def add(name,at,detail=''):
            con.execute("INSERT INTO events(ref,kind,who,source,text,at,key,detail) VALUES ('W4','inform','worker','W5',?,?,?,?)",(f'W5: {name}.',at,name,detail))
        for i in range(20):add(f'Before {i}',began-60)
        add('Waiting longest',began+1)
        for i in range(230):add(f'Shown {i}',began+1,'{"seen":1}')
        for i in range(8):add(f'New {i}',began+1)
    got=team.context('W4')
    assert 'Waiting longest.' in got and 'New 0.' in got and 'Before' not in got and 'Shown' not in got


def test_padding_is_not_sent(team):
    pad=' '*5000
    out=call('work_progress',{'inform':{'ref':'W2','fact':pad+'The disk is full'+pad,'urgent':True,'consequence':pad+'writes fail'+pad}},WORKER)
    assert out['route']=='WAKE_WORKER' and told(team,'W2')==['W1: The disk is full — writes fail'] and pad not in team.sent[0][1]
