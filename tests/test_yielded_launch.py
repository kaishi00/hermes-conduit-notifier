"""Hermes adopts a foreground process when a message comes in (notifier #2069)."""
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest
from test_assignment_runtime import (runtime, home, on, bots, hermes, work, rt, assign, admit,
                                     end, snapshot, WORKER, BOT_CHAT)

JOB = 'proc_69101bbe65e9'


def yield_job(runtime, *, result=None, registry=None, omit=None):
    work.step_started(WORKER, 'terminal', {'command': 'test'}, tool_call_id='fg')
    job = SimpleNamespace(id=JOB, parent_session_id=WORKER, pid=12345, session_key='route',
                          owner_task_id='owner', started_at=time.time(), notify_on_complete=True,
                          detached=False, exited=False, exit_code=None)
    runtime.jobs[JOB] = job
    data = dict(status='yielded_to_background', session_id=JOB, pid=job.pid, output='partial',
                error=None, exit_code=None, notify_on_complete=True)
    data.update(result or {})
    data.pop(omit, None)
    vars(job).update(registry or {})
    work.step_ended(WORKER, 'terminal', tool_call_id='fg', status='ok', result=json.dumps(data))
    return job, data


def test_yielded_result_once(runtime, on, hermes):
    assign(on, hermes)
    job, _ = yield_job(runtime)
    admit(runtime, job)
    end(runtime, 'Both inputs checked.', 'completed')
    assert snapshot(on)['state'] == 'completed'
    note, = runtime.messages[BOT_CHAT]
    assert 'Both inputs checked.' in note['content']
    with on._db() as con:
        con.execute("UPDATE outbox SET outcome='' WHERE id LIKE 'result-%'")
    rt.recover(on)
    work.flush_wakes()
    assert len(runtime.messages[BOT_CHAT]) == 1


def test_yielded_wait_then_retained_result(runtime, home, on, hermes):
    assign(on, hermes)
    job, data = yield_job(runtime)
    assert work._process_receipts[str(home), 'W1'][1:3] == (JOB, True)
    end(runtime)
    a = snapshot(on)
    assert a['state'] == 'waiting'
    assert not runtime.messages[BOT_CHAT]
    key = json.dumps(['completion', JOB, job.started_at], separators=(',', ':'))
    meta = dict(owner=WORKER, target=WORKER, identity=key, route='route',
                resumes_parent=True, display_kind='process_complete')
    with sqlite3.connect(runtime.db) as db:
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,role,content,tool_name,tool_call_id,display_kind,timestamp,active DEFAULT 1)')
        db.execute("INSERT INTO messages(session_id,role,content,tool_name,tool_call_id,timestamp) VALUES (?,'tool',?,'terminal','fg',?)",
                   (WORKER, json.dumps(data), time.time()))
        db.execute('INSERT INTO session_admissions VALUES (NULL,?,?,?,?,?,?)',
                   (WORKER, 'automation:route', key, 'terminal', 'completed', json.dumps(dict(text='Done', local_automation_v1=meta))))
        db.execute("INSERT INTO messages(session_id,role,content,display_kind,timestamp) VALUES (?,'user','Done','process_complete',?)",
                   (WORKER, time.time()))
    job.pid, job.exited, job.exit_code, job.completion_reason = None, True, 0, 'exited'
    assert rt.inspect_job(home, a, JOB, a['jobs'][JOB], finishing=True)[1] == 'delivered'
    for altered in [dict(data, pid=99), dict(data, status='unrelated', exit_code=0)]:
        with sqlite3.connect(runtime.db) as db:
            db.execute("UPDATE messages SET content=? WHERE role='tool'", (json.dumps(altered),))
        with pytest.raises(ValueError):
            rt.inspect_job(home, a, JOB, a['jobs'][JOB], finishing=True)


@pytest.mark.parametrize('bad', [
    dict(omit='session_id'), dict(result=dict(session_id='proc_6910')), dict(result=dict(session_id='proc_1234567890ab')),
    dict(result=dict(status='running')), dict(omit='exit_code'), dict(omit='error'), dict(result=dict(error='failure')),
    dict(result=dict(exit_code=1)), dict(result=dict(exit_code=0)), dict(result=dict(notify_on_complete=False)),
    dict(result=dict(pid=12345.0)), dict(registry=dict(pid=999)), dict(registry=dict(detached=True)),
    dict(registry=dict(parent_session_id='other')), dict(registry=dict(notify_on_complete=False)),
    dict(registry=dict(session_key='')), dict(registry=dict(owner_task_id='')),
])
def test_unverified_yield(runtime, home, on, hermes, bad):
    assign(on, hermes)
    yield_job(runtime, **bad)
    a = snapshot(on)
    assert a['uncertain'] and not a['jobs']
    assert not work._process_receipts[str(home), 'W1'][1]


@pytest.mark.parametrize('case', [
    'running', 'failed', 'missing', 'wrong owner', 'changed pid',
    'failed but notified', 'foreign route', 'malformed identities',
])
def test_yield_is_not_completion(runtime, on, hermes, monkeypatch, case):
    monkeypatch.setattr(work.work_broker.Broker, 'wake', lambda *args: 'queued')
    assign(on, hermes)
    job, _ = yield_job(runtime)
    assert JOB in snapshot(on)['jobs']
    if case == 'failed':
        job.exited, job.exit_code = True, 1
    if case == 'missing':
        job.exited, job.exit_code = True, 0
    if case not in ('running', 'failed', 'missing'):
        admit(runtime, job)
        if case == 'wrong owner':
            job.parent_session_id = 'other'
        elif case == 'changed pid':
            job.pid += 1
        elif case == 'failed but notified':
            job.exit_code = 1
        elif case == 'foreign route':
            with sqlite3.connect(runtime.db) as db:
                db.execute("UPDATE session_admissions SET principal_id='automation:other'")
        elif case == 'malformed identities':
            with sqlite3.connect(runtime.db) as db:
                db.execute("UPDATE session_admissions SET payload_json=json_set(payload_json,'$.local_automation_v1.identities',request_id)")
    end(runtime, 'Should not go straight through.', 'completed')
    assert snapshot(on)['state'] == 'blocked'
    assert not runtime.messages[BOT_CHAT]

@pytest.mark.parametrize('other', [None, dict(session_id='proc_1234567890ab'), dict(pid=101)])
def test_yielded_owner_wait(runtime, on, hermes, monkeypatch, other):
    # A real process_manage wait consumes the notice. The result may omit the
    # handle and PID, but a different job can run the same command.
    monkeypatch.setattr(work.work_broker.Broker, 'wake', lambda *args: 'queued')
    assign(on, hermes)
    job, _ = yield_job(runtime)
    job.exited, job.exit_code, job.command = True, 0, 'test'
    monkeypatch.setattr(rt.registry(), 'is_completion_consumed', lambda name: name == JOB)
    result = dict(status='exited', command='test', exit_code=0, **(other or {}))
    with sqlite3.connect(runtime.db) as db:
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,role,content,tool_name,timestamp,active DEFAULT 1)')
        db.execute("INSERT INTO messages(session_id,role,content,tool_name,timestamp) VALUES (?,'tool',?,'process_manage',?)",
                   (WORKER, json.dumps(result), time.time()))
    end(runtime, 'Both inputs checked.', 'completed')
    assert snapshot(on)['state'] == ('blocked' if other else 'completed')
    assert len(runtime.messages[BOT_CHAT]) == (0 if other else 1)
