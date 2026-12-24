"""What Hermes waits on, kept for a call from Hermes to read and answer
with no chat open (calls_store: note_waiting, answer_waiting)."""

import importlib.util
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("conduit_push_test_call_waiting_store", ROOT / "calls_store.py")
store_module = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = store_module
_spec.loader.exec_module(store_module)
CallStore = store_module.CallStore
map_answer = store_module.map_answer
is_skip = store_module.is_skip

BATCH = [
    {"qid": "q0", "question": "Which environment?", "choices": ["staging (Recommended)", "prod"], "multi_select": False},
    {"qid": "q1", "question": "Which tests should run?", "choices": ["unit", "ui", "smoke"], "multi_select": True},
]

# A batch Conduit shows as a form: several questions, some with no choices.
FORM = [
    {"qid": "q0", "question": "Leaving from?", "choices": [], "multi_select": False},
    {"qid": "q1", "question": "Your kind of escape?", "choices": ["Beach", "City", "Pass"], "multi_select": False},
    {"qid": "q2", "question": "Total trip budget?", "choices": [], "multi_select": False},
]


@pytest.fixture
def store(tmp_path):
    clock = {"now": 1000.0}
    calls = CallStore(tmp_path, clock=lambda: clock["now"])
    calls.update_settings({"enabled": True, "alerts": True})
    calls.clock_state = clock
    return calls


def test_no_wait_is_a_calls_with_alert_calls_off(tmp_path):
    calls = CallStore(tmp_path)
    assert calls.note_waiting("s1", "question", request_id="conduit-push-a", questions=BATCH) is False
    assert calls.waiting_for("s1") is None


def test_an_approval_follower_ends_once_alert_calls_are_off(tmp_path):
    calls = CallStore(tmp_path)
    calls.update_settings({"enabled": True, "alerts": True})
    assert calls.note_waiting("s1", "approval", description="Run it?", command="make") is True
    assert calls.has_waiting("s1", "approval")
    calls.update_settings({"alerts": False})
    calls.forget_waiting("s1", "approval")
    assert calls.note_waiting("s1", "approval", description="Run it again?", command="make") is False
    assert not calls.has_waiting("s1", "approval"), "an unfollowed wait keeps no follower going"
    assert len(calls.waiting_list()) == 1, "it is still listed"


def test_a_listed_only_question_is_no_calls_with_alert_calls_on(store):
    # Asked with no push out (an unpaired profile): only its chat takes the answer.
    assert store.note_waiting("s1", "question", request_id="conduit-push-a", questions=BATCH, title="Deploy",
                              listed_only=True) is False
    listed, = store.waiting_list()
    assert (listed["summary"], listed["title"], listed["questions"]) == ("Which environment?", "Deploy", 2)
    assert store.waiting_for("s1") is None
    assert store.answer_waiting("s1", answer="prod")["status"] == "not_waiting"
    assert store.forget_waiting("s1", "question") == 1
    assert store.waiting_list() == []


def test_a_listed_only_question_takes_no_written_answer(tmp_path):
    # Nothing polls for it: taken here, the user's words would reach nobody.
    calls = CallStore(tmp_path)
    calls.note_waiting("s1", "question", request_id="conduit-push-a", questions=BATCH, listed_only=True)
    assert CallStore(tmp_path).answer_in_writing("s1", "prod") is False
    assert len(calls.waiting_list()) == 1
    # One a push went out for still takes them, alert calls on or off.
    calls.note_waiting("s1", "question", request_id="conduit-push-b", questions=BATCH)
    assert calls.answer_in_writing("s1", "prod") is True


def test_a_full_list_drops_a_listed_wait_before_one_a_call_may_answer(tmp_path):
    from calls_store import MAX_WAITING
    calls = CallStore(tmp_path)
    calls.update_settings({"enabled": True, "alerts": True})
    calls.note_waiting("followed", "approval", description="Run it?", command="make")
    calls.update_settings({"alerts": False})
    for index in range(MAX_WAITING):
        calls.note_waiting(f"s{index}", "approval", description="Run it?", command="make")
    listed = calls.waiting_list()
    assert len(listed) == MAX_WAITING
    assert listed[-1]["session_ids"] == ["followed"], "the followed wait stays"
    assert calls.waiting_for("followed") is not None


