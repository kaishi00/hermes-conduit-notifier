"""Conduit's stores leave the journal mode to Hermes' policy (sqlite_journal).

WAL's ``-shm`` mapping is not safe across a VM boundary (virtiofs/9p: Docker
Desktop, OrbStack, Lima), where touching it kills the process with SIGBUS.
These tests hold the shared decision: a cross-VM path stays out of WAL, an
existing WAL file is never downgraded, the plugin test environment keeps the
old behaviour, and the helper is read once per database path.
"""

import importlib.util
import re
import sqlite3
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _load(name):
    if name in sys.modules:
        return sys.modules[name]
    tail = name.rsplit(".", 1)[-1]
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{tail}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


journal = _load("conduit_push.sqlite_journal")
directory = _load("conduit_push.directory_store")


@pytest.fixture(autouse=True)
def _fresh_decisions():
    journal.reset()
    yield
    journal.reset()


def _refuse_wal(conn, *, db_label="state.db", require_wal=False):
    """What Hermes' helper does on a cross-VM path: leave the file in DELETE."""
    return conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]


def _mode(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()


def test_a_cross_vm_path_leaves_a_new_store_out_of_wal(tmp_path, monkeypatch):
    calls = []

    def helper(conn, *, db_label="state.db", require_wal=False):
        calls.append(db_label)
        return conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]

    monkeypatch.setattr(journal, "_hermes_apply_wal", helper)
    store = directory.Directory(tmp_path)
    con = store._connect()
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        con.close()
    assert calls == ["directory.db"]
    assert _mode(store.path) == "delete"


def test_without_hermes_the_stores_keep_the_old_wal_behaviour(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "_hermes_apply_wal", None)
    store = directory.Directory(tmp_path)
    con = store._connect()
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        con.close()
    assert _mode(store.path) == "wal"


def test_an_existing_wal_database_is_never_downgraded(tmp_path, monkeypatch):
    db = tmp_path / "existing.db"
    first = sqlite3.connect(db, isolation_level=None)
    try:
        assert first.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        first.execute("CREATE TABLE t (v)")
        first.execute("INSERT INTO t VALUES (1)")
    finally:
        first.close()
    calls = []

    def keeps_wal(conn, *, db_label="state.db", require_wal=False):
        # Hermes' existing-WAL path: read the header, warn, return "wal".
        calls.append(db_label)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        return "wal"

    monkeypatch.setattr(journal, "_hermes_apply_wal", keeps_wal)
    for _ in range(3):
        conn = sqlite3.connect(db, isolation_level=None)
        try:
            journal.apply(conn, db)
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        finally:
            conn.close()
    # The helper is asked once for Hermes' warning, then the file is left WAL.
    assert calls == ["existing.db"]


def test_a_cached_no_wal_decision_never_downgrades_a_file_later_put_in_wal(tmp_path, monkeypatch):
    db = tmp_path / "late.db"
    monkeypatch.setattr(journal, "_hermes_apply_wal", _refuse_wal)
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        journal.apply(conn, db)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        conn.close()
    # Another process (or an older Conduit) puts the file in WAL afterwards.
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    finally:
        conn.close()
    for _ in range(3):
        conn = sqlite3.connect(db, isolation_level=None)
        try:
            journal.apply(conn, db)
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        finally:
            conn.close()


def test_the_decision_is_made_once_for_a_database_path(tmp_path, monkeypatch):
    db = tmp_path / "once.db"
    calls = []

    def helper(conn, *, db_label="state.db", require_wal=False):
        calls.append(db_label)
        return conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]

    monkeypatch.setattr(journal, "_hermes_apply_wal", helper)
    for _ in range(20):
        conn = sqlite3.connect(db, isolation_level=None)
        try:
            journal.apply(conn, db)
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        finally:
            conn.close()
    assert calls == ["once.db"]


def test_an_existing_wal_file_on_a_cross_vm_path_asks_the_helper_once_and_stays_wal(tmp_path, monkeypatch):
    db = tmp_path / "cross-vm.db"
    first = sqlite3.connect(db, isolation_level=None)
    try:
        assert first.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    finally:
        first.close()
    calls = []

    def helper(conn, *, db_label="state.db", require_wal=False):
        # Hermes' existing-WAL branch on virtiofs/9p: warn about the file and
        # leave it WAL (the never-live-downgrade invariant).
        calls.append(db_label)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        return "wal"

    monkeypatch.setattr(journal, "_hermes_apply_wal", helper)
    for _ in range(5):
        conn = sqlite3.connect(db, isolation_level=None)
        try:
            journal.apply(conn, db)
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        finally:
            conn.close()
    assert calls == ["cross-vm.db"]


def test_an_indeterminate_helper_answer_is_not_cached_as_no_wal(tmp_path, monkeypatch):
    db = tmp_path / "locked.db"
    calls = []

    def helper(conn, *, db_label="state.db", require_wal=False):
        # Hermes' answer when a concurrent opener blocks the header probe: the
        # assumed mode, with nothing touched.
        calls.append(True)
        return "wal"

    monkeypatch.setattr(journal, "_hermes_apply_wal", helper)
    for _ in range(2):
        conn = sqlite3.connect(db, isolation_level=None)
        try:
            assert journal.apply(conn, db) == ""
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        finally:
            conn.close()
    assert len(calls) == 2


@pytest.mark.parametrize("error", [sqlite3.OperationalError("database is locked"),
                                   TypeError("a bug inside the helper")])
def test_a_helper_that_fails_leaves_the_mode_alone_instead_of_forcing_wal(tmp_path, monkeypatch, error):
    db = tmp_path / "locked.db"

    def helper(conn, *, db_label="state.db", require_wal=False):
        raise error

    monkeypatch.setattr(journal, "_hermes_apply_wal", helper)
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        assert journal.apply(conn, db) == ""
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        conn.close()


