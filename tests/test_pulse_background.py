"""Real feed, Work registry and broker against the in-memory Hermes dispatch."""
import contextlib
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_chats_gateway import api, core, _client, BASE
from test_pulse import pulse, control
from test_work import home, hermes, on, work, BOT_CHAT

URL = BASE + "/pulse/background?conduit_profile=default"


@pytest.fixture
def setup(home, on, hermes, monkeypatch):
    modules = {"pulse": pulse, "pulse_control": control, "pulse_background": control.pulse_background}
    monkeypatch.setattr(core, "_plugin_package_module", modules.__getitem__)
    monkeypatch.setattr(core, "_calls_home", lambda: home)
    monkeypatch.setattr(core, "_profile_scope", lambda p: contextlib.nullcontext())
    monkeypatch.setattr(api.workstreams, "_work_tool", lambda: work)
    monkeypatch.setattr(work, "_bot_chat_of", lambda h: BOT_CHAT)
    store = pulse.open_store(home)
    store.set("enabled", True)
    card = store.add_card(dict(kind="noticed", level="screen", title="Follow up", news="Test",
                               created_at=time.time(), chat_id="source", profile="default",
                               look=json.dumps(dict(shape="plain", actions=[
                                   dict(does="ask", label="Draft", say="Draft only. Do not send."),
                                   dict(does="draft", label="Copy", text="private copy")]))))
    http = _client()
    row = http.get(BASE + "/pulse/feed?looks=1&proposals=1").json()["cards"][0]
    body = {"card": card, "revision": row["background"]["revision"]}
    preview = http.post(URL, json=body).json()
    assert preview["text"].startswith("Draft only. Do not send.") and "default/source" in preview["text"]
    assert "private copy" not in preview["text"] and not hermes.calls
    return http, store, {**body, "confirm": preview["confirm"]}, preview["text"]


def test_busy_bot_and_simultaneous_taps(setup, hermes, on):
    http, _, body, text = setup
    owner = object()
    main = hermes.live(BOT_CHAT, transport=owner, running=True)
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda _: http.post(URL, json=body).json(), range(2)))
    assert {r["ref"] for r in responses} == {"W1"}
    assert sorted(r["existing"] for r in responses) == [False, True]
    assert [m for m, _, _ in hermes.calls] == ["session.create", "prompt.submit"]
    assert hermes.calls[1][1] == {"text": text, "session_id": "rt-20261031_work_1"}
    assert hermes._sessions[main]["running"] and hermes._sessions[main]["transport"] is owner
    w = on.get("W1")
    assert not w.coordinator and not work._watched(w) and on.slots() == {"W1": "working"}
    from conduit_push import work_routes
    assert "Pulse task W1" in work.digest(BOT_CHAT)
    assert "Pulse task W1" in work_routes.digest(on, BOT_CHAT, [], lambda *a: False)
    assert "Pulse task W1" not in work_routes.digest(on, "other", [], lambda *a: False)
    assert work.turn_ended(w.session_id, "Draft ready.")
    assert work.turn_finished(w.session_id, failed=False, interrupted=False)
    assert on.get(w.ref).last_result == "Draft ready."
    assert not work._wakes and "W1" in work.digest(BOT_CHAT)
    assert http.post(URL, json=body).json()["existing"]
    assert hermes.created == 1


def test_stale_or_other_bot(setup, hermes, monkeypatch):
    http, store, body, _ = setup
    for key in ("confirm", "revision", "text"):
        assert http.post(URL, json={**body, key: "other"}).status_code >= 400
    assert http.post(URL.replace("default", "other"), json=body).status_code >= 400
    with monkeypatch.context() as patch:
        patch.setattr(work, "_bot_chat_of", lambda h: "another")
        assert http.post(URL, json=body).status_code >= 400
    control.dismiss(store, body["card"], True)
    assert http.post(URL, json=body).status_code >= 400
    assert not hermes.calls


@pytest.mark.parametrize("bad", ["alias", "lost", "unknown"])
def test_no_repeat_after_uncertainty(setup, hermes, monkeypatch, bad):
    http, _, body, _ = setup
    if bad == "alias":
        monkeypatch.setattr(hermes, "session_create", lambda p: dict(session_id=BOT_CHAT, stored_session_id=BOT_CHAT))
    else:
        send = hermes.prompt_submit

        def lost(p):
            send(p)
            if bad == "unknown":
                return {"status": "unexpected"}
            raise TimeoutError()
        monkeypatch.setattr(hermes, "prompt_submit", lost)
    for _ in range(2):
        assert http.post(URL, json=body).json()["status"] == "failed"
    methods = [m for m, _, _ in hermes.calls]
    assert methods.count("session.create") == 1
    assert methods.count("prompt.submit") == int(bad != "alias")
    if bad == "alias":
        assert methods == ["session.create"]


