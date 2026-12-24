"""The user's list keeps a bot's last finished workstreams, and a finished one's notification opens it."""
import json
import sys
import time
from importlib import import_module

import pytest
from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,plugin,assign,end,call,snapshot,WORKER,BOT_CHAT

routes=import_module(work.__package__+'.work_routes')
filing=import_module(work.__package__+'.work_resolution')


def finish(runtime,on,hermes,body='All done.'):
    assign(on,hermes);end(runtime,body,'completed');rt.recover(on);work.flush_wakes()
    assert on.get('W1').closed_at and on.get('W1').resolved_by=='bot'


def finished(on,ref,at,**more):
    """Another one the runtime put away with its result, at ``at``."""
    with on._db() as con:
        row=dict(con.execute("SELECT * FROM work WHERE ref='W1'").fetchone())
        row.update(ref=ref,session_id='chat-'+ref,ask_id='',title='Work '+ref,closed_at=at,updated_at=at,**more)
        if 'id' in row:row.pop('id')
        con.execute(f"INSERT INTO work({','.join(row)}) VALUES ({','.join('?'*len(row))})",list(row.values()))
        a=dict(rt.get(con,'W1'),ref=ref,session=row['session_id'],put_away=at)
        con.execute('INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)',(rt.PREFIX+ref,json.dumps(a)))


def refs(home,**more):
    return [row['ref'] for row in work.app_list(home,**more)['work']]


def test_a_finished_one_stays_in_the_users_list_until_three_newer_ones(runtime,on,home,hermes):
    finish(runtime,on,hermes)
    listed=work.app_list(home);row,=listed['work']
    assert row['ref']=='W1' and row['status']=='done' and not row['closed'] and row['closed_at']==0
    assert listed['resolved_count']==0 and not refs(home,resolved=True)
    now=time.time()
    for i in (2,3):finished(on,f'W{i}',now+i)
    assert refs(home)==['W3','W2','W1']
    finished(on,'W4',now+4)
    assert refs(home)==['W4','W3','W2'] and refs(home,resolved=True)==['W1']
    assert work.app_list(home)['resolved_count']==1
    # The coordinator's own lists go by the row: all four are put away.
    assert not on.list(limit=-1) and on.count(closed=True)==4


def test_one_put_away_before_this_is_listed_too(runtime,on,home,hermes):
    finish(runtime,on,hermes)
    with on._db() as con:
        a=rt.get(con,'W1');a.pop('put_away')
        con.execute('INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)',(rt.PREFIX+'W1',json.dumps(a)))
    assert refs(home)==['W1']


@pytest.mark.parametrize('by',['user','bot'])
def test_putting_one_away_for_good_takes_it_out(runtime,on,home,hermes,by):
    finish(runtime,on,hermes)
    if by=='user':
        answer=work.app_act(home,'W1','resolve')
        assert answer['ok'] and answer['work']['closed'] and answer['work']['resolved_by']=='user'
    else:
        assert call('work_close',{'ref':'W1'},BOT_CHAT)['ok']
    assert not refs(home) and refs(home,resolved=True)==['W1'] and work.app_list(home)['resolved_count']==1


@pytest.mark.parametrize('action,kept',[('pin','pinned_at'),('leave_alone','left_alone_at')])
def test_keeping_one_opens_it_again(runtime,on,home,hermes,action,kept):
    finish(runtime,on,hermes)
    row,=work.app_list(home)['work']
    assert action in row['manage'] and 'resolve' in row['manage'] and 'reopen' not in row['manage']
    assert work.app_act(home,'W1',action)['ok']
    assert not on.get('W1').closed_at and getattr(on.get('W1'),kept)
    for i in (2,3,4):finished(on,f'W{i}',time.time()+i)
    assert 'W1' in refs(home)  # however many finish after it


def test_a_reply_from_the_list_starts_it_again(runtime,on,home,hermes):
    finish(runtime,on,hermes);before=snapshot(on)['id'];hermes.live(WORKER,running=False)
    row,=work.app_list(home)['work'];assert row['actions']==['send']
    answer=work.app_act(home,'W1','send',{'text':'Add a chart too'})
    assert answer['ok'],answer
    work.turn_started(WORKER)
    assert on.get('W1').status=='running' and not on.get('W1').closed_at
    assert rt.state(on,'W1')=='working' and snapshot(on)['id']!=before


def test_nothing_changes_with_the_runtime_off(runtime,on,home,hermes):
    finish(runtime,on,hermes);(home/'conduit'/'assignment-v1').write_text('off')
    assert not refs(home) and refs(home,resolved=True)==['W1'] and work.app_list(home)['resolved_count']==1


@pytest.fixture
def pushes(home,monkeypatch):
    """What reaches the phone, with nobody watching any chat."""
    pkg=sys.modules[work.__package__];sent=[]
    from contextlib import nullcontext
    fake=dict(_in_home=lambda *_:nullcontext(),get_hermes_home=lambda:home,_current_profile=lambda:'herta',_bot_name=lambda:'Herta',
              _chat_muted=lambda chat:False,_source_notifies=lambda *a:True,_desktop_watched=lambda *a:False,
              _conduit_watched=lambda *a:False,_computer_in_use=lambda:False,_session_title=lambda chat:'title of '+chat,
              push_event=plugin.push_event,event_id=plugin.event_id,enqueue=lambda event:sent.append(event) or True)
    for name,value in fake.items():monkeypatch.setattr(pkg,name,value,raising=False)
    monkeypatch.setattr(work.work_broker,'profile_of',lambda *_:'herta')
    return sent


def test_a_finished_ones_notification_opens_it(runtime,on,home,hermes,pushes):
    finish(runtime,on,hermes,'Secret detail.')
    event,=pushes
    assert event['session_id']==WORKER and event['session_title']==on.get('W1').title=='Runtime task'
    assert event['body']=='Finished. The report is in this chat.' and 'Secret' not in json.dumps(event)
    rt.recover(on);work.flush_wakes()
    assert len(pushes)==1


@pytest.mark.parametrize('where',[WORKER,BOT_CHAT])
@pytest.mark.parametrize('how',['_chat_muted','_desktop_watched','_conduit_watched'])
def test_it_stays_quiet_where_the_user_is_or_wants_none(runtime,on,home,hermes,pushes,monkeypatch,where,how):
    monkeypatch.setattr(sys.modules[work.__package__],how,lambda chat,*a:chat==where)
    assign(on,hermes)
    assert routes.notify_owner(on,BOT_CHAT,'result-1','W1')=='quiet' and not pushes


def test_a_reply_in_a_workstream_is_named_by_its_work(runtime,on,home,hermes,pushes):
    assign(on,hermes)
    assert routes.notify_reply(on,on.get('W1'),time.time())=='accepted'
    event,=pushes
    assert event['session_id']==WORKER and event['session_title']=='Runtime task' and event['body']=='Replied to you.'
