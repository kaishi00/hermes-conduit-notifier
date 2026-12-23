"""Cards kept as pages (page_card, page_store, page_tool, dashboard/api/pages.py)."""

from concurrent.futures import ThreadPoolExecutor
import json
import sys

import pytest

from test_card_data import MARKUP, _answers
from test_card_markup import BASE, api, http  # noqa: F401 — http is a fixture
from test_pages import Clock, pages, tool


def _module(name):
    return api.core._plugin_package_module(name)


@pytest.fixture()
def asked(monkeypatch):
    """What a page's refresh asks; ``answer`` says what comes back."""
    monkeypatch.setattr(_module("card_pictures"), "wanted", lambda query: "")
    answer = {"title": "Brooklyn"}
    calls = _answers(monkeypatch, lambda args: answer["title"] if isinstance(answer["title"], Exception)
                     else {"data": {"web": [{"title": answer["title"]}]}}, _module("card_data"))
    return calls, answer


def _keep(http, markup=MARKUP, sessions=("s1", "s2")):
    response = http.post(f"{BASE}/pages", json={"markup": markup, "sessions": list(sessions)})
    assert response.status_code == 200, response.text
    return response.json()["page"]


def _refresh(http, page, **body):
    return http.post(f"{BASE}/pages/{page['id']}/refresh", json=body).json()["page"]


def test_a_chats_card_is_kept_once_and_changed_versions_after(http, asked):
    page = _keep(http)
    assert page["kind"] == "card" and page["title"] == "Bagels" and page["current"] == 1 and "kept" not in page
    filled = MARKUP.replace("<Data", '<Data got={"Queens"}')
    assert _keep(http, filled, ["s2", "s1"])["current"] == 1, "the same card, filled since: nothing changed"
    changed = MARKUP.replace('label="Top"', 'label="Best"')
    # The chat goes by its first id where it was kept.
    assert _keep(http, changed, ["s1"]) == {**_keep(http, changed, ["s1"]), "id": page["id"], "current": 2}
    assert _keep(http, MARKUP, ["other"])["id"] != page["id"], "another chat's card"
    rows = http.get(f"{BASE}/pages").json()["pages"]
    assert [row["kind"] for row in rows] == ["card", "card"] and "kept" not in rows[0]


def test_a_kept_card_is_known_by_every_id_its_chat_has_had(http, asked):
    page = _keep(http, sessions=["s1", "s2"])
    assert _keep(http, sessions=["s2"])["id"] == page["id"]
    # A chat takes a new id when it's compressed, and may lose the old ones.
    assert _keep(http, sessions=["s3", "s2"])["id"] == page["id"]
    assert _keep(http, sessions=["s3"])["id"] == page["id"]
    assert len(http.get(f"{BASE}/pages").json()["pages"]) == 1


def test_two_cards_with_no_name_are_two_pages(http, asked):
    first, second = ('<Card><Text>One</Text></Card>', '<Card><Text>Two</Text></Card>')
    page = _keep(http, first)
    assert _keep(http, second)["id"] != page["id"] and _keep(http, first)["id"] == page["id"]


def test_two_keeps_of_one_card_at_once_make_one_page(tmp_path):
    cards, store = _module("page_card"), _module("page_store").PageStore(tmp_path)
    with ThreadPoolExecutor(8) as pool:
        kept = list(pool.map(lambda _: cards.keep(store, MARKUP, ["s1"])["id"], range(16)))
    assert len(set(kept)) == 1 and len(store.pages()) == 1 and store.page(kept[0])["current"] == 1


def test_a_card_opens_while_hermes_changes_it(tmp_path):
    cards, store = _module("page_card"), _module("page_store").PageStore(tmp_path)
    page = cards.keep(store, MARKUP, ["s1"])["id"]
    with ThreadPoolExecutor(2) as pool:
        writing = pool.submit(lambda: [store.publish("Bagels", MARKUP, page, kind="card") for _ in range(40)])
        while not writing.done():
            shown = cards.read(store, page)
            assert shown["version"] == shown["current"]
        writing.result()


def test_a_kept_card_is_drawn_with_its_answers_asked_again(http, asked):
    calls, answer = asked
    page = _keep(http)
    shown = http.get(f"{BASE}/pages/{page['id']}/card").json()["page"]
    assert shown["card"]["state"] == [{"name": "top", "text": "Looking"}] and calls == [], "opening it asks nothing"
    fresh = _refresh(http, page)
    assert fresh["card"]["state"] == [{"name": "top", "text": "Brooklyn"}] and fresh["filled"] == ["top"]
    assert calls[0][2]["own_rules"] is False and fresh["problems"] == [] and "Brooklyn" in fresh["markdown"]
    assert _refresh(http, page, max_age=300) == fresh and len(calls) == 1, "young enough"
    answer["title"] = "Queens"
    assert _refresh(http, page)["card"]["state"][0]["text"] == "Queens"
    answer["title"] = RuntimeError("down")
    kept = _refresh(http, page)
    assert kept["card"]["state"][0]["text"] == "Queens", "what it showed last stays"
    assert kept["problems"] == ["top: it failed"]
    assert http.get(f"{BASE}/pages/{page['id']}").json()["page"]["current"] == 1, "looking again adds no version"


