"""A saved worker report whose Bot Chat notification was refused (#2081)."""
import importlib.util
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from test_assignment_runtime import (runtime, on, bots, hermes, plugin, assign, end, work, launch, snapshot, rt,
                                     BOT_CHAT, WORKER)  # noqa: F401


REAL_WAKE = work.work_broker.Broker.wake
REPORT = 'Synthetic report: inspected sample A.'


@pytest.fixture
def home(tmp_path, request):
    return (tmp_path / 'profiles' if getattr(request, 'param', '') == 'named' else tmp_path) / 'hermes'


def row(on):
    return work._app_row(on, on.get('W1'))


def deny(*args):
    raise work.work_broker.BrokerError('denied', code=4001, reason='permission_denied')


@pytest.fixture
def refused(runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, 'wake', REAL_WAKE)
    hermes.refuse['prompt.submit'] = {'code': 4001, 'message': 'denied', 'data': {'reason': 'permission_denied'}}
    work._queue_wake(on.home, BOT_CHAT, 'Unrelated W1: approve the synthetic change', kind='answer')
    end(runtime, REPORT, None)
    assert 'Unrelated' in hermes.named('prompt.submit')[0][1]['text']
    hermes.calls.clear()
    hermes.refuse.clear()
    card = row(on)
    assert 'retry_notification' in card['actions']
    return {'notification_id': card['notification']['id']}


def retry(on, body):
    return work.app_act(on.home, 'W1', 'retry_notification', body)


@pytest.mark.parametrize('home', ['named'], indirect=True)
def test_named_profile_reopens_only_its_chat(refused, on, hermes):
    assert row(on)['link'] == work._link('W1', WORKER, 'hermes')
    hermes._sessions.pop('rt-' + BOT_CHAT)
    assert retry(on, refused)['ok']
    resume, submit = hermes.calls
    assert resume[1]['profile'] == 'hermes' and resume[1]['session_id'] == BOT_CHAT
    assert submit[1]['session_id'] == 'rt-' + BOT_CHAT


def test_restored_only_notifies_once(refused, on, hermes):
    before = on.get('W1')
    assert not retry(on, {})['ok']
    assert not retry(on, {'notification_id': 'unknown'})['ok']
    answer = retry(on, refused)
    assert answer['ok'] and 'notification' not in answer['work']
    assert 'report_delivery_unconfirmed' not in row(on)
    assert not retry(on, refused)['ok']
    assert on.get('W1') == before
    (_, params, _), = hermes.calls
    assert params['session_id'] == 'rt-' + BOT_CHAT and params['display_kind'] == 'hidden'
    assert 'work_read' in params['text'] and 'W1' in params['text']
    assert 'Unrelated' not in params['text'] and REPORT not in params['text']


@pytest.mark.parametrize('change', ['chat', 'turn', 'report', 'coordinator', 'off', 'closed', 'profile'])
def test_stale_retry_fails_closed(refused, on, hermes, monkeypatch, change):
    if change == 'chat':
        monkeypatch.setattr(work, '_bot_chat_of', lambda *_: 'another')
    elif change == 'off':
        on.set_policy('off')
    elif change == 'coordinator':
        with on._db() as con:
            con.execute("UPDATE work SET coordinator='another' WHERE ref='W1'")
    else:
        fields = {'turn': {'turn_at': on.get('W1').turn_at + 1}, 'report': {'last_result': 'later'},
                  'closed': {'closed_at': 1},
                  'profile': {'executor': {'bot': 'another'}}}
        on.update('W1', **fields[change])
    assert not retry(on, refused)['ok']
    assert not hermes.calls


@pytest.mark.parametrize('field,value', [('id', 'replacement'), ('attempt', 42), ('intent', 'changed')])
def test_replaced_assignment_does_not_inherit_a_refusal(refused, on, hermes, field, value):
    with on._db() as con:
        a = work.work_runtime.get(con, 'W1')
        a[field] = value
        work.work_runtime.save(con, a, 'blocked', 'needs-reconciliation')
    assert 'notification' not in row(on)
    assert not retry(on, refused)['ok'] and not hermes.calls


