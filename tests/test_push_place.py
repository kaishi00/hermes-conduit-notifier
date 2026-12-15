"""Where a push comes from (push_place): a scheduled job's name, the work a
Bot Chat's answer to a work update is about, else the chat's project. It
rides sealed with the push's content and with the desktop's quiet decision."""
import sqlite3
import sys
import types

import pytest

from test_turn_end_pushes import _load, ROOT, plugin, pushed, runs  # noqa: F401 — fixtures

events = sys.modules["conduit_push.events"]
e2e = sys.modules["conduit_push.e2e"]
push_place = sys.modules["conduit_push.push_place"]
work_tool = sys.modules["conduit_push.work_tool"]
work_store = sys.modules["conduit_push.work_store"]
quiet_turns = sys.modules["conduit_push.quiet_turns"]


@pytest.fixture
def jobs(monkeypatch):
    found = {}
    cron = types.ModuleType("cron")
    cron.__path__ = []
    module = types.ModuleType("cron.jobs")
    module.get_job = lambda job: found.get(job)
    monkeypatch.setitem(sys.modules, "cron", cron)
    monkeypatch.setitem(sys.modules, "cron.jobs", module)
    return found


@pytest.fixture
def no_project(monkeypatch):
    monkeypatch.setattr(push_place, "project_name", lambda session_id: "")


def test_a_continuable_cron_notification_uses_its_local_origin(jobs):
    jobs["a1b2c3d4e5f6"] = {
        "deliver": "origin",
        "attach_to_session": True,
        "origin": {"platform": "local", "chat_id": "origin-chat"},
    }
    assert push_place.origin_session("local-run", task_id="cron:a1b2c3d4e5f6:7") == "origin-chat"


def test_a_cron_origin_requires_an_explicit_cron_task_id(jobs):
    jobs["a1b2c3d4e5f6"] = {
        "deliver": ["origin", "all"],
        "attach_to_session": True,
        "origin": {"platform": "local", "chat_id": 12345},
    }
    assert push_place.origin_session("cron_daily_20261214_120000") == ""
    assert push_place.origin_session("local-run", task_id="cron:a1b2c3d4e5f6:7") == "12345"


def test_a_noncontinuable_or_nonorigin_cron_stays_on_its_run(jobs):
    jobs["plain"] = {
        "deliver": "origin",
        "attach_to_session": False,
        "origin": {"platform": "local", "chat_id": "origin-chat"},
    }
    jobs["local"] = {
        "deliver": "local",
        "attach_to_session": True,
        "origin": {"platform": "local", "chat_id": "origin-chat"},
    }
    assert push_place.origin_session("local-run", task_id="cron:plain:7") == ""
    assert push_place.origin_session("local-run", task_id="cron:local:7") == ""


def test_a_cron_origin_on_a_platform_or_without_a_chat_stays_on_its_run(jobs):
    jobs["tg"] = {"deliver": "origin", "attach_to_session": True,
                  "origin": {"platform": "telegram", "chat_id": "42"}}
    jobs["none"] = {"deliver": "origin", "attach_to_session": True, "origin": {"platform": "local"}}
    jobs["flag"] = {"deliver": "origin", "attach_to_session": True,
                    "origin": {"platform": "local", "chat_id": True}}
    for job in ("tg", "none", "flag"):
        assert push_place.origin_session("local-run", task_id=f"cron:{job}:7") == ""


def test_a_runs_push_is_named_by_its_job(jobs, no_project):
    jobs["daily"] = {"id": "daily", "name": "  Daily   digest "}
    assert push_place.place("cron_daily_20261129_080000") == "Daily digest"
    assert push_place.place("local-1", task_id="cron:daily:7") == "Daily digest", "a gateway-owned run, by its task"
    assert push_place.place("local-1", job="daily") == "Daily digest", "a background task, by its turn's job"
    jobs["nameless"] = {"id": "nameless"}
    assert push_place.place("cron_nameless_20261129_080000") == ""
    assert push_place.place("chat") == ""


def test_a_place_is_one_short_line(jobs, no_project):
    jobs["long"] = {"name": "x" * 90}
    named = push_place.place("cron_long_20261129_080000")
    assert len(named) == push_place.MAX_CHARS and named.endswith("…")


def test_a_place_that_cant_be_read_is_none(monkeypatch):
    def broken(_job):
        raise RuntimeError("no job reader")

    monkeypatch.setattr(push_place, "job_name", broken)
    assert push_place.place("cron_daily_20261129_080000") == ""


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(work_tool, "_home", lambda: tmp_path)
    monkeypatch.setattr(work_tool, "_update_turns", type(work_tool._update_turns)())
    store = work_store.Store(tmp_path)
    return store


