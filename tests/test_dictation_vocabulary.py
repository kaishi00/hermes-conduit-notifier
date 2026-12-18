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
