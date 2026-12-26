"""Conduit Studio's films on the host: each film's record, the phone's small
previews and the inbox of what the person did on the phone, kept for the
computer the film lives on (studio_store.FilmStore)."""

import importlib.util
import json
import pathlib
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


store_mod = _load("conduit_push.studio_store", ROOT / "studio_store.py")

PC = "asuka-computer-1"
MAC = "agriass-air-01"
FILM = "a1b2c3d4e5"
OTHER = "f6e5d4c3b2"


@pytest.fixture(autouse=True)
def plain_root(monkeypatch):
    if "hermes_constants" in sys.modules:
        monkeypatch.delattr(sys.modules["hermes_constants"], "get_default_hermes_root", raising=False)


@pytest.fixture()
def home(tmp_path):
    folder = tmp_path / "profiles" / "nahida"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture()
def clock():
    return [1_000_000.0]


@pytest.fixture()
def films(home, clock):
    store = store_mod.FilmStore(home, clock=lambda: clock[0])
    store.studio.note_computer(PC, "Asuka", "windows")
    return store


def view(**extra):
    return {"id": FILM, "title": "Anime", "plan": {"shots": []}, **extra}


def preview(films, film, rel, data, computer=PC):
    part = films.preview_part(film, computer, rel)
    part.write_bytes(data)
    return films.commit_preview(film, computer, rel, part, "video/mp4")


def test_a_films_record_round_trips_in_the_root_home(films, tmp_path):
    films.put_view(FILM, PC, "  Anime\n", view())
    assert (tmp_path / "conduit-studio" / "films" / FILM / "film.json").is_file()
    got = films.film(FILM)
    assert got["title"] == "Anime" and got["view"] == view() and got["computer"] == PC
    assert got["computer_name"] == "Asuka" and got["online"] is True
    assert [item["id"] for item in films.films()] == [FILM]
    assert films.film(OTHER) is None


def test_films_list_newest_first_and_says_when_the_computer_is_off(films, clock):
    films.put_view(FILM, PC, "Anime", view())
    clock[0] += 10
    films.put_view(OTHER, PC, "Duel", view())
    listed = films.films()
    assert [item["id"] for item in listed] == [OTHER, FILM]
    assert "view" not in listed[0]
    clock[0] += store_mod.ONLINE_S + 1
    assert films.films()[0]["online"] is False


def test_a_film_has_one_home_until_its_computer_turns_studio_off(films):
    films.studio.note_computer(MAC, "Mac", "mac")
    films.put_view(FILM, PC, "Anime", view())
    with pytest.raises(store_mod.StudioError) as refused:
        films.put_view(FILM, MAC, "Anime", view())
    assert refused.value.status == 409
    for call in (lambda: films.entries(FILM, MAC), lambda: films.preview_part(FILM, MAC, "cut.mp4"),
                 lambda: films.forget(FILM, MAC)):
        with pytest.raises(store_mod.StudioError) as refused:
            call()
        assert refused.value.status == 409
    films.studio.forget_computer(PC)
    films.put_view(FILM, MAC, "Anime", view())
    assert films.film(FILM)["computer"] == MAC


def test_a_computer_gone_for_a_week_keeps_its_films_no_longer(films, clock):
    # a computer that died without turning Studio off: asleep a few days it still keeps its films
    films.put_view(FILM, PC, "Anime", view())
    films.put_view(OTHER, PC, "Duel", view())
    clock[0] += store_mod.GONE_S - 60
    films.studio.note_computer(MAC, "Mac", "mac")
    with pytest.raises(store_mod.StudioError) as refused:
        films.put_view(FILM, MAC, "Anime", view())
    assert refused.value.status == 409
    # past GONE_S another computer takes one over, or forgets the copy
    clock[0] += 120
    assert films.studio.keeps(PC) is False and films.studio.keeps(MAC) is True
    films.put_view(FILM, MAC, "Anime", view())
    assert films.film(FILM)["computer"] == MAC
    assert films.forget(OTHER, MAC) is True and films.film(OTHER) is None
    # and a computer unseen for KNOWN_S leaves the list; a profile that worked with it keeps its name
    films.studio.note_member("nahida", PC, "Anime")
    clock[0] += store_mod.KNOWN_S
    films.studio.note_computer(MAC, "Mac", "mac")
    assert set(films.studio.computers()) == {MAC}
    assert films.studio.member("nahida")["computer"] == PC and films.studio.member_name("nahida") == "Asuka"
    # back under the same id with a new name, then gone again: the profile keeps the newer name
    films.studio.note_computer(PC, "Rei", "windows")
    clock[0] += store_mod.KNOWN_S + 60
    films.studio.note_computer(MAC, "Mac", "mac")
    assert PC not in films.studio.computers() and films.studio.member_name("nahida") == "Rei"