def _work(store, title, session):
    return store.add("workstream", title=title, coordinator="bot-chat")


def test_a_bot_chats_answer_to_a_work_update_names_its_work(registry, jobs, no_project):
    first = _work(registry, "Fix the export", "w1")
    second = _work(registry, "Update the docs", "w2")
    one = f"Work update from your workstreams. Data.\n- {first.ref} “Fix the export” finished. In short: done.\nTell…"
    work_tool.note_update_turn("bot-chat", "t1", one)
    assert push_place.place("bot-chat", turn_id="t1") == f"{first.ref} · Fix the export"
    assert push_place.place("other-chat", turn_id="t1") == "", "only in the chat the update went to"
    both = f"Work update from your workstreams.\n- {first.ref} “a” failed\n- {second.ref} “b” finished\n- {first.ref} again"
    work_tool.note_update_turn("bot-chat", "t2", both)
    assert push_place.place("bot-chat", turn_id="t2") == f"{first.ref}, {second.ref}"
    work_tool.note_update_turn("bot-chat", "t3", "Fix the export please")
    assert push_place.place("bot-chat", turn_id="t3") == "", "the user's own message names no work"
    work_tool.forget_update_turn("t1")
    assert push_place.place("bot-chat", turn_id="t1") == ""


@pytest.fixture
def chat_store(tmp_path, monkeypatch):
    monkeypatch.setattr(push_place.session_titles, "_home", lambda: tmp_path)
    rows = {}

    class Store:
        def get_session(self, session_id):
            return rows.get(session_id)

        def close(self):
            pass

    hermes_store = sys.modules["conduit_push.hermes_store"]
    monkeypatch.setattr(hermes_store, "open_store", lambda home, read_only=False: Store())
    return rows


@pytest.fixture
def projects(tmp_path, monkeypatch):
    """Hermes' projects.db reader, over a table of folders and names."""
    folders = {}
    package = types.ModuleType("hermes_cli")
    package.__path__ = []
    module = types.ModuleType("hermes_cli.projects_db")

    class Conn:
        pass

    import contextlib

    @contextlib.contextmanager
    def connect_closing(path):
        assert path == tmp_path / "projects.db"
        yield Conn()

    def project_for_path(conn, path):
        owners = [folder for folder in folders if path == folder or path.startswith(folder + "/")]
        return types.SimpleNamespace(name=folders[max(owners, key=len)]) if owners else None

    module.connect_closing = connect_closing
    module.project_for_path = project_for_path
    package.projects_db = module
    monkeypatch.setitem(sys.modules, "hermes_cli", package)
    monkeypatch.setitem(sys.modules, "hermes_cli.projects_db", module)
    return folders


def test_a_chat_is_named_by_the_project_its_folder_is_in(tmp_path, chat_store, projects):
    projects["/src/conduit"] = "Conduit"
    projects["/src/conduit/desktop"] = "Desktop"
    chat_store["a"] = {"cwd": "/src/conduit/Shared", "git_repo_root": "/src/conduit"}
    chat_store["b"] = {"cwd": "/src/conduit/desktop/src"}
    chat_store["c"] = {"cwd": "/work/other/sub", "git_repo_root": "/work/other/"}
    chat_store["d"] = {"cwd": "/home/me"}
    assert push_place.project_name("a") == "conduit", "no projects.db: only the repository's own"
    (tmp_path / "projects.db").write_bytes(b"")
    assert push_place.project_name("a") == "Conduit"
    assert push_place.project_name("b") == "Desktop", "the deepest folder wins"
    assert push_place.project_name("c") == "other", "a repository's automatic project, by its folder"
    assert push_place.project_name("d") == "", "Home"
    assert push_place.project_name("missing") == ""


def test_a_place_rides_sealed_with_the_content():
    event = events.push_event("response.ready", identifier="response:abcdef12", session_id="s", place=" Daily \n digest ")
    assert event["place"] == "Daily digest"
    assert "place" in e2e.INNER_FIELDS, "content: sealed, never beside the envelope"
    assert "place" not in events.redact_event(event), "redaction drops it"
    assert "place" not in events.push_event("call.requested", identifier="call:abcdef12", place="X")
    assert "place" not in events.push_event("response.ready", identifier="response:abcdef12", place="")


def test_a_runs_reply_names_its_job_and_the_desktop_reads_it(pushed, runs, jobs, no_project, tmp_path):
    jobs["daily"] = {"name": "Daily digest"}
    run = "cron_daily_20261129_080000"
    plugin._post_llm_call(session_id=run, turn_id="t", task_id="cron:daily:1", assistant_response="News.")
    plugin._on_session_end(session_id=run, turn_id="t", task_id="cron:daily:1", completed=True, failed=False,
                           interrupted=False)
    [event] = pushed
    assert event["place"] == "Daily digest"
    assert quiet_turns.QuietTurnStore(tmp_path).newest([run])["place"] == "Daily digest"


