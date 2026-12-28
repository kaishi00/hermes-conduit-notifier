import os
import importlib.util
import json
import pathlib
import sqlite3
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["CONDUIT_TESTS_NO_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants

_spec = importlib.util.spec_from_file_location("conduit_artifacts_index_test", ROOT / "artifacts_index.py")
index = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(index)

_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_artifacts", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)


def _db(home: pathlib.Path, rows, sessions=None, hidden_column=True):
    home.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(home / "state.db")
    hidden = ", hidden INTEGER NOT NULL DEFAULT 0, parent_session_id TEXT" if hidden_column else ""
    conn.execute(f"CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT{hidden})")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
                 " content TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL)")
    for sid, title, *rest in sessions or [("s1", "Weekend trip")]:
        if hidden_column:
            conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                         (sid, title, rest[0] if rest else 0, rest[1] if len(rest) > 1 else None))
        else:
            conn.execute("INSERT INTO sessions VALUES (?, ?)", (sid, title))
    for number, row in enumerate(rows, start=1):
        session, role, content, *extra = row
        tool_calls = extra[0] if extra else None
        tool_name = extra[1] if len(extra) > 1 else None
        conn.execute("INSERT INTO messages (session_id, role, content, tool_calls, tool_name, timestamp)"
                     " VALUES (?, ?, ?, ?, ?, ?)", (session, role, content, tool_calls, tool_name, 1_760_000_000 + number))
    conn.commit()
    conn.close()
    return index.open_db(home)


def _list(conn, **kwargs):
    kwargs.setdefault("stat", lambda path: None)
    return index.list_artifacts(conn, **kwargs)


def _no_gateway(monkeypatch):
    # The plain tag reading, as on a host without Hermes' gateway module.
    monkeypatch.setattr(index, "_extract_media", None)


def test_each_source_is_listed_newest_first(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    write = json.dumps([{"function": {"name": "write_file",
                                      "arguments": json.dumps({"path": "/root/out/report.pdf", "content": "x"})}}])
    conn = _db(tmp_path, [
        ("s1", "user", "@file:/root/uploads/notes.txt\nplease read"),
        ("s1", "assistant", "Here it is MEDIA:/root/out/map.png"),
        ("s1", "assistant", "", write),
        ("s1", "tool", json.dumps({"file_path": "/root/out/brief.mp3"}), None, "text_to_speech"),
        ("s1", "assistant", 'Chart below\n::preview{file="/root/out/chart.html"}'),
        ("s1", "assistant", "Book at [Curate](https://curate.example/reserve)."),
    ])
    items = _list(conn)["items"]
    assert [(i["source"], i["kind"], i.get("path") or i.get("url")) for i in items] == [
        ("link", "link", "https://curate.example/reserve"),
        ("preview", "page", "/root/out/chart.html"),
        ("written", "audio", "/root/out/brief.mp3"),
        ("written", "document", "/root/out/report.pdf"),
        ("delivered", "image", "/root/out/map.png"),
        ("attached", "document", "/root/uploads/notes.txt"),
    ]
    assert items[0]["name"] == "Curate"
    assert items[0]["host"] == "curate.example"
    assert items[1]["session_title"] == "Weekend trip"
    assert items[1]["name"] == "chart.html"
    assert items[1]["exists"] is False


def test_source_code_a_tool_writes_is_left_out(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    calls = json.dumps([{"function": {"name": "write_file",
                                      "arguments": json.dumps({"path": "/repo/app.py", "content": "x"})}}])
    conn = _db(tmp_path, [("s1", "assistant", "", calls),
                          ("s1", "tool", json.dumps({"path": "/repo/out.txt"}), None, "read_file")])
    assert _list(conn)["items"] == []


def test_a_path_mentioned_twice_is_listed_once_at_its_newest(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "assistant", "MEDIA:/root/a.png"), ("s1", "assistant", "again MEDIA:/root/a.png")])
    items = _list(conn)["items"]
    assert len(items) == 1 and items[0]["message_id"] == 2


def test_code_blocks_are_examples_not_deliveries(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "assistant", "Use it like:\n```\nMEDIA:/tmp/example.png\n```\n")])
    assert _list(conn)["items"] == []


def test_pages_continue_where_the_last_stopped(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "assistant", f"MEDIA:/root/{n}.png") for n in range(1, 8)])
    first = _list(conn, limit=3)
    assert [i["name"] for i in first["items"]] == ["7.png", "6.png", "5.png"]
    second = _list(conn, limit=3, before=first["next_before"])
    assert [i["name"] for i in second["items"]] == ["4.png", "3.png", "2.png"]
    third = _list(conn, limit=3, before=second["next_before"])
    assert [i["name"] for i in third["items"]] == ["1.png"]
    assert third["next_before"] is None


def test_a_request_reads_a_bounded_window(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    rows = [("s1", "assistant", "MEDIA:/root/old.png")] + [("s1", "assistant", "nothing here")] * 20
    conn = _db(tmp_path, rows)
    page = _list(conn, window_rows=5, max_scan_rows=10)
    assert page["items"] == [] and page["next_before"] == 12
    rest = _list(conn, before=page["next_before"], window_rows=5, max_scan_rows=100)
    assert [i["name"] for i in rest["items"]] == ["old.png"] and rest["next_before"] is None


def test_one_chat_kind_and_search_filters(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [
        ("s1", "assistant", "MEDIA:/root/map.png and MEDIA:/root/plan.pdf and "
                            "MEDIA:/root/clip.mp4 and MEDIA:/root/talk.mp3"),
        ("s2", "assistant", "MEDIA:/root/budget.xlsx"),
    ], sessions=[("s1", "Weekend trip"), ("s2", "Budget review")])
    assert [i["name"] for i in _list(conn, session_id="s1")["items"]] == [
        "map.png", "plan.pdf", "clip.mp4", "talk.mp3"]
    # Images and Files keep the groups older Conduits ask for.
    assert [i["name"] for i in _list(conn, group="images")["items"]] == ["map.png", "clip.mp4"]
    assert [i["name"] for i in _list(conn, group="files")["items"]] == ["budget.xlsx", "plan.pdf", "talk.mp3"]
    # Videos and Audios narrow them to the kind the user picked.
    assert [i["name"] for i in _list(conn, group="videos")["items"]] == ["clip.mp4"]
    assert [i["name"] for i in _list(conn, group="audios")["items"]] == ["talk.mp3"]
    assert [i["name"] for i in _list(conn, query="budget REVIEW")["items"]] == ["budget.xlsx"]


def test_one_chat_includes_the_sessions_it_continues_and_spawned(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [
        ("root", "assistant", "MEDIA:/root/before-compression.png"),
        ("tip", "assistant", "MEDIA:/root/after-compression.png"),
        ("sub", "tool", json.dumps({"file_path": "/root/sub.pdf"}), None, "export_report"),
        ("other", "assistant", "MEDIA:/root/elsewhere.png"),
    ], sessions=[("root", "Trip", 0, None), ("tip", None, 0, "root"), ("sub", "", 0, "tip"),
                 ("other", "Other", 0, None)])
    for asked in ("root", "tip", "sub"):
        names = [i["name"] for i in _list(conn, session_ids=[asked])["items"]]
        assert names == ["sub.pdf", "after-compression.png", "before-compression.png"], asked
    titles = {i["name"]: i["session_title"] for i in _list(conn)["items"]}
    assert titles["after-compression.png"] == "Trip" and titles["sub.pdf"] == "Trip"
    assert titles["elsewhere.png"] == "Other"


def test_one_chat_is_read_in_one_call_under_a_busy_history(tmp_path, monkeypatch):
    # A chat under thousands of newer rows from other chats (cron runs, say)
    # lists its own artifacts at once instead of paging the whole history.
    _no_gateway(monkeypatch)
    rows = [("s1", "assistant", "MEDIA:/root/old.png"), ("s1", "assistant", "MEDIA:/root/new.png")]
    rows += [("cron", "assistant", f"run {n} MEDIA:/root/run{n}.png") for n in range(300)]
    conn = _db(tmp_path, rows, sessions=[("s1", "Trip"), ("cron", "Cron")])
    page = _list(conn, session_ids=["s1"], window_rows=10, max_scan_rows=50)
    assert [i["name"] for i in page["items"]] == ["new.png", "old.png"] and page["next_before"] is None
    first = _list(conn, session_ids=["s1"], limit=1, window_rows=10, max_scan_rows=50)
    assert [i["name"] for i in first["items"]] == ["new.png"] and first["next_before"] is not None
    rest = _list(conn, session_ids=["s1"], before=first["next_before"], window_rows=10, max_scan_rows=50)
    assert [i["name"] for i in rest["items"]] == ["old.png"] and rest["next_before"] is None
    capped = _list(conn, session_ids=["s1"], window_rows=10, max_scan_rows=1)
    assert [i["name"] for i in capped["items"]] == ["new.png"] and capped["next_before"] is not None
    tail = _list(conn, session_ids=["s1"], before=capped["next_before"], window_rows=10, max_scan_rows=1)
    assert [i["name"] for i in tail["items"]] == ["old.png"]


def test_a_chat_with_no_usable_id_lists_nothing(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "assistant", "MEDIA:/root/a.png")])
    assert _list(conn, session_ids=[""]) == {"items": [], "next_before": None}