def test_a_record_too_large_is_refused(films, monkeypatch):
    monkeypatch.setattr(store_mod, "MAX_VIEW_BYTES", 100)
    with pytest.raises(store_mod.StudioError) as refused:
        films.put_view(FILM, PC, "Anime", view(notes=["x" * 200]))
    assert refused.value.status == 413 and films.film(FILM) is None


@pytest.mark.parametrize("rel", ["../film.json", "/etc/passwd", "a/../../b", "C:/x.mp4", "a\\b.mp4", "", "a//b",
                                 "./a.mp4", "x" * 513])
def test_a_preview_path_outside_the_film_is_refused(films, rel):
    films.put_view(FILM, PC, "Anime", view())
    with pytest.raises(store_mod.StudioError) as refused:
        films.preview_part(FILM, PC, rel)
    assert refused.value.status == 400


def test_previews_are_kept_by_their_path_in_the_film(films):
    films.put_view(FILM, PC, "Anime", view())
    entry = preview(films, FILM, "renders/working.mp4", b"cut")
    assert entry["bytes"] == 3 and entry["name"].endswith(".mp4")
    path, info = films.preview_path(FILM, "renders/working.mp4")
    assert path.read_bytes() == b"cut" and info["mime"] == "video/mp4"
    preview(films, FILM, "renders/working.mp4", b"newer cut")
    assert films.preview_path(FILM, "renders/working.mp4")[0].read_bytes() == b"newer cut"
    assert list(films.previews(FILM)) == ["renders/working.mp4"]
    assert films.drop_preview(FILM, PC, "renders/working.mp4") is True
    assert films.preview_path(FILM, "renders/working.mp4") is None
    assert not any(path.suffix == ".mp4" for path in (films.root / FILM / "previews").iterdir())


def test_previews_past_the_hosts_cap_evict_the_oldest_film_but_keep_its_record(films, clock, monkeypatch):
    monkeypatch.setattr(store_mod, "MAX_PREVIEWS_BYTES", 10)
    films.put_view(OTHER, PC, "Old", view())
    preview(films, OTHER, "cut.mp4", b"123456")
    clock[0] += 5
    films.put_view(FILM, PC, "New", view())
    preview(films, FILM, "cut.mp4", b"1234567")
    assert films.previews(OTHER) == {} and films.film(OTHER)["title"] == "Old"
    assert films.preview_path(FILM, "cut.mp4") is not None
    with pytest.raises(store_mod.StudioError) as refused:
        preview(films, FILM, "poster.jpg", b"12345")
    assert refused.value.status == 507
    assert list(films.previews(FILM)) == ["cut.mp4"]
    assert not list((films.root / FILM / "incoming").iterdir())


def test_a_preview_too_large_is_refused(films, monkeypatch):
    monkeypatch.setattr(store_mod, "MAX_PREVIEW_BYTES", 4)
    films.put_view(FILM, PC, "Anime", view())
    with pytest.raises(store_mod.StudioError) as refused:
        preview(films, FILM, "cut.mp4", b"12345")
    assert refused.value.status == 413 and films.previews(FILM) == {}


def test_the_inbox_takes_only_what_the_phone_may_do(films):
    films.put_view(FILM, PC, "Anime", view())
    for act in ({"op": "export-cut", "cut": "working"}, {"op": "add-own", "paths": ["/etc/passwd"]},
                {"op": "command", "key": "k", "allow": True}, {"text": "no op"}, "change", None):
        with pytest.raises(store_mod.StudioError) as refused:
            films.add_entry(FILM, act)
        assert refused.value.status == 400
    with pytest.raises(store_mod.StudioError) as refused:
        films.add_entry(FILM, {"op": "change", "text": "x" * (store_mod.MAX_ACT_BYTES + 1)})
    assert refused.value.status == 413
    with pytest.raises(store_mod.StudioError) as refused:
        films.add_entry(OTHER, {"op": "approve-cut"})
    assert refused.value.status == 404


