"""No provider requests. Exercise the watch, real ledger, and coordinator outbox."""
import importlib
import json
import pytest

from test_work import home, on, hermes, batched, work, start  # noqa: F401
from test_work_watch import Helper, two, told, watch  # noqa: F401

decision = importlib.import_module(work.__package__ + '.work_decision')


def setup_pair(on, home, mode='jev-go-no-overage', kind='found', prior='assumes'):
    two(on)
    if mode:
        (home / 'config.yaml').write_text('plugins:\n  entries:\n    conduit_push:\n      settings:\n'
                                         f'        work_watch_route: {mode}\n')
    on.event_add('W2', prior, 'worker', 'private GET /private/endpoint old')
    on.set_meta('watch_at', str(on.events('W2')[-1]['id']))
    on.event_add('W1', kind, 'worker', 'private GET /private/endpoint new')


@pytest.fixture
def go(monkeypatch):
    calls = []
    monkeypatch.setattr(decision, '_key', lambda home: 'fake')

    def request(key, url, body=None):
        calls.append((url, body))
        if body is None:
            return {'usage': {k: {'status': 'ok', 'percent': 30} for k in ('rolling', 'weekly', 'monthly')}}
        return {'model': 'jev-1.16', 'answers': {'review': {'type': 'noul', 'noul': 0.96}},
                'usage': {'input_tokens': 289, 'output_tokens': 20}}
    monkeypatch.setattr(decision, '_request', request)
    return calls


@pytest.mark.parametrize('kind', ['changed', 'found'])
def test_local_first_positive_only(on, home, hermes, told, go, kind):
    setup_pair(on, home, kind=kind)
    helper = Helper()
    flag = watch.check(home, ask=helper)
    assert flag['woke'] and flag['ref'] == 'W1' and flag['with'] == ['W2']
    assert not helper.read
    line, = batched()
    assert 'endpoint new' in line and 'endpoint old' in line and 'not a finding' in line
    assert not on.outbox_rows('W2', 'send')
    assert watch.check(home, ask=helper) is None
    reads = on.ledger(kinds=('watch',))
    assert len(reads) == 1
    if kind == 'changed':
        assert not go
    else:
        assert len(go) == 2 and go[1][0] == '/inference/go/systemone/v1/systemone'
        assert go[1][1]['model'] == 'jev-1.16'
        assert all(x not in json.dumps(go) for x in ('private', 'endpoint', 'W1', 'W2', 'Billing'))
        assert json.loads(reads[0]['detail'])['tokens'] == 309


@pytest.mark.parametrize('failure', ['unset', 'local', 'no_key', 'budget', 'quota', 'timeout', 'invalid',
                                     'uncertain', 'negative', 'mixed', 'third', 'correction', 'user'])
def test_ordinary_helper_preserved(on, home, hermes, told, monkeypatch, go, failure):
    setup_pair(on, home, mode={'unset': None, 'local': 'local'}.get(failure, 'jev-go-no-overage'))
    original = decision._request

    def request(key, url, body=None):
        data = original(key, url, body)
        if body is None:
            if failure == 'quota':
                data['usage']['monthly']['status'] = 'rate-limited'
            return data
        if failure == 'timeout':
            raise TimeoutError('redacted')
        if failure == 'invalid':
            return None
        data['answers']['review']['noul'] = 0.91 if failure == 'uncertain' else 0.02
        return data
    monkeypatch.setattr(decision, '_request', request)
    if failure == 'no_key':
        monkeypatch.setattr(decision, '_key', lambda home: None)
    if failure == 'budget':
        on.set_watch_budget({'reads': 1, 'wakeups': 1})
    if failure == 'third':
        start('third', 'other project')
    if failure in ('mixed', 'correction', 'user'):
        on.event_add('W2', 'user' if failure != 'mixed' else 'found', 'user', 'correction')
    helper = Helper({'flag': True, 'between': ['W1', 'W2'], 'why': 'ordinary'})
    assert watch.check(home, ask=helper)['why'] == 'ordinary'
    assert len(helper.read) == len(batched()) == 1
    attempted = failure in ('timeout', 'invalid', 'uncertain', 'negative')
    assert len(on.ledger(kinds=('watch',))) == (2 if attempted else 1)
    assert len(go) == (2 if attempted else 1 if failure in ('quota', 'budget') else 0)

def test_shared_number_is_never_a_deterministic_dependency(on, home, hermes, told, go):
    two(on)
    (home / 'config.yaml').write_text('plugins: {entries: {conduit_push: {settings: '
                                      '{work_watch_route: jev-go-no-overage}}}}')
    on.event_add('W2', 'ended', 'worker', 'private #12345')
    on.set_meta('watch_at', str(on.events('W2')[-1]['id']))
    on.event_add('W1', 'changed', 'worker', 'W2 private #12345')
    assert watch.check(home, ask=Helper())['woke']
    assert 'unscoped' in go[1][1]['state']
    assert all(x not in json.dumps(go) for x in ('12345', 'W2', 'private'))

def test_profile_only_no_environment_fallback(tmp_path, monkeypatch):
    import sys
    import types
    calls = []

    def dotenv_values(path, *, interpolate):
        assert not interpolate
        calls.append(path)
        return {'OPENCODE_GO_API_KEY': path.read_text()}
    monkeypatch.setitem(sys.modules, 'dotenv', types.SimpleNamespace(dotenv_values=dotenv_values))
    monkeypatch.setenv('OPENCODE_GO_API_KEY', 'foreign')
    assert decision._key(tmp_path) is None
    env = tmp_path / '.env'
    env.write_text('${OPENCODE_GO_API_KEY}')
    assert decision._key(tmp_path) is None
    env.write_text('synthetic')
    assert decision._key(tmp_path) == 'synthetic'
    assert calls == [env, env]


@pytest.mark.parametrize('status', [302, 403, 429])
def test_no_redirect_or_paid_retry(monkeypatch, status):
    calls = []

    class Connection:
        def __init__(self, host, timeout):
            assert host == 'opencode.ai' and timeout == 4

        def request(self, method, path, body, headers):
            calls.append((method, path))

        def getresponse(self):
            self.status = status
            return self

        def close(self):
            pass
    monkeypatch.setattr(decision.http.client, 'HTTPSConnection', Connection)
    assert decision._request('synthetic', decision._ENDPOINT, {}) is None
    assert calls == [('POST', '/inference/go/systemone/v1/systemone')]