def test_a_parent_loop_ends(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("a", "assistant", "MEDIA:/root/a.png")],
               sessions=[("a", "", 0, "b"), ("b", "", 0, "a")])
    assert sorted(index.lineage(conn, ["a"])) == ["a", "b"]
    assert _list(conn, session_ids=["a"])["items"][0]["session_title"] == ""


def test_hidden_chats_are_left_out_and_older_stores_still_read(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path / "a", [("s1", "assistant", "MEDIA:/root/a.png"), ("s2", "assistant", "MEDIA:/root/b.png")],
               sessions=[("s1", "Shown", 0), ("s2", "Hidden", 1)])
    assert [i["name"] for i in _list(conn)["items"]] == ["a.png"]
    old = _db(tmp_path / "b", [("s1", "assistant", "MEDIA:/root/a.png")], hidden_column=False)
    assert [i["name"] for i in _list(old)["items"]] == ["a.png"]


def test_a_bots_workstreams_are_left_out_hidden_or_not(tmp_path, monkeypatch):
    # Hermes shows a resolved workstream so Desktop's link opens it (notifier
    # #540); the profile's list still leaves it and what continues it out,
    # and the workstream's own chat still lists its artifacts.
    _no_gateway(monkeypatch)
    conn = _db(tmp_path / "a", [("s1", "assistant", "MEDIA:/root/a.png"), ("ws", "assistant", "MEDIA:/root/b.png"),
                                ("ws-tip", "assistant", "MEDIA:/root/c.png"), ("ws-tip2", "assistant", "MEDIA:/root/d.png")],
               sessions=[("s1", "Shown", 0), ("ws", "Disk", 0), ("ws-tip", "Disk", 0, "ws"),
                         ("ws-tip2", "Disk", 0, "ws-tip")])
    assert [i["name"] for i in _list(conn, workstreams=["ws"])["items"]] == ["a.png"]
    assert [i["name"] for i in _list(conn, session_id="ws", workstreams=["ws"])["items"]] == ["d.png", "c.png", "b.png"]
    assert len(_list(conn)["items"]) == 4


def test_a_bots_hidden_bot_chat_is_listed(tmp_path, monkeypatch):
    # Bot Mode keeps a bot's Bot Chat as a hidden session titled "Bot Chat";
    # other hidden chats (a group room member's turns) stay out of the
    # profile list.
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("bot", "assistant", "MEDIA:/root/.hermes/cache/images/wallpaper.png"),
                          ("room", "assistant", "MEDIA:/root/room.png"),
                          ("more", "assistant", "MEDIA:/root/later.png"),
                          ("s1", "assistant", "MEDIA:/root/a.png")],
               sessions=[("bot", "Bot Chat", 1), ("room", "Group: Council", 1), ("more", "", 1, "bot"),
                         ("s1", "Shown", 0)])
    assert [i["name"] for i in _list(conn)["items"]] == ["a.png", "later.png", "wallpaper.png"]
    # Its own sheet asks for it by id.
    assert [i["name"] for i in _list(conn, session_ids=["bot"])["items"]] == ["later.png", "wallpaper.png"]


def test_a_chat_branched_off_a_hidden_room_doesnt_list_the_room(tmp_path, monkeypatch):
    # A chat's own list follows its lineage, but a hidden chat it was
    # branched from stays out; the chat named by id is read though hidden.
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("room", "assistant", "MEDIA:/root/room.png"),
                          ("branch", "assistant", "MEDIA:/root/branch.png")],
               sessions=[("room", "Group: Council", 1), ("branch", "Notes", 0, "room")])
    assert [i["name"] for i in _list(conn, session_ids=["branch"])["items"]] == ["branch.png"]
    assert [i["name"] for i in _list(conn, session_ids=["room"])["items"]] == ["branch.png", "room.png"]


def test_a_bot_chat_doesnt_bring_in_the_hidden_chat_it_came_from(tmp_path, monkeypatch):
    # Only what continues a Bot Chat is listed with it; a hidden room it
    # somehow descends from stays out. The title is matched trimmed.
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("room", "assistant", "MEDIA:/root/room.png"),
                          ("bot", "assistant", "MEDIA:/root/bot.png")],
               sessions=[("room", "Group: Council", 1), ("bot", " Bot Chat\n", 1, "room")])
    assert [i["name"] for i in _list(conn)["items"]] == ["bot.png"]


def test_a_file_on_disk_reports_its_size(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    target = tmp_path / "out" / "photo.jpg"
    target.parent.mkdir()
    target.write_bytes(b"12345")
    conn = _db(tmp_path / "home", [("s1", "assistant", f"MEDIA:{target}")])
    item = index.list_artifacts(conn)["items"][0]
    assert item["exists"] is True and item["size"] == 5


def test_links_need_a_web_address(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "assistant", "See https://example.com/a, and ![chart](https://img.example/c.png)")])
    items = _list(conn)["items"]
    assert [(i["kind"], i["url"]) for i in items] == [
        ("image", "https://img.example/c.png"), ("link", "https://example.com/a")]


