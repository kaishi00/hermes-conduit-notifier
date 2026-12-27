"""The suite never touches a real Hermes home, whichever Hermes it finds and wherever its temporary folder is."""
import os
import pathlib
import sqlite3
import subprocess
import sys
import textwrap

import pytest

import conftest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_home_and_hermes_home_are_this_runs_own():
    for name in ("HOME", "HERMES_HOME"):
        assert pathlib.Path(os.environ[name]).is_relative_to(conftest._area)
    assert pathlib.Path.home() == pathlib.Path(os.environ["HOME"])


def test_guest_files_elsewhere_are_refused_before_they_are_opened(tmp_path, monkeypatch):
    monkeypatch.setattr(conftest, "_private", [str(tmp_path / "mine")])
    theirs, mine = tmp_path / "theirs" / "conduit-guests", tmp_path / "mine" / "conduit-guests"
    for where in (theirs, mine):
        conftest._private.append(str(where))
        where.mkdir(parents=True)
        (where / "loop.lock").touch()
        conftest._private.pop()
    path = theirs / "reminders.db"
    for reach in (lambda: sqlite3.connect(path), lambda: sqlite3.connect(f"{path.as_uri()}?mode=rwc", uri=True),
                  lambda: open(theirs / "loop.lock"), lambda: os.open(theirs / "loop.lock", os.O_RDWR),
                  lambda: os.remove(theirs / "loop.lock"), lambda: os.replace(mine / "loop.lock", theirs / "loop.lock"),
                  lambda: sqlite3.connect(tmp_path / "mine" / ".." / "theirs" / "conduit-guests" / "reminders.db")):
        with pytest.raises(PermissionError, match="outside its own folder"):
            reach()
    assert not path.exists() and conftest._strays
    conftest._strays.clear()
    sqlite3.connect(mine / "reminders.db").close()


def test_a_real_hermes_and_a_temporary_folder_inside_its_home_reach_nothing_of_it(tmp_path):
    """As a bot runs it: Hermes there to import, and TMPDIR in the profile's own scratch folder."""
    home = tmp_path / "person"
    scratch = home / ".hermes" / "profiles" / "bot" / "cache" / "scratch"
    hermes = tmp_path / "hermes-install"
    scratch.mkdir(parents=True)
    hermes.mkdir()
    (hermes / "hermes_constants.py").write_text(textwrap.dedent("""
        import os, pathlib

        def get_hermes_home():
            return pathlib.Path(os.environ["HERMES_HOME"])

        def get_default_hermes_root(home=None):  # Hermes' own rule
            native, here = pathlib.Path.home() / ".hermes", pathlib.Path(home or os.environ["HERMES_HOME"])
            if here.resolve().is_relative_to(native.resolve()):
                return native
            return here.parent.parent if here.parent.name == "profiles" else here
        """))
    env = {**os.environ, "HOME": str(home), "HERMES_HOME": str(scratch.parents[1]), "TMPDIR": str(scratch),
           "PYTHONPATH": str(hermes)}
    env.pop("PYTEST_XDIST_WORKER", None)
    done = subprocess.run([sys.executable, "-m", "pytest", "--rootdir=tests", "tests/test_guest_reminders.py", "-q",
                           "-p", "no:cacheprovider", "-p", "no:xdist"],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=240)
    assert done.returncode == 0, done.stdout[-3000:]
    assert not (home / ".hermes" / "conduit-guests").exists()
