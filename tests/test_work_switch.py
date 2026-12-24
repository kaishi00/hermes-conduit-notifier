"""Who gets the new way of working: nobody by a plugin update alone, a TestFlight Conduit's host, and a bot whose user picked it."""
import json

import pytest
from test_work import work, plugin, home, on, bots, hermes, start, call, as_bot, BOT_CHAT, NAHIDA_CHAT

passive, runtime, asks, stores = work.work_passive, work.work_runtime, work.work_worker_ask, work.work_store


def ways(home):
    stores._managed_cache.clear()
    return passive.enabled(home), runtime.enabled(home), asks.enabled(home)


def save(home, **body):
    return work.app_set_settings(home, body)


def test_an_update_alone_changes_nothing(home):
    home.mkdir(parents=True, exist_ok=True)
    assert ways(home) == (False, False, False)
    said = work.app_settings(home)
    assert (said["managed_work"], said["managed_work_picked"], said["managed_work_host"]) == ("off", False, None)
    assert "decision_model" not in said


def test_a_testflight_conduit_turns_it_on_for_every_bot_that_never_picked(bots):
    first, other = bots["hermes"], bots["nahida"]
    assert save(first, managed_work_host="on")["managed_work"] == "on"
    assert ways(first) == ways(other) == (True, True, True)
    assert "decision_model" in work.app_settings(other)


def test_a_bots_own_pick_wins_and_a_later_testflight_connection_leaves_it(bots):
    first, other = bots["hermes"], bots["nahida"]
    save(first, managed_work_host="on")
    said = save(first, managed_work="off")
    assert (said["managed_work"], said["managed_work_picked"]) == ("off", True)
    save(first, managed_work_host="on")
    assert ways(first) == (False, False, False) and ways(other) == (True, True, True)
    assert save(first, managed_work="on")["managed_work"] == "on"


def test_a_host_turned_off_stays_off(bots):
    stores.set_host_managed_work(bots["hermes"], "off")
    save(bots["hermes"], managed_work_host="on")
    assert ways(bots["hermes"]) == (False, False, False)


def test_the_hosts_other_default_is_kept_beside_it(bots):
    home = bots["hermes"]
    stores.set_host_default_policy(home, "strict")
    stores.set_host_managed_work(home, "on")
    kept = json.loads((stores.host_root(home) / stores.HOST_DEFAULTS_FILE).read_text())
    assert kept == {"workstreams": "strict", "managed_work": "on"}
    stores.set_host_default_policy(home, None)
    assert ways(home)[0]


@pytest.mark.parametrize("body", [{"managed_work": "auto"}, {"managed_work": True}, {"managed_work_host": "off"}, {"managed_work_host": None}])
def test_anything_else_is_refused_and_changes_nothing(home, body):
    home.mkdir(parents=True, exist_ok=True)
    assert save(home, **body)["ok"] is False
    assert ways(home) == (False, False, False)


def test_a_damaged_or_foreign_file_never_turns_it_on(home, tmp_path):
    home.mkdir(parents=True, exist_ok=True)
    path = stores.host_root(home) / stores.HOST_DEFAULTS_FILE
    for text in ("{", "[]", '{"managed_work": true}', '{"managed_work": "yes"}'):
        path.write_text(text)
        assert not ways(home)[0], text
    (tmp_path / "elsewhere").write_text("on")
    (home / "conduit").mkdir(exist_ok=True)
    (home / "conduit" / passive.MAIN).symlink_to(tmp_path / "elsewhere")
    assert not ways(home)[0]


def test_a_copied_bot_folder_brings_no_choice_of_another_bots(home):
    home.mkdir(parents=True, exist_ok=True)
    (home / "conduit").mkdir(exist_ok=True)
    (home / "conduit" / passive.MAIN).write_text("/another/bot")
    assert not ways(home)[0] and work.app_settings(home)["managed_work_picked"] is False
    stores.set_host_managed_work(home, "on")
    assert ways(home) == (True, True, True)