def test_the_route_reads_the_profile_store(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    _db(tmp_path, [("s1", "assistant", "MEDIA:/root/map.png")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    body = client.get(f"{BASE}/artifacts").json()
    assert body["ok"] is True and body["items"][0]["name"] == "map.png" and body["next_before"] is None
    assert client.get(f"{BASE}/artifacts?kind=bogus").status_code == 400
    one = client.get(f"{BASE}/artifacts?session_id=gone&session_id=s1").json()
    assert [i["name"] for i in one["items"]] == ["map.png"]
    assert client.get(f"{BASE}/artifacts?session_id=gone").json()["items"] == []


def _file(conn, path, **kwargs):
    kwargs.setdefault("stat", lambda path: 7)
    return index.find_file(conn, path, **kwargs)


def test_one_file_is_found_only_where_the_list_has_it(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    write = json.dumps([{"function": {"name": "write_file", "arguments": json.dumps({"path": "/root/Übersicht 2026.pdf"})}}])
    conn = _db(tmp_path, [
        ("s1", "assistant", "MEDIA:/root/plan.pdf"),
        ("s1", "assistant", "", write),
        ("s1", "assistant", "The key is in /root/plan-secret.pdf, see https://example.com/root/plan.pdf"),
        ("room", "assistant", "MEDIA:/root/hidden.pdf"),
        ("work", "assistant", "MEDIA:/root/work.pdf"),
        ("s1", "assistant", "MEDIA:~/notes.md"),
    ], sessions=[("s1", "Trip"), ("room", "Room", 1), ("work", "Work")])
    found = _file(conn, "/root/plan.pdf")
    assert (found["path"], found["source"], found["kind"], found["exists"]) == ("/root/plan.pdf", "delivered", "document", True)
    assert _file(conn, "/root/Übersicht 2026.pdf")["source"] == "written"
    # Named in a reply, but no artifact.
    assert _file(conn, "/root/plan-secret.pdf") is None
    assert _file(conn, "/root/../root/plan.pdf") is None and _file(conn, "/etc/plan.pdf") is None
    assert _file(conn, "/root/hidden.pdf") is None
    assert _file(conn, "/root/work.pdf", workstreams=["work"]) is None
    # Its ~ written either way.
    assert _file(conn, os.path.expanduser("~/notes.md"))["path"] == "~/notes.md"
    # On another machine this host's home says nothing.
    assert _file(conn, os.path.expanduser("~/notes.md"), stat=None) is None
    assert _file(conn, "~/notes.md", stat=None)["path"] == "~/notes.md"
    assert _file(conn, "/root/plan.pdf", stat=lambda path: None)["exists"] is False
    # Taken out of Artifacts by the user.
    assert _file(conn, "/root/plan.pdf", removed={"/root/plan.pdf": 1_770_000_000}) is None


def test_one_file_is_found_past_the_first_page(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "assistant", "MEDIA:/root/old.pdf"), *[("s1", "assistant", "hi")] * 30])
    small = {"window_rows": 4, "max_scan_rows": 8}
    assert _file(conn, "/root/old.pdf", **small)["name"] == "old.pdf"
    with pytest.raises(TimeoutError):
        _file(conn, "/root/old.pdf", give_up=lambda: True, **small)


def test_the_file_route_answers_the_row_or_null(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    plan = tmp_path / "plan.pdf"
    plan.write_bytes(b"%PDF")
    _db(tmp_path, [("s1", "assistant", f"MEDIA:{plan}\nMEDIA:/root/gone.pdf")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)

    def ask(path):
        return client.get(f"{BASE}/artifacts/file", params={"path": path})

    assert ask(str(plan)).json()["file"]["size"] == 4
    assert ask("/root/gone.pdf").json()["file"]["exists"] is False
    assert ask("/etc/passwd").json() == {"ok": True, "file": None}
    assert ask("plan.pdf").status_code == 400
    assert client.get(f"{BASE}/artifacts/file").status_code == 422

    def slow(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(index, "find_file", slow)
    late = ask(str(plan))
    assert late.status_code == 504 and late.json()["detail"].startswith("Finding that file")


def test_a_profile_without_a_store_has_no_artifacts(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path / "missing")
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    assert api.workspace.list_artifacts() == {"items": [], "next_before": None}


def test_a_newer_mention_the_filter_leaves_out_keeps_an_older_one(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "assistant", "MEDIA:/root/plan.pdf"), ("s2", "assistant", "again MEDIA:/root/plan.pdf")],
               sessions=[("s1", "Budget review"), ("s2", "Weekend trip")])
    items = _list(conn, query="budget")["items"]
    assert [(i["name"], i["session_title"]) for i in items] == [("plan.pdf", "Budget review")]


def test_a_links_host_leaves_out_credentials(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "assistant", "See https://user:secret@Example.com/")])
    item = _list(conn)["items"][0]
    assert item["host"] == "example.com" and item["name"] == "example.com"
    assert "secret" not in item["name"] and item["url"] == "https://Example.com/"


def test_the_route_turns_a_request_away_while_both_reads_run(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    _db(tmp_path, [("s1", "assistant", "MEDIA:/root/map.png")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    assert api.workspace._artifacts_slots.acquire(blocking=False) and api.workspace._artifacts_slots.acquire(blocking=False)
    try:
        assert client.get(f"{BASE}/artifacts").status_code == 503
    finally:
        api.workspace._artifacts_slots.release()
        api.workspace._artifacts_slots.release()
    # Every finished read gave its slot back.
    for _ in range(3):
        assert client.get(f"{BASE}/artifacts").status_code == 200
    assert api.workspace._artifacts_slots.acquire(blocking=False) and api.workspace._artifacts_slots.acquire(blocking=False)
    api.workspace._artifacts_slots.release()
    api.workspace._artifacts_slots.release()


def test_one_lineage_budget_covers_every_chain(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    sessions = [(f"a{n}", "", 0, f"a{n + 1}" if n < 299 else None) for n in range(300)]
    conn = _db(tmp_path, [("a0", "assistant", "MEDIA:/root/a.png")], sessions=sessions)
    assert len(index.lineage(conn, ["a0", "a5"])) <= index.MAX_LINEAGE


def test_unusable_chat_ids_list_nothing(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    _db(tmp_path, [("s1", "assistant", "MEDIA:/root/map.png")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    assert api.workspace.list_artifacts(session_ids=["x" * 500, "  "]) == {"items": [], "next_before": None}


def test_a_file_reference_in_a_code_block_is_not_an_attachment(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "user", "Use it like:\n```\n@file:/root/example.txt\n```\n")])
    assert _list(conn)["items"] == []


def test_a_malformed_link_or_timestamp_skips_only_its_own_row(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "assistant", "MEDIA:/root/a.png"), ("s1", "assistant", "see https://[::1 in the log")])
    conn.close()
    raw = sqlite3.connect(tmp_path / "state.db")
    raw.execute("UPDATE messages SET timestamp = 'soon' WHERE id = 1")
    raw.commit()
    raw.close()
    items = _list(index.open_db(tmp_path))["items"]
    assert [i["name"] for i in items] == ["a.png"] and items[0]["timestamp"] == 0.0


def test_tool_results_under_every_producer_key_are_read(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [
        ("s1", "tool", json.dumps({"saved_to": "/root/b.wav"}), None, "text_to_speech"),
        ("s1", "tool", json.dumps({"files_created": ["/root/a.png"]}), None, "generate_image"),
        ("s1", "tool", json.dumps({"output_file": "/root/c.pdf"}), None, "export_report"),
    ])
    assert sorted(i["name"] for i in _list(conn)["items"]) == ["a.png", "b.wav", "c.pdf"]


def test_image_generate_pictures_are_listed(tmp_path, monkeypatch):
    # image_generate reports its picture under "image": a cached file, or a
    # hosted URL from a provider that doesn't download it.
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [
        ("s1", "tool", json.dumps({"success": True, "image": "/root/.hermes/cache/images/cat.png",
                                   "model": "gpt-image-2", "prompt": "a cat"}), None, "image_generate"),
        ("s1", "tool", json.dumps({"success": True, "image": "https://fal.media/files/dog_",
                                   "model": "flux"}), None, "image_generate"),
        ("s1", "tool", json.dumps({"success": False, "image": None, "error": "no provider"}), None,
         "image_generate"),
    ])
    items = {i.get("path") or i.get("url"): i for i in _list(conn)["items"]}
    assert set(items) == {"/root/.hermes/cache/images/cat.png", "https://fal.media/files/dog_"}
    assert items["/root/.hermes/cache/images/cat.png"]["kind"] == "image"
    assert items["https://fal.media/files/dog_"]["kind"] == "image"
    assert items["/root/.hermes/cache/images/cat.png"]["source"] == "written"
    assert items["https://fal.media/files/dog_"]["source"] == "link"


def test_one_message_cannot_overflow_the_page(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    links = " ".join(f"https://example.com/{n}" for n in range(5000))
    conn = _db(tmp_path, [("s1", "assistant", links)])
    page = index.list_artifacts(conn, limit=10)
    assert len(page["items"]) <= index.MAX_LIMIT, len(page["items"])


def test_one_message_cannot_make_a_page_stat_thousands_of_files(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    tags = "\n".join(f"MEDIA:/root/out/{n}.png" for n in range(5000))
    conn = _db(tmp_path, [("s1", "assistant", tags)])
    statted = []
    page = index.list_artifacts(conn, limit=10, stat=lambda path: statted.append(path) or 1)
    assert len(page["items"]) <= index.MAX_LIMIT
    assert len(statted) <= index.MAX_LIMIT, len(statted)


def test_missing_files_can_be_left_out_and_links_stay(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    kept = tmp_path / "out" / "kept.pdf"
    kept.parent.mkdir()
    kept.write_bytes(b"pdf")
    conn = _db(tmp_path / "home", [("s1", "assistant", f"MEDIA:{kept}"),
                                   ("s1", "assistant", f"MEDIA:{tmp_path / 'gone.pdf'}"),
                                   ("s1", "assistant", "See https://example.com/a")])
    every = index.list_artifacts(conn)["items"]
    assert [i["name"] for i in every] == ["example.com/a", "gone.pdf", "kept.pdf"]
    present = index.list_artifacts(conn, include_missing=False)["items"]
    assert [i["name"] for i in present] == ["example.com/a", "kept.pdf"]


def test_a_missing_file_is_statted_once_while_left_out(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "assistant", "MEDIA:/root/gone.pdf"), ("s2", "assistant", "again MEDIA:/root/gone.pdf")])
    statted = []
    page = index.list_artifacts(conn, include_missing=False, stat=lambda path: statted.append(path) or None)
    assert page["items"] == [] and statted == ["/root/gone.pdf"]


def test_a_machine_that_cannot_check_a_file_says_nothing_and_keeps_it(tmp_path, monkeypatch):
    # notifier#1362: an SSH profile's files live on its own machine, so this
    # host must not call them gone (nor invent a size).
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [("s1", "assistant", "MEDIA:/srv/app/report.pdf"),
                          ("s1", "assistant", "See https://example.com/a")])
    rows = {i["name"]: i for i in index.list_artifacts(conn, stat=None)["items"]}
    report = rows["report.pdf"]
    assert "exists" not in report and "size" not in report
    # missing=hide leaves it in: existence was never checked.
    assert [i["name"] for i in index.list_artifacts(conn, stat=None, include_missing=False)["items"]] == [
        "example.com/a", "report.pdf"]


def test_the_route_hides_missing_files_on_request(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    _db(tmp_path, [("s1", "assistant", f"MEDIA:{tmp_path / 'gone.png'}")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    assert [i["name"] for i in client.get(f"{BASE}/artifacts?missing=show").json()["items"]] == ["gone.png"]
    assert client.get(f"{BASE}/artifacts?missing=hide").json()["items"] == []
    assert client.get(f"{BASE}/artifacts?missing=bogus").status_code == 400


# --- A file a reply names (hermes-conduit#1809) -----------------------------


def _read_call(path):
    return json.dumps([{"function": {"name": "read_file", "arguments": json.dumps({"path": path})}}])


def test_a_bare_name_resolves_to_the_path_the_chat_read_it_at(tmp_path):
    real = tmp_path / "yelan-audits" / "hermes-conduit" / "Conduit" / "Services"
    real.mkdir(parents=True)
    (real / "AppState.swift").write_text("x")
    (tmp_path / "MyAppState.swift").write_text("x")
    conn = _db(tmp_path / "home", [
        ("s1", "assistant", "", _read_call(str(tmp_path / "MyAppState.swift"))),
        ("s1", "assistant", "", _read_call(str(real / "AppState.swift"))),
        ("s1", "assistant", "The fix is in `AppState.swift`."),
    ])
    found = index.resolve_name(conn, ["s1"], "AppState.swift", exists=lambda p: pathlib.Path(p).is_file())
    assert found == {"path": str(real / "AppState.swift"), "via": "chat"}
    rel = index.resolve_name(conn, ["s1"], "./Services/AppState.swift", exists=lambda p: pathlib.Path(p).is_file())
    assert rel["path"] == str(real / "AppState.swift")
    # A name that only ends the same way isn't the file.
    assert index.resolve_name(conn, ["s1"], "pState.swift", exists=lambda p: True) == {"path": None}


def test_the_newest_existing_mention_wins_and_tool_output_counts(tmp_path):
    old = tmp_path / "old" / "report.json"
    new = tmp_path / "new" / "report.json"
    for path in (old, new):
        path.parent.mkdir(parents=True)
        path.write_text("{}")
    gone = tmp_path / "gone" / "report.json"
    conn = _db(tmp_path / "home", [
        ("s1", "tool", f"{old}:12: match", None, "terminal"),
        ("s1", "tool", json.dumps({"output": f"wrote {new}"}), None, "terminal"),
        ("s1", "assistant", f"Also tried {gone}."),
    ])
    found = index.resolve_name(conn, ["s1"], "report.json", exists=lambda p: pathlib.Path(p).is_file())
    assert found["path"] == str(new)


def test_the_chats_folder_comes_first_and_lineage_is_read(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, parent_session_id TEXT, cwd TEXT)")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
                 " content TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL)")
    conn.execute("INSERT INTO sessions VALUES ('parent', 't', NULL, ?)", (str(tmp_path / "work"),))
    conn.execute("INSERT INTO sessions VALUES ('child', 't', 'parent', NULL)")
    conn.execute("INSERT INTO messages (session_id, role, content) VALUES ('parent', 'assistant', ?)",
                 (f"see {tmp_path}/elsewhere/notes.md",))
    conn.commit()
    conn.close()
    (tmp_path / "work" / "docs").mkdir(parents=True)
    (tmp_path / "work" / "docs" / "notes.md").write_text("x")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "notes.md").write_text("x")
    db = index.open_db(home)
    check = lambda p: pathlib.Path(p).is_file()  # noqa: E731
    assert index.resolve_name(db, ["child"], "docs/notes.md", exists=check) == {
        "path": str(tmp_path / "work" / "docs" / "notes.md"), "via": "folder"}
    assert index.resolve_name(db, ["child"], "notes.md", exists=check) == {
        "path": str(tmp_path / "elsewhere" / "notes.md"), "via": "chat"}


def _folders_db(home, rows):
    home.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, parent_session_id TEXT, cwd TEXT,"
                 " git_repo_root TEXT)")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
                 " content TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL)")
    conn.executemany("INSERT INTO sessions VALUES (?, 't', NULL, ?, ?)", rows)
    conn.commit()
    conn.close()
    return index.open_db(home)


def test_a_project_chat_in_a_subfolder_finds_a_link_from_the_repos_top(tmp_path):
    # hermes-conduit#1809: Hermes puts a chat in a project when its folder is
    # anywhere inside it, and replies name files from the repository's top.
    repo = tmp_path / "acme"
    (repo / "docs" / "specs").mkdir(parents=True)
    (repo / "docs" / "specs" / "plan.md").write_text("x")
    (repo / "app").mkdir()
    (repo / "app" / "README.md").write_text("x")
    (repo / "README.md").write_text("x")
    db = _folders_db(tmp_path / "home", [("s1", str(repo / "app"), str(repo))])
    check = lambda p: pathlib.Path(p).is_file()  # noqa: E731
    assert index.resolve_name(db, ["s1"], "docs/specs/plan.md", exists=check) == {
        "path": str(repo / "docs" / "specs" / "plan.md"), "via": "folder"}
    # The chat's own folder still comes first.
    assert index.resolve_name(db, ["s1"], "README.md", exists=check)["path"] == str(repo / "app" / "README.md")


def test_a_chat_with_no_folder_joins_the_terminal_folder(tmp_path):
    work = tmp_path / "work"
    (work / "notes").mkdir(parents=True)
    (work / "notes" / "todo.md").write_text("x")
    db = _folders_db(tmp_path / "home", [("s1", None, None), ("s2", str(tmp_path / "other"), None)])
    check = lambda p: pathlib.Path(p).is_file()  # noqa: E731
    assert index.resolve_name(db, ["s1"], "notes/todo.md", exists=check, default_folder=str(work)) == {
        "path": str(work / "notes" / "todo.md"), "via": "folder"}
    # A chat with a folder of its own doesn't fall back to the terminal's,
    # as Hermes' file tools don't.
    assert index.resolve_name(db, ["s2"], "notes/todo.md", exists=check, default_folder=str(work)) == {"path": None}
    # Nor does a relative or blank one count.
    assert index.resolve_name(db, ["s1"], "notes/todo.md", exists=check, default_folder="work") == {"path": None}
    assert index.resolve_name(db, ["s1"], "notes/todo.md", exists=check, default_folder="") == {"path": None}


def test_the_terminal_folder_is_read_from_a_local_terminals_config(tmp_path, monkeypatch):
    config = types.ModuleType("hermes_cli.config")
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config)
    work = tmp_path / "work"
    config.load_config = lambda: {"terminal": {"backend": "local", "cwd": str(work)}}
    assert api.workspace._terminal_folder() == str(work)
    config.load_config = lambda: {"terminal": {"backend": "docker", "cwd": "/workspace"}}
    assert api.workspace._terminal_folder() is None
    config.load_config = lambda: {"terminal": {"cwd": "."}}
    assert api.workspace._terminal_folder() is None
    config.load_config = lambda: {}
    assert api.workspace._terminal_folder() is None
    # Without Hermes' config (an older Hermes), there's no folder to add.
    monkeypatch.setitem(sys.modules, "hermes_cli.config", None)
    assert api.workspace._terminal_folder() is None


def test_nothing_resolves_outside_the_chat_or_past_the_folder(tmp_path):
    conn = _db(tmp_path / "home", [("s2", "assistant", "/root/secret/plan.md")],
               sessions=[("s1", "a"), ("s2", "b")])
    assert index.resolve_name(conn, ["s1"], "plan.md", exists=lambda p: True) == {"path": None}
    assert index.resolve_name(conn, ["s2"], "../plan.md", exists=lambda p: True) == {"path": None}
    assert index.resolve_name(conn, [], "plan.md", exists=lambda p: True) == {"path": None}
    assert index.resolve_name(conn, ["s2"], "", exists=lambda p: True) == {"path": None}
    # A file the chat named that is gone is reported as not found.
    assert index.resolve_name(conn, ["s2"], "plan.md", exists=lambda p: False) == {"path": None}
    # Without a check (an SSH profile), the newest mention is taken.
    assert index.resolve_name(conn, ["s2"], "plan.md")["path"] == "/root/secret/plan.md"


def test_an_absolute_path_is_only_checked(tmp_path):
    conn = _db(tmp_path / "home", [])
    (tmp_path / "a.md").write_text("x")
    check = lambda p: pathlib.Path(p).is_file()  # noqa: E731
    assert index.resolve_name(conn, ["s1"], str(tmp_path / "a.md"), exists=check)["path"] == str(tmp_path / "a.md")
    assert index.resolve_name(conn, ["s1"], str(tmp_path / "b.md"), exists=check)["path"] is None


def _hermes_file_routes(monkeypatch):
    """Hermes' own file routing, as a local install has it."""
    import types
    files = types.ModuleType("hermes_cli.web_routers.files")
    files._fs_backend = lambda profile: None
    files._fs_profile_home = lambda profile: None
    files._is_sensitive_path = lambda path: False
    monkeypatch.setitem(sys.modules, "hermes_cli.web_routers.files", files)


def test_the_resolve_route_reads_the_profile_store(tmp_path, monkeypatch):
    _hermes_file_routes(monkeypatch)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "report.xlsx").write_text("x")
    _db(tmp_path, [("s1", "tool", json.dumps({"file_path": str(tmp_path / "out" / "report.xlsx")}), None,
                    "execute_code")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    body = client.get(f"{BASE}/workspace/resolve", params={"path": "report.xlsx", "session_id": ["gone", "s1"]}).json()
    assert body == {"ok": True, "path": str(tmp_path / "out" / "report.xlsx"), "via": "chat", "isDirectory": False}
    missing = client.get(f"{BASE}/workspace/resolve", params={"path": "nope.xlsx", "session_id": "s1"}).json()
    assert missing == {"ok": True, "path": None}


def test_a_hidden_room_the_chat_came_from_is_not_read(tmp_path):
    conn = _db(tmp_path / "home", [("room", "assistant", "/srv/room/plan.md"),
                                   ("chat", "assistant", "See `plan.md`.")],
               sessions=[("room", "Room", 1), ("chat", "Chat", 0, "room")])
    assert index.resolve_name(conn, ["chat"], "plan.md", exists=lambda p: True) == {"path": None}
    # Asked for by its own id, the hidden session is read.
    assert index.resolve_name(conn, ["room"], "plan.md", exists=lambda p: True)["path"] == "/srv/room/plan.md"


def test_a_windows_path_in_a_tool_call_resolves(tmp_path):
    conn = _db(tmp_path / "home", [
        ("s1", "assistant", "", _read_call("C:\\proj\\Conduit\\AppState.swift")),
        ("s1", "tool", "C:\\proj\\Conduit\\AppStateTests.swift:12: ok", None, "terminal"),
    ])
    assert index.resolve_name(conn, ["s1"], "AppState.swift", exists=lambda p: True) == {
        "path": "C:/proj/Conduit/AppState.swift", "via": "chat"}
    assert index.resolve_name(conn, ["s1"], "Conduit\\AppState.swift", exists=lambda p: True)["path"] == (
        "C:/proj/Conduit/AppState.swift")


def test_the_resolve_route_never_answers_with_a_secret_file(tmp_path, monkeypatch):
    _hermes_file_routes(monkeypatch)
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_rsa").write_text("x")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / ".env").write_text("x")
    _db(tmp_path, [("s1", "tool", f"cat {tmp_path / 'out' / '.env'}", None, "terminal")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    for params in ({"path": str(tmp_path / ".ssh" / "id_rsa")}, {"path": ".env", "session_id": "s1"}):
        assert client.get(f"{BASE}/workspace/resolve", params=params).json() == {"ok": True, "path": None}


def test_the_chats_own_folder_wins_over_a_continuations(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, parent_session_id TEXT, cwd TEXT)")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
                 " content TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL)")
    conn.execute("INSERT INTO sessions VALUES ('sub', 't', 'main', '/tree')")
    conn.execute("INSERT INTO sessions VALUES ('main', 't', NULL, 'C:\\proj')")
    conn.commit()
    conn.close()
    db = index.open_db(home)
    assert index.resolve_name(db, ["main"], "README.md", exists=lambda p: True) == {
        "path": "C:/proj/README.md", "via": "folder"}


def test_without_hermes_routing_the_resolve_route_refuses(tmp_path, monkeypatch):
    _db(tmp_path, []).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_routers.files", None)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    assert client.get(f"{BASE}/workspace/resolve", params={"path": "a.md", "session_id": "s1"}).status_code == 501


def test_a_chat_without_a_folder_skips_the_join(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    conn = sqlite3.connect(home / "state.db")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, parent_session_id TEXT, cwd TEXT)")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
                 " content TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL)")
    conn.execute("INSERT INTO sessions VALUES ('s1', 't', NULL, NULL)")
    conn.execute("INSERT INTO sessions VALUES ('s2', 't', NULL, '/')")
    conn.execute("INSERT INTO sessions VALUES ('s3', 't', NULL, 'C:\\')")
    conn.execute("INSERT INTO messages (session_id, role, content) VALUES ('s1', 'tool', '/srv/app/README.md')")
    conn.execute("INSERT INTO messages (session_id, role, content) VALUES ('s2', 'tool', '/srv/app/README.md')")
    conn.execute("INSERT INTO messages (session_id, role, content) VALUES ('s3', 'tool', '/srv/app/README.md')")
    conn.commit()
    conn.close()
    db = index.open_db(home)
    # Unchecked (an SSH profile): the chat's own path, never /README.md.
    for sid in ("s1", "s2", "s3"):
        assert index.resolve_name(db, [sid], "README.md") == {"path": "/srv/app/README.md", "via": "chat"}


def test_a_url_ending_in_the_name_is_not_a_file(tmp_path):
    conn = _db(tmp_path / "home", [("s1", "assistant", "Mirror: https://mirror.example/AppState.swift")])
    assert index.resolve_name(conn, ["s1"], "AppState.swift", exists=lambda p: True) == {"path": None}
    assert index.resolve_name(conn, ["s1"], "//mirror.example/AppState.swift", exists=lambda p: True) == {"path": None}


def test_a_quoted_path_with_spaces_or_brackets_is_read_whole(tmp_path):
    conn = _db(tmp_path / "home", [
        ("s1", "assistant", "", _read_call("/Users/me/My Project/AppState.swift")),
        ("s1", "tool", 'saved "/Users/me/Reports (2026)/Report (final).pdf"', None, "terminal"),
        ("s1", "assistant", "Wrote `/Users/me/My Project/notes v2.md`."),
    ])
    check = lambda p: True  # noqa: E731
    # Never a piece of it (/Project/AppState.swift).
    assert index.resolve_name(conn, ["s1"], "AppState.swift", exists=check) == {
        "path": "/Users/me/My Project/AppState.swift", "via": "chat"}
    # A quote that only starts with a path still names it.
    said = _db(tmp_path / "home2", [("s1", "assistant", '"/srv/app/plan.md has been updated"')])
    assert index.resolve_name(said, ["s1"], "plan.md", exists=check)["path"] == "/srv/app/plan.md"
    # A quote holding two paths is two paths, even unchecked (an SSH profile).
    moved = _db(tmp_path / "home3", [("s1", "tool", json.dumps({"message": "/srv/old.md moved to /srv/new.md"}),
                                      None, "terminal")])
    assert index.resolve_name(moved, ["s1"], "new.md")["path"] == "/srv/new.md"
    assert index.resolve_name(moved, ["s1"], "old.md")["path"] == "/srv/old.md"
    joined = _db(tmp_path / "home5", [("s1", "tool", json.dumps({"detail": "/srv/other.md,/b/plan.md"}), None,
                                       "terminal")])
    assert index.resolve_name(joined, ["s1"], "plan.md")["path"] == "/b/plan.md"
    # Unchecked (an SSH profile), quoted prose is never taken for a path.
    prose = _db(tmp_path / "home6", [("s1", "tool", json.dumps({"detail": "/srv/app moved to backup/old.md"}),
                                      None, "terminal")])
    assert index.resolve_name(prose, ["s1"], "old.md") == {"path": None}
    # Checked, a quoted run the host doesn't have falls back to its pieces,
    # and a piece of a folder's name (/Project/AppState.swift) isn't one.
    spaced = _db(tmp_path / "home7", [("s1", "tool", '"/srv/app moved to /w/AppState.swift"', None, "terminal"),
                                      ("s1", "tool", '"/Users/me/My Project/AppState.swift"', None, "terminal")])
    assert index.resolve_name(spaced, ["s1"], "AppState.swift",
                              exists=lambda p: p == "/w/AppState.swift")["path"] == "/w/AppState.swift"
    renamed = _db(tmp_path / "home4", [("s1", "tool", json.dumps({"detail": "/srv/old.md renamed to backup/old.md"}),
                                        None, "terminal")])
    assert index.resolve_name(renamed, ["s1"], "old.md")["path"] == "/srv/old.md"
    assert index.resolve_name(conn, ["s1"], "Report (final).pdf", exists=check)["path"] == (
        "/Users/me/Reports (2026)/Report (final).pdf")
    assert index.resolve_name(conn, ["s1"], "notes v2.md", exists=check)["path"] == "/Users/me/My Project/notes v2.md"


def test_a_name_ending_in_punctuation_still_matches(tmp_path):
    conn = _db(tmp_path / "home", [
        ("s1", "tool", "wrote /notes/report_ and /notes/why?", None, "terminal"),
        ("s1", "tool", "then /logs/build_. And /q/wow!.", None, "terminal"),
        ("s1", "assistant", "See /srv/app/plan.md."),
    ])
    check = lambda p: True  # noqa: E731
    assert index.resolve_name(conn, ["s1"], "report_", exists=check)["path"] == "/notes/report_"
    assert index.resolve_name(conn, ["s1"], "why?", exists=check)["path"] == "/notes/why?"
    assert index.resolve_name(conn, ["s1"], "build_", exists=check)["path"] == "/logs/build_"
    assert index.resolve_name(conn, ["s1"], "wow!", exists=check)["path"] == "/q/wow!"
    # A sentence's full stop is still not the name's.
    assert index.resolve_name(conn, ["s1"], "plan.md", exists=check)["path"] == "/srv/app/plan.md"


def _resolve_client(tmp_path, monkeypatch, rows):
    _hermes_file_routes(monkeypatch)
    _db(tmp_path / "home", rows).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path / "home")
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_a_hosted_install_never_answers_outside_its_locked_root(tmp_path, monkeypatch):
    import types
    root = tmp_path / "root"
    (root / "out").mkdir(parents=True)
    (root / "out" / "a.md").write_text("x")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "b.md").write_text("x")
    (root / "link.md").symlink_to(tmp_path / "outside" / "b.md")
    server_files = types.ModuleType("hermes_cli.web_server_files")
    server_files._managed_files_policy = lambda *a, **k: types.SimpleNamespace(locked_root=root)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_files", server_files)
    client = _resolve_client(tmp_path, monkeypatch, [
        ("s1", "tool", f"{root / 'out' / 'a.md'} {tmp_path / 'outside' / 'b.md'} {root / 'link.md'}", None,
         "terminal")])

    def resolve(name):
        return client.get(f"{BASE}/workspace/resolve", params={"path": name, "session_id": "s1"}).json()["path"]

    assert resolve("a.md") == str(root / "out" / "a.md")
    assert resolve("b.md") is None
    assert resolve(str(tmp_path / "outside" / "b.md")) is None
    # A link inside the root to a file outside it is outside.
    assert resolve("link.md") is None


