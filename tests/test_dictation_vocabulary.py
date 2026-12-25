"""The user's dictation words and corrections, one list per Hermes (dictation_vocabulary,
dashboard/api/dictation.py), and Hermes' speech to text reading them (hermes-conduit issue 4858)."""

import contextlib
import importlib.util
import os
import pathlib
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


vocabulary = _load("conduit_push.dictation_vocabulary", ROOT / "dictation_vocabulary.py")
_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_dictation", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)


@pytest.fixture()
def store(tmp_path):
    return vocabulary.VocabularyStore(tmp_path, clock=lambda: 1_000.0)


def test_words_keep_their_spelling_and_drop_repeats_and_blanks(store):
    saved = store.replace({"words": ["  ZD-111-3A ", "zd-111-3a", "", "Kai\u0000shi", "Conduit   app"]})
    assert saved["words"] == ["ZD-111-3A", "Kaishi", "Conduit app"]
    assert store.view()["words"] == ["ZD-111-3A", "Kaishi", "Conduit app"]
    assert store.view()["updated_at"] == 1_000.0


def test_a_write_answers_with_the_time_it_saved(store):
    assert store.replace({"words": ["Conduit"]})["updated_at"] == 1_000.0
    later = vocabulary.VocabularyStore(store.path.parent, clock=lambda: 2_000.0)
    assert later.learn({"heard": "milan", "written": "Milim"})["updated_at"] == 2_000.0
    assert later.view()["updated_at"] == 2_000.0


def test_a_strict_read_refuses_a_file_it_cant_read(store, monkeypatch):
    store.replace({"words": ["Conduit"]})
    monkeypatch.setattr(type(store.path), "read_text", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("denied")))
    assert store.view()["words"] == []
    with pytest.raises(OSError):
        store.view(strict=True)


def test_corrections_drop_no_ops_and_a_later_pair_for_the_same_words_wins(store):
    saved = store.replace({"corrections": [
        {"heard": "zt-111-3a", "written": "ZD-111-3A"},
        {"heard": "same", "written": "same"},
        {"heard": "", "written": "x"},
        {"heard": "ZT-111-3A", "written": "ZD-111-3B"},
    ]})
    assert saved["corrections"] == [{"heard": "ZT-111-3A", "written": "ZD-111-3B"}]


def test_a_list_left_out_stays(store):
    store.replace({"words": ["Kaishi"], "corrections": [{"heard": "a", "written": "b"}]})
    assert store.replace({"words": ["Conduit"]})["corrections"] == [{"heard": "a", "written": "b"}]


def test_learning_adds_the_newest_pair_and_keeps_the_rest(store):
    store.replace({"words": ["Kaishi"], "corrections": [{"heard": "one", "written": "1"}]})
    learned = store.learn({"heard": "zt-111-3a", "written": "ZD-111-3A"})
    assert learned["words"] == ["Kaishi"]
    assert learned["corrections"] == [{"heard": "one", "written": "1"}, {"heard": "zt-111-3a", "written": "ZD-111-3A"}]
    with pytest.raises(vocabulary.VocabularyError):
        store.learn({"heard": "same", "written": "same"})


def test_lists_are_capped(store):
    saved = store.replace({"words": [f"w{i}" for i in range(150)],
                           "corrections": [{"heard": f"h{i}", "written": f"w{i}"} for i in range(150)]})
    assert len(saved["words"]) == vocabulary.MAX_WORDS and saved["words"][0] == "w0"
    # The newest corrections are the ones kept.
    assert len(saved["corrections"]) == vocabulary.MAX_CORRECTIONS and saved["corrections"][-1]["heard"] == "h149"


def test_a_garbled_file_reads_as_empty(tmp_path, store):
    (tmp_path / vocabulary.FILE_NAME).write_text("{not json", encoding="utf-8")
    assert store.view() == {"words": [], "corrections": [], "updated_at": 0.0}


def test_the_prompt_lists_words_and_written_forms_after_the_hosts_own():
    state = {"words": ["Kaishi", "ZD-111-3A"], "corrections": [{"heard": "zt-111-3a", "written": "ZD-111-3A"},
                                                                {"heard": "con do it", "written": "Conduit"}]}
    assert vocabulary.prompt_with_hints("Technical talk.", state) == "Technical talk. Glossary: Kaishi, ZD-111-3A, Conduit."
    assert vocabulary.prompt_with_hints(None, state) == "Glossary: Kaishi, ZD-111-3A, Conduit."
    assert vocabulary.prompt_with_hints("As set.", {"words": [], "corrections": []}) == "As set."