class Ctx:
    def __init__(self):
        self.tools, self.times = {}, 0

    def register_tool(self, name, schema, **_):
        self.tools[name] = schema
        self.times += name == "work_progress"


def test_the_tools_follow_the_switch_without_a_restart(home, monkeypatch):
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(work, "_pinned_home", home)
    ctx = Ctx()
    work._offer_tools(ctx)
    options = lambda: ctx.tools["work_progress"]["parameters"]["properties"]
    assert "assignment" not in options() and "said" not in ctx.tools["work_ask"]["parameters"]["properties"]
    save(home, managed_work="on")
    assert "assignment" in options() and "said" in ctx.tools["work_ask"]["parameters"]["properties"]
    work.follow_switch()
    assert ctx.times == 2  # the same switch again offers nothing again
    # Turned off by another process: the next turn follows it.
    passive.pick(home, "off")
    work.turn_started("some-chat")
    assert "assignment" not in options() and ctx.times == 3


def test_a_long_report_is_kept_as_before_until_its_on(on, hermes, home):
    assert start()["ok"]
    for value, limit in (("off", stores.RESULT_CHARS), ("on", stores.KEPT_CHARS)):
        passive.pick(home, value)
        kept = on.update("W1", last_result="word " * 6000).last_result
        assert limit - 200 < len(kept) <= limit, value


def test_work_under_way_can_be_read_and_closed_after_the_switch_goes_off(on, hermes, home):
    passive.pick(home, "on")
    on.set_coordination("auto")
    assert start()["ok"]
    passive.pick(home, "off")
    assert call("work_read", {"ref": "W1"})["ok"] and call("work_list", {})["ok"]
    assert call("work_stop", {"ref": "W1"})["ok"] and call("work_close", {"ref": "W1"})["ok"]


@pytest.mark.parametrize("value, limit", [("off", stores.RESULT_CHARS), ("on", stores.KEPT_CHARS)])
def test_a_cut_report_never_goes_as_a_whole_answer(on, hermes, home, monkeypatch, value, limit):
    passive.pick(home, value)
    monkeypatch.setattr(work, "_pinned_home", home)
    ctx = Ctx()
    work._offer_tools(ctx)
    assert f"up to {limit:,} characters" in ctx.tools["work_reply"]["description"]
    assert start()["ok"]
    on.update("W1", status="done", last_result="word " * 6000)
    ask = on.add(kind="ask_in", title="From Nahida", goal="How did it go?", coordinator=BOT_CHAT, status="waiting",
                 reply_to={"bot": "nahida", "ref": "A1"})
    said = call("work_reply", {"ref": ask.ref, "from": "W1"})
    assert said["ok"] is False and said["error"] == "too_long", said


@pytest.mark.parametrize("asker, answerer, limit", [("on", "on", stores.KEPT_CHARS), ("off", "on", stores.RESULT_CHARS),
                                                    ("on", "off", stores.RESULT_CHARS), ("off", "off", stores.RESULT_CHARS)])
def test_an_answer_is_never_longer_than_the_bot_that_asked_keeps(bots, hermes, monkeypatch, asker, answerer, limit):
    passive.pick(bots["hermes"], asker)
    passive.pick(bots["nahida"], answerer)
    assert call("work_ask", {"bot": "nahida", "text": "Summarise the outage."})["ok"]
    as_bot(monkeypatch, bots, "nahida")
    over = call("work_reply", {"ref": "A1", "text": "x" * (limit + 1)}, session_id=NAHIDA_CHAT)
    assert over["error"] == "too_long" and f"{limit:,}" in over["note"], over
    whole = "z" * limit
    assert call("work_reply", {"ref": "A1", "text": whole}, session_id=NAHIDA_CHAT)["ok"]
    assert stores.Store(bots["hermes"]).get("A1").last_result == whole
