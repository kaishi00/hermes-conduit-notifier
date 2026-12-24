"""The way work runs needs no file: only `off` in one turns a part of it off."""
import json

import pytest
from test_work import work,plugin,home,on,bots,hermes,start,call,_brief,BOT_CHAT,WORKER,SIDE_CHAT,_side_chat

passive=work.work_passive
PARTS=dict([('passive-v1',lambda h:passive.enabled(h)),('assignment-v1',lambda h:work.work_runtime.enabled(h)),('worker-ask-v1',lambda h:work.work_worker_ask.enabled(h))])


def test_on_with_no_file_and_off_with_one(home,tmp_path):
    home.mkdir(parents=True,exist_ok=True)
    assert all(on(home) for on in PARTS.values())
    for name,part in PARTS.items():
        flag=home/'conduit'/name;flag.parent.mkdir(exist_ok=True)
        flag.write_text(str(home));assert part(home)      # as a trial left it
        flag.write_text('/another/bot');assert part(home)  # copied along with that bot's folder
        flag.write_text('off\n');assert not part(home)
        assert name!='passive-v1' or not any(p(home) for p in PARTS.values())  # the others stand on this one
        flag.unlink();(tmp_path/'elsewhere').write_text(str(home));flag.symlink_to(tmp_path/'elsewhere');assert not part(home)
        flag.unlink()
    assert not passive.enabled(tmp_path/'gone')


def test_starting_up_makes_no_registry_for_a_bot_with_no_work(home):
    passive.loaded(home)
    assert not work.work_store.exists(home)
    work.work_store.Store(home).set_meta('x','1');passive.loaded(home)
    assert work.work_store.Store(home).meta_keys('passive_loaded:')


def test_a_new_workstream_gets_the_notes_the_users_words_and_the_screen_rule(on,hermes,home,monkeypatch):
    on.set_coordination('auto')
    assert call('work_note',{'text':'He prefers short answers'})['ok']
    monkeypatch.setattr(work,'_users_words',lambda *a:'Fix the login, please')
    monkeypatch.setattr(work,'screen_possible',lambda:True)
    assert start()['ok']
    brief=_brief(hermes)
    assert 'Original assignment' in brief and 'He prefers short answers' in brief
    assert 'Use work_ask(bot,text) only for scoped dependencies' in brief.split('\n',1)[0]  # how both apps know it
    assert brief.count('Fix the login, please')==1 and 'as they wrote it' in brief and "bot's screen" not in brief
    assert 'call work_progress with screen set to what they need to do there' in brief
    assert brief.index('as they wrote it')<brief.index('Original assignment')


def test_a_registry_from_before_questions_still_shows_its_work(on,hermes):
    on.set_coordination('auto');assert start()['ok']
    with on._db() as con:con.execute('DROP TABLE proposals')
    assert 'W1' in work.digest(BOT_CHAT)


def test_a_side_chat_can_still_pass_a_note_to_another_bot(bots,hermes):
    _side_chat(bots,hermes)
    told=call('work_tell',{'bot':'nahida','text':'The landings are on the list.'},session_id=SIDE_CHAT)
    assert told['ok'] and told['request_id']=='RQ1',told