def test_a_call_reads_a_followed_wait_for_two_hours_the_list_longer(tmp_path):
    clock = {"now": 1000.0}
    calls = CallStore(tmp_path, clock=lambda: clock["now"])
    calls.update_settings({"enabled": True, "alerts": True})
    calls.note_waiting("s1", "approval", description="Run it?", command="make")
    clock["now"] += 2 * 3600
    assert calls.waiting_for("s1") is None and not calls.has_waiting("s1", "approval")
    assert calls.answer_waiting("s1", choice="once")["status"] == "not_waiting"
    assert len(calls.waiting_list()) == 1, "still listed while Hermes may wait"


def test_the_needs_you_list_keeps_every_wait_even_with_alert_calls_off(tmp_path):
    clock = {"now": 1000.0}
    calls = CallStore(tmp_path, clock=lambda: clock["now"])
    assert calls.note_waiting(["s1", "rt-1"], "approval", description="Run the migration?",
                              command="rm -rf build", title="Release prep") is False
    clock["now"] = 1005.0
    calls.note_waiting("s2", "question", request_id="conduit-push-a", questions=BATCH, title="Deploy\nplan")
    listed = calls.waiting_list()
    assert [item["kind"] for item in listed] == ["question", "approval"], "newest first"
    question, approval = listed
    assert question["title"] == "Deploy plan" and question["summary"] == "Which environment?"
    assert question["questions"] == 2 and question["session_ids"] == ["s2"]
    assert approval["summary"] == "Run the migration?" and approval["title"] == "Release prep"
    assert approval["session_ids"] == ["s1", "rt-1"] and approval["at"] == 1000.0
    assert "command" not in approval, "the list never shows a command"
    stored = json.loads((tmp_path / "conduit-calls.json").read_text())["waiting"]
    assert all(not item["command"] and not item["command_sha"] for item in stored), "nor keeps one"
    # Without alert calls, a call can neither read nor answer them.
    assert calls.waiting_for("s1") is None
    assert calls.answer_waiting("s1", choice="once")["status"] == "not_waiting"
    # Answered anywhere: it leaves the list.
    assert calls.forget_waiting("rt-1", "approval") == 1
    assert [item["kind"] for item in calls.waiting_list()] == ["question"]


def test_a_wait_in_a_room_this_hermes_hosts_names_the_room(tmp_path):
    # hermes-conduit#2064: Needs you opens the room, whose card answers it.
    calls = CallStore(tmp_path, clock=lambda: 1000.0)
    calls.note_waiting("s1", "approval", description="Run it?", title="Zoo trip", room="conduit-1")
    calls.note_waiting("s2", "approval", description="Run that?", room="bad/room id")
    calls.note_waiting("s3", "approval", description="And this?")
    listed = {item["session_ids"][0]: item for item in calls.waiting_list()}
    assert listed["s1"]["room"] == "conduit-1" and listed["s1"]["title"] == "Zoo trip"
    assert "room" not in listed["s2"] and "room" not in listed["s3"]


def test_the_needs_you_list_drops_waits_hermes_gave_up_on(store):
    store.note_waiting("s1", "approval", description="Run it?", command="make")
    store.note_waiting("w1", "approval", description="Push it?", command="git push")
    store.clock_state["now"] = 1400.0
    store.note_waiting("s2", "question", request_id="conduit-push-a", questions=BATCH)
    listed = store.waiting_list(max_age={"approval": 330.0})
    assert [item["session_ids"] for item in listed] == [["s2"]]
    # A workstream's waits are listed too (Eric, 2026-12-04).
    assert sorted(item["session_ids"][0] for item in store.waiting_list()) == ["s1", "s2", "w1"]
    # With alert calls on they stay a call's to read too.
    assert store.waiting_for("s1")["kind"] == "approval"


