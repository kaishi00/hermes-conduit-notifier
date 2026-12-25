import os
import contextlib
import contextvars
import importlib.util
import pathlib
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

# client.py imports hermes_constants at import time; same stub as the clarify tests.
if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_personality", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_plugin():
    # A synthetic package of its own, so this doesn't collide with the one the
    # clarify tests build (Hermes' plugin loader does the same).
    name = "conduit_push_personality"
    pkg_spec = importlib.util.spec_from_file_location(name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(pkg_spec)
    sys.modules[name] = module
    pkg_spec.loader.exec_module(module)
    return module


api = _load_plugin_api()
plugin = _load_plugin()

_active_profile = contextvars.ContextVar("active_profile", default=None)


@pytest.fixture
def hermes(monkeypatch, tmp_path):
    """Stub Hermes: per-profile homes, profile scope, and load_soul_md."""
    state = types.SimpleNamespace(souls={}, calls=[], entered=[])

    def home():
        return tmp_path / (_active_profile.get() or "default")

    @contextlib.contextmanager
    def scope(profile):
        state.entered.append(profile)
        token = _active_profile.set(profile)
        try:
            yield
        finally:
            _active_profile.reset(token)

    def load_soul_md(context_length=None, home_override=None):
        state.calls.append(home_override)
        return state.souls.get(Path(home_override).name)

    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = home
    profiles = types.ModuleType("hermes_cli.web_server_profiles")
    profiles._config_profile_scope = scope
    prompt_builder = types.ModuleType("agent.prompt_builder")
    prompt_builder.load_soul_md = load_soul_md
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_profiles", profiles)
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.prompt_builder", prompt_builder)
    monkeypatch.setattr(api.memory, "_personality_limiter",
                        api.core._MintLimiter(api.memory.PERSONALITY_LIMIT, api.memory.PERSONALITY_WINDOW_S))
    state.home = tmp_path
    return state


@pytest.fixture
def client(hermes):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


# --- Route ------------------------------------------------------------------


def test_route_returns_the_soul(client, hermes):
    hermes.souls["default"] = "You are Judge Judy. Be brisk."
    response = client.get(f"{BASE}/personality")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True, "available": True, "text": "You are Judge Judy. Be brisk."}
    assert hermes.calls == [hermes.home / "default"]


@pytest.mark.parametrize("soul", [None, "", "   \n  "])
def test_route_without_a_soul_is_unavailable(client, hermes, soul):
    hermes.souls["default"] = soul
    assert client.get(f"{BASE}/personality").json() == {"ok": True, "available": False, "text": ""}


def test_text_is_capped(client, hermes):
    hermes.souls["default"] = "x" * 20000
    text = client.get(f"{BASE}/personality").json()["text"]
    assert len(text) == api.memory.PERSONALITY_MAX_CHARS
    assert text.endswith("…")


def test_older_hermes_without_load_soul_md_is_unavailable(client, hermes, monkeypatch):
    # The module exists but lacks the name: plain ImportError naming the module.
    monkeypatch.setitem(sys.modules, "agent.prompt_builder", types.ModuleType("agent.prompt_builder"))
    assert client.get(f"{BASE}/personality").json() == {"ok": True, "available": False, "text": ""}