def test_a_long_list_keeps_its_newest_words_in_the_prompt():
    words = [f"term-{i:03d}-xxxxxxxx" for i in range(100)]
    prompt = vocabulary.prompt_with_hints(None, {"words": words, "corrections": []})
    assert len(prompt) <= vocabulary.MAX_PROMPT_HINT_CHARS + len("Glossary: .")
    assert prompt.endswith("term-099-xxxxxxxx.") and "term-000-" not in prompt


def test_the_hook_reads_the_root_homes_list_for_any_profile(tmp_path, monkeypatch):
    profile_home = tmp_path / "profiles" / "work"
    profile_home.mkdir(parents=True)
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: profile_home)
    vocabulary.VocabularyStore(tmp_path).replace({"words": ["Kaishi"]})
    assert vocabulary.pre_transcription(file_path="x.wav", provider="openai", prompt="Base.", source="gateway") == {
        "prompt": "Base. Glossary: Kaishi."}
    vocabulary.VocabularyStore(tmp_path).replace({"words": []})
    assert vocabulary.pre_transcription(prompt="Base.") is None


def test_the_hook_never_fails_a_transcription(monkeypatch):
    def broken():
        raise OSError("gone")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", broken)
    assert vocabulary.pre_transcription(prompt="Base.") is None


def _live_socket(tmp_path, monkeypatch, seen):
    streaming = types.ModuleType("speech.transcription.streaming")
    streaming.open_streaming_session = lambda on_partial=None, stt_config=None, purpose="dictation": seen.append((stt_config, purpose)) or "session"
    transcriber = types.ModuleType("speech.transcription.transcriber")
    transcriber._load_stt_config = lambda: {"provider": "openai", "prompt": "Base."}
    package = types.ModuleType("speech.transcription")
    package.streaming, package.transcriber = streaming, transcriber
    monkeypatch.setitem(sys.modules, "speech", types.ModuleType("speech"))
    monkeypatch.setitem(sys.modules, "speech.transcription", package)
    monkeypatch.setitem(sys.modules, "speech.transcription.streaming", streaming)
    monkeypatch.setitem(sys.modules, "speech.transcription.transcriber", transcriber)
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    vocabulary.VocabularyStore(tmp_path).replace({"words": ["Kaishi"]})
    return streaming


def test_the_live_socket_gets_the_same_prompt(tmp_path, monkeypatch):
    seen = []
    streaming = _live_socket(tmp_path, monkeypatch, seen)
    vocabulary.install()
    vocabulary.install()  # once only
    assert streaming.open_streaming_session(None, purpose="conversation") == "session"
    assert seen == [({"provider": "openai", "prompt": "Base. Glossary: Kaishi."}, "conversation")]
    # Unloading the plugin puts Hermes' own back.
    vocabulary.uninstall()
    assert not getattr(streaming.open_streaming_session, "_conduit_vocabulary", False)
    streaming.open_streaming_session(None, {"prompt": "Raw."})
    assert seen[-1] == ({"prompt": "Raw."}, "dictation")


def test_one_profiles_unload_leaves_another_loads_wrapper_on(tmp_path, monkeypatch):
    seen = []
    streaming = _live_socket(tmp_path, monkeypatch, seen)
    other = _load("conduit_push__home_other.dictation_vocabulary", ROOT / "dictation_vocabulary.py")
    try:
        vocabulary.install()
        other.install()
        vocabulary.uninstall()
        streaming.open_streaming_session(None, {"prompt": "Base."})
        assert seen[-1] == ({"prompt": "Base. Glossary: Kaishi."}, "dictation"), "the other profile's load keeps it on"
    finally:
        other.uninstall()
    assert not getattr(streaming.open_streaming_session, "_conduit_vocabulary", False)


def test_a_garbled_time_reads_as_none(tmp_path):
    (tmp_path / vocabulary.FILE_NAME).write_text('{"words": ["Kaishi"], "updated_at": ' + "9" * 400 + "}", encoding="utf-8")
    state = vocabulary.VocabularyStore(tmp_path).view()
    assert state["words"] == ["Kaishi"] and state["updated_at"] == 0.0