def test_the_computer_applies_each_entry_once_in_order(films, clock):
    films.put_view(FILM, PC, "Anime", view())
    first = films.add_entry(FILM, {"op": "change", "where": "cut", "cut": "working", "frame": 48, "text": "Hold"},
                            seen=999.5)
    clock[0] += 1
    second = films.add_entry(FILM, {"op": "approve-cut", "key": "working"})
    assert first["seen"] == 999.5 and first["state"] == "waiting"
    assert [entry["id"] for entry in films.entries(FILM, PC)] == [first["id"], second["id"]]
    assert films.waiting_films(PC) == [FILM] and films.waiting_films(MAC) == []
    assert films.films()[0]["waiting"] == 2
    assert films.settle(FILM, PC, first["id"], True) is True
    assert films.settle(FILM, PC, first["id"], False, "again") is False
    assert films.settle(FILM, PC, second["id"], False, "  The cut\nchanged since  ") is True
    assert films.entries(FILM, PC) == [] and films.waiting_films(PC) == []
    states = {entry["id"]: entry for entry in films.film(FILM)["inbox"]}
    assert states[first["id"]]["state"] == "applied"
    assert states[second["id"]]["state"] == "refused" and states[second["id"]]["why"] == "The cut changed since"


def test_the_phone_takes_back_an_entry_only_while_it_waits(films):
    films.put_view(FILM, PC, "Anime", view())
    entry = films.add_entry(FILM, {"op": "approve-asset", "id": "asset-1"})
    applied = films.add_entry(FILM, {"op": "approve-asset", "id": "asset-2"})
    films.settle(FILM, PC, applied["id"], True)
    assert films.withdraw(FILM, applied["id"]) is False
    assert films.withdraw(FILM, entry["id"]) is True
    assert films.withdraw(FILM, entry["id"]) is False
    assert films.settle(FILM, PC, entry["id"], True) is False
    assert films.entries(FILM, PC) == []


def test_a_phone_file_waits_beside_its_entry_and_goes_when_settled(films):
    films.put_view(FILM, PC, "Anime", view())
    part = films.upload_part(FILM)
    part.write_bytes(b"frame")
    entry = films.add_upload(FILM, part, "C:\\Users\\me\\IMG_0042.HEIC", need="need-12345")
    assert entry["act"] == {"op": "add-own", "name": "IMG_0042.HEIC", "bytes": 5, "need": "need-12345"}
    path = films.upload_path(FILM, PC, entry["id"])
    assert path.read_bytes() == b"frame" and path.suffix == ".heic" and not part.exists()
    with pytest.raises(store_mod.StudioError):
        films.upload_path(FILM, MAC, entry["id"])
    films.settle(FILM, PC, entry["id"], True)
    assert films.upload_path(FILM, PC, entry["id"]) is None and not path.exists()

    part = films.upload_part(FILM)
    part.write_bytes(b"clip")
    taken_back = films.add_upload(FILM, part, "clip.mov")
    stored = films.upload_path(FILM, PC, taken_back["id"])
    films.withdraw(FILM, taken_back["id"])
    assert not stored.exists()


def test_an_upload_without_a_name_leaves_no_file(films):
    films.put_view(FILM, PC, "Anime", view())
    part = films.upload_part(FILM)
    part.write_bytes(b"x")
    with pytest.raises(store_mod.StudioError):
        films.add_upload(FILM, part, "..")
    assert not part.exists() and films.entries(FILM, PC) == []


def test_a_full_inbox_refuses_more_until_the_computer_catches_up(films, monkeypatch):
    monkeypatch.setattr(store_mod, "MAX_WAITING", 2)
    films.put_view(FILM, PC, "Anime", view())
    first = films.add_entry(FILM, {"op": "submit", "ids": None, "to": None})
    films.add_entry(FILM, {"op": "submit", "ids": None, "to": None})
    with pytest.raises(store_mod.StudioError) as refused:
        films.add_entry(FILM, {"op": "submit", "ids": None, "to": None})
    assert refused.value.status == 429
    films.settle(FILM, PC, first["id"], True)
    films.add_entry(FILM, {"op": "submit", "ids": None, "to": None})


