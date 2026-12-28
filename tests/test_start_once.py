"""The same task handed out twice at once starts once (issue 1879): work_start looks for work like it, and nothing may
start between that look and the new row unseen."""
import threading

import pytest

import test_work as base
from test_work import NAHIDA_CHAT, as_bot, bots, call, hermes, home, on, store_mod, work  # noqa: F401

LOGIN = {"title": "Login crash", "instructions": "Find out why the login page crashes after the password."}
EXPORT = {"title": "Billing export", "instructions": "Move the monthly invoices to the new spreadsheet."}


def together(monkeypatch, *starts, session_id=base.BOT_CHAT):
    """These starts, each past its first look before any has a row: two calls of one turn, or two Hermes processes."""
    looked = threading.Barrier(len(starts))
    first = threading.local()
    real = work._related

    def related(*args):
        found = real(*args)
        if not getattr(first, "done", False):
            first.done = True
            looked.wait(10)
        return found

    monkeypatch.setattr(work, "_related", related)
    out = [None] * len(starts)

    def run(at):
        out[at] = call("work_start", starts[at], session_id=session_id)

    threads = [threading.Thread(target=run, args=(at,)) for at in range(len(starts))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    monkeypatch.setattr(work, "_related", real)
    assert None not in out
    return out


def workstreams(store):
    return [row for row in store.list(include_closed=True, limit=-1) if row.kind == "workstream"]


def asked(bots, hermes, *texts):
    """Furina's requests, open with Nahida."""
    for text in texts:
        assert call("work_ask", {"bot": "nahida", "text": text})["ok"]
    work.flush_wakes()
    hermes.calls.clear()
    return store_mod.Store(bots["nahida"])


@pytest.mark.parametrize("copies", [2, 4])
def test_one_request_handed_out_twice_at_once_starts_once(bots, hermes, monkeypatch, copies):
    nahida = asked(bots, hermes, "Fix the login crash.")
    as_bot(monkeypatch, bots, "nahida")
    out = together(monkeypatch, *[{**LOGIN, "ask": "A1"}] * copies, session_id=NAHIDA_CHAT)
    started = [answer for answer in out if answer["ok"]]
    refused = [answer for answer in out if not answer["ok"]]
    assert [answer["ref"] for answer in started] == ["W1"], out
    assert {(answer["error"], answer["similar"][0]["ref"]) for answer in refused} == {("similar_work", "W1")}
    row, = workstreams(nahida)
    assert row.status == "running" and row.requested_by["ask"] == "A1"
    assert len(hermes.named("session.create")) == len(hermes.named("prompt.submit")) == 1
    # What comes after still reaches the one that runs, and the request is answered once.
    assert call("work_send", {"ref": "W1", "text": "Check Safari too.", "ask": "A1"}, session_id=NAHIDA_CHAT)["ok"]
    assert call("work_reply", {"ref": "A1", "text": "Fixed."}, session_id=NAHIDA_CHAT)["ok"]
    assert call("work_reply", {"ref": "A1", "text": "Fixed."}, session_id=NAHIDA_CHAT)["error"] == "answered"


def test_the_copy_hears_of_the_first_even_when_that_took_the_last_slot(on, hermes, monkeypatch):
    on.set_max_running(1)
    out = together(monkeypatch, LOGIN, LOGIN)
    assert sorted(str(answer.get("error")) for answer in out) == ["None", "similar_work"], out
    # A different task at that moment is told the truth: the bot is full.
    assert call("work_start", EXPORT)["error"] == "busy"


def test_two_parts_of_one_request_still_start_at_once(bots, hermes, monkeypatch):
    nahida = asked(bots, hermes, "Fix the login crash and move the invoices.")
    as_bot(monkeypatch, bots, "nahida")
    out = together(monkeypatch, {**LOGIN, "ask": "A1"}, {**EXPORT, "ask": "A1"}, session_id=NAHIDA_CHAT)
    assert all(answer["ok"] for answer in out), out
    assert [row.requested_by["ask"] for row in workstreams(nahida)] == ["A1", "A1"]


def test_two_requests_at_once_keep_their_own_work(bots, hermes, monkeypatch):
    nahida = asked(bots, hermes, "Fix the login crash.", "Move the invoices.")
    as_bot(monkeypatch, bots, "nahida")
    out = together(monkeypatch, {**LOGIN, "ask": "A1"}, {**EXPORT, "ask": "A2"}, session_id=NAHIDA_CHAT)
    assert all(answer["ok"] for answer in out), out
    assert {row.title: row.requested_by["ask"] for row in workstreams(nahida)} == {
        "Login crash": "A1", "Billing export": "A2"}


def test_new_still_starts_the_same_task_again(on, hermes, monkeypatch):
    assert call("work_start", LOGIN)["ok"]
    assert call("work_start", LOGIN)["error"] == "similar_work"
    assert call("work_start", {**LOGIN, "new": True})["ok"]
    assert len(workstreams(on)) == 2


def test_a_start_that_never_got_a_chat_leaves_the_task_free_to_start_again(on, hermes, monkeypatch):
    """Hermes ended between the row and its chat: the row is closed, holds no slot, and the same task starts anew."""
    class Ended(BaseException):
        pass

    def ended(self, *args, **kwargs):
        raise Ended

    with monkeypatch.context() as gone:
        gone.setattr(base.broker_mod.Broker, "start", ended)
        with pytest.raises(Ended):
            call("work_start", LOGIN)
    assert workstreams(on)[0].status == "starting" and hermes.calls == []
    on.update("W1", host="1:5.000")  # a process that's gone
    work._swept.clear()
    monkeypatch.setattr(work, "_PROCESS_STARTED", work.time.time())
    assert call("work_start", LOGIN)["ref"] == "W2"
    first, = [row for row in workstreams(on) if row.ref == "W1"]
    assert first.status == "interrupted" and first.closed_at and first.error == work._BRIEF_UNSENT
    work.flush_wakes()  # the Bot Chat hears of the first one, in a turn that isn't a start
    briefs = [params for _, params, _ in hermes.named("prompt.submit") if params.get("display_kind") != "hidden"]
    assert on.capacity()["held"] == 1 and len(briefs) == len(hermes.named("session.create")) == 1


@pytest.mark.parametrize("title, instructions, other, elsewhere", [
    ("修复登录崩溃", "找出输入密码后页面崩溃的原因", "整理季度账单", "把每月的发票移到新的表格里"),
    ("ログイン画面を修正", "パスワード入力後に落ちる原因を調べる", "請求書の書き出し", "毎月の請求を新しい表に移す"),
    ("Починить вход", "Выясни, почему страница падает после пароля", "Выгрузка счетов", "Перенеси счета в новую таблицу"),
    ("แก้หน้าเข้าสู่ระบบ", "หาสาเหตุที่หน้าเว็บล่มหลังใส่รหัสผ่าน", "ส่งออกใบแจ้งหนี้", "ย้ายใบแจ้งหนี้รายเดือนไปตารางใหม่"),
    ("लॉगिन क्रैश ठीक करो", "पासवर्ड के बाद पेज क्यों बंद होता है", "बिल निर्यात", "मासिक चालान नई शीट में डालो"),
])
def test_a_task_in_any_script_is_known_again(on, hermes, title, instructions, other, elsewhere):
    task = {"title": title, "instructions": instructions}
    assert call("work_start", task)["ok"]
    again = call("work_start", task)
    assert again["error"] == "similar_work" and again["similar"][0]["ref"] == "W1"
    assert call("work_start", {"title": other, "instructions": elsewhere})["ok"]


def test_titles_without_spaces_that_share_only_the_kind_of_job_are_two_tasks():
    def alike(a, b):
        return work._similar(work._words(a), work._words(b))

    assert alike("修复登录页面崩溃", "修复登录页面的崩溃")
    assert not alike("修复登录页面崩溃", "修复支付页面崩溃")
    assert not alike("修复端口 8080 崩溃", "修复端口 9090 崩溃")
    assert not alike("แก้ปัญหา ๑๒๓", "แก้ปัญหา ๑๒๔")
    assert work._words("كَتَبَ الرسالة") == {"كَتَبَ", "الرسالة"}
    # A long brief shares a few neighbouring characters with any other: no reason to call one the next step of the other.
    assert work._words("Fix the login page in v3.12") == {"fix", "login", "page", "v3.12"}


def test_a_refused_start_without_a_chat_does_not_block_a_retry(on, hermes, monkeypatch):
    hermes.refuse["session.create"] = {"code": -32000, "message": "busy"}
    assert call("work_start", LOGIN)["error"] == "hermes"
    failed = on.get("W1")
    assert failed.status == "failed" and not failed.session_id
    assert call("work_send", {"ref": "W1", "text": "Try again."})["error"] == "not_now"
    assert not hermes.named("prompt.submit")

    hermes.refuse.clear()
    out = together(monkeypatch, LOGIN, LOGIN)
    assert [reply["ref"] for reply in out if reply["ok"]] == ["W2"], out
    refused, = [reply for reply in out if not reply["ok"]]
    assert refused["error"] == "similar_work" and [row["ref"] for row in refused["similar"]] == ["W2"]
    assert on.get("W1") == failed
    assert len(hermes.named("session.create")) == 2 and len(hermes.named("prompt.submit")) == 1


def test_a_refused_brief_still_offers_the_chat_it_got(on, hermes):
    hermes.refuse["prompt.submit"] = {"code": -32000, "message": "busy"}
    assert call("work_start", LOGIN)["error"] == "hermes"
    failed = on.get("W1")
    assert failed.status == "failed" and failed.session_id
    hermes.refuse.clear()
    refused = call("work_start", LOGIN)
    assert refused["error"] == "similar_work" and refused["similar"][0]["ref"] == "W1"
    assert len(hermes.named("session.create")) == 1


def test_a_refusal_does_not_enable_an_automatic_retry(on, hermes, monkeypatch):
    hermes.refuse["session.create"] = {"code": -32000, "message": "busy"}
    assert call("work_start", LOGIN)["error"] == "hermes"
    hermes.refuse.clear()
    monkeypatch.setitem(work._asks, (base.BOT_CHAT, "turn"), LOGIN["instructions"])
    monkeypatch.setattr(work, "_model_title", lambda *_: LOGIN["title"])
    assert "W1" in work._hand_off(base.BOT_CHAT, "turn", "terminal")
    assert len(hermes.named("session.create")) == 1 and not hermes.named("prompt.submit")


def test_a_start_refused_for_its_worktree_can_be_made_without_one(on, hermes, tmp_path):
    """What the refusal itself says to do next."""
    refused = call("work_start", {**LOGIN, "cwd": str(tmp_path), "worktree": True})
    assert refused["error"] == "worktree" and "Start it without worktree" in refused["note"]
    assert not hermes.calls and not on.get("W1").session_id
    assert call("work_start", {**LOGIN, "cwd": str(tmp_path)})["ref"] == "W2"
    assert on.get("W1").status == "failed" and len(hermes.named("prompt.submit")) == 1


def test_a_request_whose_first_start_was_refused_is_worked_on_and_answered_once(bots, hermes, monkeypatch):
    nahida = asked(bots, hermes, "Fix the login crash.")
    as_bot(monkeypatch, bots, "nahida")
    hermes.refuse["session.create"] = {"code": -32000, "message": "busy"}
    assert call("work_start", {**LOGIN, "ask": "A1"}, session_id=NAHIDA_CHAT)["error"] == "hermes"
    hermes.refuse.clear()
    assert call("work_start", {**LOGIN, "ask": "A1"}, session_id=NAHIDA_CHAT)["ref"] == "W2"
    assert {row.ref: (row.status, row.requested_by["ask"]) for row in workstreams(nahida)} == {
        "W1": ("failed", "A1"), "W2": ("running", "A1")}
    assert call("work_reply", {"ref": "A1", "text": "Fixed."}, session_id=NAHIDA_CHAT)["ok"]
    assert call("work_reply", {"ref": "A1", "text": "Fixed."}, session_id=NAHIDA_CHAT)["error"] == "answered"