def test_the_plugin_registers_the_hook():
    source = (ROOT / "__init__.py").read_text(encoding="utf-8")
    assert 'register_hook("pre_transcription", dictation_vocabulary.pre_transcription)' in source
    assert "dictation_vocabulary.install()" in source
    assert "dictation_vocabulary.uninstall()" in source


# --- Routes ----------------------------------------------------------------------------


@pytest.fixture()
def route_home(tmp_path, monkeypatch):
    profile_home = tmp_path / "profiles" / "work"
    profile_home.mkdir(parents=True)
    monkeypatch.setattr(api.core, "_calls_home", lambda: profile_home)
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: contextlib.nullcontext())
    api.dictation._dictation_limiter._mints.clear()
    api.dictation._dictation_read_limiter._mints.clear()
    return tmp_path


@pytest.fixture()
def edits_home(route_home, monkeypatch):
    monkeypatch.setattr(api.capabilities, "hermes_id", lambda: "a" * 32)
    return route_home


def _http():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_the_routes_save_learn_and_read_one_list_in_the_root_home(route_home):
    http = _http()
    saved = http.put(f"{BASE}/dictation/vocabulary?profile=work", json={"words": ["Kaishi"]})
    assert saved.status_code == 200 and saved.headers["cache-control"] == "no-store"
    assert saved.json()["vocabulary"]["words"] == ["Kaishi"]
    learned = http.post(f"{BASE}/dictation/corrections", json={"heard": "zt-111-3a", "written": "ZD-111-3A"})
    assert learned.json()["vocabulary"]["corrections"] == [{"heard": "zt-111-3a", "written": "ZD-111-3A"}]
    read = http.get(f"{BASE}/dictation/vocabulary").json()["vocabulary"]
    assert read["words"] == ["Kaishi"] and len(read["corrections"]) == 1
    assert (route_home / vocabulary.FILE_NAME).exists()


def test_the_routes_refuse_bad_requests(route_home):
    http = _http()
    assert http.put(f"{BASE}/dictation/vocabulary", json={"words": "Kaishi"}).status_code == 400
    assert http.put(f"{BASE}/dictation/vocabulary", json=[1]).status_code == 400
    assert http.post(f"{BASE}/dictation/corrections", json={"heard": "a", "written": "a"}).status_code == 400


def test_a_list_that_cant_be_read_answers_503(route_home):
    # A directory where the file goes: there, but it can't be read.
    (route_home / vocabulary.FILE_NAME).mkdir()
    answer = _http().get(f"{BASE}/dictation/vocabulary")
    assert answer.status_code == 503


def test_dictation_words_are_a_capability():
    assert "dictation-vocabulary" in api.capabilities.ROUTE_CAPABILITIES


# --- Per-entry edits (hermes-conduit issue 4877) ---------------------------------------

IDENTITY = "a" * 32


def _edit_body(**overrides):
    body = {"hermes_id": IDENTITY, "add_words": [], "remove_words": [],
            "set_corrections": [], "remove_corrections": []}
    body.update(overrides)
    return body


def test_get_and_edits_report_identity_and_support_only_when_available(edits_home, monkeypatch):
    http = _http()
    read = http.get(f"{BASE}/dictation/vocabulary")
    assert read.status_code == 200 and read.headers["cache-control"] == "no-store"
    body = read.json()
    assert body["ok"] is True and body["hermes_id"] == IDENTITY and body["edits"] is True
    caps = http.get(f"{BASE}/capabilities").json()
    assert caps["hermes_id"] == body["hermes_id"]
    assert "dictation-vocabulary-edits" in caps["capabilities"]
    assert body["vocabulary"] == {"words": [], "corrections": [], "updated_at": 0.0}

    saved = http.post(f"{BASE}/dictation/vocabulary/edits", json=_edit_body(add_words=["Kaishi"]))
    assert saved.status_code == 200 and saved.headers["cache-control"] == "no-store"
    assert saved.json() == http.get(f"{BASE}/dictation/vocabulary").json()

    monkeypatch.setattr(api.capabilities, "hermes_id", lambda: None)
    old = http.get(f"{BASE}/dictation/vocabulary").json()
    assert "hermes_id" not in old and "edits" not in old
    assert "dictation-vocabulary-edits" not in api.capabilities.ROUTE_CAPABILITIES


