"""Pages, kept on the host (page_store, page_tool, dashboard/api/pages.py)."""

import contextlib
import importlib.util
import json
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


pages = _load("conduit_push.page_store", ROOT / "page_store.py")
tool = _load("conduit_push.page_tool", ROOT / "page_tool.py")
_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_pages", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)

HTML = "<!DOCTYPE html><html><body><h1>Habits</h1></body></html>"

INTERACTIVE = "conduit_page_publish_interactive"
COUNTER = {"version": 1, "blocks": [{"type": "counter", "label": "Count <units> & parts", "initial": 2}]}


def test_interactive_publishes_local_runtime_and_pinned_page(store):
    receipt = _call(INTERACTIVE, {"title": "Count", "document": COUNTER}, store)
    assert receipt["ok"], receipt
    html, version = store.html(receipt["id"], receipt["version"])
    assert version == 1 and receipt["directive"] == f'::page{{id="{receipt["id"]}" v="1"}}'
    assert "Count &lt;units&gt; &amp; parts" in html
    assert html.count("<script>") == 1 and ".textContent" in html
    assert "default-src 'none'" in html and "script-src-attr 'none'" in html
    assert store.data(receipt["id"]) == {}


@pytest.mark.parametrize("args", [
    {"html": "<p>HTML is not input</p>"},
    {"script": "console.log('hello')"},
    {"page_id": "not-an-update"},
    {"document": {"version": True, "blocks": COUNTER["blocks"]}},
    {"document": {"version": 2, "blocks": COUNTER["blocks"]}},
    {"document": {"version": 1, "blocks": [{"type": "storage", "key": "test"}]}},
    {"document": {"version": 1, "blocks": [{"type": "counter", "label": "Count", "initial": True}]}},
    {"document": {"version": 1, "blocks": [{"type": "counter", "label": "Count", "initial": 1000}]}},
    {"document": {"version": 1, "blocks": [{"type": "counter", "label": "Count", "initial": 1, "url": "https://example.invalid"}]}},
    {"document": {"version": 1, "blocks": [{"type": "text", "text": "x" * 1025}]}},
    {"document": {"version": 1, "blocks": [{"type": "text", "text": "\ud800"}]}},
    {"document": {"version": 1, "blocks": [{"type": "text", "text": "Hi"}] * 33}},
    {"document": {"version": 1, "blocks": [{"type": "section", "title": "Outer", "collapsed": False, "children": COUNTER["blocks"]}]}},
])
def test_interactive_rejects_outside_closed_contract_without_writing(store, args):
    receipt = _call(INTERACTIVE, {"title": "Count", "document": COUNTER, **args}, store)
    assert receipt["ok"] is False and receipt["error"] == "invalid", receipt
    assert store.pages() == []


def test_interactive_child_cannot_publish(store):
    receipt = json.loads(tool.handle(INTERACTIVE, {"title": "Count", "document": COUNTER},
                                    store=store, session_id="child", is_child=lambda sid: sid == "child"))
    assert receipt["error"] == "subagent", receipt
    assert store.pages() == []


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture()
def store(tmp_path):
    return pages.PageStore(tmp_path, clock=Clock())


def _tick(store, seconds=1.0):
    store.clock.now += seconds


# --- The store ---------------------------------------------------------------------


def test_a_publish_makes_a_page_with_its_first_version(store, tmp_path):
    meta = store.publish("Habit tracker", HTML, description="Ticks per day", note="first", session_id="s1")
    assert pages.PAGE_ID.fullmatch(meta["id"]) and meta["id"].startswith("habit-tracker-")
    assert meta["current"] == 1 and meta["title"] == "Habit tracker" and meta["description"] == "Ticks per day"
    assert meta["versions"] == [{"n": 1, "created_at": 1_000_000.0, "size": len(HTML), "session_id": "s1",
                                 "note": "first"}]
    folder = tmp_path / "conduit-pages" / meta["id"]
    assert (folder / "v1.html").read_text() == HTML
    assert json.loads((folder / "meta.json").read_text())["id"] == meta["id"]
    assert store.html(meta["id"]) == (HTML, 1)


