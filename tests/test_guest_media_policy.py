"""Which of Hermes' files a guest may be offered, and that an offer made before the rule is held to it too.

Hermes' own check is stood in for here; upstream/test_guest_files_upstream.py asks the real one."""
import os

import pytest

from test_guest_offers import _fetch, _guest, _upload, files, ledger_module, root  # noqa: F401

# Made-up places in a home's cache that are no media folder, whatever the file is called.
NOT_MEDIA = ("other/a.png", "other/a.txt", "other/images/a.png", "someday/new.json", "loose.png", "loose.json",
             "images.old/a.png", "IMAGES/a.png")


@pytest.fixture
def asked():
    return []


@pytest.fixture
def store(root, asked, monkeypatch):  # noqa: F811
    # As Hermes' default does, it would deliver all of these: only the plugin's own rule can refuse.
    monkeypatch.setattr(files, "_validator", lambda: lambda path: asked.append(path) or path)
    return files.GuestFiles(root, ledger_module.Ledger(root))


def _put(path, data=b"made up"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _home(root, bot):  # noqa: F811
    return root if bot == "default" else root / "profiles" / bot


def _shown(bot, chat_id="c1", mode="private"):
    return ledger_module.Chat(id=chat_id, profile=bot, started_by="g_mei", mode=mode, created_at=1)


def _old_offer(store, path, *, bot="rei", chat="c1"):
    """An offer as an older plugin kept it, whatever the rule says now."""
    real = os.path.realpath(path)
    info = os.stat(real)
    return store.ledger.put_offer("g_mei", real, info.st_size, info.st_mtime_ns, os.path.basename(real), "image/png",
                                  bot=bot, chat=chat, ino=info.st_ino, dev=info.st_dev)


@pytest.mark.parametrize("bot", ["rei", "default"])
@pytest.mark.parametrize("folder", files.MEDIA_FOLDERS)
def test_a_bots_media_is_offered_and_read(root, store, asked, bot, folder):  # noqa: F811
    path = _put(_home(root, bot) / "cache" / folder / "deeper" / "made.bin")
    mei = _guest("g_mei", bots=(bot,))
    store.ledger.add_chat(_shown(bot))
    entry = store.offer(mei, str(path), chat=store.ledger.chat("c1"))
    assert entry is not None and asked == [os.path.realpath(path)]
    assert _fetch(store, mei, entry["file"]) == "ok"
    assert store.read_window("g_mei", entry["file"], 0)[1] == [b"made up"]


@pytest.mark.parametrize("bot", ["rei", "default"])
@pytest.mark.parametrize("relative", NOT_MEDIA)
def test_the_rest_of_a_cache_is_neither_offered_nor_fetched_by_an_old_offer(root, store, bot, relative):  # noqa: F811
    path = _put(_home(root, bot) / "cache" / relative)
    mei = _guest("g_mei", bots=(bot,))
    store.ledger.add_chat(_shown(bot))
    assert store.offer(mei, str(path), chat=store.ledger.chat("c1")) is None
    assert store.offer(mei, str(path), chat=None, chat_id="s_owner", bot=bot) is None
    assert _fetch(store, mei, _old_offer(store, path, bot=bot)) == "not_yours"


@pytest.mark.parametrize("bot, other", [("rei", "default"), ("default", "rei"), ("rei", "ami")])
def test_another_bots_media_is_refused_even_when_the_guest_has_both(root, store, bot, other):  # noqa: F811
    path = _put(_home(root, other) / "cache" / "images" / "a.png")
    mei = _guest("g_mei", bots=(bot, other))
    store.ledger.add_chat(_shown(bot))
    assert store.offer(mei, str(path), chat=store.ledger.chat("c1")) is None
    assert store.offer(mei, str(path), chat=None, chat_id="s_owner", bot=bot) is None  # an owner's chat with bot
    assert _fetch(store, mei, _old_offer(store, path, bot=bot)) == "not_yours"
    store.ledger.add_chat(_shown(other, "c2"))
    assert store.offer(mei, str(path), chat=store.ledger.chat("c2")) is not None  # in that bot's own chat


def _refuses(path):
    return None


def _breaks(path):
    raise RuntimeError("no answer")


@pytest.mark.parametrize("validator", [
    None, _refuses, _breaks, lambda path: "", lambda path: True, lambda path: path + ".other", "not callable"])
def test_media_needs_hermes_own_yes_for_that_very_file(root, store, monkeypatch, tmp_path, validator):  # noqa: F811
    inside = _put(root / "profiles" / "rei" / "cache" / "images" / "a.png")
    outside = _put(tmp_path / "work" / "report.pdf")
    mei = _guest("g_mei")
    store.ledger.add_chat(_shown("rei"))
    chat = store.ledger.chat("c1")
    entries = [store.offer(mei, str(path), chat=chat) for path in (inside, outside)]
    assert [_fetch(store, mei, entry["file"]) for entry in entries] == ["ok", "ok"]
    monkeypatch.setattr(files, "_validator", lambda: validator)
    assert [store.offer(mei, str(path), chat=chat) for path in (inside, outside)] == [None, None]
    assert [_fetch(store, mei, entry["file"]) for entry in entries] == ["not_yours", "not_yours"]


def test_uploads_and_bots_pictures_keep_their_own_rights_without_hermes_check(root, store, monkeypatch):  # noqa: F811
    monkeypatch.setattr(files, "_validator", lambda: None)
    mei = _guest("g_mei")
    store.ledger.add_chat(_shown("rei"))
    upload = store.offer(mei, str(_upload(root, store, "g_mei", chat="c1")), chat=store.ledger.chat("c1"))
    assert _fetch(store, mei, upload["file"]) == "ok"
    home = root / "profiles" / "rei"
    _put(home / "assets" / "avatar.png")
    picture = store.offer_picture(mei, "rei", home)
    assert _fetch(store, mei, picture["file"]) == "ok"
    assert _fetch(store, _guest("g_mei", bots=("ami",)), picture["file"]) == "not_yours"


def test_a_picture_offer_reaches_only_that_bots_assets(root, store):  # noqa: F811
    path = _put(root / "profiles" / "rei" / "cache" / "images" / "a.png")
    assert _fetch(store, _guest("g_mei"), _old_offer(store, path, chat=None)) == "not_yours"
    other = _put(root / "profiles" / "ami" / "assets" / "avatar.png")
    assert _fetch(store, _guest("g_mei"), _old_offer(store, other, chat=None)) == "not_yours"


def test_a_link_is_judged_by_where_it_leads(root, store):  # noqa: F811
    images = root / "profiles" / "rei" / "cache" / "images"
    images.mkdir(parents=True)
    mei, chat = _guest("g_mei"), _shown("rei")
    for number, relative in enumerate(("cache/other/a.png", "profiles/rei/other/note.png",
                                       "profiles/ami/cache/images/a.png")):
        link = images / f"{number}.png"
        link.symlink_to(_put(root / relative))
        assert store.offer(mei, str(link), chat=chat) is None, relative


def test_a_folder_linked_inside_the_root_is_no_media_folder(root, store):  # noqa: F811
    path = _put(root / "profiles" / "rei" / "other" / "note.png")
    cache = root / "profiles" / "rei" / "cache"
    cache.mkdir()
    (cache / "images").symlink_to(path.parent)
    assert store.offer(_guest("g_mei"), str(cache / "images" / "note.png"), chat=_shown("rei")) is None
    (cache / "videos").symlink_to(root.parent)  # above the root
    assert store.offer(_guest("g_mei"), str(path), chat=_shown("rei")) is None


@pytest.mark.parametrize("moved_to", ["profiles/rei/cache/images/kept", "../elsewhere"])
def test_the_guest_records_are_never_offered_wherever_a_link_puts_them(root, store, moved_to):  # noqa: F811
    kept = root / moved_to
    kept.mkdir(parents=True)
    (root / "conduit-guests").symlink_to(kept)
    mei = _guest("g_mei")
    store.ledger.add_chat(_shown("rei"))
    chat = store.ledger.chat("c1")
    beside = _put(root / "profiles" / "rei" / "cache" / "images" / "a.png")
    assert store.offer(mei, str(beside), chat=chat) is not None
    record = _put(kept / "a.png")
    assert store.offer(mei, str(record), chat=chat) is None
    assert _fetch(store, mei, _old_offer(store, record)) == "not_yours"


def test_a_cache_moved_to_another_disk_follows_the_same_rule(root, store, tmp_path):  # noqa: F811
    for bot in ("rei", "ami"):
        (tmp_path / "disk" / bot).mkdir(parents=True)
        (root / "profiles" / bot).mkdir(parents=True)
        (root / "profiles" / bot / "cache").symlink_to(tmp_path / "disk" / bot)
    mei = _guest("g_mei", bots=("rei", "ami"))
    store.ledger.add_chat(_shown("rei"))
    chat = store.ledger.chat("c1")
    entry = store.offer(mei, str(_put(root / "profiles" / "rei" / "cache" / "images" / "a.png")), chat=chat)
    assert _fetch(store, mei, entry["file"]) == "ok"
    for relative in ("rei/other/a.png", "ami/images/a.png"):
        path = _put(tmp_path / "disk" / relative)
        assert store.offer(mei, str(path), chat=chat) is None, relative
        assert _fetch(store, mei, _old_offer(store, path)) == "not_yours", relative


def test_an_old_offer_whose_folder_became_a_link_is_refused(root, store, tmp_path):  # noqa: F811
    path = _put(root / "profiles" / "rei" / "cache" / "images" / "sub" / "a.png")
    mei = _guest("g_mei")
    store.ledger.add_chat(_shown("rei"))
    entry = store.offer(mei, str(path), chat=store.ledger.chat("c1"))
    path.parent.rename(tmp_path / "moved")
    path.parent.symlink_to(tmp_path / "moved")  # the very same file, reached another way
    assert _fetch(store, mei, entry["file"]) == "not_yours"


def test_a_removed_file_still_answers_gone(root, store):  # noqa: F811
    path = _put(root / "profiles" / "rei" / "cache" / "images" / "a.png")
    mei = _guest("g_mei")
    store.ledger.add_chat(_shown("rei"))
    entry = store.offer(mei, str(path), chat=store.ledger.chat("c1"))
    path.unlink()
    assert _fetch(store, mei, entry["file"]) == "gone"


def test_profiles_that_cant_be_listed_refuse(root, store, monkeypatch, tmp_path):  # noqa: F811
    outside = _put(tmp_path / "work" / "report.pdf")
    mei = _guest("g_mei")
    store.ledger.add_chat(_shown("rei"))
    entry = store.offer(mei, str(outside), chat=store.ledger.chat("c1"))
    assert _fetch(store, mei, entry["file"]) == "ok"
    monkeypatch.setattr(files.Path, "iterdir", lambda self: (_ for _ in ()).throw(PermissionError("no")))
    assert store.offer(mei, str(outside), chat=store.ledger.chat("c1")) is None
    assert _fetch(store, mei, entry["file"]) == "unavailable"