def test_settled_entries_stay_a_week_and_the_last_hundred(films, clock, monkeypatch):
    monkeypatch.setattr(store_mod, "SETTLED_KEEP", 2)
    films.put_view(FILM, PC, "Anime", view())
    ids = []
    for _ in range(3):
        entry = films.add_entry(FILM, {"op": "approve-cut"})
        films.settle(FILM, PC, entry["id"], True)
        ids.append(entry["id"])
    waiting = films.add_entry(FILM, {"op": "approve-cut"})
    assert [entry["id"] for entry in films.film(FILM)["inbox"]] == ids[1:] + [waiting["id"]]
    clock[0] += store_mod.SETTLED_KEEP_S + 1
    films.add_entry(FILM, {"op": "approve-cut"})
    inbox = films.film(FILM)["inbox"]
    assert all(entry["state"] == "waiting" for entry in inbox) and len(inbox) == 2


def test_forgetting_a_film_drops_its_copy(films):
    films.put_view(FILM, PC, "Anime", view())
    preview(films, FILM, "cut.mp4", b"cut")
    assert films.forget(FILM, PC) is True
    assert films.film(FILM) is None and not (films.root / FILM).exists()
    assert films.forget(FILM, PC) is False


def test_a_copy_that_cannot_be_moved_aside_stays_whole(films, monkeypatch):
    films.put_view(FILM, PC, "Anime", view())
    films.add_entry(FILM, {"op": "approve-cut"})

    def stuck(self, target):
        raise PermissionError("in use")

    monkeypatch.setattr(pathlib.Path, "rename", stuck)
    with pytest.raises(store_mod.StudioError) as refused:
        films.forget(FILM, PC)
    assert refused.value.status == 409
    # the record and inbox are still there, so trying again can remove them
    assert films.film(FILM)["title"] == "Anime" and len(films.film(FILM)["inbox"]) == 1
    monkeypatch.undo()
    assert films.forget(FILM, PC) is True and films.film(FILM) is None


def test_a_forgotten_films_set_aside_folder_is_swept(films):
    films.put_view(FILM, PC, "Anime", view())
    leftover = films.root / ".old.gone-1234"
    leftover.mkdir(parents=True)
    (leftover / "cut.mp4").write_bytes(b"x")
    assert films.forget(FILM, PC) is True
    assert not leftover.exists() and not list(films.root.glob(".*.gone-*"))


def test_an_act_on_a_film_that_isnt_here_leaves_no_lock(films):
    with pytest.raises(store_mod.StudioError):
        films.add_entry(FILM, {"op": "approve-cut"})
    assert films.withdraw(FILM, "abcdefgh1234") is False
    assert not list(films.root.glob(f".{FILM}*.lock"))


def test_a_folder_left_with_no_record_can_be_forgotten(films):
    # a write that raced a forget left the folder without its film.json
    (films.root / FILM / "previews").mkdir(parents=True)
    assert films.forget(FILM, PC) is True and not (films.root / FILM).exists()


def test_listing_sets_aside_a_folder_left_a_day_with_no_record(films, clock):
    import os
    old, new = films.root / FILM, films.root / OTHER
    (old / "previews").mkdir(parents=True)
    (new / "incoming").mkdir(parents=True)
    os.utime(old, (clock[0] - store_mod.PART_STALE_S - 1, clock[0] - store_mod.PART_STALE_S - 1))
    os.utime(new, (clock[0] - 10, clock[0] - 10))
    assert films.films() == []
    assert not old.exists() and new.exists() and not list(films.root.glob(".*.gone-*"))


def test_a_preview_after_its_film_was_forgotten_brings_nothing_back(films):
    films.put_view(FILM, PC, "Anime", view())
    part = films.preview_part(FILM, PC, "cut.mp4")
    part.write_bytes(b"cut")
    assert films.forget(FILM, PC) is True
    locks = sorted(films.root.glob(f".{FILM}*.lock"))
    with pytest.raises(store_mod.StudioError) as refused:
        films.commit_preview(FILM, PC, "cut.mp4", part)
    assert refused.value.status == 404
    assert not (films.root / FILM).exists() and sorted(films.root.glob(f".{FILM}*.lock")) == locks


def test_a_preview_whose_upload_went_missing_says_so(films):
    films.put_view(FILM, PC, "Anime", view())
    part = films.preview_part(FILM, PC, "cut.mp4")
    with pytest.raises(store_mod.StudioError) as refused:
        films.commit_preview(FILM, PC, "cut.mp4", part)
    assert refused.value.status == 404 and "upload" in str(refused.value)


