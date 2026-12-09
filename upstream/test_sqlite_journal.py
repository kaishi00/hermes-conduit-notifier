"""Hermes' journal-mode helper still refuses WAL on a cross-VM filesystem.

Conduit's stores (sqlite_journal.py) hand their journal mode to this helper.
WAL's memory-mapped ``-shm`` file is not coherent across a VM boundary
(virtiofs/9p: Docker Desktop, OrbStack, Lima), where touching it kills the
process with SIGBUS. If the helper stops refusing WAL there, that crash comes
back; if it moves again, Conduit's optional imports (contract.yml
``moved_modules``) need the new home.
"""

from __future__ import annotations

import importlib
import sqlite3

import pytest


def _helper():
    for name in ("sqlite_support", "hermes_state_wal"):
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        helper = getattr(module, "apply_wal_with_fallback", None)
        if callable(helper):
            return module, helper
    pytest.skip("this Hermes has no apply_wal_with_fallback (before v0.21.6)")


def test_hermes_refuses_to_enable_wal_on_a_cross_vm_path(tmp_path, monkeypatch):
    module, helper = _helper()
    # Every Hermes that ships the helper (v0.21.6 on) ships this check beside
    # it. A rename must fail here, not skip: this is the only test of the
    # real refusal, and the patch below would otherwise patch nothing.
    assert callable(getattr(module, "_detect_cross_vm_fs", None)), (
        f"{module.__name__} has apply_wal_with_fallback but no _detect_cross_vm_fs: "
        "find where Hermes' cross-VM check went and point this test at it")
    # Detection reads Linux's mountinfo; report this temp directory as
    # virtiofs so the helper's own refusal branch runs on any host.
    monkeypatch.setattr(module, "_detect_cross_vm_fs", lambda directory, *args, **kwargs: True)
    cache = getattr(module, "_cross_vm_fs_cache", None)
    if isinstance(cache, dict):
        cache.clear()
    # Reach the filesystem branch even on a SQLite with the WAL-reset bug.
    vulnerable = getattr(module, "is_sqlite_wal_reset_vulnerable", None)
    if callable(vulnerable):
        monkeypatch.setattr(module, "is_sqlite_wal_reset_vulnerable", lambda *args, **kwargs: False)

    db = tmp_path / "conduit-pulse.db"
    conn = sqlite3.connect(db)
    try:
        helper(conn, db_label=db.name)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].strip().lower() == "delete"
    finally:
        conn.close()