def test_the_edit_route_refuses_missing_or_wrong_host_identity_before_mutation(route_home, monkeypatch):
    http = _http()
    http.put(f"{BASE}/dictation/vocabulary", json={"words": ["Keep"]})
    before = http.get(f"{BASE}/dictation/vocabulary").json()["vocabulary"]
    monkeypatch.setattr(api.capabilities, "hermes_id", lambda: "b" * 32)
    wrong = http.post(f"{BASE}/dictation/vocabulary/edits", json=_edit_body(add_words=["Added"]))
    assert wrong.status_code == 409
    assert http.get(f"{BASE}/dictation/vocabulary").json()["vocabulary"] == before
    monkeypatch.setattr(api.capabilities, "hermes_id", lambda: None)
    missing = http.post(f"{BASE}/dictation/vocabulary/edits", json=_edit_body(add_words=["Added"]))
    assert missing.status_code == 409
    assert http.get(f"{BASE}/dictation/vocabulary").json()["vocabulary"] == before


def test_edits_add_remove_and_rewrite_case_insensitively(edits_home):
    http = _http()
    http.put(f"{BASE}/dictation/vocabulary", json={
        "words": ["Kaishi", "OldTerm"],
        "corrections": [{"heard": "conduit", "written": "Conduit"},
                        {"heard": "Milan", "written": "Milim"}],
    })
    response = http.post(f"{BASE}/dictation/vocabulary/edits", json=_edit_body(
        add_words=["Newterm", "kaishi"],
        remove_words=["OLDTERM"],
        set_corrections=[{"heard": "CONDUIT", "written": "Conduit app"},
                         {"heard": "new heard", "written": "New Written"}],
        remove_corrections=["milan"],
    ))
    assert response.status_code == 200
    saved = response.json()
    assert saved["vocabulary"]["words"] == ["kaishi", "Newterm"]
    assert saved["vocabulary"]["corrections"] == [
        {"heard": "CONDUIT", "written": "Conduit app"},
        {"heard": "new heard", "written": "New Written"},
    ]
    assert saved == http.get(f"{BASE}/dictation/vocabulary").json()


def test_remove_runs_before_add_and_set_in_one_edit(edits_home):
    http = _http()
    http.put(f"{BASE}/dictation/vocabulary", json={
        "words": ["a", "b"], "corrections": [{"heard": "X", "written": "X"}]})
    response = http.post(f"{BASE}/dictation/vocabulary/edits", json=_edit_body(
        remove_words=["A"], add_words=["A", "a"],
        remove_corrections=["x"], set_corrections=[{"heard": "x", "written": "X2"}],
    ))
    assert response.status_code == 200
    vocabulary_saved = response.json()["vocabulary"]
    assert vocabulary_saved["words"] == ["b", "a"]
    assert vocabulary_saved["corrections"] == [{"heard": "x", "written": "X2"}]


def test_newest_accepted_edit_wins_and_replays_change_nothing(tmp_path):
    clock = {"now": 100.0}
    store = vocabulary.VocabularyStore(tmp_path, clock=lambda: clock["now"])
    store.replace({"words": ["Old", "Keep"], "corrections": [{"heard": "Bar", "written": "Bar1"}]})
    first = store.edit(_edit_body(
        add_words=["Foo"], set_corrections=[{"heard": "Bar", "written": "Bar2"}]), IDENTITY)
    assert first["updated_at"] == 100.0
    assert first["words"] == ["Old", "Keep", "Foo"]
    assert first["corrections"] == [{"heard": "Bar", "written": "Bar2"}]

    clock["now"] = 200.0
    second_body = _edit_body(add_words=["FOO"], set_corrections=[{"heard": "BAR", "written": "Bar3"}])
    second = store.edit(second_body, IDENTITY)
    assert second["updated_at"] == 200.0
    assert second["words"] == ["Old", "Keep", "FOO"]
    assert second["corrections"] == [{"heard": "BAR", "written": "Bar3"}]

    clock["now"] = 300.0
    replay = store.edit(second_body, IDENTITY)
    assert replay == second and replay["updated_at"] == 200.0