def test_listing_removes_a_set_aside_film_a_restart_left(films):
    films.put_view(FILM, PC, "Anime", view())
    leftover = films.root / f".{OTHER}.gone-abcd1234"
    (leftover / "previews").mkdir(parents=True)
    assert [film["id"] for film in films.films()] == [FILM]
    assert not leftover.exists()


def test_a_set_aside_film_doesnt_take_room_from_live_ones(films, monkeypatch, clock):
    monkeypatch.setattr(store_mod, "MAX_PREVIEWS_BYTES", 10)
    films.put_view(OTHER, PC, "Live", view())
    preview(films, OTHER, "cut.mp4", b"123")
    # a forgotten film a restart left set aside, newer and full of previews
    gone = films.root / f".{FILM}.gone-abcd1234"
    (gone / "previews").mkdir(parents=True)
    (gone / "film.json").write_text(json.dumps({"id": FILM, "computer": PC, "updated": clock[0] + 99}))
    (gone / "previews.json").write_text(json.dumps({"cut.mp4": {"name": "x.mp4", "bytes": 9, "at": 1}}))
    clock[0] += 5
    films.put_view(FILM, PC, "New", view())
    preview(films, FILM, "cut.mp4", b"1234")
    assert "cut.mp4" in films.previews(OTHER)


def test_the_computer_writing_to_a_forgotten_film_brings_nothing_back(films):
    films.put_view(FILM, PC, "Anime", view())
    entry = films.add_entry(FILM, {"op": "approve-cut"})
    preview(films, FILM, "cut.mp4", b"cut")
    assert films.forget(FILM, PC) is True
    locks = sorted(films.root.glob(f".{FILM}*.lock"))
    for call in (lambda: films.settle(FILM, PC, entry["id"], True),
                 lambda: films.drop_preview(FILM, PC, "cut.mp4"),
                 lambda: films.preview_part(FILM, PC, "cut.mp4"),
                 lambda: films.upload_part(FILM)):
        with pytest.raises(store_mod.StudioError) as refused:
            call()
        assert refused.value.status == 404
    assert not (films.root / FILM).exists() and sorted(films.root.glob(f".{FILM}*.lock")) == locks


def test_a_forget_waits_for_a_write_already_under_way(films, monkeypatch):
    import threading
    films.put_view(FILM, PC, "Anime", view())
    entry = films.add_entry(FILM, {"op": "approve-cut"})
    checked, go = threading.Event(), threading.Event()
    real = store_mod.FilmStore._owned

    def paused(self, film, computer):
        real(self, film, computer)
        checked.set()
        assert go.wait(5)

    monkeypatch.setattr(store_mod.FilmStore, "_owned", paused)
    settled = []
    writer = threading.Thread(target=lambda: settled.append(films.settle(FILM, PC, entry["id"], True)))
    writer.start()
    assert checked.wait(5)
    monkeypatch.setattr(store_mod.FilmStore, "_owned", real)
    forgot = []
    remover = threading.Thread(target=lambda: forgot.append(films.forget(FILM, PC)))
    remover.start()
    remover.join(0.3)
    # the removal waits for the write that holds the film's lock
    assert remover.is_alive() and (films.root / FILM / "film.json").exists()
    go.set()
    writer.join(5)
    remover.join(5)
    assert settled == [True] and forgot == [True] and not (films.root / FILM).exists()


def test_the_record_less_sweep_waits_for_a_preview_making_room(films, monkeypatch, clock):
    import os
    import threading
    stale = films.root / OTHER
    (stale / "previews").mkdir(parents=True)
    os.utime(stale, (clock[0] - store_mod.PART_STALE_S - 1, clock[0] - store_mod.PART_STALE_S - 1))
    films.put_view(FILM, PC, "Anime", view())
    part = films.preview_part(FILM, PC, "cut.mp4")
    part.write_bytes(b"cut")
    inside, go = threading.Event(), threading.Event()
    real = store_mod.FilmStore._make_room

    def paused(self, need, keep):
        inside.set()
        assert go.wait(5)
        return real(self, need, keep)

    monkeypatch.setattr(store_mod.FilmStore, "_make_room", paused)
    committer = threading.Thread(target=lambda: films.commit_preview(FILM, PC, "cut.mp4", part))
    committer.start()
    assert inside.wait(5)
    lister = threading.Thread(target=films.films)
    lister.start()
    lister.join(0.3)
    # the sweep's rename waits for the preview holding the previews lock
    assert lister.is_alive() and stale.exists()
    go.set()
    committer.join(5)
    lister.join(5)
    assert not stale.exists() and "cut.mp4" in films.previews(FILM)


