"""What tells the plugin that a workstream's chat changed, on a real Hermes store.

The Work list keeps what it found in each chat until Hermes' own mark of the
transcript moves (``work_attribution._marks``): the chat's messages, its live
ones, the newest, ``sessions.transcript_revision`` for one rewritten in place,
and the turns it took in. The unit tests fake those columns; this checks that
Hermes moves each of them itself, and that the counts come from its indexes,
since the apps read the list every few seconds. A Hermes without the column
has no mark, and its chats are read each time.

Run in a child with a Hermes home of its own, since Hermes reads its home from
the environment as its modules load.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from conftest import ROOT

CHILD = r"""
import importlib, json, sqlite3, sys, types
from contextlib import closing
from pathlib import Path

root, home = Path(sys.argv[1]), Path(sys.argv[2])
package = types.ModuleType("conduit_push")
package.__path__ = [str(root)]
sys.modules["conduit_push"] = package
cards = importlib.import_module("conduit_push.work_attribution")
stores = importlib.import_module("conduit_push.work_store")
hermes = importlib.import_module("conduit_push.hermes_store")

sid = "20261225_090000_aaaaaa"
with hermes.open_store(home) as db:
    db.ensure_session(sid, "api_server")

class Counting(sqlite3.Connection):
    asked = []
    def execute(self, sql, *args):
        Counting.asked.append((sql, args))
        return super().execute(sql, *args)

store = stores.Store(home)
store.set_meta("a", "1")
work = types.SimpleNamespace(kind="workstream", ref="W1", session_id=sid)

def mark():
    with closing(sqlite3.connect((home / "state.db").as_uri() + "?mode=ro", uri=True, factory=Counting)) as db:
        return cards._marks(store, [work], db).get("W1")

found = {"marked": mark() is not None, "moved": {}}
def change(name, sql, *args):
    before = mark()
    with sqlite3.connect(home / "state.db") as db:
        db.execute(sql, args)
    db.close()
    found["moved"][name] = mark() != before

change("a message", "INSERT INTO messages(session_id,role,content,timestamp) VALUES(?,'user','one',1)", sid)
change("a rewrite", "UPDATE messages SET content='two' WHERE session_id=?", sid)
change("its display", "UPDATE messages SET display_metadata='{}' WHERE session_id=?", sid)
change("taken back", "UPDATE messages SET active=0 WHERE session_id=?", sid)
with closing(sqlite3.connect(home / "state.db")) as db:
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='session_admissions'").fetchone():
        change("a turn", "INSERT INTO session_admissions(admission_id,request_id,principal_id,target_session_id,lineage_json,"
               "payload_json,payload_digest,intent,status) VALUES('a','r','p',?,'[]','{}','d','queue','terminal')", sid)
    if found["marked"]:
        sql, args = Counting.asked[-1]
        found["plan"] = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql, *args)]
json.dump(found, sys.stdout)
"""


def test_hermes_moves_the_mark_of_every_change(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env = {"HERMES_HOME": str(home), "PATH": "/usr/bin:/bin", "NO_COLOR": "1"}
    out = subprocess.run([sys.executable, "-c", CHILD, str(ROOT), str(home)], env=env, capture_output=True,
                         text=True, timeout=300, cwd=home)
    assert out.returncode == 0, out.stderr[-4000:]
    found = json.loads(out.stdout.strip().splitlines()[-1])
    if not found["marked"]:
        return  # this Hermes keeps no mark: every chat is read each time
    assert found["moved"] and all(found["moved"].values()), found["moved"]
    tables = [step for step in found["plan"] if "messages" in step or "session_admissions" in step]
    assert tables and all("COVERING INDEX" in step for step in tables), found["plan"]