def test_a_quiet_reply_works_out_no_place(pushed, runs, monkeypatch, tmp_path):
    monkeypatch.setattr(push_place, "place", lambda *args, **kwargs: pytest.fail("looked up for a quiet reply"))
    plugin._post_llm_call(session_id="s", turn_id="t", assistant_response="[SILENT]")
    plugin._on_session_end(session_id="s", turn_id="t", completed=True, failed=False, interrupted=False)
    assert pushed == []
    assert "place" not in quiet_turns.QuietTurnStore(tmp_path).newest(["s"])


def test_a_failed_answer_to_a_work_update_names_its_work(pushed, runs, registry, jobs, no_project):
    first = _work(registry, "Fix the export", "w1")
    update = f"Work update from your workstreams.\n- {first.ref} “Fix the export” finished."
    plugin._pre_llm_call(session_id="bot-chat", turn_id="t", user_message=update)
    plugin._on_session_end(session_id="bot-chat", turn_id="t", completed=False, failed=True, interrupted=False)
    failed = [event for event in pushed if event.get("type") == "turn.failed"]
    assert failed and failed[0]["place"] == f"{first.ref} · Fix the export", "read before the note is dropped"
    assert push_place.place("bot-chat", turn_id="t") == "", "and the note is gone after"


def test_the_desktops_place_is_cut_as_the_pushs_is(tmp_path):
    store = quiet_turns.QuietTurnStore(tmp_path)
    store.note("s", False, "x" * 90)
    kept = store.newest(["s"])["place"]
    assert len(kept) == quiet_turns.MAX_PLACE_CHARS and kept.endswith("…")


def _noted_update(registry):
    first = _work(registry, "Fix the export", "w1")
    plugin._pre_llm_call(session_id="bot-chat", turn_id="t",
                         user_message=f"Work update from your workstreams.\n- {first.ref} “Fix the export” finished.")
    return f"{first.ref} · Fix the export"


def test_a_question_asked_in_an_answer_to_a_work_update_names_its_work(pushed, runs, registry, jobs, no_project,
                                                                       monkeypatch):
    # notifier#1170: the hook's clarify push passes its turn, so it's named by the work.
    monkeypatch.setattr(plugin, "_clarify_loop_active", False)
    named = _noted_update(registry)
    plugin._pre_tool_call(session_id="bot-chat", turn_id="t", tool_name="clarify", tool_call_id="c1",
                          args={"question": "Ship it?"})
    asked = [event for event in pushed if event.get("type") == "input.needed"]
    assert asked and asked[0]["place"] == named


def test_a_question_on_the_middleware_path_names_its_work(pushed, runs, registry, jobs, no_project, monkeypatch):
    import time
    loop = sys.modules["conduit_push.clarify_loop"]
    named = _noted_update(registry)
    queued = []
    monkeypatch.setattr(loop.client, "load_state", lambda: {"credential": "x"})
    monkeypatch.setattr(loop.client, "enqueue", lambda event: queued.append(event) or True)
    monkeypatch.setattr(loop.client, "poll_decision", lambda request_id: {"status": "answered", "answer": "Yes"})
    monkeypatch.setattr(loop.client, "cancel_decision", lambda request_id: True)
    monkeypatch.setattr(loop, "POLL_INTERVAL_SECONDS", 0.01)
    loop.middleware(tool_name="clarify", args={"question": "Ship it?", "choices": ["Yes", "No"]},
                    next_call=lambda args: time.sleep(5), session_id="bot-chat", turn_id="t")
    assert queued and queued[0]["type"] == "input.needed" and queued[0]["place"] == named


def test_an_approval_asked_in_an_answer_to_a_work_update_names_its_work(pushed, runs, registry, jobs, no_project):
    named = _noted_update(registry)
    plugin._pre_approval_request(session_key="bot-chat", session_id="bot-chat", turn_id="t",
                                 description="Run the migration")
    asked = [event for event in pushed if event.get("type") == "approval.needed"]
    assert asked and asked[0]["place"] == named


def test_a_work_read_that_fails_at_turn_end_names_no_work_but_still_pushes(pushed, runs, monkeypatch):
    def broken(*_):
        raise RuntimeError("store unreadable")
    monkeypatch.setattr(work_tool, "update_place", broken)
    assert plugin._work_place("bot-chat", "t") == ""