def test_hermes_without_the_agent_package_is_unavailable(hermes, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent.prompt_builder", None)  # import raises ModuleNotFoundError
    assert api.memory.personality() == {"available": False, "text": ""}


def test_a_broken_import_inside_hermes_is_not_reported_as_missing(hermes, monkeypatch):
    def broken():
        raise ModuleNotFoundError("No module named 'yaml'", name="yaml")

    monkeypatch.setattr(api.memory, "_hermes_soul_md", broken)
    with pytest.raises(ModuleNotFoundError):
        api.memory.personality()


def test_route_reads_the_requested_profile(client, hermes):
    hermes.souls["default"] = "default soul"
    hermes.souls["coder"] = "coder soul"
    assert client.get(f"{BASE}/personality?profile=coder").json()["text"] == "coder soul"
    assert client.get(f"{BASE}/personality").json()["text"] == "default soul"
    # Always enters the scope, even without a profile.
    assert hermes.entered == ["coder", None]
    assert hermes.calls == [hermes.home / "coder", hermes.home / "default"]


def test_named_profile_fails_closed_without_profile_scoping(client, hermes, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_profiles", types.ModuleType("hermes_cli.web_server_profiles"))
    response = client.get(f"{BASE}/personality?profile=coder")
    assert response.status_code == 503
    assert hermes.calls == []


def test_unknown_profile_passes_hermes_error_through(client, hermes, monkeypatch):
    from fastapi import HTTPException

    @contextlib.contextmanager
    def scope(profile):
        if profile:
            raise HTTPException(status_code=404, detail="Profile not found")
        yield

    monkeypatch.setattr(sys.modules["hermes_cli.web_server_profiles"], "_config_profile_scope", scope)
    response = client.get(f"{BASE}/personality?profile=ghost")
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"


def test_route_hides_unexpected_errors(client, hermes, monkeypatch):
    def broken():
        raise OSError("/home/secret/.hermes/SOUL.md unreadable")

    monkeypatch.setattr(api.memory, "_hermes_soul_md", broken)
    response = client.get(f"{BASE}/personality")
    assert response.status_code == 500
    assert "secret" not in response.text
    assert response.json()["detail"] == "Personality request failed on the host (OSError)"


def test_route_is_rate_limited_per_profile(client, hermes, monkeypatch):
    monkeypatch.setattr(api.memory, "_personality_limiter", api.core._MintLimiter(1, 60.0, message="slow down"))
    assert client.get(f"{BASE}/personality").status_code == 200
    assert client.get(f"{BASE}/personality?profile=coder").status_code == 200
    limited = client.get(f"{BASE}/personality?profile=current")
    assert limited.status_code == 429
    assert limited.json()["detail"] == "slow down"
    assert limited.headers["cache-control"] == "no-store"


# --- pre_llm_call hook --------------------------------------------------------


@pytest.fixture(autouse=True)
def _plugins_own_voice_note(monkeypatch):
    # The note the plugin falls back to: inside a real Hermes install, its own
    # tools.voice_live wording would otherwise win (notifier #322).
    monkeypatch.setattr(plugin, "_voice_live_prefix", plugin._VOICE_LIVE_NOTE_PREFIX)


VOICE_NOTE = (
    "[Note: this message is a delegation from a live spoken conversation. The text is a voice "
    "transcript ...]"
)


def _history(content, *, extra=()):
    return [{"role": "system", "content": "sys"}, {"role": "user", "content": "earlier"},
            {"role": "assistant", "content": "ok"}, *extra, {"role": "user", "content": content}]


def test_register_adds_the_hook():
    hooks = {}
    ctx = types.SimpleNamespace(profile_name="default", register_hook=lambda name, fn: hooks.setdefault(name, fn),
                                register_cli_command=lambda **kwargs: None)
    plugin.register(ctx)
    assert hooks["pre_llm_call"].__wrapped__ is plugin._pre_llm_call


def test_hook_fires_on_a_voice_live_turn_with_string_content():
    content = f"{VOICE_NOTE}\n[Recent spoken conversation, newest last:\nuser: hi]\n\nwhat's the verdict?"
    result = plugin._pre_llm_call(conversation_history=_history(content), user_message="what's the verdict?")
    assert result == {"context": plugin.PERSONA_VOICE_NOTE}
    assert "*sets down the gavel*" in plugin.PERSONA_VOICE_NOTE


def test_a_phone_that_shows_cards_adds_the_screen_to_the_voice_note(monkeypatch):
    content = f"{VOICE_NOTE}\n\nshow me the forecast"
    # A call's screen, not any Conduit that draws cards: one that draws them
    # in chats alone (the desktop) has no screen a call can put them on.
    monkeypatch.setattr(plugin.show_tool, "call_screen", lambda: True)
    monkeypatch.setattr(plugin.show_tool, "available", lambda: False)
    note = plugin._pre_llm_call(conversation_history=_history(content))["context"]
    assert note == plugin.PERSONA_VOICE_NOTE + "\n" + plugin.SHOW_VOICE_NOTE
    assert "conduit_show" in note
    monkeypatch.setattr(plugin.show_tool, "call_screen", lambda: False)
    monkeypatch.setattr(plugin.show_tool, "available", lambda: True)
    assert plugin._pre_llm_call(conversation_history=_history(content)) == {"context": plugin.PERSONA_VOICE_NOTE}


def test_hook_fires_on_a_voice_live_turn_with_list_content():
    content = [{"type": "text", "text": VOICE_NOTE}, {"type": "image_url", "image_url": {"url": "data:"}},
               {"type": "text", "text": "what is this?"}]
    assert plugin._pre_llm_call(conversation_history=_history(content)) == {"context": plugin.PERSONA_VOICE_NOTE}


@pytest.mark.parametrize("module", ["speech.voice.live_policy", "speech.voice.live", "tools.voice_live"])  # 1.0.3 on, 0.23.6 on, before
def test_hook_uses_hermes_own_note_when_available(monkeypatch, module):
    voice_live = types.ModuleType(module)
    voice_live.VOICE_LIVE_TURN_NOTE = "[Note: a newer spoken-delegation wording]"
    for name in ("speech", "speech.voice", "tools"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    for name in ("speech.voice.live_policy", "speech.voice.live", "tools.voice_live"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, module, voice_live)
    monkeypatch.setattr(plugin, "_voice_live_prefix", None)
    assert plugin._pre_llm_call(conversation_history=_history("[Note: a newer spoken-delegation wording]\n\nhi"))
    assert plugin._pre_llm_call(conversation_history=_history(f"{VOICE_NOTE}\n\nhi")) is None


@pytest.mark.parametrize("history", [
    None,
    [],
    "not a list",
    _history("plain typed message"),
    _history(f"quoting it: {VOICE_NOTE}"),
    _history([{"type": "image_url", "image_url": {"url": "data:"}}]),
    # Only the current (last) user turn counts.
    [{"role": "user", "content": f"{VOICE_NOTE}\n\nold"}, {"role": "assistant", "content": "ok"},
     {"role": "user", "content": "typed now"}],
    [{"role": "assistant", "content": VOICE_NOTE}],
])
def test_hook_is_a_no_op_otherwise(history):
    assert plugin._pre_llm_call(conversation_history=history) is None


def test_hook_never_raises():
    class Exploding(list):
        def __reversed__(self):
            raise RuntimeError("boom")

    assert plugin._pre_llm_call(conversation_history=Exploding([{}])) is None
    assert plugin._pre_llm_call() is None
    assert plugin._pre_llm_call(conversation_history=[{"role": "user", "content": [None, 3, {"type": "text"}]}]) is None


def _manifest_list(manifest, key):
    """A top-level list in plugin.yaml, or None when the key is missing."""
    lines = manifest.splitlines()
    if f"{key}:" not in lines:
        return None
    items = []
    for line in lines[lines.index(f"{key}:") + 1:]:
        if not line.startswith("  - "):
            break
        items.append(line[4:].strip())
    return items


def test_manifest_declares_what_register_registers(monkeypatch):
    # Hermes' plugin validator compares these canonical keys with what
    # register() registers, so each must list exactly that.
    monkeypatch.setattr(plugin, "_clarify_loop_active", plugin._clarify_loop_active)
    monkeypatch.setattr(plugin.clarify_loop, "profile", plugin.clarify_loop.profile)
    hooks, tools, middleware = [], [], []
    ctx = types.SimpleNamespace(profile_name="default", register_hook=lambda name, fn: hooks.append(name),
                                register_tool=lambda name, **kwargs: tools.append(name),
                                register_skill=lambda name, path: None,
                                register_middleware=lambda kind, fn: middleware.append(kind),
                                register_cli_command=lambda **kwargs: None)
    plugin.register(ctx)
    manifest = (ROOT / "plugin.yaml").read_text()
    assert sorted(_manifest_list(manifest, "provides_hooks") or []) == sorted(hooks)
    assert sorted(_manifest_list(manifest, "provides_tools") or []) == sorted(tools) and tools
    assert _manifest_list(manifest, "provides_middleware") == middleware
    assert _manifest_list(manifest, "hooks") is None, "provides_hooks is the canonical key"


def test_a_hermes_that_refuses_the_hook_keeps_the_other_hooks():
    hooks = []

    def register_hook(name, fn):
        if name == "pre_llm_call":
            raise ValueError("unknown hook")
        hooks.append(name)

    ctx = types.SimpleNamespace(profile_name="default", register_hook=register_hook,
                                register_cli_command=lambda **kwargs: None)
    plugin.register(ctx)
    assert "post_llm_call" in hooks and "subagent_stop" in hooks


def test_hook_finds_the_note_in_a_later_text_part():
    content = [{"type": "text", "text": "[Note: something else first]"}, {"type": "text", "text": f"{VOICE_NOTE}\n\nhi"}]
    assert plugin._pre_llm_call(conversation_history=_history(content)) == {"context": plugin.PERSONA_VOICE_NOTE}


def test_older_load_soul_md_without_home_override_reads_the_scoped_home(client, hermes, monkeypatch):
    hermes.souls["work"] = "Work persona."

    def load_soul_md(context_length=None):
        return hermes.souls.get(sys.modules["hermes_constants"].get_hermes_home().name)

    monkeypatch.setattr(sys.modules["agent.prompt_builder"], "load_soul_md", load_soul_md)
    response = client.get(f"{BASE}/personality", params={"profile": "work"})
    assert response.status_code == 200
    assert response.json()["text"] == "Work persona."


def test_a_hung_read_times_out(client, hermes, monkeypatch):
    import threading

    release = threading.Event()

    def hung():
        release.wait(5)
        return "late"

    monkeypatch.setattr(api.memory, "_hermes_soul_md", hung)
    monkeypatch.setattr(api.memory, "PERSONALITY_TIMEOUT_S", 0.2)
    try:
        response = client.get(f"{BASE}/personality")
    finally:
        release.set()
    assert response.status_code == 504
    assert response.headers["cache-control"] == "no-store"
