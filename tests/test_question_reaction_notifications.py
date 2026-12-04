"""Question reactions keep their chat wake, with conditional notification guidance."""
import sqlite3
import time

import pytest

from test_work import OTHER_CHAT, home, hermes, on, work, batched

CASES = [
    pytest.param('dismiss', {}, 'dismissed', '', '', id='dismissal'),
    pytest.param('approve', {}, 'approved', '', '', id='approval'),
    pytest.param('decline', {}, 'declined', '', '', id='decline'),
    pytest.param('answer', {'choice': 'Later'}, 'answered', 'Later', 'choices', id='choice'),
    pytest.param('answer', {'choice': 'After lunch'}, 'answered', 'After lunch', 'clarify', id='written-answer'),
]


@pytest.fixture
def reaction_chat(home, hermes):
    # On real Hermes, an unseeded fixture chat is correctly considered deleted
    # and its open proposals withdrawn. Seed a real disposable catalog row:
    # never disable the production deleted-chat guard to test card reactions.
    from conduit_push import hermes_store
    try:
        store = hermes_store.open_store(home)
    except ModuleNotFoundError as error:
        if error.name != 'hermes_state':
            raise
        # Standalone CI has no Hermes session catalog. The stock unknown-catalog
        # contract retains questions; do not invent a catalog or disable its guard.
        assert not work.work_coord._chat_gone(home, OTHER_CHAT)
        return
    try:
        store.get_session(OTHER_CHAT)
    finally:
        store.close()
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('INSERT INTO sessions (id, source, started_at) VALUES (?, ?, ?)',
                   (OTHER_CHAT, 'desktop', time.time()))
    assert not work.work_coord._chat_gone(home, OTHER_CHAT)


@pytest.mark.parametrize('action,body,status,answer,kind', CASES)
def test_reaction_wake_preserves_acknowledgement_and_adds_conditional_progress_rule(
        on, hermes, home, reaction_chat, monkeypatch, action, body, status, answer, kind):
    monkeypatch.setattr(work, 'WAKE_BATCH_S', 3600.0)
    item = on.proposal_add('', 'When should the synthetic check run?', chat=OTHER_CHAT,
                           choices=['Soon', 'Later'] if kind == 'choices' else None,
                           source='clarify' if kind == 'clarify' else '')
    result = work.app_act(home, item, action, body)
    assert result == {'ok': True, 'id': item, 'status': status, **({'answer': answer} if answer else {})}
    if action == 'dismiss':
        # Official 0.220.3 intentionally wakes no chat for a dismissal.
        assert batched() == []
        assert on.outbox_rows('', 'wake') == []
        assert on.proposal(item)['status'] == status
        assert work.work_coord.question_card(on.proposal(item))['actions'] == []
        return
    [line] = batched()  # cancel the timer, then execute the real batching producer below
    work._send_wake(home, OTHER_CHAT)
    [wake] = on.outbox_rows('', 'wake')
    text = wake['text']
    assert line in text
    assert 'Then tell them in a line what you did' in text
    assert wake['target'] == OTHER_CHAT
    assert on.proposal(item)['status'] == status
    assert work.work_coord.question_card(on.proposal(item))['actions'] == []
    # New contract: preserve all of the above; change only notification intent.
    assert 'conduit_notify' in text and 'progress_only=true' in text
    assert 'routine acknowledgement' in text
    assert 'work will continue' in text
    assert 'last tool action' in text
    assert 'completed or substantive' in text
    assert 'new question' in text and 'approval request' in text and 'user-action blocker' in text
    assert 'uncertain' in text
