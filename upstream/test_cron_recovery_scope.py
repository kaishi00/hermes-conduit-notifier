"""A cron run Hermes recovers is delivered inside its profile's secrets
(cron_recovery_scope).

A run whose process ended before it recorded the run finished is picked up
on every scheduler tick (cron/scheduler_authority.py ``reconcile_pending``),
outside the secret scope an ordinary run delivers in. On a gateway that
serves profiles, its delivery's first secret read (a home channel's
``MATRIX_HOME_ROOM`` for a job delivered to its origin with none) raises
UnscopedSecretError, the recovery is deferred, and it fails again every
minute for good (Eric's server, 2026-11-26 to 11-29).

Each test runs one such recovery in a fresh Hermes home of its own, in a
process of its own (Hermes' home and multiplexing are per process): a job
with ``deliver: origin`` and no origin, its run's receipt in
cron/admissions, multiplexing on, one tick. Without the plugin it's a known
failure until Hermes scopes the recovery; with the guard the receipt is
booked and gone.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from conftest import ROOT

TICK = r"""
import importlib.util, json, os, sys
if os.environ.get('PROFILE_HOME'):
    # A secondary profile's tick on a process whose own home is another (notifier#1182).
    from hermes_constants import set_hermes_home_override
    set_hermes_home_override(os.environ['PROFILE_HOME'])
    import agent.secret_scope as secret_scope
    scoped = secret_scope.set_secret_scope
    def noting(*args, **kwargs):
        print('SCOPE-HOME ' + str(kwargs.get('profile_home')))
        return scoped(*args, **kwargs)
    secret_scope.set_secret_scope = noting
from cron.jobs import create_job
from cron.scheduler_authority import journal_path
job = create_job(prompt='homework', schedule='0 9 * * 1-5', name='Homework', deliver='origin')
path = journal_path(job['id'], 'run-1')
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps({'params': {'job_id': job['id'], 'request_id': 'run-1', 'extra_prompt': None},
                            'refusal': [True, '# Cron Job: Homework\n', 'the homework', None], 'job': job}))
if len(sys.argv) > 1:
    spec = importlib.util.spec_from_file_location('conduit_cron_recovery_scope', sys.argv[1])
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    assert guard.install()
import cron.scheduler_authority as authority
from agent.secret_scope import set_multiplex_context
set_multiplex_context(True)
authority.reconcile_pending(allow_connect=False)
print('RECEIPT-LEFT' if path.exists() else 'RECEIPT-BOOKED')
"""


def _tick(tmp_path: Path, *guard: str, profile: str = "") -> subprocess.CompletedProcess:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("{}\n")
    env = {"HERMES_HOME": str(home), "HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "NO_COLOR": "1"}
    if profile:
        (home / "profiles" / profile).mkdir(parents=True)
        (home / "profiles" / profile / "config.yaml").write_text("{}\n")
        env["PROFILE_HOME"] = str(home / "profiles" / profile)
    return subprocess.run([sys.executable, "-c", TICK, *guard], env=env, capture_output=True, text=True, timeout=120)


def test_hermes_delivers_a_recovered_cron_run_inside_its_profile(tmp_path: Path, known_failure) -> None:
    done = _tick(tmp_path)
    assert "RECEIPT-" in done.stdout, done.stderr[-2000:]
    known_failure("RECEIPT-BOOKED" in done.stdout, "recovered run unscoped",
                  done.stderr.strip().splitlines()[-1] if done.stderr.strip() else done.stdout)


def test_the_guard_books_the_recovered_run(tmp_path: Path) -> None:
    done = _tick(tmp_path, str(ROOT / "cron_recovery_scope.py"))
    assert "RECEIPT-BOOKED" in done.stdout, (done.stdout + done.stderr)[-2000:]
    assert "UnscopedSecretError" not in done.stderr


def test_a_secondary_profiles_recovered_run_is_booked_in_its_own_scope(tmp_path: Path) -> None:
    # notifier#1182: the multiplexing case the guard is for. The process's own home is the root; the
    # tick runs for profile "work" (Hermes' home override), whose receipt is recovered in its scope.
    done = _tick(tmp_path, str(ROOT / "cron_recovery_scope.py"), profile="work")
    assert "RECEIPT-BOOKED" in done.stdout, (done.stdout + done.stderr)[-2000:]
    scopes = [line.split(" ", 1)[1] for line in done.stdout.splitlines() if line.startswith("SCOPE-HOME ")]
    assert scopes and set(scopes) == {str(tmp_path / "home" / "profiles" / "work")}, done.stdout
    assert "UnscopedSecretError" not in done.stderr