def test_panel_and_bot_context(refused, on):
    panel = work.app_list(on.home)
    assert panel['counts']['needs_you'] == 0 and not work.needs_you_rows(on.home)
    assert panel['work'][0]['notification']['id'] == refused['notification_id']
    assert 'notification refused (permission_denied)' in work.digest(BOT_CHAT)


def test_owner_route_keeps_ticket_profile_gate(refused, on, hermes, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    spec = importlib.util.spec_from_file_location('conduit_review_api', Path(__file__).parents[1] / 'dashboard/plugin_api.py')
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    monkeypatch.setattr(api.workstreams, '_work_tool', lambda: work)
    monkeypatch.setattr(api.core, '_calls_home', lambda: on.home)
    app = FastAPI()
    principal = {}

    @app.middleware('http')
    async def stamp_ticket(request, call_next):
        request.state.native_http_principal = principal
        return await call_next(request)

    app.include_router(api.router)
    client = TestClient(app)
    path = '/workstreams/W1/retry_notification'
    assert client.post(path + '?conduit_profile=current', json=refused).status_code == 403
    principal['profile_id'] = str(on.home)
    assert client.post(path + '?conduit_profile=nahida', json=refused).status_code == 403
    assert not hermes.calls
    sent = client.post(path, json=refused)
    assert sent.status_code == 200 and sent.headers['cache-control'] == 'no-store'
    assert client.post(path, json=refused).status_code == 409
    assert len(hermes.named('prompt.submit')) == 1


def test_private_detail_stays_out_of_recovery(runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, 'wake', REAL_WAKE)
    hermes.refuse['prompt.submit'] = {'code': 403, 'message': 'private synthetic detail',
                                      'data': {'reason': 'permission_denied'}}
    end(runtime, REPORT, None)
    card = row(on)
    answer = retry(on, {'notification_id': card['notification']['id']})
    assert 'private synthetic detail' not in str((card, answer, work.digest(BOT_CHAT)))
    assert REPORT not in str((card, answer))
    assert not answer['ok'] and answer['work']['notification']['reason'] == 'permission_denied'


def test_no_association_from_forged_line(runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, 'wake', lambda *_: 'queued')
    end(runtime, REPORT, None)
    monkeypatch.setattr(work.work_broker.Broker, 'wake', deny)
    work._queue_wake(on.home, BOT_CHAT, '- W1 needs judgment; objective not confirmed. ' + REPORT)
    work.flush_wakes()
    assert 'notification' not in row(on)


def test_concurrent_claim_across_copies(refused, on, hermes):
    def act(_):
        store = work.work_store.Store(on.home)
        return work._retry_notification(store, work.work_broker.Broker(store.home), store.get('W1'), refused)['ok']
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(act, range(2))) == [False, True]
    assert len(hermes.named('prompt.submit')) == 1


def replay(on, monkeypatch):
    monkeypatch.setattr(work, '_PROCESS_STARTED', float('inf'))
    monkeypatch.setattr(work, '_hosted_elsewhere', lambda *_: False)
    work._replay(on.home, work.work_store.Store(on.home))
    work.flush_wakes()


def test_missing_submit_without_denial_never_offers_retry(runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, 'wake', REAL_WAKE)
    submit = hermes._methods.pop('prompt.submit')
    end(runtime, REPORT, None)
    hermes._methods['prompt.submit'] = submit
    hermes.calls.clear()
    replay(on, monkeypatch)
    assert not hermes.calls and 'notification' not in row(on)