def test_a_bad_film_id_is_refused(films):
    for call in (lambda: films.put_view("../x", PC, "A", {}), lambda: films.film("a/b"),
                 lambda: films.add_entry("..", {"op": "approve-cut"})):
        with pytest.raises(store_mod.StudioError) as refused:
            call()
        assert refused.value.status == 400


def test_giving_up_a_films_previews_spares_one_on_its_way_in(films, clock, monkeypatch):
    monkeypatch.setattr(store_mod, "MAX_PREVIEWS_BYTES", 10)
    films.put_view(OTHER, PC, "Old", view())
    preview(films, OTHER, "cut.mp4", b"123456")
    incoming = films.preview_part(OTHER, PC, "poster.jpg")
    incoming.write_bytes(b"12")
    clock[0] += 5
    films.put_view(FILM, PC, "New", view())
    preview(films, FILM, "cut.mp4", b"1234567")
    assert films.previews(OTHER) == {} and incoming.exists()


def test_an_upload_whose_entry_wasnt_written_leaves_no_file(films, monkeypatch):
    films.put_view(FILM, PC, "Anime", view())
    part = films.upload_part(FILM)
    part.write_bytes(b"clip")
    real = films.studio._write_file

    def failing(path, data):
        if path.name == "inbox.json":
            raise OSError("disk full")
        return real(path, data)

    monkeypatch.setattr(films.studio, "_write_file", failing)
    with pytest.raises(OSError):
        films.add_upload(FILM, part, "clip.mov")
    assert list((films.root / FILM / "uploads").iterdir()) == []


def test_settled_entries_go_after_a_week_even_with_nothing_new(films, clock):
    films.put_view(FILM, PC, "Anime", view())
    entry = films.add_entry(FILM, {"op": "approve-cut"})
    films.settle(FILM, PC, entry["id"], True)
    assert len(films.film(FILM)["inbox"]) == 1
    clock[0] += store_mod.SETTLED_KEEP_S + 1
    assert films.film(FILM)["inbox"] == []


def test_the_first_computer_cant_forget_a_film_another_took_over(films):
    films.studio.note_computer(MAC, "Mac", "mac")
    films.put_view(FILM, PC, "Anime", view())
    films.studio.forget_computer(PC)
    films.put_view(FILM, MAC, "Anime", view())
    with pytest.raises(store_mod.StudioError) as refused:
        films.forget(FILM, PC)
    assert refused.value.status == 409 and films.film(FILM)["computer"] == MAC


def test_an_upload_cut_short_goes_after_a_day(films, clock):
    films.put_view(FILM, PC, "Anime", view())
    stale = films.upload_part(FILM)
    stale.write_bytes(b"half")
    import os
    os.utime(stale, (clock[0] - store_mod.PART_STALE_S - 1, clock[0] - store_mod.PART_STALE_S - 1))
    fresh = films.upload_part(FILM)
    assert not stale.exists() and fresh.parent.is_dir()


def test_the_wake_stamp_is_the_newest_entrys_id(films):
    films.put_view(FILM, PC, "Anime", view())
    entry = films.add_entry(FILM, {"op": "approve-cut"})
    assert films.inbox_stamp() == entry["id"]


def test_a_film_forgotten_meanwhile_takes_no_phone_act(films):
    films.put_view(FILM, PC, "Anime", view())
    films.forget(FILM, PC)
    with pytest.raises(store_mod.StudioError) as refused:
        films.add_entry(FILM, {"op": "approve-cut"})
    assert refused.value.status == 404 and not (films.root / FILM).exists()


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_numbers_that_arent_finite_are_refused(films, bad):
    with pytest.raises(store_mod.StudioError) as refused:
        films.put_view(FILM, PC, "Anime", view(frame=bad))
    assert refused.value.status == 400
    films.put_view(FILM, PC, "Anime", view())
    with pytest.raises(store_mod.StudioError) as refused:
        films.add_entry(FILM, {"op": "change", "frame": bad})
    assert refused.value.status == 400
    entry = films.add_entry(FILM, {"op": "approve-cut"}, seen=bad)
    assert "seen" not in entry
    json.dumps(films.film(FILM), allow_nan=False)