def test_refuse_wrong_ticket_or_policy(setup, hermes, monkeypatch):
    http, _, body, _ = setup
    with monkeypatch.context() as patch:
        patch.setattr(core, "_native_ticket_home", lambda request: "/different/profile")
        assert http.post(URL, json=body).status_code == 403
    monkeypatch.setattr(work, "policy", lambda _: "off")
    assert http.post(URL, json=body).status_code == 409
    assert not hermes.calls


def test_named_profile_and_approval_change(setup, home, hermes, monkeypatch):
    _, _, _, _ = setup
    mod = control.pulse_background
    child = home / "profiles" / "research"
    child.mkdir(parents=True)
    store = work.work_store.Store(child)
    store.set_policy("strict")
    card = dict(id=1, kind="followup", news="Run tests", title="Run", created_at=5,
                profile="research", chat_id="origin")
    spec = mod.offer(card, "default")
    task = mod.prepare("default", card, "research", spec)
    assert mod.run(home, work, task, None)["ok"] is False
    monkeypatch.setattr(work, "workstream_rule", lambda _: "manual")
    preview = mod.run(child, work, task, None)
    assert "Go ahead with it now." in preview["text"] and "ask with clarify" in preview["text"]
    with monkeypatch.context() as changed:
        changed.setattr(work, "workstream_rule", lambda _: "off")
        assert mod.run(child, work, task, preview["confirm"])["ok"] is False
    assert not hermes.calls
    assert mod.run(child, work, task, preview["confirm"])["ref"] == "W1"
    assert hermes.calls[0][1]["profile"] == "research"
    assert store.get("W1").requested_by["chat"] == "origin"
    assert not work.work_store.Store(home).get("W1")
    assert not mod.offer(dict(card, done_at=4), "default")
    assert not mod.offer(dict(card, look={"reminder": True}), "default")
    assert not mod.prepare("default", dict(card, news="changed"), "research", spec)


def test_scheduled_restore_capacity_and_work_panel(setup, hermes, on, home):
    mod = control.pulse_background
    card = dict(id=11, kind="noticed", news="Check the run", title="Restore", created_at=7,
                profile="default", chat_id="cron-run", do_it_elsewhere="cron",
                do_it_like={"route": "bot", "profile": "other"},
                look={"actions": [{"does": "ask", "label": "Restore", "say": "Ask before restoring."}]})
    task = mod.prepare("default", card, "default", mod.offer(card, "default"))
    on.set_max_running(1)
    preview = mod.run(home, work, task, None)
    assert preview["text"].startswith("Ask before restoring.") and "default/cron-run" in preview["text"]
    busy = on.add("workstream", title="Busy", status="running")
    assert mod.run(home, work, task, preview["confirm"])["error"] == "busy"
    assert not hermes.calls
    on.update(busy.ref, status="done")
    ref = mod.run(home, work, task, preview["confirm"])["ref"]
    row = next(item for item in work.app_list(home)["work"] if item["ref"] == ref)
    assert row["status"] == "running"
    assert hermes.calls[1][1]["session_id"] == "rt-20261031_work_1"
    assert not work._wakes


def test_restart_at_submit_cannot_infer_non_delivery(setup, on, hermes, home):
    http, _, body, _ = setup
    ref = http.post(URL, json=body).json()["ref"]
    on.update(ref, status="interrupted")
    before = len(hermes.calls)
    work._recover_one(home, on, None, on.get(ref), "continue", None)
    assert "unconfirmed" in on.get(ref).error
    assert http.post(URL, json=body).json()["ref"] == ref
    assert len(hermes.calls) == before and not work._wakes


def test_worker_link_uses_board_not_hidden_chat():
    card = dict(id=5, kind="noticed", news="Review", title="Task", created_at=2, profile="default",
                chat_id="hidden-worker", kanban_task="T12")
    text = control.pulse_background._prompt(card)
    assert "Kanban task T12" in text and "hidden-worker" not in text
