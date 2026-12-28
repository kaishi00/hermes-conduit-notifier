"""Hermes' archive folder (cache/pruned) is no media folder either, whatever the file is called."""
import pytest

from test_guest_media_policy import _home, _old_offer, _put, _shown, asked, store  # noqa: F401
from test_guest_offers import _fetch, _guest, root  # noqa: F401

pytestmark = [pytest.mark.parametrize("bot", ["rei", "default"]),
              pytest.mark.parametrize("name", ["made-up.json", "made-up.txt", "made-up.png", "deeper/made-up.png"])]


@pytest.fixture
def case(root, store, bot, name):  # noqa: F811
    """The guest, their chat, an archived file, and one of the same name and bytes where media belongs."""
    store.ledger.add_chat(_shown(bot))
    cache = _home(root, bot) / "cache"
    return (_guest("g_mei", bots=(bot,)), store.ledger.chat("c1"), _put(cache / "pruned" / name),
            _put(cache / "images" / name))


def test_archived_output_gets_no_new_offer(store, asked, case, bot):  # noqa: F811
    mei, chat, archived, media = case
    entry = store.offer(mei, str(media), chat=chat)
    assert entry is not None and _fetch(store, mei, entry["file"]) == "ok"
    asked.clear()
    assert store.offer(mei, str(archived), chat=chat) is None  # a guest's chat
    assert store.offer(mei, str(archived), chat=None, chat_id="s_owner", bot=bot) is None  # an owner's chat
    assert asked == []  # refused by its folder, whatever Hermes would have said


def test_archived_output_isnt_fetched_by_an_offer_made_earlier(store, case, bot):  # noqa: F811
    mei, _, archived, media = case
    assert _fetch(store, mei, _old_offer(store, media, bot=bot)) == "ok"
    assert _fetch(store, mei, _old_offer(store, archived, bot=bot)) == "not_yours"
