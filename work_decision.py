"""Optional, positive-only fast path for one pair in the dependency watch.

Never send titles, paths, values, references, user words or worker text to
System One. Only constant, low-cardinality relationship descriptions leave
the profile. A negative answer cannot suppress an ordinary dependency read.
"""
import http.client
import json
import re
from pathlib import Path

from . import session_titles

MODEL = 'jev-1.16'
_ENDPOINT = '/inference/go/systemone/v1/systemone'
_ROUTE = re.compile(r'\b(?:GET|POST|PUT|PATCH|DELETE) /[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)+\b')
_ARTIFACTS = {
    'API route': _ROUTE,
    'unscoped issue or PR number': re.compile(r'(?<!\w)#[1-9]\d{2,7}\b'),
    'pull request': re.compile(r'https://github\.com/[\w.-]+/[\w.-]+/pull/[1-9]\d*\b'),
    'source file': re.compile(r'(?<![\w./-])(?:[\w.-]+/)+[\w.-]+\.(?:py|swift|ts|tsx|js)\b'),
}


def _mode(home):
    try:
        data = session_titles._yaml_load((Path(home) / 'config.yaml').read_text(encoding='utf-8-sig'))
        return data['plugins']['entries']['conduit_push']['settings']['work_watch_route']
    except Exception:
        return None


def _key(home):
    # Only this profile's literal Go key. Never interpolate from the launch
    # environment or consult a shared provider pool or a Console key.
    from dotenv import dotenv_values
    path = Path(home) / '.env'
    if path.is_symlink() or not path.is_file():
        return None
    key = dotenv_values(path, interpolate=False).get('OPENCODE_GO_API_KEY')
    return key if key and re.fullmatch(r'[A-Za-z0-9._-]+', key) else None


def _request(key, path, body=None):
    conn = http.client.HTTPSConnection('opencode.ai', timeout=4)
    try:
        conn.request('GET' if body is None else 'POST', path,
                     None if body is None else json.dumps(body),
                     {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:  # no redirects, retries or alternate endpoints
            return None
        raw = response.read(16385)
        return json.loads(raw) if len(raw) <= 16384 else None
    finally:
        conn.close()


def _available(key):
    usage = _request(key, '/inference/go/v1/usage')['usage']
    return all(usage[k]['status'] == 'ok' and type(usage[k]['percent']) is int
               and 0 <= usage[k]['percent'] < 95 for k in ('rolling', 'weekly', 'monthly'))


def _review(key, kind, prior, artifact, active, named):
    # All interpolations come from closed local categories, not reports.
    if artifact not in _ARTIFACTS:
        raise ValueError('unsupported artifact')
    source = {'changed': 'changed something', 'found': 'reported a finding'}[kind]
    target = {'changed': 'reported a change', 'ended': 'reported a turn result',
              'found': 'reported a finding', 'assumes': 'reported an assumption'}[prior]
    state = (f'A {source}. B {target}. Both mention the same {artifact}. '
             f'B is {"active" if active else "recently settled"}. '
             f'A {"names B" if named else "does not name B"}. Matching numbers may refer to different projects.')
    data = _request(key, _ENDPOINT, {'model': MODEL, 'state': state, 'questions': {
        'review': {'type': 'noul', 'instructions': 'Could this affect B and warrant a dependency review?'}}})
    answer = data['answers']['review']
    usage = data['usage']
    tokens = sum(v for v in (usage.get('input_tokens'), usage.get('output_tokens'))
                 if type(v) is int and v > 0)
    p = answer.get('noul')
    return (data.get('model') == MODEL and answer.get('type') == 'noul'
            and type(p) in (int, float) and 0.95 <= p <= 1), tokens


def _pair(store, new, opened, since, kinds):
    if len(new) != 1 or len(opened) != 2:
        return None
    a, b = opened
    event = new[0]
    if b.ref == event['ref']:
        a, b = b, a
    if (a.ref != event['ref'] or a.coordinator != b.coordinator
            or any(w.left_alone_at for w in opened)):
        return None
    if event['kind'] not in ('found', 'changed') or event['who'] != 'worker':
        return None
    prior = store.events(b.ref, since=since, kinds=kinds, limit=1)
    if not prior or prior[0]['id'] >= event['id'] or prior[0]['who'] != 'worker':
        return None
    other = prior[0]
    if other['kind'] not in ('assumes', 'found', 'changed', 'ended'):
        return None
    matches = [label for label, pattern in _ARTIFACTS.items()
               if set(pattern.findall(event['text'])) & set(pattern.findall(other['text']))]
    named = bool(re.search(r'\b' + re.escape(b.ref) + r'\b', event['text']))
    if len(matches) == 1:
        return a.ref, b.ref, event['kind'], other['kind'], matches[0], b.active, named
    return None


def inspect(home, store, new, opened, flags, since, kinds):
    """Return only a positive review hint. Original read slot stays reserved
    for fallback. Charge a separate attempt only when actually trying Go.
    """
    try:
        mode = _mode(home)
        if mode not in ('local', 'jev-go-no-overage') or flags:
            return None
        pair = _pair(store, new, opened, since, kinds)
        if not pair:
            return None
        a, b, kind, prior, artifact, active, named = pair
        result = {'flag': True, 'between': [a, b], 'why':
                  f'Both reports mention the same {artifact}. Check the original evidence for impact before acting.'}
        if (kind, prior) == ('changed', 'assumes') and artifact != 'unscoped issue or PR number':
            return result, 0
        if mode != 'jev-go-no-overage':
            return None
        key = _key(home)
        if not key or not _available(key):
            return None
        row = store.reserve_watch_read('decision:' + str(new[0]['id']))
        if row is None:
            return None
        positive, tokens = _review(key, kind, prior, artifact, active, named)
        if positive:
            store.release_watch_spare(row)
            return result, tokens
        store.finish_watch_read(row, tokens, False)
        return None
    except Exception:
        # Transport and credential errors may contain secrets. No logging.
        return None