def test_listing_the_films_sweeps_parts_cut_short(films, clock):
    import os
    films.put_view(FILM, PC, "Anime", view())
    stale = films.preview_part(FILM, PC, "cut.mp4")
    stale.write_bytes(b"half")
    os.utime(stale, (clock[0] - store_mod.PART_STALE_S - 1, clock[0] - store_mod.PART_STALE_S - 1))
    fresh = films.upload_part(FILM)
    fresh.write_bytes(b"new")
    films.films()
    assert not stale.exists() and fresh.exists()


def test_a_film_called_previews_takes_a_preview(films):
    # its own lock is named apart from the previews' shared one
    films.put_view("previews", PC, "Odd name", view())
    part = films.preview_part("previews", PC, "cut.mp4")
    part.write_bytes(b"cut")
    assert films.commit_preview("previews", PC, "cut.mp4", part, "video/mp4")["bytes"] == 3


def test_a_set_aside_film_offers_no_work(films):
    films.put_view(FILM, PC, "Anime", view())
    films.add_entry(FILM, {"op": "approve-cut"})
    (films.root / FILM).rename(films.root / f".{FILM}.gone-abcd")
    assert films.waiting_films(PC) == []


def test_hot_reads_parse_a_record_and_a_queued_call_once_per_write(films, tmp_path, monkeypatch):
    """The films list, a long poll's ticks and owner checks read a film's
    record (up to 4 MB) and a queued call (a transcript) once per write,
    not on every call (notifier#1568)."""
    films.put_view(FILM, PC, "Anime", view(big="x" * 1000))
    films.add_entry(FILM, {"op": "chat-say", "text": "hi"})
    films.studio.add_request(PC, "nahida", "Nahida", "s1", "Chat", "join", {"text": "y" * 1000})
    parsed = []
    real_load, real_read = store_mod._load, pathlib.Path.read_text

    def note(path):
        # This store's files only: read_text is the whole process', where the feed listener's watch reads its settings.
        if path.is_relative_to(tmp_path):
            parsed.append(path.name)

    monkeypatch.setattr(store_mod, "_load", lambda path: note(path) or real_load(path))
    monkeypatch.setattr(pathlib.Path, "read_text",
                        lambda self, *args, **kwargs: note(self) or real_read(self, *args, **kwargs))
    store_mod._SUMMARIES.clear()
    for _ in range(3):
        assert films.films()[0]["waiting"] == 1
        assert films.waiting_films(PC) == [FILM] and films.computer_of(FILM) == PC
        assert films.studio.has_waiting(PC) and not films.studio.has_waiting(MAC)
    reads = [name for name in parsed if name != "computers.json"]
    assert len(set(reads)) == len(reads) == 3, f"each file parsed once, not per call: {parsed}"
    # a new record, owner or inbox entry is read at once
    parsed.clear()
    films.put_view(FILM, PC, "Anime II", view())
    films.add_entry(FILM, {"op": "chat-say", "text": "again"})
    listed = films.films()[0]
    assert listed["title"] == "Anime II" and listed["waiting"] == 2
    # a taken call is the whole call, not its summary
    claimed = films.studio.claim(PC)
    assert len(claimed) == 1 and claimed[0]["args"] == {"text": "y" * 1000} and claimed[0]["tool"] == "join"
    assert not films.studio.has_waiting(PC)
    films.studio.forget_computer(PC)
    films.put_view(FILM, MAC, "Anime II", view())
    assert films.computer_of(FILM) == MAC and films.waiting_films(PC) == []


def test_a_record_that_couldnt_be_read_is_read_again(films, monkeypatch):
    """A read that failed (a file in use for a moment) isn't kept as no film."""
    films.put_view(FILM, PC, "Anime", view())
    store_mod._SUMMARIES.clear()
    real = pathlib.Path.read_text
    failing = [True]

    def read_text(self, *args, **kwargs):
        if failing[0] and self.name == "film.json":
            raise PermissionError("in use")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    assert films.computer_of(FILM) == ""
    failing[0] = False
    assert films.computer_of(FILM) == PC


def test_a_record_that_isnt_utf8_reads_as_no_film(films):
    films.put_view(FILM, PC, "Anime", view())
    (films.root / FILM / "film.json").write_bytes(b"\xff\xfe{")
    assert films.computer_of(FILM) == "" and films.films() == [] and films.waiting_films(PC) == []