def test_retry_of_overlapping_remove_and_set_preserves_hint_order(tmp_path):
    times = iter([1.0, 2.0, 3.0])
    store = vocabulary.VocabularyStore(tmp_path, clock=lambda: next(times))
    store.replace({"corrections": [{"heard": key, "written": "old-" + key} for key in "ab"]})
    body = _edit_body(remove_corrections=["a"], set_corrections=[
        {"heard": key, "written": "new-" + key} for key in "ab"])
    first = store.edit(body, IDENTITY)
    assert store.edit(body, IDENTITY) == first


def test_edits_reject_malformed_bodies_without_changing_the_list(edits_home):
    http = _http()
    http.put(f"{BASE}/dictation/vocabulary", json={"words": ["Keep"]})
    before = http.get(f"{BASE}/dictation/vocabulary").json()["vocabulary"]
    bad_bodies = [
        None, [], {}, {"hermes_id": IDENTITY, "add_words": [], "remove_words": [],
                        "set_corrections": [], "remove_corrections": "x"},
        {"hermes_id": 7, "add_words": [], "remove_words": [], "set_corrections": [], "remove_corrections": []},
        _edit_body(add_words="x"), _edit_body(remove_words=[1]), _edit_body(remove_corrections=[None]),
        _edit_body(set_corrections=[{"heard": "a"}]), _edit_body(set_corrections=[{"heard": "a", "written": 2}]),
        _edit_body(set_corrections=[{"heard": "same", "written": "same"}]),
        {key: value for key, value in _edit_body().items() if key != "remove_corrections"},
        {key: value for key, value in _edit_body().items() if key != "add_words"},
    ]
    for body in bad_bodies:
        response = http.post(f"{BASE}/dictation/vocabulary/edits", json=body)
        assert response.status_code == 400, (body, response.status_code, response.text)
    malformed = http.post(f"{BASE}/dictation/vocabulary/edits", content="{not json",
                          headers={"content-type": "application/json"})
    assert malformed.status_code == 400
    assert http.get(f"{BASE}/dictation/vocabulary").json()["vocabulary"] == before


def test_edits_refuse_excess_instead_of_evicting_other_entries(edits_home):
    http = _http()
    words = [f"word-{i}" for i in range(vocabulary.MAX_WORDS)]
    pairs = [{"heard": f"heard-{i}", "written": f"written-{i}"}
             for i in range(vocabulary.MAX_CORRECTIONS)]
    http.put(f"{BASE}/dictation/vocabulary", json={"words": words, "corrections": pairs})
    before = http.get(f"{BASE}/dictation/vocabulary").json()["vocabulary"]

    over_word = http.post(f"{BASE}/dictation/vocabulary/edits", json=_edit_body(add_words=["one-more"]))
    assert over_word.status_code == 400
    assert http.get(f"{BASE}/dictation/vocabulary").json()["vocabulary"] == before

    # A remove plus two adds still exceeds: the whole edit is refused, the removal included.
    atomic = http.post(f"{BASE}/dictation/vocabulary/edits", json=_edit_body(
        remove_words=["word-0"], add_words=["one-more", "two-more"]))
    assert atomic.status_code == 400
    assert http.get(f"{BASE}/dictation/vocabulary").json()["vocabulary"] == before

    over_pair = http.post(f"{BASE}/dictation/vocabulary/edits", json=_edit_body(
        set_corrections=[{"heard": "another", "written": "Another"}]))
    assert over_pair.status_code == 400
    assert http.get(f"{BASE}/dictation/vocabulary").json()["vocabulary"] == before

    # Rewriting an existing key at the cap is allowed; removing one frees a slot.
    rewrite = http.post(f"{BASE}/dictation/vocabulary/edits", json=_edit_body(
        add_words=["WORD-0"], set_corrections=[{"heard": "HEARD-0", "written": "Rewritten"}]))
    assert rewrite.status_code == 200
    saved = rewrite.json()["vocabulary"]
    assert saved["words"][0] == "WORD-0" and len(saved["words"]) == vocabulary.MAX_WORDS
    assert saved["corrections"][-1]["written"] == "Rewritten"
    assert len(saved["corrections"]) == vocabulary.MAX_CORRECTIONS

    swap = http.post(f"{BASE}/dictation/vocabulary/edits", json=_edit_body(
        remove_words=["word-1"], add_words=["replacement"],
        remove_corrections=["heard-1"],
        set_corrections=[{"heard": "replacement heard", "written": "Replacement"}]))
    assert swap.status_code == 200
    swapped = swap.json()["vocabulary"]
    assert len(swapped["words"]) == len(swapped["corrections"]) == vocabulary.MAX_WORDS
    assert "replacement" in swapped["words"] and "word-1" not in swapped["words"]
    assert {"heard": "replacement heard", "written": "Replacement"} in swapped["corrections"]


