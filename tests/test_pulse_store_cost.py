"""What Pulse's page costs. In a busy Hermes each SQLite call can wait its turn for the interpreter, so a page made of
200 of them, each setting on a connection of its own, took over a second (Eric, 2026-12-25)."""

import sqlite3
import time

import pytest

from test_pulse import control, live, store  # noqa: F401


@pytest.fixture
def cost(monkeypatch):
    """What an answer asks of Pulse's store: its statements, one entry a connection."""
    opened, connect = [], sqlite3.connect

    def counted(path, *args, **kwargs):
        conn = connect(path, *args, **kwargs)
        if str(path).endswith(store.DB_NAME):
            opened.append([])
            conn.set_trace_callback(opened[-1].append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", counted)
    return opened


def test_a_store_sets_its_tables_up_once(tmp_path, cost):
    store.open_store(tmp_path)
    first, cost[:] = sum(map(len, cost)), []
    store.open_store(tmp_path)
    assert first > 60 and sum(map(len, cost)) < 15


def test_a_store_made_anew_or_changed_by_another_process_is_set_up_again(tmp_path):
    path = store.open_store(tmp_path).path
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE cards")
    conn.close()
    assert store.open_store(tmp_path).cards() == []
    for file in tmp_path.glob(f"{store.DB_NAME}*"):
        file.unlink()
    assert store.open_store(tmp_path).cards() == []


def test_the_page_is_read_over_one_connection(live, tmp_path, cost):  # noqa: F811
    now = time.time()
    alone = control.state(live.store, tmp_path, now)
    apart, cost[:] = sum(map(len, cost)), []
    with live.store.one_connection():
        assert control.state(live.store, tmp_path, now) == alone
    assert len(cost) == 1 and len(cost[0]) < apart / 3


def test_a_setting_is_as_it_was_last_written(tmp_path, monkeypatch):
    kept = store.open_store(tmp_path)
    other = sqlite3.connect(kept.path, isolation_level=None)
    with kept.one_connection():
        assert kept.get("home_title") == "Pulse"
        kept.set("home_title", "Mine")
        assert kept.get("home_title") == "Mine"
        assert kept.swap("home_title", "Mine", "Ours") and kept.get("home_title") == "Ours"
        other.execute("UPDATE settings SET value_json='\"Theirs\"' WHERE key='home_title'")
        monkeypatch.setattr(store._Kept, "SETTINGS_S", 0)  # a second later
        assert kept.get("home_title") == "Theirs"
    other.close()


def test_a_write_that_fails_is_undone_and_the_next_one_works(tmp_path):
    kept = store.open_store(tmp_path)
    with kept.one_connection():
        with pytest.raises(RuntimeError):
            with kept._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO settings(key, value_json) VALUES('home_title', '\"Half\"')")
                raise RuntimeError
        assert kept.get("home_title") == "Pulse"
        with kept._connect():
            kept.set("home_title", "Inside")  # asked for while the kept one is in use: over one of its own
        assert kept.get("home_title") == "Inside"


def test_another_bots_store_has_its_own(tmp_path):
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    a, b = store.open_store(tmp_path / "a"), store.open_store(tmp_path / "b")
    b.set("home_title", "B's")
    with a.one_connection(), b.one_connection():
        assert (a.get("home_title"), b.get("home_title")) == ("Pulse", "B's")