def test_a_questions_row_carries_its_card_as_the_push_did(store):
    # hermes-conduit#2556: a Conduit on screen draws the card from the list.
    card = {"kind": "clarify", "request_id": "conduit-push-a", "question": "Which environment?",
            "choices": ["staging", "production"],
            "questions": [{"qid": "q0", "question": "Which environment?", "choices": ["staging", "production"]},
                          {"qid": "q1", "question": "Which tests?", "choices": ["unit", "ui"], "multi_select": True},
                          {"qid": "", "question": "No id"}, "junk"],
            "extra": "dropped"}
    store.note_waiting("s1", "question", request_id="conduit-push-a", questions=BATCH, decision=card)
    # Another wait's card, or a malformed one, isn't kept.
    store.note_waiting("s2", "question", request_id="conduit-push-b", questions=BATCH, decision=card)
    store.note_waiting("s3", "question", request_id="conduit-push-c", questions=BATCH, decision="card")
    store.note_waiting("s4", "approval", description="Run it?", decision=card)
    listed = {item["session_ids"][0]: item for item in store.waiting_list()}
    assert listed["s1"]["decision"] == {
        "kind": "clarify", "request_id": "conduit-push-a", "question": "Which environment?",
        "choices": ["staging", "production"],
        "questions": [{"qid": "q0", "question": "Which environment?", "choices": ["staging", "production"]},
                      {"qid": "q1", "question": "Which tests?", "choices": ["unit", "ui"], "multi_select": True}]}
    assert all("decision" not in listed[key] for key in ("s2", "s3", "s4"))
    # The relay holds a question: its wait takes the card then, and only
    # its own.
    assert store.keep_waiting_card("conduit-push-c", {**card, "request_id": "conduit-push-c"}) is True
    assert store.keep_waiting_card("conduit-push-b", card) is False
    assert store.keep_waiting_card("conduit-push-zz", {**card, "request_id": "conduit-push-zz"}) is False
    listed = {item["session_ids"][0]: item for item in store.waiting_list()}
    assert listed["s3"]["decision"]["request_id"] == "conduit-push-c" and "decision" not in listed["s2"]
    # The relay let the question go while Hermes still waits on its own
    # prompt: listed, without a card that would refuse the answer.
    assert store.forget_waiting_card("conduit-push-a") is True
    assert store.forget_waiting_card("conduit-push-a") is False
    listed = {item["session_ids"][0]: item for item in store.waiting_list()}
    assert "decision" not in listed["s1"] and listed["s1"]["kind"] == "question"
    # A legacy one-question call's card stays scalar.
    store.note_waiting("s5", "question", request_id="conduit-push-e", questions=BATCH,
                       decision={"kind": "clarify", "request_id": "conduit-push-e", "question": "Go on?"})
    assert next(item for item in store.waiting_list() if item["session_ids"] == ["s5"])["decision"] == {
        "kind": "clarify", "request_id": "conduit-push-e", "question": "Go on?"}


def test_a_wait_kept_before_the_list_still_reads_as_a_calls(tmp_path):
    clock = {"now": 1000.0}
    calls = CallStore(tmp_path, clock=lambda: clock["now"])
    calls.update_settings({"enabled": True, "alerts": True})
    calls.note_waiting("s1", "approval", description="Run it?", command="make")
    raw = json.loads(calls.path.read_text())
    for item in raw["waiting"]:
        item.pop("followed"), item.pop("title")
    calls.path.write_text(json.dumps(raw))
    assert calls.waiting_for("s1")["kind"] == "approval"
    assert calls.waiting_list()[0]["title"] == ""