def test_a_tool_that_cant_be_asked_now_leaves_the_last_answer(http, asked):
    markup = MARKUP.replace("web_search", "mcp__gone__now").replace("<Data", '<Data got={"Queens"}')
    page = _keep(http, markup)
    kept = _refresh(http, page)
    assert kept["card"]["state"][0]["text"] == "Queens" and kept["filled"] == ["top"] and asked[0] == []
    assert len(kept["problems"]) == 1 and "mcp__gone__now" in kept["problems"][0]


def test_only_a_card_that_asks_an_mcp_server_looks_for_them(http, asked, monkeypatch):
    looked = []
    monkeypatch.setattr(_module("card_data"), "connect", lambda: looked.append(1))
    _refresh(http, _keep(http, MARKUP.replace('name="top"', 'name="mcp_top"').replace("{top}", "{mcp_top}")))
    assert looked == []
    _refresh(http, _keep(http, MARKUP.replace('tool="web_search"', 'note="a > b" tool="mcp__gone__now"')))
    assert looked == [1]


def test_an_older_conduit_opens_a_card_page_as_its_words(http, asked):
    page = _keep(http, MARKUP.replace('label="Top"', 'label="A <b>"'))
    answer = http.get(f"{BASE}/pages/{page['id']}/html")
    assert answer.status_code == 200 and answer.headers["x-conduit-page-version"] == "1"
    assert "Looking" in answer.text and "<b>" not in answer.text and "<Data" not in answer.text


def test_what_isnt_a_card_is_refused(http, asked):
    assert http.post(f"{BASE}/pages", json={"markup": MARKUP, "sessions": []}).status_code == 400, "whose card?"
    assert http.post(f"{BASE}/pages", json={"markup": "<Nope />", "sessions": ["s"]}).status_code == 400
    assert http.post(f"{BASE}/pages", json={"sessions": ["s"]}).status_code == 400
    assert http.post(f"{BASE}/pages", json={"markup": MARKUP, "sessions": "s"}).status_code == 400
    store = _module("page_store").PageStore(api.core._calls_home())
    page = store.publish("Page", "<p>Hi</p>")
    assert http.get(f"{BASE}/pages/{page['id']}/card").status_code == 404
    kept = _keep(http)
    assert http.get(f"{BASE}/pages/{kept['id']}/card?v=9").status_code == 404
    assert http.post(f"{BASE}/pages/{kept['id']}/refresh", json={"max_age": "now"}).status_code == 400
    with pytest.raises(_module("page_store").PageError):
        store.publish("Page", "<p>Hi</p>", page_id=kept["id"])


def test_a_refresh_never_undoes_a_newer_one(tmp_path):
    store = pages.PageStore(tmp_path, clock=Clock())
    page = store.publish("Card", "one", kind=pages.CARD)
    store.refill(page["id"], 1, "one", "two")
    store.refill(page["id"], 1, "one", "three")
    assert store.html(page["id"]) == ("two", 1)
    assert store.page(page["id"])["versions"][0]["size"] == 3


def test_hermes_publishes_and_reads_a_card(tmp_path, monkeypatch):
    store = pages.PageStore(tmp_path, clock=Clock())
    has = {"on": True}
    present = sys.modules.get("conduit_push.present_store") or __import__("conduit_push.present_store", fromlist=["x"])
    monkeypatch.setattr(present.PresentStore, "has_feature_everywhere", lambda self, feature: has["on"])
    monkeypatch.setattr(tool, "get_hermes_home", lambda: tmp_path)
    from conduit_push import card_data

    asked = _answers(monkeypatch, {"data": {"web": [{"title": "Brooklyn"}]}}, card_data)

    def call(name, **args):
        return json.loads(tool.handle(name, args, session_id="s1", store=store))

    made = call(tool.PUBLISH, title="Bagels", card=f"```ui\n{MARKUP}\n<Nope />\n```")
    assert made["ok"] and "Nope" in made["problems"][0]
    assert asked[0][2] == {"session_id": "s1", "turn_id": None, "own_rules": True}, "a call of that chat"
    source = call(tool.READ, page_id=made["id"])
    assert 'got={"Brooklyn"}' in source["card"] and "html" not in source
    assert call(tool.PUBLISH, title="Bagels", card=MARKUP, page_id=made["id"])["version"] == 2
    assert call(tool.PUBLISH, title="B", html="<p>", page_id=made["id"])["error"] == "invalid"
    assert call(tool.PUBLISH, title="B", html="<p>", card=MARKUP)["error"] == "invalid"
    has["on"] = False
    assert "too old" in call(tool.PUBLISH, title="B", card=MARKUP)["note"]


def test_a_kept_card_starts_as_the_user_left_it(http, asked):
    markup = MARKUP.replace("<Metric", "<State servings={4} />\n<Metric", 1)
    saved = http.post(f"{BASE}/boards/card-state", json={"sessions": ["s1"], "key": "bagels", "title": "Bagels",
                                                         "state": [{"name": "servings", "number": 9}]})
    assert saved.status_code == 200
    page = _keep(http, markup)
    assert http.get(f"{BASE}/pages/{page['id']}/data").json()["data"] == {
        "card-state": [{"name": "servings", "number": 9}]}