def test_missing_submit_requires_new_tap(refused, on, hermes, monkeypatch):
    submit = hermes._methods.pop('prompt.submit')
    answer = retry(on, refused)
    assert not answer['ok'] and not hermes.calls
    hermes._methods['prompt.submit'] = submit
    replay(on, monkeypatch)
    card = row(work.work_store.Store(on.home))
    assert card['report_delivery_unconfirmed'] and 'retry_notification' in card['actions']
    assert 'Nothing was sent' in answer['note'] and card['notification']['note'] == answer['note']
    fresh = card['notification']['id']
    assert fresh != refused['notification_id'] and fresh == answer['work']['notification']['id']
    assert 'id' not in work._read(on.home, on.get('W1'), False)['notification']
    assert not retry(on, refused)['ok'] and not hermes.calls
    assert retry(on, {'notification_id': fresh})['ok']
    assert len(hermes.named('prompt.submit')) == 1


def test_busy_retry_requires_new_tap(refused, on, hermes, monkeypatch):
    hermes.refuse['prompt.submit'] = {'code': 4090, 'message': 'busy', 'data': {'reason': work.work_broker.OWNER_BUSY}}
    answer = retry(on, refused)
    assert not answer['ok']
    fresh = answer['work']['notification']
    assert fresh['id'] != refused['notification_id']
    assert answer['work']['report_delivery_unconfirmed']
    assert 'busy' in answer['note'].lower() and fresh['note'] == answer['note']
    assert 'busy' in work.digest(BOT_CHAT).lower()
    assert work._read(on.home, on.get('W1'), False)['notification']['note'] == fresh['note']
    hermes.refuse.clear()
    replay(on, monkeypatch)
    assert not retry(on, refused)['ok'] and len(hermes.named('prompt.submit')) == 1
    assert retry(on, {'notification_id': fresh['id']})['ok']
    assert len(hermes.named('prompt.submit')) == 2


def test_refused_again_needs_a_fresh_tap(refused, on, hermes):
    hermes.refuse['prompt.submit'] = {'code': 4001, 'message': 'denied', 'data': {'reason': 'permission_denied'}}
    answer = retry(on, refused)
    assert not answer['ok']
    fresh = answer['work']['notification']['id']
    hermes.refuse.clear()
    assert not retry(on, refused)['ok']
    assert retry(on, {'notification_id': fresh})['ok']
    assert len(hermes.named('prompt.submit')) == 2


@pytest.mark.parametrize('failure', ['timeout', 'crash', 'unconfirmed', 'no_status', 'busy_timeout',
                                     'method_error', 'method_status'])
def test_no_retry_after_ambiguous_delivery_or_restart(refused, on, hermes, monkeypatch, failure):
    def lost(params):
        if failure == 'method_status':
            return {'status': 'submit_unavailable'}
        if failure == 'method_error':
            raise work.work_broker.BrokerError('unknown method prompt.submit', code=-32601)
        if failure == 'busy_timeout':
            raise work.work_broker.BrokerError('busy', timed_out=True, reason=work.work_broker.OWNER_BUSY)
        if failure == 'crash':
            raise SystemExit
        if failure == 'no_status':
            return {}
        raise work.work_broker.BrokerError('unknown', timed_out=failure == 'timeout',
                                           reason=work.work_broker.OWNER_UNCONFIRMED)
    monkeypatch.setattr(hermes, 'prompt_submit', lost)
    if failure == 'crash':
        with pytest.raises(SystemExit):
            retry(on, refused)
    else:
        assert not retry(on, refused)['ok']
    monkeypatch.setattr(work, '_PROCESS_STARTED', float('inf'))
    monkeypatch.setattr(work, '_hosted_elsewhere', lambda *_: False)
    store = work.work_store.Store(on.home)
    work._replay(on.home, store)
    work.flush_wakes()
    assert row(store)['report_delivery_unconfirmed']
    assert 'notification' not in row(store) and not retry(store, refused)['ok']
    assert len(hermes.named('prompt.submit')) == 1