def test_a_call_reads_the_batch_and_answers_it_one_question_at_a_time(store):
    assert store.note_waiting(["s1", "rt-1"], "question", request_id="conduit-push-a", questions=BATCH)
    waiting = store.waiting_for("rt-1")
    assert waiting["kind"] == "question"
    assert [q["number"] for q in waiting["questions"]] == [1, 2]
    assert waiting["questions"][0]["choices"] == ["staging (Recommended)", "prod"]

    first = store.answer_waiting("s1", answer="the recommended one")
    assert first["status"] == "answered" and first["answer"] == "staging"
    assert first["next"]["number"] == 2 and first["next"]["multi_select"] is True
    assert store.take_answers("conduit-push-a") is None, "not until every question has an answer"

    second = store.answer_waiting("s1", answer="one and three")
    assert second["answer"] == "unit, smoke" and "next" not in second
    assert store.answers_ready("conduit-push-a")
    assert store.take_answers("conduit-push-a") == {"q0": "staging (Recommended)", "q1": json.dumps(["unit", "smoke"])}
    assert store.waiting_for("s1") is None, "taken once"


def test_a_forms_questions_may_be_left_blank_by_saying_skip(store):
    store.note_waiting("s1", "question", request_id="conduit-push-f", questions=FORM)
    waiting = store.waiting_for("s1")
    assert [question["may_leave_blank"] for question in waiting["questions"]] == [True, True, True]

    first = store.answer_waiting("s1", answer="Toronto")
    assert first["answer"] == "Toronto" and first["next"]["may_leave_blank"] is True
    # A choice it names comes first: "pass" picks the choice called Pass.
    assert store.answer_waiting("s1", answer="pass", question=2)["answer"] == "Pass"
    skipped = store.answer_waiting("s1", answer="Leave it blank, please.")
    assert skipped == {"status": "answered", "question": 3, "answer": "left blank", "skipped": True}
    assert store.take_answers("conduit-push-f") == {"q0": "Toronto", "q1": "Pass", "q2": ""}


def test_words_that_leave_it_blank_win_over_a_choice_named_inside_them(store):
    # Only a choice named whole is picked over them: "leave it blank" beside
    # a choice called Blank, or "I'll pass" beside Pass, leaves it blank.
    form = [
        {"qid": "q0", "question": "Anything to add?", "choices": [], "multi_select": False},
        {"qid": "q1", "question": "Which cushion?", "choices": ["Blank", "Striped"], "multi_select": False},
        {"qid": "q2", "question": "Your kind of escape?", "choices": ["Beach", "Pass"], "multi_select": False},
    ]
    store.note_waiting("s1", "question", request_id="conduit-push-g", questions=form)
    assert store.answer_waiting("s1", answer="leave it blank", question=2)["skipped"] is True
    assert store.answer_waiting("s1", answer="I'll pass", question=3)["skipped"] is True
    assert store.answer_waiting("s1", answer="blank")["answer"] == "blank", "not a skip: the words go as they are"
    assert store.take_answers("conduit-push-g") == {"q0": "blank", "q1": "", "q2": ""}


def test_any_question_may_be_left_blank_as_its_cards_skip_does(store):
    # A batch of choices only, and a question on its own, may be skipped too,
    # as the card's Skip leaves them (hermes-conduit#3080): each has its qid.
    store.note_waiting("s1", "question", request_id="conduit-push-a", questions=BATCH)
    assert [question["may_leave_blank"] for question in store.waiting_for("s1")["questions"]] == [True, True]
    assert store.answer_waiting("s1", answer="skip")["skipped"] is True
    store.note_waiting("s2", "question", request_id="conduit-push-b", questions=FORM[:1])
    assert store.waiting_for("s2")["questions"][0]["may_leave_blank"] is True
    assert store.answer_waiting("s2", answer="skip") == {"status": "answered", "question": 1, "answer": "left blank",
                                                         "skipped": True}
    assert store.take_answers("conduit-push-b") == {"q0": ""}