def test_a_title_without_letters_still_gets_an_id(store):
    assert store.publish("📈!!", HTML)["id"].startswith("page-")
    assert store.publish("Café crème " * 10, HTML)["id"].startswith("cafe-creme-cafe-creme")


def test_publishing_again_adds_a_version_and_keeps_the_old_one(store):
    first = store.publish("Habits", HTML, description="kept")
    _tick(store)
    again = store.publish("Habits v2", "<p>two</p>", page_id=first["id"], note="dark mode")
    assert again["id"] == first["id"] and again["current"] == 2 and again["title"] == "Habits v2"
    assert again["description"] == "kept", "a publish without a description keeps the page's"
    assert again["updated_at"] == 1_000_001.0 and again["created_at"] == 1_000_000.0
    assert store.html(first["id"]) == ("<p>two</p>", 2)
    assert store.html(first["id"], 1) == (HTML, 1)
    assert [v["note"] for v in store.page(first["id"])["versions"]] == [None, "dark mode"]


def test_the_oldest_versions_go_past_the_cap_never_the_current(store, tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "MAX_VERSIONS", 3)
    page_id = store.publish("Page", "<p>1</p>")["id"]
    for n in range(2, 6):
        store.publish("Page", f"<p>{n}</p>", page_id=page_id)
    meta = store.page(page_id)
    assert [v["n"] for v in meta["versions"]] == [3, 4, 5] and meta["current"] == 5
    assert sorted(p.name for p in (tmp_path / "conduit-pages" / page_id).glob("v*.html")) == \
        ["v3.html", "v4.html", "v5.html"]
    with pytest.raises(pages.PageError) as error:
        store.html(page_id, 1)
    assert error.value.code == "not_found"


def test_the_list_is_newest_first_without_versions(store):
    old = store.publish("Old", HTML)["id"]
    _tick(store)
    new = store.publish("New", HTML)["id"]
    _tick(store)
    store.publish("Old", HTML, page_id=old)
    listed = store.pages()
    assert [page["id"] for page in listed] == [old, new]
    assert listed[0]["version_count"] == 2 and "versions" not in listed[0]