@pytest.mark.parametrize('change', ['profile', 'session', 'turn', 'bot_chat', 'assignment', 'new_notice', 'disabled'])
def test_changed_while_reopening_never_submits(refused, on, hermes, monkeypatch, change):
    hermes._sessions.pop('rt-' + BOT_CHAT)
    resume = hermes.session_resume
    def changed(params):
        answer = resume(params)
        if change == 'profile':
            answer['info']['profile_name'] = 'other'
        elif change == 'session':
            answer['stored_session_id'] = 'other'
        elif change == 'bot_chat':
            monkeypatch.setattr(work, '_bot_chat_of', lambda *_: 'other')
        elif change == 'disabled':
            monkeypatch.setattr(work.work_runtime, 'enabled', lambda *_: False)
        elif change == 'new_notice':
            on.outbox_done(on.outbox_add('W1', 'line', BOT_CHAT, 'New notice'), 'refused')
        elif change == 'assignment':
            with on._db() as con:
                a = work.work_runtime.get(con, 'W1')
                a['id'] = 'replacement'
                work.work_runtime.save(con, a, 'blocked', 'needs-reconciliation')
        else:
            on.update('W1', turn_at=on.get('W1').turn_at + 1)
        return answer
    monkeypatch.setattr(hermes, 'session_resume', changed)
    assert not retry(on, refused)['ok']
    assert not hermes.named('prompt.submit')