# Conduit reads the same words the same way (HermesCallWaitingTests'
# testSkipIsReadTheSameWayAsThePlugin): the two lists move together.
SKIPS = [
    "skip", "Skip it.", "skip this one, please", "I'll pass", "leave it blank", "Leave that empty",
    "go ahead and skip it please", "Überspringen", "lass es leer", "ich passe", "sáltala", "déjalo en blanco",
    "je passe", "laisse-le vide", "lewati saja", "biarkan kosong", "salta questa domanda", "lascialo in bianco",
    "pomiń to pytanie", "pode pular", "deixa em branco", "Пропусти этот вопрос", "оставь пустым", "bunu atla",
    "boş bırak", "スキップ", "スキップでお願いします", "飛ばしてください", "空欄のままでお願いします", "跳过", "这个问题跳过吧",
    "留空", "스킵해 주세요", "비워 두세요", "이건 패스할게요", "skip to the next question", "Skip to the next one.",
    "überspringen, nächste Frage", "salta a la siguiente pregunta", "passons à la suivante",
    "lewati, lanjut ke berikutnya", "salta alla prossima domanda", "pomiń, następne pytanie", "pula pra próxima",
    "пропусти, следующий вопрос", "atla, sonraki soru", "スキップして次の質問へ", "跳过，下一题", "跳過，下一個",
    "건너뛰어, 다음 질문으로", "다음으로 넘어가",
]
NOT_SKIPS = [
    "", "Toronto", "not sure yet", "next week", "don't skip it", "skip the hotel", "skip?", "blanco", "leer",
    "go ahead and skip it now please", "nicht überspringen", "no lo saltes", "不要跳过", "跳过吗", "スキップしないで",
    "건너뛰지 마세요", "the next one", "next question", "nächste Woche", "la siguiente", "次の質問", "下一个", "다음",
]


@pytest.mark.parametrize("words", SKIPS)
def test_skip_words_in_the_apps_languages(words):
    assert is_skip(words)


@pytest.mark.parametrize("words", NOT_SKIPS)
def test_words_that_are_an_answer_not_a_skip(words):
    assert not is_skip(words)


def test_answering_a_question_already_answered_or_gone(store):
    store.note_waiting("s1", "question", request_id="conduit-push-a", questions=BATCH[:1])
    store.answer_waiting("s1", answer="2", question=1)
    assert store.answer_waiting("s1", answer="1", question=1)["status"] == "answered"
    assert store.take_answers("conduit-push-a") == {"q0": "prod"}
    assert store.answer_waiting("s1", answer="1")["status"] == "not_waiting"
    store.note_waiting("s1", "question", request_id="conduit-push-b", questions=BATCH)
    with pytest.raises(ValueError):
        store.answer_waiting("s1", answer="1", question=5)


def test_a_long_multi_select_answer_survives_a_reload(store):
    choices = [f"choice {number} " + "x" * 190 for number in range(12)]
    store.note_waiting("s1", "question", request_id="conduit-push-c",
                       questions=[{"qid": "q0", "question": "Which?", "choices": choices, "multi_select": True}])
    store.answer_waiting("s1", answer=", ".join(str(number) for number in range(1, 13)))
    assert json.loads(store.take_answers("conduit-push-c")["q0"]) == choices


def test_an_answer_hermes_should_hear_in_the_users_words(store):
    choices = ["staging (Recommended)", "prod"]
    assert map_answer("Before I choose: what does prod change?", choices, False) == (
        "Before I choose: what does prod change?", [])
    assert map_answer("not the recommended one", choices, False) == ("not the recommended one", [])
    assert map_answer("something else entirely", choices, False) == ("something else entirely", [])
    assert map_answer("the second one", choices, False) == ("prod", ["prod"])
    assert map_answer("Staging", choices, False) == ("staging (Recommended)", ["staging"])
    assert map_answer("let's go with prod", choices, False) == ("prod", ["prod"])
    assert map_answer("1 and 2", choices, False) == ("1 and 2", []), "one choice only"
    assert map_answer("7", choices, False) == ("7", [])


