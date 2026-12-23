"""A card's pictures found by what they show (card_pictures)."""

import os
import sys
import threading
import time
import types

import pytest

from test_card_markup import BASE, _card, _items, api, card_markup, http, tool  # noqa: F401 — http is a fixture

pictures = card_markup.card_pictures
JPEG = b"\xff\xd8\xff" + b"0" * pictures.SMALLEST_BYTES
PAGE = '<html><head><meta property="og:image" content="/bagel.jpg?a=1&amp;b=2"></head>'


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(pictures, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(pictures, "_finding", set())
    monkeypatch.setattr(pictures, "_missed", {})
    return tmp_path


def _wait():
    for thread in threading.enumerate():
        if thread.name == "conduit-picture":
            thread.join(5)


def test_a_picture_named_by_its_query_is_a_file_of_this_host():
    card, problems = _card('<Image query="Sesame  bagel" label="A bagel" />')
    assert problems == []
    assert _items(card) == [{"kind": "image", "url": pictures.url_for("sesame bagel"), "label": "A bagel"}]
    assert card["sections"][0]["items"][0]["url"].startswith("MEDIA:/")


def test_a_query_is_written_out_and_a_card_finds_only_so_many():
    card, problems = _card('<State q="x" /><Text>a</Text><Image query={`photo of ${q}`} /><Image query="" />')
    assert len(_items(card)) == 1 and len(problems) == 1, "what the user types never goes into a search"
    many = "".join(f'<Image query="bagel {n}" />' for n in range(card_markup.MAX_PICTURES + 1))
    card, problems = _card(many + '<Image query="bagel 0" />')
    assert len(_items(card)) == card_markup.MAX_PICTURES + 1, "one asked for twice counts once"
    assert len(problems) == 1


def test_the_first_page_with_a_picture_of_its_own_gives_it(home):
    asked = []

    def fetch(url, limit):
        asked.append(url)
        return {
            "https://a.example/none": (url, b"<html></html>"),
            "https://b.example/icon": (url, b'<meta name="twitter:image" content="https://b.example/i.png">'),
            "https://b.example/i.png": (url, b"\x89PNG\r\n\x1a\n"),
            "https://c.example/bagels": ("https://c.example/final/", PAGE.encode()),
            "https://c.example/bagel.jpg?a=1&b=2": (url, JPEG),
        }.get(url)

    path = pictures.path_for("bagel")
    pages = ["https://gone.example", "https://a.example/none", "https://b.example/icon", "https://c.example/bagels"]
    assert pictures.find("bagel", path, lambda query: pages, fetch)
    assert path.read_bytes() == JPEG and path.is_relative_to(home / "cache")
    assert asked[-1] == "https://c.example/bagel.jpg?a=1&b=2"
    assert not list(path.parent.glob(".*")), "nothing half written is left"


def test_only_an_https_picture_that_both_apps_draw_counts():
    assert pictures.named_picture('<meta property="og:image" content="http://a.example/x.jpg">', "https://a.example") is None
    assert pictures.named_picture("<meta content='x.png' property='og:image'>", "https://a.example/b/") == \
        "https://a.example/b/x.png"
    assert pictures.is_picture(b"RIFF1234WEBPVP8 ") and not pictures.is_picture(b"<svg xmlns=")


def test_a_picture_is_searched_for_once(monkeypatch):
    found = []
    monkeypatch.setattr(pictures, "find", lambda query, path: found.append(query))
    assert pictures.wanted("Bagel") == pictures.wanted("bagel") == pictures.url_for("bagel")
    _wait()
    pictures.wanted("bagel")
    _wait()
    assert found == ["Bagel"], "one nothing was found for waits before it's searched again"
    monkeypatch.setattr(pictures, "MISSED_S", 0.0)
    pictures.wanted("bagel")
    _wait()
    assert len(found) == 2


def test_a_kept_picture_isnt_searched_for_and_the_oldest_go(monkeypatch):
    monkeypatch.setattr(pictures, "find", lambda query, path: pytest.fail("it's here already"))
    monkeypatch.setattr(pictures, "MAX_KEPT", 2)
    for age, query in ((30, "a"), (20, "b")):
        pictures._save(pictures.path_for(query), JPEG)
        os.utime(pictures.path_for(query), (age, age))
    pictures.wanted("a")
    _wait()
    pictures._save(pictures.path_for("c"), JPEG)
    assert [pictures.path_for(query).exists() for query in "abc"] == [True, False, True], "asked for lately is kept"


def test_the_search_goes_through_hermes_dispatch(monkeypatch):
    calls = []

    def run(name, args, **kwargs):
        calls.append((name, args, kwargs))
        return {"success": True, "data": {"web": [{"url": "http://a.example"}, {"url": "https://b.example"}, "x"]}}

    monkeypatch.setattr(pictures.tool_dispatch, "run_json", run)
    assert pictures._search("bagel") == ["https://b.example"]
    assert calls == [("web_search", {"query": "bagel", "limit": pictures.RESULTS}, {"own_rules": False})]
    monkeypatch.setattr(pictures.tool_dispatch, "run_json", lambda *args, **kwargs: {"success": False, "error": "no"})
    assert pictures._search("bagel") == []


def test_each_hop_passes_hermes_checks(monkeypatch):
    httpx = pytest.importorskip("httpx")
    pages = {"https://a.example/": httpx.Response(302, headers={"location": "https://inside.example/"}),
             "https://ok.example/": httpx.Response(200, content=b"x" * 50),
             "https://down.example/": httpx.Response(302, headers={"location": ""})}
    seen = []

    def answer(request):
        seen.append(str(request.url))
        return pages[str(request.url)]

    safety = types.ModuleType("tools.url_safety")
    safety.is_safe_url = lambda url: "inside" not in url
    safety.create_ssrf_safe_client = lambda **kwargs: httpx.Client(transport=httpx.MockTransport(answer), **kwargs)
    policy = types.ModuleType("tools.website_policy")
    policy.check_website_access = lambda url: {"rule": "x"} if "blocked" in url else None
    for name, module in (("tools", types.ModuleType("tools")), ("tools.url_safety", safety),
                         ("tools.website_policy", policy)):
        monkeypatch.setitem(sys.modules, name, module)
    assert pictures._fetch("https://ok.example/", 10) == ("https://ok.example/", b"x" * 10)
    assert pictures._fetch("https://a.example/", 10) is None
    assert pictures._fetch("https://blocked.example/", 10) is None
    assert pictures._fetch("http://ok.example/", 10) is None
    assert pictures._fetch("https://down.example/", 10) is None
    assert seen == ["https://ok.example/", "https://a.example/", "https://down.example/"], "a redirect to nowhere isn't asked again"


def test_only_a_drawn_card_finds_its_pictures(http, monkeypatch):  # noqa: F811
    asked = []
    module = api.core._plugin_package_module("card_pictures")
    monkeypatch.setattr(module, "wanted", lambda query: asked.append(query) or module.url_for(query))
    markup = '<Image query="bagel" />'
    _card(markup)
    card_markup.problems_note([{"role": "assistant", "content": f"```ui\n{markup}\n```"}])
    assert asked == []
    answer = http.post(f"{BASE}/boards/ui", json={"blocks": [{"markup": markup + '<Image query="unfin'}]})
    assert answer.json()["cards"][0]["card"]["sections"][0]["items"][0]["url"].startswith("MEDIA:")
    assert asked == ["bagel"], "one still being written waits"


def test_hermes_hears_of_queries_only_where_they_draw(monkeypatch):
    has = {tool.card_schema.BOARD_FEATURE, tool.card_markup.FEATURE}
    monkeypatch.setattr(tool, "available", lambda: True)
    monkeypatch.setattr(tool, "_store", lambda: types.SimpleNamespace(has_feature_everywhere=has.__contains__))
    monkeypatch.setattr(tool, "_finds_pictures", lambda: True)
    monkeypatch.setattr(tool, "proactive_boards_enabled", lambda: False)
    monkeypatch.setattr(tool, "_with_templates", lambda rule: rule)
    assert tool.PICTURES_RULE not in tool.board_rule("conduit")
    has.add(pictures.FEATURE)
    assert tool.board_rule("conduit").endswith("\n" + tool.PICTURES_RULE)
    monkeypatch.setattr(tool, "_finds_pictures", lambda: False)
    assert tool.PICTURES_RULE not in tool.board_rule("conduit")


def test_a_few_threads_find_the_pictures_and_past_the_queue_one_can_be_asked_for_again(home, monkeypatch):
    go, found = threading.Event(), []
    monkeypatch.setattr(pictures, "find", lambda query, path: go.wait(5) and found.append(query) is None)
    room = pictures.AT_ONCE + pictures.MAX_WAITING
    for n in range(pictures.AT_ONCE):
        pictures.wanted(f"bagel {n}")
        _until(lambda: not pictures._waiting)
    for n in range(pictures.AT_ONCE, room + 5):
        pictures.wanted(f"bagel {n}")
    assert sum(thread.name == "conduit-picture" for thread in threading.enumerate()) == pictures.AT_ONCE
    assert len(pictures._waiting) == pictures.MAX_WAITING
    go.set()
    _wait()
    assert sorted(found) == sorted(f"bagel {n}" for n in range(room)) and pictures._finders == 0
    pictures.wanted(f"bagel {room}")
    _wait()
    assert found[-1] == f"bagel {room}"


def test_a_picture_no_thread_could_look_for_is_asked_for_again(monkeypatch):
    found = []
    monkeypatch.setattr(pictures, "find", lambda query, path: found.append(query) is None)

    def refused(self):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as none:
        none.setattr(threading.Thread, "start", refused)
        assert pictures.wanted("bagel") == pictures.url_for("bagel")
    assert not pictures._waiting and not pictures._finding and pictures._finders == 0
    pictures.wanted("bagel")
    _wait()
    assert found == ["bagel"]


def test_a_search_out_of_time_fetches_no_picture(monkeypatch):
    now, asked = [0.0], []

    def fetch(url, limit):
        asked.append(url)
        now[0] += pictures.FIND_S + 1
        return url, PAGE.encode()

    monkeypatch.setattr(pictures.time, "monotonic", lambda: now[0])
    assert not pictures.find("bagel", pictures.path_for("bagel"), lambda query: ["https://a.example", "https://b.example"], fetch)
    assert asked == ["https://a.example"]


def test_a_picture_that_doesnt_come_in_time_isnt_kept_in_part(monkeypatch):
    now = iter([0.0, 1.0, pictures.TIMEOUT_S * 2 + 1])
    monkeypatch.setattr(pictures.time, "monotonic", lambda: next(now))
    assert pictures._read(iter([JPEG, JPEG, JPEG]), pictures.PICTURE_BYTES) is None


def _until(done):
    for _ in range(500):
        if done():
            return
        time.sleep(0.01)
    raise AssertionError("never came")