def test_limits_are_refused(store, monkeypatch):
    too_big = "x" * (pages.MAX_HTML_BYTES + 1)
    with pytest.raises(pages.PageError) as error:
        store.publish("Big", too_big)
    assert error.value.code == "too_large"
    # The size is the UTF-8 bytes, not the characters.
    with pytest.raises(pages.PageError):
        store.publish("Big", "é" * (pages.MAX_HTML_BYTES // 2 + 1))
    assert store.pages() == []
    monkeypatch.setattr(pages, "MAX_PAGES", 2)
    store.publish("One", HTML)
    store.publish("Two", HTML)
    with pytest.raises(pages.PageError) as error:
        store.publish("Three", HTML)
    assert error.value.code == "too_many"


def test_bad_publishes_are_refused(store):
    for title, html in ((None, HTML), ("", HTML), ("  ", HTML), (5, HTML), ("T", ""), ("T", None), ("T", b"<p>")):
        with pytest.raises(pages.PageError) as error:
            store.publish(title, html)
        assert error.value.code == "invalid"
    for page_id in ("missing-page", "../etc", "A", "a/b", 7):
        with pytest.raises(pages.PageError) as error:
            store.publish("T", HTML, page_id=page_id)
        assert error.value.code == "not_found"
    assert store.pages() == []


def test_titles_and_notes_are_cleaned_and_cut(store):
    meta = store.publish("  Tab\x00le  " + "x" * 300, HTML, note="n" * 500)
    assert meta["title"].startswith("Table") and len(meta["title"]) == pages.MAX_TITLE_CHARS
    assert len(meta["versions"][0]["note"]) == pages.MAX_NOTE_CHARS


def test_a_failed_first_version_leaves_no_page(store, monkeypatch):
    real = pages._write

    def failing(path, body):
        if path.name.endswith(".html"):
            raise OSError("disk full")
        real(path, body)

    monkeypatch.setattr(pages, "_write", failing)
    with pytest.raises(OSError):
        store.publish("Page", HTML)
    assert store.pages() == [] and list((store.root).iterdir()) == [store.root / ".lock"]


def test_delete_removes_the_page_and_its_data(store, tmp_path):
    page_id = store.publish("Page", HTML)["id"]
    store.set_data(page_id, "k", 1)
    store.delete(page_id)
    assert store.pages() == [] and not (tmp_path / "conduit-pages" / page_id).exists()
    with pytest.raises(pages.PageError):
        store.delete(page_id)


def test_data_is_kept_per_page(store):
    page_id = store.publish("Tracker", HTML)["id"]
    other = store.publish("Other", HTML)["id"]
    assert store.data(page_id) == {}
    store.set_data(page_id, "days", {"mon": True, "tue": [1, 2.5, None, "x"]})
    store.set_data(page_id, "count.v1", 3)
    assert store.data(page_id) == {"days": {"mon": True, "tue": [1, 2.5, None, "x"]}, "count.v1": 3}
    assert store.data(other) == {}
    assert store.remove_data(page_id, "count.v1") is True and store.remove_data(page_id, "count.v1") is False
    assert store.data(page_id) == {"days": {"mon": True, "tue": [1, 2.5, None, "x"]}}
    # A new version keeps the page's data.
    store.publish("Tracker", HTML, page_id=page_id)
    assert "days" in store.data(page_id)


def test_data_keys_and_values_are_checked(store, monkeypatch):
    page_id = store.publish("Tracker", HTML)["id"]
    for key in ("", "a/b", "a b", "x" * 129, None, 3, "ключ", ".", ".."):
        with pytest.raises(pages.PageError) as error:
            store.set_data(page_id, key, 1)
        assert error.value.code == "bad_key"
    with pytest.raises(pages.PageError) as error:
        store.set_data(page_id, "k", float("nan"))
    assert error.value.code == "invalid"
    with pytest.raises(pages.PageError) as error:
        store.set_data("no-such-page", "k", 1)
    assert error.value.code == "not_found"
    monkeypatch.setattr(pages, "MAX_DATA_BYTES", 100)
    store.set_data(page_id, "a", "x" * 50)
    with pytest.raises(pages.PageError) as error:
        store.set_data(page_id, "b", "x" * 50)
    assert error.value.code == "too_large"
    assert store.data(page_id) == {"a": "x" * 50}, "a refused write changes nothing"


def test_hand_edited_files_are_read_safely(store, tmp_path):
    page_id = store.publish("Page", HTML)["id"]
    folder = tmp_path / "conduit-pages" / page_id
    (folder / "data.json").write_text("[" * 100_000 + "]" * 100_000)
    assert store.data(page_id) == {}
    (folder / "data.json").write_text(json.dumps({"ok": 1, "bad key": 2}))
    assert store.data(page_id) == {"ok": 1}
    # "." and ".." pass the character class but name no key (#1419): a read
    # leaves them out, and the next write drops them from the file.
    (folder / "data.json").write_text(json.dumps({"ok": 1, ".": 2, "..": 3}))
    assert store.data(page_id) == {"ok": 1}
    store.set_data(page_id, "more", 4)
    assert json.loads((folder / "data.json").read_text()) == {"ok": 1, "more": 4}
    meta = json.loads((folder / "meta.json").read_text())
    (folder / "meta.json").write_text(json.dumps({**meta, "current": 99, "versions": meta["versions"] + ["junk"]}))
    assert store.page(page_id)["current"] == 1
    (folder / "meta.json").write_text("not json")
    assert store.pages() == []
    (tmp_path / "conduit-pages" / "stray-file").write_text("x")
    (tmp_path / "conduit-pages" / "Not_A_Page").mkdir()
    assert store.pages() == []


def test_an_unreadable_data_file_is_not_overwritten(store, monkeypatch):
    page_id = store.publish("Page", HTML)["id"]
    store.set_data(page_id, "keep", 1)
    path = store.root / page_id / "data.json"
    real = type(path).read_text

    def unreadable(self, *args, **kwargs):
        if self == path:
            raise PermissionError("busy")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", unreadable)
    with pytest.raises(OSError):
        store.set_data(page_id, "other", 2)
    monkeypatch.undo()
    assert store.data(page_id) == {"keep": 1}


def test_the_directive_is_quoted():
    assert pages.directive("habits-3f2a9c") == '::page{id="habits-3f2a9c"}'
    assert pages.directive("habits-3f2a9c", 2) == '::page{id="habits-3f2a9c" v="2"}'


# --- The tools ---------------------------------------------------------------------


def _call(name, args, store, session_id="s1"):
    return json.loads(tool.handle(name, args, session_id=session_id, store=store))


def test_publish_tells_the_model_to_put_the_directive_on_its_own_line(store):
    answer = _call("conduit_page_publish", {"title": "Habits", "html": HTML, "description": "d"}, store)
    page_id = answer["id"]
    assert answer["ok"] and answer["version"] == 1 and answer["directive"] == f'::page{{id="{page_id}"}}'
    assert f'Put ::page{{id="{page_id}"}} on its own line in your reply' in answer["note"]
    assert store.page(page_id)["versions"][0]["session_id"] == "s1"
    again = _call("conduit_page_publish", {"title": "Habits", "html": "<p>2</p>", "page_id": page_id, "note": "n"}, store)
    assert again["version"] == 2 and again["id"] == page_id and "version 2" in again["note"]


def test_portable_publish_returns_a_version_pinned_card_fetchable_by_the_existing_viewer(route_home, monkeypatch):
    monkeypatch.setattr(tool, "get_hermes_home", lambda: route_home)
    registered = {}
    tool.register(types.SimpleNamespace(register_tool=lambda **entry: registered.update({entry["name"]: entry})))
    body = "<style>p { color: navy }</style><p>Résumé &amp; notes</p>"
    assert "conduit_page_publish_portable" in registered
    receipt = json.loads(registered["conduit_page_publish_portable"]["handler"](
        {"title": "Meeting notes", "html": body}, session_id="fixture-session"))
    page_id = receipt["id"]
    assert receipt["ok"] and receipt["directive"] == f'::page{{id="{page_id}" v="1"}}'
    path = f"{BASE}/pages/{page_id}"
    first = _http().get(f"{path}/html?v=1")
    assert first.status_code == 200 and first.headers["x-conduit-page-version"] == "1"
    assert '<meta http-equiv="Content-Security-Policy"' in first.text
    assert "<style>p { color: navy }</style></head>" in first.text
    assert "<body><p>Résumé &amp; notes</p></body>" in first.text
    assert _http().get(f"{path}/html?v=1").content == first.content
    assert _http().get(path).json()["page"]["versions"][0]["session_id"] == "fixture-session"


@pytest.mark.parametrize(("body", "code"), [
    ("", "invalid"),
    (None, "invalid"),
    ("https://example.invalid/page.html", "invalid"),
    ("reports/status.html", "invalid"),
    ("<p>nul\x00</p>", "invalid"),
    ("<p>bad \ud800</p>", "invalid"),
    ("<p><em>mismatched</p></em>", "invalid"),
    ("<p><script>console.log(1)</script></p>", "unsupported_html"),
    ("<p onclick='demo()'>event</p>", "unsupported_html"),
    ("<form><input></form>", "unsupported_html"),
    ("<a href='https://example.invalid'>external</a>", "unsupported_html"),
    ("<img src='file:///report.png'>", "unsupported_html"),
    ("<img src='data:image/png;base64,eA==' srcset='https://example.invalid/p.png'>", "unsupported_html"),
    ("<meta http-equiv='refresh' content='0; url=https://example.invalid'><p>redirect</p>", "unsupported_html"),
    ("<style><!-- <head> --></style><p>nonsense</p>", "unsupported_html"),
    ("<p>" + "é" * (pages.MAX_HTML_BYTES // 2) + "</p>", "too_large"),
])
def test_portable_publication_refusals_leave_no_page(store, body, code):
    receipt = _call("conduit_page_publish_portable", {"title": "Rejected", "html": body}, store)
    assert receipt["ok"] is False and receipt["error"] == code
    assert store.pages() == [] and not store.root.exists()


def test_portable_publish_never_reuses_an_existing_pages_storage(store):
    existing = _call("conduit_page_publish", {"title": "Personal", "html": HTML}, store)["id"]
    store.set_data(existing, "private", "user input")
    args = {"title": "Replacement", "html": "<p>Other</p>", "page_id": existing}
    receipt = _call("conduit_page_publish_portable", args, store)
    assert receipt["ok"] is False and receipt["error"] == "invalid"
    assert store.html(existing) == (HTML, 1)
    assert store.data(existing) == {"private": "user input"}


def test_list_read_and_data(store):
    page_id = _call("conduit_page_publish", {"title": "Habits", "html": HTML}, store)["id"]
    _call("conduit_page_publish", {"title": "Habits", "html": "<p>2</p>", "page_id": page_id}, store)
    listed = _call("conduit_page_list", {}, store)
    assert [page["id"] for page in listed["pages"]] == [page_id]
    assert listed["pages"][0]["version_count"] == 2 and listed["pages"][0]["updated_at"].endswith("+00:00")
    read = _call("conduit_page_read", {"page_id": page_id}, store)
    assert (read["html"], read["version"], read["current"], read["versions"]) == ("<p>2</p>", 2, 2, [1, 2])
    assert _call("conduit_page_read", {"page_id": page_id, "version": 1}, store)["html"] == HTML
    assert _call("conduit_page_read", {"page_id": page_id, "version": "1"}, store)["html"] == HTML
    assert _call("conduit_page_data", {"page_id": page_id}, store)["data"] == {}
    store.set_data(page_id, "done", ["mon"])
    assert _call("conduit_page_data", {"page_id": page_id}, store)["data"] == {"done": ["mon"]}
    assert _call("conduit_page_list", {}, pages.PageStore(store.root.parent / "empty"))["pages"] == []


def test_tool_errors_are_answers_not_exceptions(store, monkeypatch):
    assert _call("conduit_page_read", {"page_id": "nope-123"}, store)["error"] == "not_found"
    assert _call("conduit_page_read", {}, store)["error"] == "not_found"
    page_id = _call("conduit_page_publish", {"title": "T", "html": HTML}, store)["id"]
    assert _call("conduit_page_read", {"page_id": page_id, "version": 9}, store)["error"] == "not_found"
    assert _call("conduit_page_read", {"page_id": page_id, "version": "two"}, store)["error"] == "invalid"
    assert _call("conduit_page_read", {"page_id": page_id, "version": True}, store)["error"] == "invalid"
    assert _call("conduit_page_publish", {"title": "T"}, store)["error"] == "invalid"
    assert _call("conduit_page_publish", "not a dict", store)["error"] == "invalid"
    big = {"title": "T", "html": "x" * (pages.MAX_HTML_BYTES + 1)}
    assert _call("conduit_page_publish", big, store)["error"] == "too_large"
    monkeypatch.setattr(store, "pages", lambda: 1 / 0)
    answer = _call("conduit_page_list", {}, store)
    assert answer["ok"] is False and answer["error"] == "unavailable"


def test_a_subagent_reads_pages_but_never_publishes(store):
    page_id = _call("conduit_page_publish", {"title": "Habits", "html": HTML}, store)["id"]
    child = lambda session: session == "child"  # noqa: E731

    def as_child(name, args):
        return json.loads(tool.handle(name, args, session_id="child", store=store, is_child=child))

    refused = as_child("conduit_page_publish", {"title": "Habits", "html": "<p>2</p>", "page_id": page_id})
    assert refused["ok"] is False and refused["error"] == "subagent" and "Hand the HTML back" in refused["note"]
    assert as_child("conduit_page_publish", {"title": "New", "html": HTML})["error"] == "subagent"
    assert as_child("conduit_page_publish_portable", {"title": "New", "html": HTML})["error"] == "subagent"
    assert [page["id"] for page in store.pages()] == [page_id] and store.page(page_id)["current"] == 1
    assert as_child("conduit_page_read", {"page_id": page_id})["html"] == HTML
    assert as_child("conduit_page_list", {})["ok"] and as_child("conduit_page_data", {"page_id": page_id})["ok"]
    # The main conversation still publishes with the same check in place.
    assert json.loads(tool.handle("conduit_page_publish", {"title": "Habits", "html": "<p>2</p>", "page_id": page_id},
                                  session_id="main", store=store, is_child=child))["version"] == 2


def test_register_hands_the_subagent_check_to_the_handlers(tmp_path, monkeypatch):
    registered = []
    monkeypatch.setattr(tool, "get_hermes_home", lambda: tmp_path)
    tool.register(types.SimpleNamespace(register_tool=lambda **kwargs: registered.append(kwargs)),
                  is_child=lambda session: session == "child")
    publish = registered[0]["handler"]
    assert json.loads(publish({"title": "T", "html": HTML}, session_id="child"))["error"] == "subagent"
    assert json.loads(publish({"title": "T", "html": HTML}, session_id="main"))["ok"] is True


def test_a_profile_keeps_a_total_allowance_and_a_page_gives_up_its_oldest_versions_first(store, monkeypatch):
    body = "x" * 1000
    monkeypatch.setattr(pages, "MAX_TOTAL_BYTES", 3500)
    first = store.publish("One", body)["id"]
    store.publish("One", body, page_id=first)
    store.publish("One", body, page_id=first)
    store.set_data(first, "k", "v")
    assert 3000 < store.used() <= 3500
    # A fourth version fits once the oldest goes; the current one never does.
    meta = store.publish("One", body, page_id=first)
    assert [v["n"] for v in meta["versions"]] == [2, 3, 4] and meta["current"] == 4
    assert not (store.root / first / "v1.html").exists() and store.data(first) == {"k": "v"}
    # Another page has nothing of its own to give up: refused, nothing left behind.
    with pytest.raises(pages.PageError) as refused:
        store.publish("Two", body)
    assert refused.value.code == "full" and "delete a page" in str(refused.value)
    assert [page["id"] for page in store.pages()] == [first]
    assert [entry.name for entry in store.root.iterdir() if entry.is_dir()] == [first]
    # A version too big for the room every older one would free is refused, and the page is as it was.
    with pytest.raises(pages.PageError) as refused:
        store.publish("One", "x" * 3400, page_id=first)
    assert refused.value.code == "full"
    assert [v["n"] for v in store.page(first)["versions"]] == [2, 3, 4] and store.html(first)[0] == body
    assert _call("conduit_page_publish", {"title": "Two", "html": body}, store)["error"] == "full"
    store.delete(first)
    assert store.used() == 0 and store.publish("Two", body)["current"] == 1


def test_saved_data_counts_against_the_profiles_allowance(store, monkeypatch):
    first = store.publish("One", "x" * 1000)["id"]
    store.set_data(first, "small", "v")
    monkeypatch.setattr(pages, "MAX_TOTAL_BYTES", store.used() + 100)
    with pytest.raises(pages.PageError) as refused:
        store.set_data(first, "big", "y" * 200)
    assert refused.value.code == "full" and store.data(first) == {"small": "v"}
    # Replacing a value counts what it replaces, and removing one always fits.
    store.set_data(first, "small", "w" * 50)
    assert store.remove_data(first, "small") is True and store.used() <= pages.MAX_TOTAL_BYTES


def test_the_allowance_counts_the_meta_a_publish_grows(store, monkeypatch):
    first = store.publish("One", "x" * 1000)["id"]
    # Room for the next version's HTML, not for the entry its meta gains.
    monkeypatch.setattr(pages, "MAX_TOTAL_BYTES", store.used() + 1000 + 10)
    meta = store.publish("One", "x" * 1000, page_id=first, note="n" * 200)
    assert [v["n"] for v in meta["versions"]] == [2] and store.used() <= pages.MAX_TOTAL_BYTES


def test_a_version_whose_meta_never_saved_leaves_no_file(store, monkeypatch):
    first = store.publish("One", HTML)["id"]
    write = pages._write

    def failing(path, body):
        if path.name == pages.META_NAME:
            raise OSError("disk full")
        write(path, body)

    monkeypatch.setattr(pages, "_write", failing)
    with pytest.raises(OSError):
        store.publish("One", HTML, page_id=first)
    monkeypatch.setattr(pages, "_write", write)
    assert sorted(entry.name for entry in (store.root / first).iterdir() if entry.name.endswith(".html")) == ["v1.html"]
    assert [v["n"] for v in store.page(first)["versions"]] == [1]
    assert store.publish("One", HTML, page_id=first)["current"] == 2


def test_a_version_that_isnt_a_whole_number_is_refused(store):
    first = store.publish("One", HTML)["id"]
    assert _call("conduit_page_read", {"page_id": first, "version": 1.5}, store)["error"] == "invalid"
    assert _call("conduit_page_read", {"page_id": first, "version": 1.0}, store)["ok"] is True


def test_the_tools_register_in_the_conduit_toolset():
    registered = []
    ctx = types.SimpleNamespace(register_tool=lambda **kwargs: registered.append(kwargs))
    tool.register(ctx)
    assert [entry["name"] for entry in registered] == ["conduit_page_publish", "conduit_page_list", "conduit_page_read",
                                                       "conduit_page_data", "conduit_page_publish_portable",
                                                       INTERACTIVE]
    yaml = (ROOT / "plugin.yaml").read_text()
    for entry in registered:
        assert entry["toolset"] == "conduit" and entry["schema"]["name"] == entry["name"]
        assert f"  - {entry['name']}\n" in yaml
    assert registered[0]["schema"]["parameters"]["required"] == ["title", "html"]
    # Each handler runs its own tool.
    answer = json.loads(registered[1]["handler"]({}, session_id="s"))
    assert answer["ok"] is True and "pages" in answer


def test_a_hermes_without_tool_display_fields_still_gets_the_tools():
    names = []

    def register_tool(name, toolset, schema, handler, check_fn=None):
        names.append(name)

    tool.register(types.SimpleNamespace(register_tool=register_tool))
    assert names == ["conduit_page_publish", "conduit_page_list", "conduit_page_read", "conduit_page_data",
                     "conduit_page_publish_portable", INTERACTIVE]


# --- Routes ------------------------------------------------------------------------


@pytest.fixture()
def route_home(tmp_path, monkeypatch):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: contextlib.nullcontext())
    api.pages._pages_limiter._mints.clear()
    return tmp_path


def _http():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def _published(home, title="Habits", html=HTML, **kwargs):
    return pages.PageStore(home).publish(title, html, **kwargs)


def test_the_routes_list_read_and_delete_pages(route_home):
    http = _http()
    assert http.get(f"{BASE}/pages").json() == {"ok": True, "pages": []}
    meta = _published(route_home, description="d")
    _published(route_home, html="<p>2</p>", page_id=meta["id"])
    listed = http.get(f"{BASE}/pages?profile=work")
    assert listed.status_code == 200 and listed.headers["cache-control"] == "no-store"
    [row] = listed.json()["pages"]
    assert row["id"] == meta["id"] and row["version_count"] == 2 and "versions" not in row
    page = http.get(f"{BASE}/pages/{meta['id']}").json()["page"]
    assert [v["n"] for v in page["versions"]] == [1, 2] and page["current"] == 2
    deleted = http.delete(f"{BASE}/pages/{meta['id']}")
    assert deleted.json() == {"ok": True, "deleted": meta["id"]}
    assert http.get(f"{BASE}/pages/{meta['id']}").status_code == 404
    assert http.delete(f"{BASE}/pages/{meta['id']}").status_code == 404


def test_the_html_route_serves_each_version_sandboxed(route_home):
    http = _http()
    meta = _published(route_home)
    _published(route_home, html="<p>2</p>", page_id=meta["id"])
    current = http.get(f"{BASE}/pages/{meta['id']}/html")
    assert current.status_code == 200 and current.text == "<p>2</p>"
    assert current.headers["content-type"] == "text/html; charset=utf-8"
    assert current.headers["content-security-policy"].startswith("sandbox allow-scripts")
    assert "allow-same-origin" not in current.headers["content-security-policy"]
    assert current.headers["cache-control"] == "no-store" and current.headers["x-content-type-options"] == "nosniff"
    assert current.headers["x-conduit-page-version"] == "2"
    first = http.get(f"{BASE}/pages/{meta['id']}/html?v=1")
    assert first.text == HTML and first.headers["x-conduit-page-version"] == "1"
    assert http.get(f"{BASE}/pages/{meta['id']}/html?v=7").status_code == 404
    assert http.get(f"{BASE}/pages/{meta['id']}/html?v=x").status_code == 400
    missing = http.get(f"{BASE}/pages/no-such-page/html")
    assert missing.status_code == 404 and missing.headers["cache-control"] == "no-store"


def test_the_data_routes_back_window_hermes_storage(route_home):
    http = _http()
    page_id = _published(route_home)["id"]
    assert http.get(f"{BASE}/pages/{page_id}/data").json() == {"ok": True, "data": {}}
    saved = http.put(f"{BASE}/pages/{page_id}/data/days.v1", json={"value": {"mon": True}})
    assert saved.status_code == 200 and saved.json() == {"ok": True, "key": "days.v1", "value": {"mon": True}}
    assert http.put(f"{BASE}/pages/{page_id}/data/note", json={"value": None}).status_code == 200
    assert http.get(f"{BASE}/pages/{page_id}/data").json()["data"] == {"days.v1": {"mon": True}, "note": None}
    assert http.delete(f"{BASE}/pages/{page_id}/data/note").json() == {"ok": True, "key": "note", "removed": True}
    assert http.delete(f"{BASE}/pages/{page_id}/data/note").json()["removed"] is False
    assert pages.PageStore(route_home).data(page_id) == {"days.v1": {"mon": True}}


def test_the_data_routes_refuse_bad_requests(route_home, monkeypatch):
    http = _http()
    page_id = _published(route_home)["id"]
    assert http.put(f"{BASE}/pages/{page_id}/data/bad key", json={"value": 1}).status_code == 400
    assert http.put(f"{BASE}/pages/{page_id}/data/k", json={"nothing": 1}).status_code == 400
    assert http.put(f"{BASE}/pages/{page_id}/data/k", json=[1]).status_code == 400
    assert http.put(f"{BASE}/pages/no-such-page/data/k", json={"value": 1}).status_code == 404
    assert http.get(f"{BASE}/pages/no-such-page/data").status_code == 404
    too_big = http.put(f"{BASE}/pages/{page_id}/data/k", json={"value": "x" * (pages.MAX_DATA_BYTES + 10)})
    assert too_big.status_code == 413
    # The dashboard's own copy of the store (core._plugin_package_module).
    monkeypatch.setattr(api.core._plugin_package_module("page_store"), "MAX_DATA_BYTES", 64)
    over = http.put(f"{BASE}/pages/{page_id}/data/k", json={"value": "x" * 100})
    assert over.status_code == 413 and over.headers["cache-control"] == "no-store"
    assert pages.PageStore(route_home).data(page_id) == {}


def test_the_routes_act_for_the_profile_they_name(route_home, monkeypatch):
    # Each request runs inside the profile scope it names, where _calls_home is that profile's home.
    homes = {None: route_home / "default", "work": route_home / "work"}
    current = {"profile": None}

    @contextlib.contextmanager
    def scope(profile):
        current["profile"] = profile
        try:
            yield
        finally:
            current["profile"] = None

    monkeypatch.setattr(api.core, "_profile_scope", scope)
    monkeypatch.setattr(api.core, "_calls_home", lambda: homes[current["profile"]])
    page_id = _published(homes["work"])["id"]
    http = _http()
    assert [row["id"] for row in http.get(f"{BASE}/pages?profile=work").json()["pages"]] == [page_id]
    assert http.get(f"{BASE}/pages").json()["pages"] == []
    assert http.get(f"{BASE}/pages/{page_id}/html").status_code == 404
    assert http.get(f"{BASE}/pages/{page_id}/html?profile=work").text == HTML


def test_pages_are_a_capability():
    assert "pages" in api.capabilities.ROUTE_CAPABILITIES


def test_page_store_locks_are_scoped_per_root(tmp_path):
    import threading

    store_a = pages.PageStore(tmp_path / "profile_a")
    store_b = pages.PageStore(tmp_path / "profile_b")
    store_a2 = pages.PageStore(tmp_path / "profile_a")

    assert pages._lock_for(store_a.root) is pages._lock_for(store_a2.root)
    assert pages._lock_for(store_a.root) is not pages._lock_for(store_b.root)

    # Holding store_a's lock must not block store_b's lock on another thread.
    entered_b = threading.Event()
    release_a = threading.Event()

    def hold_b():
        with store_b._locked():
            entered_b.set()

    with store_a._locked():
        thread = threading.Thread(target=hold_b)
        thread.start()
        assert entered_b.wait(2.0), "different roots must not serialize on a process-wide lock"
        release_a.set()
        thread.join(2.0)