def test_a_longer_label_said_and_a_label_named_recommended_pick_only_themselves():
    """Conduit issue 3975, matching HermesCallWaiting.pickedChoices."""
    regions = ["Production", "Production East", "Staging"]
    assert map_answer("Production East, please", regions, True) == (json.dumps(["Production East"]), ["Production East"])
    assert map_answer("production and staging", regions, True)[1] == ["Production", "Staging"]
    assert map_answer("Production East and Production", regions, True)[1] == ["Production", "Production East"]
    overlapping = ["Production", "Production East", "East Production"]
    assert map_answer("Production East Production please", overlapping, True)[1] == ["Production East", "East Production"]
    assert map_answer("the recommended one", ["Defaults (Recommended)", "Recommended"], False)[1] == ["Defaults"]
    assert map_answer("Recommended please", ["Defaults (Recommended)", "Recommended"], False)[1] == ["Recommended"]
    # Conduit issue 3993: "option" asks for the marked choice, naming words say the label.
    assert map_answer("the recommended option", ["Defaults (Recommended)", "Recommended"], False)[1] == ["Defaults"]
    assert map_answer("the one called Recommended", ["Defaults (Recommended)", "Recommended"], False)[1] == ["Recommended"]
    assert map_answer("the option named recommended", ["Defaults (Recommended)", "Recommended"], False)[1] == ["Recommended"]
    presets = ["Defaults (Recommended)", "Recommended settings"]
    assert map_answer("recommended settings please", presets, False) == ("Recommended settings", ["Recommended settings"])
    assert map_answer("the recommended one", presets, False) == ("Defaults (Recommended)", ["Defaults"])


def test_an_approval_is_answered_once_and_a_cut_command_only_denied(store):
    assert store.note_waiting("s1", "approval", description="Delete the build cache", command="rm -rf build")
    waiting = store.waiting_for("s1")
    assert waiting == {"kind": "approval", "description": "Delete the build cache", "command": "rm -rf build",
                       "command_cut": False, "answered": False}
    with pytest.raises(ValueError):
        store.answer_waiting("s1", choice="always")
    assert store.answer_waiting("s1", choice="once")["status"] == "answered"
    taken = store.take_approval("s1")
    assert taken["choice"] == "once" and len(taken["command_sha"]) == 64
    assert store.take_approval("s1") is None

    store.note_waiting("s2", "approval", description="Run a long script", command="x" * 2000)
    assert store.waiting_for("s2")["command_cut"] is True
    assert store.answer_waiting("s2", choice="once")["status"] == "refused"
    assert store.answer_waiting("s2", choice="deny", reason="Before I choose: why?")["status"] == "answered"
    assert store.take_approval("s2")["reason"] == "Before I choose: why?"


def test_a_wait_is_forgotten_once_answered_elsewhere_or_old(store):
    store.note_waiting("s1", "approval", description="Deploy", command="make deploy")
    store.note_waiting("s1", "question", request_id="conduit-push-a", questions=BATCH)
    assert store.forget_waiting("s1", "approval") == 1
    assert store.waiting_for("s1")["kind"] == "question"
    store.clock_state["now"] += store_module.WAITING_TTL_S + 1
    assert store.waiting_for("s1") is None


def test_an_approval_with_no_command_can_only_be_denied(store):
    store.note_waiting("s1", "approval", description="Clean up", command="")
    assert store.answer_waiting("s1", choice="once")["status"] == "refused"
    assert store.answer_waiting("s1", choice="deny")["status"] == "answered"


def test_a_calls_approval_answer_is_said_to_go_only_once_hermes_took_it(store):
    store.note_waiting("s1", "approval", description="Delete the build cache", command="rm -rf build")
    answer_id = store.answer_waiting("s1", choice="once")["answer_id"]
    claimed = store.take_approval("s1", keep=True)
    assert claimed["answer_id"] == answer_id
    # Being passed on: not taken back however long it takes.
    assert store.approval_delivery(answer_id, wait_s=0) == "claimed"
    assert store.waiting_for("s1")["answered"] is True
    store.settle_approval(answer_id, True)
    assert store.approval_delivery(answer_id, wait_s=0) == "resolved"
    assert store.waiting_for("s1") is None

    store.note_waiting("s1", "approval", description="Deploy", command="make deploy")
    answer_id = store.answer_waiting("s1", choice="deny")["answer_id"]
    store.take_approval("s1", keep=True)
    store.settle_approval(answer_id, False)
    assert store.approval_delivery(answer_id, wait_s=0) == "missed"