def test_owner_busy_keeps_a_replayable_line(runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    def busy(*_):
        raise work.work_broker.BrokerError('busy', reason=work.work_broker.OWNER_BUSY)
    monkeypatch.setattr(work.work_broker.Broker, 'wake', busy)
    monkeypatch.setattr(work, 'WAKE_OWNER_BUSY_RETRY_S', 60)
    work._queue_wake(on.home, BOT_CHAT, 'Synthetic question', kind='ask', ref='A1')
    end(runtime, REPORT, None)
    assert 'notification' not in row(on)
    assert sorted(r['kind'] for r in on.outbox_pending()) == ['line', 'line_ask']
    monkeypatch.setattr(work.work_broker.Broker, 'wake', deny)
    work.flush_wakes()
    assert on.outbox_rows('A1', 'line_ask')[0]['outcome'] == 'refused'
    assert row(on)['notification']['state'] == 'refused'


@pytest.mark.parametrize('status', ['permission_denied', 'queued'])
def test_retry_settlement_retries_only_the_write(refused, on, hermes, monkeypatch, status):
    done = work.work_store.Store.outbox_done
    writes = []
    def flaky(store, item, outcome):
        writes.append((item, outcome))
        if len(writes) == 1:
            raise OSError('synthetic transient write failure')
        done(store, item, outcome)
    monkeypatch.setattr(work.work_store.Store, 'outbox_done', flaky)
    monkeypatch.setattr(hermes, 'prompt_submit', lambda _: {'status': status})
    answer = retry(on, refused)
    assert len(writes) == 2 and writes[0] == writes[1]
    assert not retry(on, refused)['ok'] and len(hermes.named('prompt.submit')) == 1
    if status == 'permission_denied':
        assert not answer['ok'] and 'retry_notification' in row(on)['actions']
    else:
        assert answer['ok'] and 'report_delivery_unconfirmed' not in row(on)


def test_busy_then_refused_report(runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    monkeypatch.setattr(work, '_coordinator_busy', lambda *_: True)
    monkeypatch.setattr(work, 'WAKE_BUSY_RETRY_S', 60)
    end(runtime, REPORT, None)
    assert 'notification' not in row(on)
    monkeypatch.setattr(work, '_coordinator_busy', lambda *_: False)
    monkeypatch.setattr(work.work_broker.Broker, 'wake', deny)
    work.flush_wakes()
    card = row(on)
    assert (card['status'], card['assignment_state']) == ('waiting', 'blocked')
    assert not card['result'] and card['report_delivery_unconfirmed']
    assert REPORT not in str(card['notification'])
    assert card['notification']['state'] == 'refused'
    assert card['notification']['reason'] == 'permission_denied'
    assert card['link'] == work._link('W1', WORKER, 'default')
    for view in (work._list(on, {})['work'][0], work._read(on.home, on.get('W1'), False)):
        assert view['notification']['reason'] == 'permission_denied'
        assert 'id' not in view['notification']
        assert view['result'] == REPORT and view['link'] == card['link']


@pytest.mark.parametrize('error', [work.work_broker.BrokerError('permission_denied', code=4001, timed_out=True),
                                   work.work_broker.BrokerError('timeout', reason='permission_denied', timed_out=True),
                                   RuntimeError('permission_denied')])
def test_uncertain_is_not_refusal(runtime, on, hermes, monkeypatch, error):
    assign(on, hermes)
    def fail(*args):
        raise error
    monkeypatch.setattr(work.work_broker.Broker, 'wake', fail)
    end(runtime, REPORT, None)
    assert 'notification' not in row(on)
    assert row(on)['report_delivery_unconfirmed'] and not row(on)['result']
    assert 'retry_notification' not in row(on)['actions']
    assert on.outbox_rows('W1', 'line')[0]['outcome'] == 'refused'


def test_multiple_lines_are_distinct_and_not_authority(refused, on, hermes):
    line, = on.outbox_rows('W1', 'line')
    prefix = line['id'].rsplit('-', 1)[0] + '-'
    work._queue_wake(on.home, BOT_CHAT, REPORT, ref='W1', report=prefix)
    work.flush_wakes()
    assert len({r['id'] for r in on.outbox_rows('W1', 'line')}) == 2
    assert 'notification' not in row(on) and 'report_delivery_unconfirmed' not in row(on)
    assert not retry(on, refused)['ok']


@pytest.mark.parametrize('later', ['', 'queued', 'refused', 'expired', 'unknown', 'permission_denied'])
def test_later_notice_supersedes_even_a_confirmed_denial(refused, on, hermes, later):
    item = on.outbox_add('W1', 'line', BOT_CHAT, 'Later notice')
    on.outbox_done(item, later)
    card = row(on)
    assert bool(card.get('report_delivery_unconfirmed')) == (later in ('refused', 'expired', 'unknown', 'permission_denied'))
    assert 'retry_notification' not in card['actions'] and 'notification' not in card
    assert not retry(on, refused)['ok'] and not hermes.calls


def test_compaction_preserves_hint_not_stale_action(refused, on, hermes, monkeypatch):
    from test_semantic_routes import routes
    monkeypatch.setattr(work.work_intent, 'chain', lambda home, sid: [sid, WORKER])
    assert routes.compact(on, on.get('W1'), 'condensed')
    assert row(on)['report_delivery_unconfirmed'] and 'notification' not in row(on)
    assert not retry(on, refused)['ok'] and not hermes.calls


def test_report_while_running_and_later_denied_escalation_are_not_retryable(runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    launch(runtime, 'proc_0123456789ab', 61)
    monkeypatch.setattr(work.work_broker.Broker, 'wake', deny)
    end(runtime, REPORT, None)
    assert row(on)['status'] == 'running' and 'notification' not in row(on)
    rt.escalate(on, snapshot(on), 'assignment deadline reached')
    work.flush_wakes()
    assert row(on)['report_delivery_unconfirmed'] and 'notification' not in row(on)


@pytest.mark.parametrize('reason', ['', work.work_broker.OWNER_UNCONFIRMED])
def test_error_message_is_not_confirmation(runtime, on, hermes, monkeypatch, reason):
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, 'wake', REAL_WAKE)
    hermes.refuse['prompt.submit'] = {'code': 4001, 'message': 'permission_denied', 'data': {'reason': reason}}
    end(runtime, REPORT, None)
    assert row(on)['report_delivery_unconfirmed'] and 'notification' not in row(on)


def test_upstream_hint_is_not_permission(runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, 'wake', lambda *_: 'refused')
    end(runtime, REPORT, None)
    line, = on.outbox_rows('W1', 'line')
    card = row(on)
    assert card['report_delivery_unconfirmed'] and not card['result']
    assert card['link'] == work._link('W1', WORKER, 'default')
    assert 'notification' not in card and 'retry_notification' not in card['actions']
    hermes.calls.clear()
    assert not retry(on, {'notification_id': work.work_runtime.token(line['id'])})['ok']
    assert not hermes.calls


def test_access_restored_the_next_day(refused, on, hermes):
    # The report is what must be current, not the hour: whoever fixes access in the morning still has the button.
    with on._db() as db:
        db.execute("UPDATE outbox SET created_at=created_at-? WHERE kind='line'", (4 * work.REPLAY_MAX_S,))
    assert 'retry_notification' in row(on)['actions'] and retry(on, refused)['ok']


def test_a_reopen_that_times_out_sent_nothing(refused, on, hermes, monkeypatch):
    hermes._sessions.pop('rt-' + BOT_CHAT)
    resume = hermes.session_resume

    def slow(_):
        raise work.work_broker.BrokerError('gave up waiting', timed_out=True)
    monkeypatch.setattr(hermes, 'session_resume', slow)
    answer = retry(on, refused)
    assert not answer['ok'] and 'Nothing was sent' in answer['note'] and not hermes.named('prompt.submit')
    assert answer['work']['report_delivery_unconfirmed']
    monkeypatch.setattr(hermes, 'session_resume', resume)
    assert not retry(on, refused)['ok']
    assert retry(on, {'notification_id': answer['work']['notification']['id']})['ok']
    assert len(hermes.named('prompt.submit')) == 1


@pytest.mark.parametrize('path', ['status', 'exception'])
def test_an_ask_in_the_same_update_fails_as_before(runtime, on, hermes, monkeypatch, path):
    assign(on, hermes)
    failed = []
    monkeypatch.setattr(work, '_asks_unreached', lambda home, store, ids, why: failed.extend(ids))
    work._queue_wake(on.home, BOT_CHAT, 'Synthetic ask', kind='ask', ref='A1')
    ask, = [r['id'] for r in on.outbox_pending() if r['ref'] == 'A1']
    monkeypatch.setattr(work.work_broker.Broker, 'wake', deny if path == 'exception' else lambda *_: 'permission_denied')
    end(runtime, REPORT, None)
    assert ask in failed and on.outbox_rows('A1', 'line_ask')[0]['outcome'] == 'refused'
    assert 'retry_notification' in row(on)['actions']


# Ordinary updates go out as they did: only a denied report's own line is kept differently.

@pytest.fixture
def updates(runtime, on, hermes, monkeypatch):
    """Updates as sent, the first ending as the test says."""
    assign(on, hermes)
    sent = []

    def first(ends):
        def wake(_, chat, text):
            sent.append(text)
            return ends() if len(sent) == 1 else 'queued'
        monkeypatch.setattr(work.work_broker.Broker, 'wake', wake)
        return sent
    return first


def test_a_crash_while_sending_loses_neither_report_nor_ask(updates, runtime, on, monkeypatch):
    def crash():
        raise SystemExit
    sent = updates(crash)
    work._queue_wake(on.home, BOT_CHAT, 'Synthetic ask', kind='ask', ref='A1')
    with pytest.raises(SystemExit):
        end(runtime, REPORT, None)
    replay(on, monkeypatch)
    assert len(sent) == 2 and REPORT in sent[1] and 'Synthetic ask' in sent[1]


def test_a_report_refused_as_hermes_stops_goes_out_after_the_restart(updates, runtime, on, monkeypatch):
    def stopping():
        monkeypatch.setattr(work, '_is_shutting_down', lambda: True)
        raise work.work_broker.BrokerError('draining', code=5030, reason='runtime_draining')
    sent = updates(stopping)
    end(runtime, REPORT, None)
    monkeypatch.setattr(work, '_is_shutting_down', lambda: False)
    replay(on, monkeypatch)
    assert len(sent) == 2 and REPORT in sent[1]


def test_a_report_goes_out_though_its_row_cannot_be_kept(updates, runtime, on, monkeypatch):
    sent = updates(lambda: 'queued')
    add = work.work_store.Store.outbox_add

    def broken(store, ref, kind, *args, **kwargs):
        if ref == 'W1' and kind == 'line':
            raise OSError('synthetic write failure')
        return add(store, ref, kind, *args, **kwargs)
    monkeypatch.setattr(work.work_store.Store, 'outbox_add', broken)
    end(runtime, REPORT, None)
    assert len(sent) == 1 and REPORT in sent[0] and 'notification' not in row(on)


def test_the_notice_is_never_the_users_request(refused, on, hermes):
    # A quick turn that runs out of steps hands the user's ask to a new workstream. This turn has none.
    assert retry(on, refused)['ok']
    (_, params, _), = hermes.named('prompt.submit')
    work.note_turn_ask(BOT_CHAT, 'user', 'Synthetic question')
    work.note_turn_ask(BOT_CHAT, 'retry', params['text'])
    assert (BOT_CHAT, 'user') in work._asks and (BOT_CHAT, 'retry') not in work._asks


@pytest.mark.parametrize('kept', [{'uncertain': True}, {'jobs': {'proc_0123456789ab': {'seen': True}}}, {'lost': 1}])
def test_what_is_learned_of_its_jobs_keeps_the_offer(refused, on, hermes, kept):
    with on._db() as con:
        a = work.work_runtime.get(con, 'W1')
        a.update(kept)
        work.work_runtime.put(con, a)
    assert retry(on, refused)['ok'] and len(hermes.named('prompt.submit')) == 1


def test_a_denied_report_with_a_missing_job_receipt_is_offered(runtime, on, hermes, monkeypatch):
    assign(on, hermes)
    monkeypatch.setattr(work.work_broker.Broker, 'wake', deny)
    monkeypatch.setattr(work.work_runtime, 'inspect_job', lambda *_, **__: (_ for _ in ()).throw(ValueError('gone')))
    monkeypatch.setattr(work.work_runtime, 'left_behind', lambda *_: '')
    with on._db() as con:
        a = work.work_runtime.get(con, 'W1')
        a['jobs']['proc_0123456789ab'] = {'seen': False}
        work.work_runtime.put(con, a)
    monkeypatch.setattr(work.work_runtime, 'withdrawn', lambda *_: False)
    end(runtime, REPORT, None)
    with on._db(write=False) as con:
        assert work.work_runtime.last_reason(con, 'W1') == 'job-receipt-missing'
    assert 'retry_notification' in row(on)['actions']


def test_an_unreadable_host_default_never_errors(refused, on, hermes, monkeypatch):
    def policy(store, raise_unreadable=False):
        if raise_unreadable:
            raise work.work_store.HostDefaultUnreadable('synthetic')
        return 'strict'
    monkeypatch.setattr(work.work_store.Store, 'policy', policy)
    work._policy_cache.clear()
    assert retry(on, refused)['ok'] and len(hermes.named('prompt.submit')) == 1


def test_turned_off_while_reopening_shows_no_action(refused, on, hermes, monkeypatch):
    hermes._sessions.pop('rt-' + BOT_CHAT)
    resume = hermes.session_resume

    def off(params):
        on.set_policy('off')
        work._policy_cache.clear()
        return resume(params)
    monkeypatch.setattr(hermes, 'session_resume', off)
    answer = retry(on, refused)
    assert not answer['ok'] and answer['work']['actions'] == [] and not hermes.named('prompt.submit')