def test_a_docker_profiles_paths_are_checked_where_the_host_keeps_them(tmp_path, monkeypatch):
    import types
    host = tmp_path / "sandbox"
    (host / "workspace").mkdir(parents=True)
    (host / "workspace" / "out.csv").write_text("x")
    server_files = types.ModuleType("hermes_cli.web_server_files")

    def agent_fs_path(path, profile_home=None):
        text = str(path)
        return pathlib.Path(str(host) + text) if text.startswith("/workspace/") else pathlib.Path(text)

    server_files._agent_fs_path = agent_fs_path
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_files", server_files)
    client = _resolve_client(tmp_path, monkeypatch, [
        ("s1", "tool", "wrote /workspace/out.csv and /workspace/gone.csv", None, "terminal")])
    body = client.get(f"{BASE}/workspace/resolve", params={"path": "out.csv", "session_id": "s1"}).json()
    # Answered in the agent's own path, which the Folder maps again.
    assert body["path"] == "/workspace/out.csv"
    gone = client.get(f"{BASE}/workspace/resolve", params={"path": "gone.csv", "session_id": "s1"}).json()
    assert gone["path"] is None


def test_an_ssh_profiles_artifacts_are_not_called_gone(tmp_path, monkeypatch):
    # notifier#1362: the files are on the profile's SSH machine, which this
    # host never consults here, so the rows say nothing instead of "gone".
    _no_gateway(monkeypatch)
    _hermes_file_routes(monkeypatch)
    monkeypatch.setattr(sys.modules["hermes_cli.web_routers.files"], "_fs_backend", lambda profile: object())
    _db(tmp_path, [("s1", "assistant", "MEDIA:/srv/app/report.pdf")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)

    for query in ("", "?missing=hide"):
        items = client.get(f"{BASE}/artifacts{query}").json()["items"]
        assert [i["name"] for i in items] == ["report.pdf"]
        assert "exists" not in items[0] and "size" not in items[0]
    # The Folder's lookup for the same file already treats it as there.
    resolved = client.get(f"{BASE}/workspace/resolve",
                          params={"path": "/srv/app/report.pdf", "session_id": "s1"}).json()
    assert resolved["path"] == "/srv/app/report.pdf"
    # The same row on a host-local profile, where the file really is gone,
    # is hidden as before.
    monkeypatch.setattr(sys.modules["hermes_cli.web_routers.files"], "_fs_backend", lambda profile: None)
    assert client.get(f"{BASE}/artifacts?missing=hide").json()["items"] == []


def test_a_sandbox_profiles_files_are_statted_where_the_host_keeps_them(tmp_path, monkeypatch):
    # notifier#1362: a chat names the sandbox's container path; Hermes maps it
    # to the host mount the Folder reads, so the row says it is there.
    _no_gateway(monkeypatch)
    host = tmp_path / "sandbox"
    (host / "workspace" / "out").mkdir(parents=True)
    (host / "workspace" / "out" / "report.pdf").write_bytes(b"12345")
    _hermes_file_routes(monkeypatch)
    server_files = types.ModuleType("hermes_cli.web_server_files")
    server_files._managed_files_policy = lambda *a, **k: types.SimpleNamespace(locked_root=None)

    def agent_fs_path(path, profile_home=None):
        text = str(path)
        return pathlib.Path(str(host) + text) if text.startswith("/workspace/") else pathlib.Path(text)

    server_files._agent_fs_path = agent_fs_path
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_files", server_files)
    _db(tmp_path, [("s1", "assistant", "MEDIA:/workspace/out/report.pdf")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    item = TestClient(app).get(f"{BASE}/artifacts").json()["items"][0]
    assert item["exists"] is True and item["size"] == 5


def test_an_ssh_profile_never_takes_quoted_prose_for_a_path(tmp_path, monkeypatch):
    client = _resolve_client(tmp_path, monkeypatch, [
        ("s1", "tool", json.dumps({"message": "/srv/app moved to backup/old.md"}), None, "terminal"),
        ("s1", "tool", '"/srv/My Project/notes.md"', None, "terminal")])
    # The profile's files are on its SSH machine: nothing here checks them.
    monkeypatch.setattr(sys.modules["hermes_cli.web_routers.files"], "_fs_backend", lambda profile: object())

    def resolve(name):
        return client.get(f"{BASE}/workspace/resolve", params={"path": name, "session_id": "s1"}).json()["path"]

    assert resolve("old.md") is None
    # Unchecked, a quoted path with a space is left out too.
    assert resolve("notes.md") is None


def test_a_quoted_path_with_an_apostrophe_is_read_whole(tmp_path):
    conn = _db(tmp_path / "home", [
        ("s1", "assistant", "", _read_call("/Users/me/John's Projects/AppState.swift")),
        ("s1", "assistant", "Saved `/Users/me/Ann's/notes.md`."),
    ])
    check = lambda p: True  # noqa: E731
    assert index.resolve_name(conn, ["s1"], "AppState.swift", exists=check)["path"] == (
        "/Users/me/John's Projects/AppState.swift")
    assert index.resolve_name(conn, ["s1"], "notes.md", exists=check)["path"] == "/Users/me/Ann's/notes.md"


def test_an_ssh_profile_never_opens_a_piece_of_a_quoted_bracket_path(tmp_path, monkeypatch):
    client = _resolve_client(tmp_path, monkeypatch, [
        ("s1", "tool", '"/Users/me/Reports (2026)/AppState.swift"', None, "terminal")])
    monkeypatch.setattr(sys.modules["hermes_cli.web_routers.files"], "_fs_backend", lambda profile: object())
    body = client.get(f"{BASE}/workspace/resolve", params={"path": "AppState.swift", "session_id": "s1"}).json()
    assert body["path"] is None, "never /AppState.swift"


def test_a_quoted_run_with_a_path_in_brackets_still_names_it(tmp_path):
    conn = _db(tmp_path / "home", [("s1", "tool", '"/a/b.md (/c/d.md)"', None, "terminal")])
    assert index.resolve_name(conn, ["s1"], "d.md", exists=lambda p: True)["path"] == "/c/d.md"


def test_a_quoted_path_whose_folder_ends_in_a_separator_is_tried_whole(tmp_path):
    real = {"/data/a;/b/old.md", "/b/old.md", "/x/old.md"}
    conn = _db(tmp_path / "home", [
        ("s1", "tool", '"/data/a;/b/old.md"', None, "terminal"),
        ("s3", "assistant", 'Moved it to "/data/a;/b/old.md."'),
        ("s2", "tool", '"/x/old.md, /y/old.md"', None, "terminal"),
    ])
    assert index.resolve_name(conn, ["s1"], "old.md", exists=real.__contains__)["path"] == "/data/a;/b/old.md"
    assert index.resolve_name(conn, ["s3"], "old.md", exists=real.__contains__)["path"] == "/data/a;/b/old.md"
    # Two paths: the whole run isn't a file, so its pieces still answer.
    assert index.resolve_name(conn, ["s2"], "old.md", exists=real.__contains__)["path"] == "/x/old.md"


def test_the_resolve_route_finds_a_link_in_the_terminal_folder(tmp_path, monkeypatch):
    # The route hands resolve_name the profile's terminal folder; the helper's
    # store keeps no cwd column, so no chat has a folder of its own.
    work = tmp_path / "work"
    (work / "notes").mkdir(parents=True)
    (work / "notes" / "todo.md").write_text("x")
    config = types.ModuleType("hermes_cli.config")
    config.load_config = lambda: {"terminal": {"backend": "local", "cwd": str(work)}}
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config)
    client = _resolve_client(tmp_path, monkeypatch, [("s1", "assistant", "Wrote `notes/todo.md`.")])
    body = client.get(f"{BASE}/workspace/resolve", params={"path": "notes/todo.md", "session_id": "s1"}).json()
    assert body == {"ok": True, "path": str(work / "notes" / "todo.md"), "via": "folder", "isDirectory": False}


def test_a_cron_reports_files_are_its_deliveries(tmp_path, monkeypatch):
    # The plugin writes a cron report into a Bot Chat as a user row whose
    # delivered files are @image:/@file: lines (issue 581): they list as the
    # run's deliveries, pictures too, and an example in code stays out.
    _no_gateway(monkeypatch)
    note = ('[Cron job "Quiz" report: shown in the chat, no reply asked for]\n\n'
            "@image:/cards/quiz.png\nQuiz: kapott?\n@file:`/var/mit leer.pdf`\n"
            "See @image:/inline.png here.\n```\n@image:/example.png\n```")
    conn = _db(tmp_path, [("s1", "user", note), ("s1", "user", "@image:/root/uploads/selfie.png\nhi")])
    items = _list(conn)["items"]
    assert sorted((i["source"], i["kind"], i["path"]) for i in items) == [
        ("delivered", "document", "/var/mit leer.pdf"),
        ("delivered", "image", "/cards/quiz.png"),
    ]


def test_a_cron_report_with_only_a_picture_lists_it(tmp_path, monkeypatch):
    # A report whose one file is a picture has no @file: line: the query
    # still reads it, and a message that only starts like a report doesn't
    # list its pictures as deliveries.
    _no_gateway(monkeypatch)
    note = '[Cron job "Cam" report: shown in the chat, no reply asked for]\n\n@image:/cam/now.jpg'
    lookalike = '[Cron job "Cam" was late]\n@image:/root/uploads/mine.png'
    conn = _db(tmp_path, [("s1", "user", note), ("s1", "user", lookalike)])
    assert [(i["source"], i["kind"], i["path"]) for i in _list(conn)["items"]] == [
        ("delivered", "image", "/cam/now.jpg"),
    ]


def test_a_cron_report_a_compaction_folded_its_summary_into_still_lists_its_files(tmp_path, monkeypatch):
    # Hermes folds a compaction's summary into the first row it keeps when
    # no role alternates, and a cron note is often that row: its files are
    # still the run's deliveries, and a file the summary names is nobody's
    # attachment. Both shapes Hermes writes, and a user's own folded turn.
    _no_gateway(monkeypatch)
    summary = "Earlier the user sent @file:/root/uploads/old.pdf and asked about @image:/root/old.png"
    after = (f"{index.MERGED_PRIOR_HEADER}\n"
             '[Cron job "Quiz" report: shown in the chat, no reply asked for]\n\n@image:/cards/quiz.png\n'
             f"@file:/var/quiz.pdf\n\n{index.MERGED_SUMMARY_DELIMITER}\n\n{summary}\n\n{index.SUMMARY_END_MARKER}")
    before = (f"{summary}\n\n{index.SUMMARY_END_MARKER}\n\n"
              '[Cron job "Cam" report: shown in the chat, no reply asked for]\n\n@image:/cam/now.jpg')
    own = f"{summary}\n\n{index.SUMMARY_END_MARKER}\n\nread @file:/root/uploads/mine.txt please"
    conn = _db(tmp_path, [("s1", "user", after), ("s1", "user", before), ("s1", "user", own)])
    assert sorted((i["source"], i["kind"], i["path"]) for i in _list(conn)["items"]) == [
        ("attached", "document", "/root/uploads/mine.txt"),
        ("delivered", "document", "/var/quiz.pdf"),
        ("delivered", "image", "/cam/now.jpg"),
        ("delivered", "image", "/cards/quiz.png"),
    ]


def test_a_folded_picture_only_report_and_a_long_one_still_list(tmp_path, monkeypatch):
    # A folded report whose one file is a picture, under a summary that
    # names no file: only the query's cron term finds the row. And a
    # summary or a report longer than the scan reads doesn't turn the
    # row's files into the user's.
    _no_gateway(monkeypatch)
    picture = (f"Earlier they talked.\n\n{index.SUMMARY_END_MARKER}\n\n"
               '[Cron job "Cam" report: shown in the chat, no reply asked for]\n\n@image:/cam/now.jpg')
    filler = "x" * (index.MAX_SCAN_CHARS + 10)
    long_summary = (f"@file:/root/uploads/old.pdf {filler}\n\n{index.SUMMARY_END_MARKER}\n\n"
                    '[Cron job "Late" report: shown in the chat, no reply asked for]\n\n@file:/var/late.pdf')
    long_report = (f"{index.MERGED_PRIOR_HEADER}\n"
                   '[Cron job "Long" report: shown in the chat, no reply asked for]\n\n@file:/var/long.pdf\n'
                   f"{filler}\n\n{index.MERGED_SUMMARY_DELIMITER}\n\nsummary\n\n{index.SUMMARY_END_MARKER}")
    conn = _db(tmp_path, [("s1", "user", picture), ("s1", "user", long_summary), ("s1", "user", long_report)])
    assert sorted((i["source"], i["kind"], i["path"]) for i in _list(conn)["items"]) == [
        ("delivered", "document", "/var/late.pdf"),
        ("delivered", "document", "/var/long.pdf"),
        ("delivered", "image", "/cam/now.jpg"),
    ]


def test_a_context_engines_summary_names_nobodys_files(tmp_path, monkeypatch):
    # LCM-X stores its summary as a user row headed "[Session Arc Summary
    # (d1, node 22)]", and a compaction carries it forward as a fresh row:
    # the files it names are nobody's attachments. A row it merged with keeps
    # its own copy. One that only quotes a header is the user's own.
    _no_gateway(monkeypatch)
    carrier = ("[Session Arc Summary (d1, node 22)]\nThe user sent @file:/root/uploads/old.pdf\n"
               "[Expand for details: about: old.pdf]\n\nread @file:/root/uploads/merged.txt")
    quoted = "about [Recent Summary (d0, node 3)]\nread @file:/root/uploads/mine.txt"
    conn = _db(tmp_path, [("s1", "user", carrier), ("s1", "user", quoted)])
    assert [(i["source"], i["path"]) for i in _list(conn)["items"]] == [("attached", "/root/uploads/mine.txt")]


def test_hermes_summary_in_a_reply_delivers_nothing(tmp_path, monkeypatch):
    # Hermes folds its handoff into the reply it keeps, or stores it alone as
    # a reply or a user row: what the summary recalls was delivered back then,
    # and the reply's own words still deliver theirs.
    _no_gateway(monkeypatch)
    folded = ("[PRIOR CONTEXT \u2014 for reference only; not a new message]\nHere MEDIA:/root/out/new.png\n\n"
              "[END OF PRIOR CONTEXT \u2014 COMPACTION SUMMARY BELOW]\n\n[CONTEXT COMPACTION] Sent MEDIA:/root/out/old.png")
    alone = "[CONTEXT COMPACTION \u2014 REFERENCE ONLY] Earlier, MEDIA:/root/out/older.png"
    asked = "[CONTEXT SUMMARY]: The user sent @file:/root/uploads/old.pdf"
    conn = _db(tmp_path, [("s1", "assistant", folded), ("s1", "assistant", alone), ("s1", "user", asked)])
    assert [(i["source"], i["path"]) for i in _list(conn)["items"]] == [("delivered", "/root/out/new.png")]


def test_the_summary_header_is_one_pattern_everywhere():
    # Pulse, the work coordination and the files list tell a context
    # engine's summary by the same header, LCM-X's own
    # (engine.py _LCM_SUMMARY_PART_HEADER_RE).
    assert f'LCM_SUMMARY_HEADER = re.compile(r"{index.LCM_SUMMARY_HEADER.pattern}")' in (
        ROOT / "work_coord.py").read_text(encoding="utf-8")
    for header in ("[Recent Summary (d0, node 342)]\n", "[Session Arc Summary (d1, node 22)]\n",
                   "[Durable Summary (d2, node 7)]\n", "[Depth-4 Summary (d4, node 9001)]\n"):
        assert index.LCM_SUMMARY_HEADER.match(header)
    assert not index.LCM_SUMMARY_HEADER.match("[Session Arc Summary quoted]\n")


def test_a_folder_link_resolves_from_a_path_inside_it_and_says_its_a_folder(tmp_path, monkeypatch):
    # Desktop issue 686: a reply named `.agents/skills/link-para-skill/`, a
    # folder in the project the agent worked in, not in the chat's own
    # folder; the chat's tool calls wrote a file inside it.
    skill = tmp_path / "project" / ".agents" / "skills" / "link-para-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("x")
    client = _resolve_client(tmp_path, monkeypatch, [
        ("s1", "assistant", "", json.dumps([{"function": {"name": "write_file", "arguments": json.dumps(
            {"path": str(skill / "SKILL.md")})}}])),
        ("s1", "assistant", "Created `.agents/skills/link-para-skill/`."),
    ])

    def resolve(name):
        return client.get(f"{BASE}/workspace/resolve", params={"path": name, "session_id": "s1"}).json()

    assert resolve(".agents/skills/link-para-skill/") == {
        "ok": True, "path": str(skill), "via": "chat", "isDirectory": True}
    assert resolve("link-para-skill/SKILL.md") == {
        "ok": True, "path": str(skill / "SKILL.md"), "via": "chat", "isDirectory": False}
    # A folder that only shares the name's start isn't it.
    assert resolve("skills/link-para")["path"] is None



class _SshShell:
    """Hermes' SSH adapter, run against this machine's shell."""

    def normalize(self, text):
        return text

    def _execute(self, command, *, stdin_data=None, timeout=None):
        import subprocess
        done = subprocess.run(["sh", "-c", command], input=stdin_data, capture_output=True, text=True,
                              timeout=timeout or 30)
        return {"output": done.stdout + done.stderr, "returncode": done.returncode}


def test_an_ssh_profile_asks_its_machine_whether_a_named_path_is_a_folder(tmp_path, monkeypatch):
    # notifier#1139: a folder named without its trailing slash still opens as a folder.
    (tmp_path / "skills" / "x").mkdir(parents=True)
    (tmp_path / "notes.md").write_text("x")
    client = _resolve_client(tmp_path, monkeypatch, [
        ("s1", "assistant", f"Made `{tmp_path}/skills/x` and wrote `{tmp_path}/notes.md`.")])
    monkeypatch.setattr(sys.modules["hermes_cli.web_routers.files"], "_fs_backend", lambda profile: _SshShell())

    def resolve(name):
        return client.get(f"{BASE}/workspace/resolve", params={"path": name, "session_id": "s1"}).json()

    folder = resolve("skills/x")
    assert folder["path"] == f"{tmp_path}/skills/x" and folder["isDirectory"] is True
    file = resolve("notes.md")
    assert file["path"] == f"{tmp_path}/notes.md" and file["isDirectory"] is False


def test_an_ssh_machine_that_doesnt_answer_falls_back_to_the_names_slash(tmp_path, monkeypatch):
    client = _resolve_client(tmp_path, monkeypatch, [("s1", "assistant", "Made `/srv/app/skills/x/`.")])

    class Down(_SshShell):
        def _execute(self, command, *, stdin_data=None, timeout=None):
            return {"output": "", "returncode": 255}
    monkeypatch.setattr(sys.modules["hermes_cli.web_routers.files"], "_fs_backend", lambda profile: Down())
    body = client.get(f"{BASE}/workspace/resolve", params={"path": "skills/x/", "session_id": "s1"}).json()
    assert body["path"] == "/srv/app/skills/x" and body["isDirectory"] is True


def test_the_ssh_folder_check_ends_well_inside_the_resolve_requests_limit(tmp_path, monkeypatch):
    # notifier#1145 review: a hung machine falls back to the name's slash rather than the request's 504.
    import workspace_files
    client = _resolve_client(tmp_path, monkeypatch, [("s1", "assistant", "Made `/srv/app/skills/x/`.")])
    asked = []

    class Slow(_SshShell):
        def _execute(self, command, *, stdin_data=None, timeout=None):
            asked.append(timeout)
            raise TimeoutError("no answer")
    monkeypatch.setattr(sys.modules["hermes_cli.web_routers.files"], "_fs_backend", lambda profile: Slow())
    body = client.get(f"{BASE}/workspace/resolve", params={"path": "skills/x/", "session_id": "s1"}).json()
    assert body["isDirectory"] is True
    assert asked and asked[-1] == workspace_files.SSH_FOLDER_CHECK_TIMEOUT_S
    assert workspace_files.SSH_FOLDER_CHECK_TIMEOUT_S + 5 <= workspace_files.SSH_STEP_TIMEOUT_S


def _ssh_artifacts_client(tmp_path, monkeypatch, backend, rows):
    _no_gateway(monkeypatch)
    _hermes_file_routes(monkeypatch)
    monkeypatch.setattr(sys.modules["hermes_cli.web_routers.files"], "_fs_backend", lambda profile: backend)
    _db(tmp_path, rows).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_an_ssh_profiles_page_asks_its_machine_once_for_every_size(tmp_path, monkeypatch):
    # notifier issue 1372: an SSH profile's rows say the size on its machine, and missing=hide
    # drops only what that machine says is gone, in one round trip per page.
    machine = tmp_path / "machine"
    machine.mkdir()
    (machine / "report.pdf").write_bytes(b"12345")
    (machine / "notes.png").write_bytes(b"123")
    asked = []

    class Machine(_SshShell):
        def _execute(self, command, *, stdin_data=None, timeout=None):
            asked.append(timeout)
            return super()._execute(command, stdin_data=stdin_data, timeout=timeout)

    client = _ssh_artifacts_client(tmp_path / "home", monkeypatch, Machine(), [
        ("s1", "assistant", f"MEDIA:{machine}/report.pdf"),
        ("s1", "assistant", f"MEDIA:{machine}/gone.pdf"),
        ("s1", "assistant", f"MEDIA:{machine}/notes.png"),
        ("s1", "assistant", "See https://example.com/a")])
    import workspace_files
    rows = {i["name"]: i for i in client.get(f"{BASE}/artifacts").json()["items"]}
    assert set(rows) == {"report.pdf", "gone.pdf", "notes.png", "example.com/a"}, rows
    assert rows["report.pdf"]["exists"] is True and rows["report.pdf"]["size"] == 5
    assert rows["notes.png"]["size"] == 3
    assert rows["gone.pdf"]["exists"] is False and "size" not in rows["gone.pdf"]
    assert "exists" not in rows["example.com/a"]
    assert asked == [workspace_files.SSH_FOLDER_CHECK_TIMEOUT_S]
    hidden = [i["name"] for i in client.get(f"{BASE}/artifacts?missing=hide").json()["items"]]
    assert sorted(hidden) == ["example.com/a", "notes.png", "report.pdf"]


def test_an_ssh_machine_that_doesnt_answer_leaves_the_rows_listed(tmp_path, monkeypatch):
    class Down(_SshShell):
        def _execute(self, command, *, stdin_data=None, timeout=None):
            raise TimeoutError("no answer")

    client = _ssh_artifacts_client(tmp_path, monkeypatch, Down(), [("s1", "assistant", "MEDIA:/srv/app/report.pdf")])
    for query in ("", "?missing=hide"):
        items = client.get(f"{BASE}/artifacts{query}").json()["items"]
        assert [i["name"] for i in items] == ["report.pdf"]
        assert "exists" not in items[0] and "size" not in items[0]


def test_a_name_that_isnt_utf8_leaves_its_row_out_not_the_page(tmp_path, monkeypatch):
    # #1408 review: a tool's JSON can spell a lone \udcXX, which no JSON answer can carry.
    _no_gateway(monkeypatch)
    _db(tmp_path, [("s1", "tool", '{"file_path": "/root/caf\\udce9.pdf"}', None, "export_report"),
                   ("s1", "assistant", "MEDIA:/root/map.png")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    answer = TestClient(app).get(f"{BASE}/artifacts")
    assert answer.status_code == 200 and [i["name"] for i in answer.json()["items"]] == ["map.png"]


def test_artifact_stat_delegates_through_artifacts_index_file_size(tmp_path, monkeypatch):
    # Custom/sandbox Hermes hosts (e.g. Farm) hook artifacts_index._file_size; workspace._artifact_stat
    # must delegate to it instead of calling os.stat directly and bypassing the hook.
    _no_gateway(monkeypatch)
    _hermes_file_routes(monkeypatch)
    server_files = types.ModuleType("hermes_cli.web_server_files")
    server_files._managed_files_policy = lambda *a, **k: types.SimpleNamespace(locked_root=None)
    server_files._agent_fs_path = lambda path, profile_home=None: pathlib.Path("/mapped" + str(path))
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_files", server_files)
    seen = []

    def hooked_size(path):
        seen.append(path)
        return 4242 if path == "/mapped/workspace/report.pdf" else None

    monkeypatch.setattr(index, "_file_size", hooked_size)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    _db(tmp_path, [("s1", "assistant", "MEDIA:/workspace/report.pdf")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    item = TestClient(app).get(f"{BASE}/artifacts").json()["items"][0]
    assert item["exists"] is True and item["size"] == 4242
    assert seen == ["/mapped/workspace/report.pdf"]


def test_non_regular_files_report_none_for_size_and_stat_falls_back_without_index(tmp_path, monkeypatch):
    # PR #1363 invariant: FIFOs and directories are not regular files, so _file_size and _artifact_stat
    # both return None; and _artifact_stat still works if artifacts_index.py is unavailable.
    regular = tmp_path / "regular.txt"
    regular.write_bytes(b"abcde")
    folder = tmp_path / "subdir"
    folder.mkdir()
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)

    assert index._file_size(str(regular)) == 5
    assert index._file_size(str(folder)) is None
    assert index._file_size(str(fifo)) is None

    _hermes_file_routes(monkeypatch)
    monkeypatch.setattr(api.workspace, "_artifacts_index", lambda: index)
    stat_fn = api.workspace._artifact_stat(None)
    assert stat_fn(str(regular)) == 5
    assert stat_fn(str(folder)) is None
    assert stat_fn(str(fifo)) is None

    def missing_index():
        raise api.core.TokenError(501, "missing artifacts_index.py")

    monkeypatch.setattr(api.workspace, "_artifacts_index", missing_index)
    fallback_stat = api.workspace._artifact_stat(None)
    assert fallback_stat(str(regular)) == 5
    assert fallback_stat(str(folder)) is None
    assert fallback_stat(str(fifo)) is None


def test_a_removed_artifact_stays_out_until_hermes_mentions_it_again(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    conn = _db(tmp_path, [
        ("s1", "assistant", "MEDIA:/root/a.png"),
        ("s1", "assistant", "MEDIA:/root/b.png and https://user:secret@example.com/x"),
        ("s1", "assistant", "MEDIA:/root/a.png"),
        ("s1", "assistant", "MEDIA:/root/c.png"),
    ])
    third = 1_760_000_003

    def listed(**kwargs):
        return [(item.get("path") or item["url"], item.get("removed")) for item in _list(conn, **kwargs)["items"]]

    everything = [("/root/c.png", None), ("/root/a.png", None), ("/root/b.png", None), ("https://example.com/x", None)]
    assert listed() == listed(removed={}) == everything
    # By the address the row gave, both mentions of the file included.
    removed = {"/root/a.png": third, "https://example.com/x": third}
    assert listed(removed=removed) == [everything[0], everything[2]]
    assert listed(removed=removed, show_removed=True) == [
        everything[0], ("/root/a.png", True), everything[2], ("https://example.com/x", True)]
    assert listed(removed=removed, group="links") == []
    # Sent again after it was removed: listed, as the newer mention it is.
    assert listed(removed={"/root/a.png": third - 1}, show_removed=True) == everything
    # A page is filled past what's removed, never handed back empty.
    page = _list(conn, removed={"/root/c.png": third + 1}, limit=1)
    assert [item["path"] for item in page["items"]] == ["/root/a.png"]


def test_the_route_leaves_out_what_was_removed_in_its_profile(tmp_path, monkeypatch):
    _no_gateway(monkeypatch)
    _db(tmp_path, [("s1", "assistant", "MEDIA:/root/map.png"), ("s1", "assistant", "MEDIA:/root/b.png")]).close()
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)

    def paths(**params):
        return [item["path"] for item in client.get(f"{BASE}/artifacts", params=params).json()["items"]]

    assert client.post(f"{BASE}/artifacts/removed", json={"remove": ["/root/map.png"]}).status_code == 200
    assert paths() == paths(removed="hide") == ["/root/b.png"]
    assert paths(removed="show") == ["/root/b.png", "/root/map.png"]
    assert client.get(f"{BASE}/artifacts", params={"removed": "maybe"}).status_code == 400
    client.post(f"{BASE}/artifacts/removed", json={"restore": ["/root/map.png"]})
    assert paths() == ["/root/b.png", "/root/map.png"]