def test_a_calls_approval_answer_nothing_took_is_taken_back(store):
    store.note_waiting("s1", "approval", description="Deploy", command="make deploy")
    answer_id = store.answer_waiting("s1", choice="once")["answer_id"]
    assert store.approval_delivery(answer_id, wait_s=0) == "withdrawn"
    # Still waiting, unanswered: the agent's process finds nothing to pass on.
    assert store.waiting_for("s1")["answered"] is False
    assert store.take_approval("s1", keep=True) is None
    assert store.approval_delivery(answer_id, wait_s=0) == "withdrawn"

    # Answered on its card before anything took it: missed, at once.
    answer_id = store.answer_waiting("s1", choice="once")["answer_id"]
    store.forget_waiting("s1", "approval")
    assert store.approval_delivery(answer_id, wait_s=60) == "missed"


def test_an_approval_answer_from_a_plugin_before_delivery_reads_as_unanswered(store):
    store.note_waiting("s1", "approval", description="Deploy", command="make deploy")
    state = json.loads(store.path.read_text())
    state["waiting"][0]["choice"] = "once"
    store.path.write_text(json.dumps(state))
    assert store.waiting_for("s1")["answered"] is False
    assert store.take_approval("s1") is None


def test_an_answer_whose_delivery_record_is_gone_is_still_taken_back(store):
    store.note_waiting("s1", "approval", description="Deploy", command="make deploy")
    answer_id = store.answer_waiting("s1", choice="once")["answer_id"]
    state = json.loads(store.path.read_text())
    state["delivered"] = []
    store.path.write_text(json.dumps(state))
    assert store.approval_delivery(answer_id, wait_s=0) == "withdrawn"
    assert store.waiting_for("s1")["answered"] is False


def test_a_parked_question_rereads_only_when_the_file_changes(store, monkeypatch):
    # The clarify loop asks every second for up to an hour (#563).
    store.note_waiting("s1", "question", request_id="conduit-push-m", questions=BATCH)
    monkeypatch.setattr(store_module, "SETTLED_NS", 0)
    loads = []
    real_load = CallStore._load

    def counting_load(self, **kwargs):
        loads.append(kwargs)
        return real_load(self, **kwargs)

    monkeypatch.setattr(CallStore, "_load", counting_load)
    for _ in range(5):
        assert store.answers_ready("conduit-push-m") is False
    assert len(loads) == 1, "an unchanged file is read once"

    store.answer_waiting("s1", answer="prod")
    store.answer_waiting("s1", answer="unit")
    assert store.answers_ready("conduit-push-m") is True, "a write is seen at once"


def test_a_just_written_file_is_never_trusted_unchanged(store, monkeypatch):
    store.note_waiting("s1", "question", request_id="conduit-push-r", questions=BATCH)
    loads = []
    real_load = CallStore._load
    monkeypatch.setattr(CallStore, "_load", lambda self, **kw: loads.append(kw) or real_load(self, **kw))
    # Written within the settle window (made wide, so a slow worker can't
    # step past it): a second write in the same timestamp tick could look
    # the same to a stat.
    monkeypatch.setattr(store_module, "SETTLED_NS", 3_600_000_000_000)
    assert store.answers_ready("conduit-push-r") is False
    assert store.answers_ready("conduit-push-r") is False
    assert len(loads) == 2


def test_a_read_that_failed_is_not_remembered_as_not_yet(store, monkeypatch):
    store.note_waiting("s1", "question", request_id="conduit-push-f", questions=BATCH)
    monkeypatch.setattr(store_module, "SETTLED_NS", 0)
    real_read = pathlib.Path.read_text
    failing = [True]

    def read_text(self, *args, **kwargs):
        if failing and self == store.path:
            failing.clear()
            raise OSError(24, "Too many open files")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    assert store.answers_ready("conduit-push-f") is False
    loads = []
    real_load = CallStore._load
    monkeypatch.setattr(CallStore, "_load", lambda self, **kw: loads.append(kw) or real_load(self, **kw))
    assert store.answers_ready("conduit-push-f") is False
    assert loads, "the failed read wasn't remembered: the file is read again"