def test_edits_keep_the_sixty_character_limit_and_allow_a_256kib_envelope(edits_home):
    http = _http()
    long_word = "w" * 80
    long_heard = "h" * 70
    long_written = "d" * 75
    saved = http.post(f"{BASE}/dictation/vocabulary/edits", json=_edit_body(
        add_words=[long_word], set_corrections=[{"heard": long_heard, "written": long_written}]))
    assert saved.status_code == 200
    vocabulary_saved = saved.json()["vocabulary"]
    assert vocabulary_saved["words"] == ["w" * vocabulary.MAX_CHARS]
    assert vocabulary_saved["corrections"] == [
        {"heard": "h" * vocabulary.MAX_CHARS, "written": "d" * vocabulary.MAX_CHARS}]

    big_but_allowed = _edit_body(add_words=["x" * 200_000])
    accepted = http.post(f"{BASE}/dictation/vocabulary/edits", json=big_but_allowed)
    assert accepted.status_code == 200
    too_big = _edit_body(add_words=["x" * (256 * 1024)])
    refused = http.post(f"{BASE}/dictation/vocabulary/edits", json=too_big)
    assert refused.status_code == 413


def test_concurrent_edits_are_atomic_and_keep_every_change(tmp_path):
    import threading
    store = vocabulary.VocabularyStore(tmp_path)
    count = 24
    barrier = threading.Barrier(count)
    failures = []

    def edit(index):
        try:
            barrier.wait(timeout=10)
            store.edit(_edit_body(add_words=[f"word-{index}"]), IDENTITY)
        except Exception as exc:  # noqa: BLE001
            failures.append(exc)

    threads = [threading.Thread(target=edit, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert failures == []
    assert sorted(store.view()["words"]) == sorted(f"word-{i}" for i in range(count))


def test_edits_are_serialized_with_conflicting_per_key_changes(tmp_path):
    import threading
    store = vocabulary.VocabularyStore(tmp_path)
    barrier = threading.Barrier(2)
    clock_a, clock_b = {"now": 10.0}, {"now": 20.0}

    def edit(store_, clock, spelling):
        barrier.wait(timeout=10)
        clock["now"] += 1
        store_.edit(_edit_body(add_words=[spelling],
                               set_corrections=[{"heard": "Term", "written": spelling}]), IDENTITY)

    first = vocabulary.VocabularyStore(tmp_path, clock=lambda: clock_a["now"])
    second = vocabulary.VocabularyStore(tmp_path, clock=lambda: clock_b["now"])
    threads = [threading.Thread(target=edit, args=(first, clock_a, "Alpha")),
               threading.Thread(target=edit, args=(second, clock_b, "alpha"))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    final = store.view()
    assert len(final["words"]) == 1 and final["words"][0] in ("Alpha", "alpha")
    assert len(final["corrections"]) == 1
    assert final["corrections"][0]["heard"].casefold() == "term"
    assert final["corrections"][0]["written"] == final["words"][0]


def test_dictation_routes_answer_the_dashboard_owner_only(route_home, monkeypatch):
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: "/home/x/.hermes/profiles/work")
    http = _http()
    calls = (
        ("get", f"{BASE}/dictation/vocabulary", {}),
        ("put", f"{BASE}/dictation/vocabulary", {"json": {"words": ["Kaishi"]}}),
        ("post", f"{BASE}/dictation/vocabulary/edits", {"json": _edit_body(add_words=["Kaishi"])}),
        ("post", f"{BASE}/dictation/corrections", {"json": {"heard": "zt", "written": "ZD"}}),
    )
    for method, path, kwargs in calls:
        answer = getattr(http, method)(path, **kwargs)
        assert answer.status_code == 403, f"{method} {path} returned {answer.status_code}"
        assert answer.headers["cache-control"] == "no-store"
        assert answer.json()["detail"] == "The dictation list answers the dashboard's owner only"
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: None)
    assert http.get(f"{BASE}/dictation/vocabulary").status_code == 200