def test_a_slow_helper_on_one_path_does_not_hold_up_another_store(tmp_path, monkeypatch):
    """#1421: the helper used to run under the one module lock."""
    import threading

    slow, quick = tmp_path / "slow.db", tmp_path / "quick.db"
    entered, release = threading.Event(), threading.Event()

    def helper(conn, *, db_label="state.db", require_wal=False):
        if db_label == "slow.db":
            entered.set()
            assert release.wait(10), "the slow helper was never released"
        return conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]

    monkeypatch.setattr(journal, "_hermes_apply_wal", helper)
    done = []

    def first_connection(path):
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            journal.apply(conn, path)
            done.append(path.name)
        finally:
            conn.close()

    held = threading.Thread(target=first_connection, args=(slow,), daemon=True)
    held.start()
    try:
        assert entered.wait(10)
        other = threading.Thread(target=first_connection, args=(quick,), daemon=True)
        other.start()
        other.join(10)
        assert done == ["quick.db"], "another store's first connection waited on the slow helper"
    finally:
        release.set()
        held.join(10)
    assert sorted(done) == ["quick.db", "slow.db"]
    assert _mode(slow) == _mode(quick) == "wal"


def test_connections_racing_for_one_path_share_one_helper_call(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    db = tmp_path / "shared.db"
    sqlite3.connect(db).close()
    calls, entered, release = [], threading.Event(), threading.Event()

    class CountingLock:
        """The path's lock, saying each time a connection comes to take it."""

        def __init__(self):
            self.lock = threading.Lock()
            self.asked = threading.Semaphore(0)

        def __enter__(self):
            self.asked.release()
            self.lock.acquire()

        def __exit__(self, *exc):
            self.lock.release()

    path_lock = CountingLock()
    journal._deciding[journal._key(db)] = path_lock

    def helper(conn, *, db_label="state.db", require_wal=False):
        calls.append(db_label)
        entered.set()
        assert release.wait(10), "the helper was never released"
        return conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]

    monkeypatch.setattr(journal, "_hermes_apply_wal", helper)

    def connect():
        conn = sqlite3.connect(db, isolation_level=None, timeout=10)
        try:
            return journal.apply(conn, db)
        finally:
            conn.close()

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            held = pool.submit(connect)
            assert entered.wait(10)
            others = [pool.submit(connect) for _ in range(3)]
            # The first took the lock; the other three have each come to it
            # while the helper is still held, so they wait there.
            for _ in range(4):
                assert path_lock.asked.acquire(timeout=10)
            assert calls == ["shared.db"]
            assert not any(other.done() for other in others), "a connection didn't wait for the path's decision"
            release.set()
            # .result() raises what a connection raised: none may fail.
            assert held.result(10) == ""
            assert [other.result(10) for other in others] == ["wal", "wal", "wal"]
    finally:
        # The pool has shut down: the stand-in leaves with the test.
        journal._deciding.pop(journal._key(db), None)
    assert calls == ["shared.db"]
    assert _mode(db) == "wal"


def test_a_by_path_load_of_the_work_store_reuses_one_journal_module(monkeypatch):
    """#1421: each by-path load used to build a journal module with its own cache."""
    import importlib.util
    import sys

    sys.modules.pop("conduit_push_sqlite_journal", None)
    loaded = []
    try:
        for name in ("work_store_alone_a", "work_store_alone_b"):
            spec = importlib.util.spec_from_file_location(name, ROOT / "work_store.py")
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, name, module)  # its dataclasses look themselves up
            spec.loader.exec_module(module)
            loaded.append(module.sqlite_journal)
        assert loaded[0] is loaded[1] is sys.modules["conduit_push_sqlite_journal"]
    finally:
        # Popped, not monkeypatch.delitem, which would put this test's module
        # back at teardown for a later by-path load to reuse; and popped when
        # the assertion fails too.
        sys.modules.pop("conduit_push_sqlite_journal", None)


def test_reset_keeps_the_per_path_locks(tmp_path):
    """A lock dropped mid-decision would let a second connection ask Hermes too (#1427)."""
    import threading

    key = journal._key(tmp_path / "kept.db")
    lock = threading.Lock()
    journal._deciding[key] = lock
    try:
        journal.reset()
        assert journal._deciding.get(key) is lock
    finally:
        journal._deciding.pop(key, None)


# The guard: a future store must not reintroduce the raw pragma.
RAW_WAL = re.compile(r"journal_mode\s*=\s*['\"]?wal\b", re.IGNORECASE)


def test_the_guard_reads_a_quoted_wal_pragma():
    for text in ("PRAGMA journal_mode=WAL", "pragma journal_mode = 'wal'", 'PRAGMA journal_mode="WAL"'):
        assert RAW_WAL.search(text), text
    assert not RAW_WAL.search("PRAGMA journal_mode=DELETE")

SKIP_DIRS = {".git", "tests", "probes", "scripts", "upstream", "relay", "mailbox", "node_modules", "__pycache__"}


def test_only_the_journal_module_sets_a_raw_wal_pragma():
    offenders = []
    for path in ROOT.rglob("*.py"):
        if SKIP_DIRS & set(path.relative_to(ROOT).parts):
            continue
        if path.name == "sqlite_journal.py":
            continue
        text = path.read_text(encoding="utf-8")
        for match in RAW_WAL.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            offenders.append(f"{path.relative_to(ROOT)}:{line}")
    assert not offenders, (
        "A raw journal_mode=WAL bypasses Hermes' cross-VM refusal; use sqlite_journal.apply:\n"
        + "\n".join(offenders))