# --- Approve or Deny on an approval's notification (hermes-conduit issue 3548) ---

import hashlib  # noqa: E402

BUILD_SHA = hashlib.sha256(b"rm -rf build").hexdigest()


def test_a_pushed_approval_is_followed_with_alert_calls_off(tmp_path):
    calls = CallStore(tmp_path)
    assert calls.note_waiting("s1", "approval", description="Clear it?", command="rm -rf build", pushed=True) is True
    assert calls.has_waiting("s1", "approval"), "its notification may answer it: the follower runs"
    assert calls.waiting_for("s1") is None, "a call still reads only with alert calls on"
    assert calls.answer_waiting("s1", choice="once")["status"] == "not_waiting", "nor answers it"


def test_approve_on_the_notification_names_the_command_it_showed(tmp_path):
    calls = CallStore(tmp_path)
    calls.note_waiting("s1", "approval", description="Clear it?", command="rm -rf build", pushed=True)
    assert calls.answer_pushed_approval("s1", choice="once", command_sha=None)["status"] == "refused"
    other = hashlib.sha256(b"rm -rf /").hexdigest()
    assert calls.answer_pushed_approval("s1", choice="once", command_sha=other)["status"] == "changed"
    assert calls.answer_pushed_approval("s1", choice="deny", command_sha=other)["status"] == "changed"
    answered = calls.answer_pushed_approval("s1", choice="once", command_sha=BUILD_SHA.upper())
    assert answered["status"] == "answered" and answered["choice"] == "once" and answered["answer_id"]
    taken = calls.take_approval("s1", keep=True)
    assert taken["choice"] == "once" and taken["command_sha"] == BUILD_SHA
    # A second tap (the Watch's copy) keeps the first answer.
    again = calls.answer_pushed_approval("s1", choice="deny", command_sha=BUILD_SHA)
    assert again["choice"] == "once" and again["answer_id"] == answered["answer_id"]


def test_deny_on_the_notification_needs_no_command(tmp_path):
    calls = CallStore(tmp_path)
    calls.note_waiting("s1", "approval", description="Clear it?", command="x" * 700, pushed=False)
    assert calls.answer_pushed_approval("s1", choice="deny", command_sha="")["status"] == "not_waiting", \
        "one whose push couldn't show the command isn't answered from it"
    calls.note_waiting("s2", "approval", description="Clear it?", command="rm -rf build", pushed=True)
    assert calls.answer_pushed_approval("s2", choice="deny", command_sha="")["status"] == "answered"


def test_a_pushed_approval_answers_for_a_calls_age_limit(tmp_path):
    clock = {"now": 1000.0}
    calls = CallStore(tmp_path, clock=lambda: clock["now"])
    calls.note_waiting("s1", "approval", description="Clear it?", command="rm -rf build", pushed=True)
    clock["now"] += 2 * 3600
    assert calls.answer_pushed_approval("s1", choice="once", command_sha=BUILD_SHA)["status"] == "not_waiting"
    assert not calls.has_waiting("s1", "approval")


@pytest.mark.parametrize("kwargs", [
    {"session_id": "", "choice": "once", "command_sha": BUILD_SHA},
    {"session_id": "s1", "choice": "always", "command_sha": BUILD_SHA},
    {"session_id": "s1", "choice": "once", "command_sha": "abc"},
])
def test_a_malformed_notification_answer_is_refused(tmp_path, kwargs):
    calls = CallStore(tmp_path)
    calls.note_waiting("s1", "approval", description="Clear it?", command="rm -rf build", pushed=True)
    with pytest.raises(ValueError):
        calls.answer_pushed_approval(kwargs.pop("session_id"), **kwargs)


def test_a_question_is_never_pushed_answerable(tmp_path):
    calls = CallStore(tmp_path)
    assert calls.note_waiting("s1", "question", request_id="conduit-push-a", questions=BATCH, pushed=True) is False
