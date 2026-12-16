#!/usr/bin/env python3
"""Real Hermes agent/tool/hook + a separate authenticated history reader, no remote services."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
NOTIFIER = HERE.parents[1]
MODES = ('in_process', 'host')
PRODUCERS = ('fixture_weather', 'fixture_inventory')
TITLES = ('North Pier Forecast', 'Stockroom Count')
MARKERS = ('18°C', 'Bolts &amp; nuts')
ANSWER = 'Here is your report.'
PLUG = 'conduit_push'
PAGE_LIST = '/api/plugins/conduit_push/pages'
CASES = (*((tool, title, marker, route, opt_in)
           for tool, title, marker in zip(PRODUCERS, TITLES, MARKERS, strict=True)
           for route, opt_in in (('private_chat', True), ('private_chat', False))),
         *((PRODUCERS[0], TITLES[0], MARKERS[0], route, True)
           for route in ('unknown', 'room', 'private_room', 'shared_chat', 'voice', 'notification', 'non_chat')),
         (PRODUCERS[1], TITLES[1], MARKERS[1], 'invalid_input', True))


def case_id(tool, route, opt_in):
    suffix = '' if route == 'private_chat' else f'-{route}'
    return f'{tool}-{str(opt_in).lower()}{suffix}'


def digest(body):
    return hashlib.sha256(body).hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def run_turns():
    from run_agent import AIAgent
    from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall
    from hermes_cli.plugins import discover_plugins, get_plugin_manager
    from persistence_assembly import open_persistence, profile_scope
    from tools.registry import registry

    manager = get_plugin_manager()
    discover_plugins()
    assert registry.get_entry('conduit_page_list', scope=manager.scope_key)
    before = json.loads(registry.dispatch('conduit_page_list', {}, scope=manager.scope_key))
    assert before.get('ok') is True and before.get('pages') == [], before
    tasks = json.loads(Path(os.environ['INLINE_TASKS']).read_text())

    def run_case(case):
        tool, title, marker, route, opt_in = case
        sid = case_id(tool, route, opt_in)
        args = {'inline_preview': opt_in}
        if tool == 'fixture_inventory':
            args.update(item='Bolts & nuts', count=-1 if route == 'invalid_input' else 17)
        with (open_persistence(profile_scope(), eager=True) as store,
              FakeLLMServer([ToolCall(tool, args), Text(ANSWER)]) as server):
            agent = AIAgent(base_url=server.base_url, api_key='fixture-local-only',
                             provider='custom', model='fake-model', platform='api_server',
                             session_id=sid, quiet_mode=True, skip_context_files=True,
                             skip_memory=True, enabled_toolsets=[tool], persistence=store)
            try:
                result = agent.run_conversation(f'Show the {title} report.', task_id=tasks[sid])
            finally:
                agent.close()
            requests = server.main_requests()
        assert len(requests) == 2, (len(requests), result.get('final_response'))
        last = requests[-1]['messages'][-1]
        assert last['role'] == 'tool', last
        receipt = json.loads(last['content'])
        if route == 'invalid_input':
            assert receipt['ok'] is False, receipt
        else:
            assert receipt.get('ok') is True and receipt['opted_in'] is opt_in and receipt['session_id'] == sid, receipt
            assert (receipt['producer_pid'] != os.getpid()) == (os.environ['INLINE_MODE'] == 'host'), receipt
        assert '<!doctype' not in last['content'], last
        text = result['final_response']
        has_card = route == 'private_chat' and opt_in
        if has_card:
            assert text.startswith('<!doctype html>\n'), (sid, text)
            assert text.endswith('</html>\n\n' + ANSWER) and marker in text, (sid, text)
            assert all(ref not in text for ref in ('::page{', '::preview{', '::conduit-board{')), text
        else:
            assert text == ANSWER, (sid, text)
        return dict(plugin=tool, title=title + ' Inline', session_id=sid, opted_in=opt_in, route=route,
                    has_card=has_card, producer=receipt, final_response=text, reply_sha256=digest(text.encode()))

    shots = list(map(run_case, CASES))
    after = json.loads(registry.dispatch('conduit_page_list', {}, scope=manager.scope_key))
    assert before == after, (before, after)

    write_json(Path(os.environ['INLINE_OUTPUT']) / 'turns.json',
               dict(mode=os.environ['INLINE_MODE'], hermes_pid=os.getpid(), pages_before=before,
                    pages_after=after, turns=shots))


def read_transcripts():
    from fastapi.testclient import TestClient
    from hermes_cli.web_server import app

    out = Path(os.environ['INLINE_OUTPUT'])
    run = json.loads((out / 'turns.json').read_text())
    auth = {'X-Hermes-Session-Token': os.environ['HERMES_DASHBOARD_SESSION_TOKEN']}
    assert run['hermes_pid'] != os.getpid()
    # Exercise the real routes and auth middleware without booting gateway/cron services.
    client = TestClient(app, base_url='http://127.0.0.1')
    assert client.get(f"/api/sessions/{run['turns'][0]['session_id']}/messages").status_code == 401
    for turn in run['turns']:
        sid = turn['session_id']
        response = client.get(f'/api/sessions/{sid}/messages', headers=auth)
        assert response.status_code == 200, (response.status_code, response.text)
        data = response.json()
        assert data['session_id'] == sid and data['pagination']['returned'] == len(data['messages'])
        assert not data['pagination']['has_more'], data['pagination']
        assistant = [row for row in data['messages'] if row['role'] == 'assistant' and row.get('content')]
        assert len(assistant) == 1 and assistant[0]['content'] == turn['final_response'], assistant
        reply = assistant[0]['content'].encode()
        assert digest(reply) == turn['reply_sha256']
        name = f'{sid}.http.json'
        (out / name).write_bytes(response.content)
        (out / f'{sid}.reply.md').write_bytes(reply)
        turn.update(history_http=200, history_file=name, history_sha256=digest(response.content),
                    row_count=len(data['messages']))
    pages = client.get(PAGE_LIST, headers=auth)
    client.close()
    assert pages.status_code == 200 and pages.json() == {'ok': True, 'pages': []}, (pages.status_code, pages.text)
    (out / 'pages-after.http.json').write_bytes(pages.content)
    root = Path(os.environ['HERMES_HOME']) / 'conduit-pages'
    records = [str(p.relative_to(root)) for p in root.rglob('*') if p.is_file() and not p.name.startswith('.')]
    assert not records, records
    run.update(reader_pid=os.getpid(), pages_http=pages.status_code, records=records)
    write_json(out / 'receipt.json', run)
    print(run['mode'], 'Hermes PID', run['hermes_pid'], 'producer PIDs',
          sorted({t['producer']['producer_pid'] for t in run['turns'] if t['producer']['ok']}),
          'reopened from PID', os.getpid(),
          'history HTTP 200 x', len(run['turns']), 'Pages HTTP 200 x 0 records', flush=True)


def orchestrate(args):
    from yaml import safe_load

    notifier = args.notifier.resolve()
    source = args.hermes.resolve()
    for mode in args.mode or MODES:
        output = (args.output / mode).resolve()
        output.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f'inline-{mode}-') as path:
            sandbox = Path(path)
            home = sandbox / 'agent'
            plugins = home / 'plugins'
            copied = plugins / PLUG
            shutil.copytree(notifier, copied, ignore=shutil.ignore_patterns(
                '.git', '.venv', 'node_modules', 'tests', 'upstream', 'relay', 'mailbox',
                '__pycache__', '.pytest_cache'))
            for name in PRODUCERS:
                shutil.copytree(HERE / 'producers' / name, plugins / name)
            for name in (PLUG, *PRODUCERS):
                manifest = safe_load((plugins / name / 'plugin.yaml').read_text())
                assert isinstance(manifest, dict) and manifest['name'] == name
                assert isinstance(manifest['version'], str) and manifest['version']
            config = {'plugins': {'isolation': mode, 'enabled': [PLUG, *PRODUCERS]},
                      'tools': {'tool_search': {'enabled': 'off'}}}
            write_json(home / 'config.yaml', config)
            assert safe_load((home / 'config.yaml').read_text()) == config
            print(f'{mode}: validated three plugin manifests and config.yaml', flush=True)
            tasks = {case_id(tool, route, opt): secrets.token_hex(16) for tool, _, _, route, opt in CASES}
            write_json(sandbox / 'tasks.json', tasks)
            write_json(copied / '_inline_admissions.json', {
                tasks[case_id(tool, route, opt)]: [case_id(tool, route, opt),
                    'private_chat' if route == 'invalid_input' else route]
                for tool, _, _, route, opt in CASES if route != 'unknown'
            })
            adapter = HERE / 'adapter.py'
            if not args.baseline:
                shutil.copyfile(adapter, copied / '_inline_fixture.py')
                shutil.copytree(HERE / 'producers', copied / 'producers')
                with (copied / '__init__.py').open('a', encoding='utf-8') as stream:
                    stream.write('\n\nfrom ._inline_fixture import wrap_hooks as _wrap_inline_fixture_hooks\n'
                                 '_wrap_inline_fixture_hooks(globals())\n')
            env = dict(HOME=str(sandbox), HERMES_HOME=str(home), HERMES_MANAGED_DIR=str(sandbox / 'managed'),
                       HERMES_GATEWAY_LOCK_DIR=str(home / '.host-state'), HERMES_DASHBOARD_SESSION_TOKEN=secrets.token_hex(16),
                       PATH=os.environ.get('PATH', '/usr/bin:/bin'), TMPDIR=path, PYTHONDONTWRITEBYTECODE='1',
                       NO_COLOR='1', HERMES_DISABLE_LAZY_INSTALLS='1', INLINE_MODE=mode, INLINE_OUTPUT=str(output),
                       INLINE_TASKS=str(sandbox / 'tasks.json'))
            # Managed Python's dependencies are pinned by Hermes bootstrap. Capture its resolved import paths in
            # the parent, then pass only those paths (not live profile environment) to isolated subprocesses.
            extras = os.environ.get('INLINE_RUNTIME_PATHS', '')
            env['PYTHONPATH'] = os.pathsep.join(p for p in (str(source), extras) if p)
            for phase in ('turns', 'read'):
                log_path = output / f'{phase}.log'
                with log_path.open('w') as stream:
                    proc = subprocess.run([sys.executable, '-u', str(Path(__file__).resolve()), '--phase', phase],
                                          env=env, cwd=source, stdout=stream, stderr=subprocess.STDOUT, timeout=120)
                log = log_path.read_text().replace(env['HERMES_DASHBOARD_SESSION_TOKEN'], '[fixture-token]')
                log_path.write_text(log)
                if proc.returncode:
                    raise SystemExit(f'{mode}/{phase} failed ({proc.returncode}):\n{log[-7000:]}')
                print(log, end='')


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--phase', choices=['turns', 'read'])
    p.add_argument('--notifier', type=Path, default=NOTIFIER)
    p.add_argument('--hermes', type=Path)
    p.add_argument('--output', type=Path)
    p.add_argument('--mode', choices=MODES, action='append')
    p.add_argument('--baseline', action='store_true', help='negative control: use the unmodified notifier')
    a = p.parse_args()
    if a.phase == 'turns':
        run_turns()
    elif a.phase == 'read':
        read_transcripts()
    else:
        if not (a.hermes and a.output):
            p.error('--hermes and --output are required')
        orchestrate(a)
