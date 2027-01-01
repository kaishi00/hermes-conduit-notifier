"""Saved artifacts (artifact_pins.py, /artifacts/pins; hermes-conduit#2467)."""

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

_spec = importlib.util.spec_from_file_location("conduit_push_artifact_pins_test", ROOT / "artifact_pins.py")
pins = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pins)
_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_artifact_pins", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)


class Clock:
    def __init__(self, now=1_000.0):
        self.now = now

    def __call__(self):
        return self.now


def _file_row(path, **extra):
    return {"kind": "document", "source": "delivered", "path": str(path), "name": pathlib.Path(path).name,
            "session_id": "s1", "session_title": "Wedding site", "message_id": 7, "timestamp": 1_700_000_000.0,
            **extra}


def _link_row(url="https://example.com/docs"):
    return {"kind": "link", "source": "link", "url": url, "name": "Docs", "session_id": "s1",
            "session_title": "Wedding site", "message_id": 8, "timestamp": 1_700_000_100.0}


def test_a_saved_file_keeps_a_copy_that_opens_after_the_original_goes(tmp_path):
    home = tmp_path / "home"
    original = tmp_path / "work" / "report.md"
    original.parent.mkdir()
    original.write_text("# Report")
    store = pins.PinStore(home, clock=Clock())

    saved = store.save({"item": _file_row(original), "note": "that report"})["pin"]
    assert saved["exists"] is True
    assert saved["note"] == "that report"
    kept = pathlib.Path(saved["kept_path"])
    assert kept.read_text() == "# Report"
    assert kept.is_relative_to(home / pins.COPY_DIR)
    assert kept.name == "report.md"

    original.unlink()
    row = store.view()["pins"][0]
    assert row["exists"] is False
    assert row["kept_path"] == str(kept)
    assert row["session_title"] == "Wedding site"


def test_saving_again_changes_only_the_note(tmp_path):
    original = tmp_path / "a.pdf"
    original.write_bytes(b"one")
    clock = Clock()
    store = pins.PinStore(tmp_path / "home", clock=clock)
    first = store.save({"item": _file_row(original)})["pin"]
    original.write_bytes(b"two")
    clock.now = 2_000.0
    second = store.save({"item": _file_row(original), "note": "  the   final one "})["pin"]
    assert second["note"] == "the final one"
    assert second["pinned_at"] == first["pinned_at"]
    assert pathlib.Path(second["kept_path"]).read_bytes() == b"one"
    assert len(store.view()["pins"]) == 1


def test_a_link_is_saved_without_a_copy(tmp_path):
    store = pins.PinStore(tmp_path, clock=Clock())
    row = store.save({"item": _link_row()})["pin"]
    assert row["url"] == "https://example.com/docs"
    assert "kept_path" not in row and "exists" not in row
    with pytest.raises(pins.PinError):
        store.save({"item": _link_row("https://user:pw@example.com/")})


def test_the_one_saved_last_is_listed_first(tmp_path):
    clock = Clock()
    store = pins.PinStore(tmp_path, clock=clock)
    store.save({"item": _link_row("https://example.com/1")})
    clock.now = 2_000.0
    store.save({"item": _link_row("https://example.com/2")})
    assert [pin["url"] for pin in store.view()["pins"]] == ["https://example.com/2", "https://example.com/1"]


def test_unsaving_removes_the_row_and_its_copy(tmp_path):
    original = tmp_path / "pic.png"
    original.write_bytes(b"png")
    store = pins.PinStore(tmp_path / "home", clock=Clock())
    kept = pathlib.Path(store.save({"item": _file_row(original)})["pin"]["kept_path"])
    assert store.remove(str(original)) == {"removed": True}
    assert not kept.exists() and not kept.parent.exists()
    assert store.view()["pins"] == []
    assert store.remove(str(original)) == {"removed": False}


def test_a_file_too_large_or_gone_is_saved_without_a_copy(tmp_path, monkeypatch):
    big = tmp_path / "big.mov"
    big.write_bytes(b"x" * 20)
    monkeypatch.setattr(pins, "MAX_COPY_BYTES", 10)
    store = pins.PinStore(tmp_path / "home", clock=Clock())
    row = store.save({"item": _file_row(big)})["pin"]
    assert row["not_kept"] == "too_large" and "kept_path" not in row
    gone = store.save({"item": _file_row(tmp_path / "gone.txt")})["pin"]
    assert gone["exists"] is False and gone["not_kept"] == "missing"


def test_copies_stop_at_the_total_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(pins, "MAX_TOTAL_COPY_BYTES", 15)
    store = pins.PinStore(tmp_path / "home", clock=Clock())
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_bytes(b"x" * 10)
    assert "kept_path" in store.save({"item": _file_row(tmp_path / "a.txt")})["pin"]
    assert store.save({"item": _file_row(tmp_path / "b.txt")})["pin"]["not_kept"] == "no_room"


def test_a_folder_or_relative_path_is_refused_or_not_copied(tmp_path):
    store = pins.PinStore(tmp_path / "home", clock=Clock())
    folder = tmp_path / "dir"
    folder.mkdir()
    assert store.save({"item": _file_row(folder)})["pin"]["not_kept"] == "not_a_file"
    with pytest.raises(pins.PinError):
        store.save({"item": _file_row("relative/file.txt")})
    with pytest.raises(pins.PinError):
        store.save({"item": _file_row(tmp_path / "x.txt"), "note": "n" * (pins.MAX_NOTE_CHARS + 1)})


def test_the_file_is_private_and_a_corrupt_one_reads_empty(tmp_path):
    store = pins.PinStore(tmp_path, clock=Clock())
    store.save({"item": _link_row()})
    assert store.path.stat().st_mode & 0o777 == 0o600
    store.path.write_text("{not json")
    assert store.view() == {"pins": []}


def test_a_removed_row_never_deletes_outside_its_copies(tmp_path):
    store = pins.PinStore(tmp_path / "home", clock=Clock())
    outside = tmp_path / "keep" / "me.txt"
    outside.parent.mkdir()
    outside.write_text("mine")
    store._remove_copy({"copy": str(outside)})
    assert outside.exists()


# --- Routes ---------------------------------------------------------------------


def _hermes_file_routes(monkeypatch, backend=None, locked_root=None, agent_fs_path=None):
    """Hermes' own file routing, as a local install has it."""
    files = types.ModuleType("hermes_cli.web_routers.files")
    files._fs_backend = lambda profile: backend
    files._fs_profile_home = lambda profile: None
    files._is_sensitive_path = lambda path: False
    monkeypatch.setitem(sys.modules, "hermes_cli.web_routers.files", files)
    server_files = types.ModuleType("hermes_cli.web_server_files")
    server_files._managed_files_policy = lambda *a, **k: types.SimpleNamespace(locked_root=locked_root)
    if agent_fs_path is not None:
        server_files._agent_fs_path = agent_fs_path
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_files", server_files)


@pytest.fixture
def client(tmp_path, monkeypatch):
    _hermes_file_routes(monkeypatch)
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path / "home")
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_routes_save_list_note_and_unsave(client, tmp_path):
    original = tmp_path / "page.html"
    original.write_text("<p>hi</p>")
    saved = client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(original, kind="page")})
    assert saved.status_code == 200, saved.text
    assert saved.headers["cache-control"] == "no-store"
    assert saved.json()["pin"]["kept_path"].endswith("page.html")

    client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(original, kind="page"), "note": "widget"})
    listed = client.get(f"{BASE}/artifacts/pins").json()
    assert listed["ok"] is True
    assert [pin["note"] for pin in listed["pins"]] == ["widget"]

    removed = client.delete(f"{BASE}/artifacts/pins", params={"id": str(original)})
    assert removed.json() == {"ok": True, "removed": True}
    assert client.get(f"{BASE}/artifacts/pins").json()["pins"] == []


# --- Remove from Artifacts and Delete from Host ----------------------------------


def _follows_links(path, profile_home=None):
    """As Hermes' own _agent_fs_path answers: a link's path is its target's."""
    return pathlib.Path(path).expanduser().resolve()


def _check(client, *paths, **params):
    answer = client.post(f"{BASE}/artifacts/files/check", json={"ids": [str(path) for path in paths]}, params=params)
    assert answer.status_code == 200, answer.text
    return answer.json()["files"]


def _delete(client, files):
    answer = client.post(f"{BASE}/artifacts/files/delete",
                         json={"files": [{"id": file["id"], "version": file["version"]} for file in files]})
    assert answer.status_code == 200, answer.text
    return [result["status"] for result in answer.json()["results"]]


def test_removing_from_artifacts_touches_only_its_own_list(client, tmp_path):
    original = tmp_path / "page.html"
    original.write_text("<p>hi</p>")
    saved = client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(original)}).json()["pin"]
    url = "https://example.com"

    answer = client.post(f"{BASE}/artifacts/removed", json={"remove": [str(original), url]})
    assert answer.json() == {"ok": True, "changed": 2} and answer.headers["cache-control"] == "no-store"
    assert original.read_text() == "<p>hi</p>"
    assert pathlib.Path(saved["kept_path"]).is_file()
    assert [pin["path"] for pin in client.get(f"{BASE}/artifacts/pins").json()["pins"]] == [str(original)]

    store = pins.RemovedStore(tmp_path / "home")
    assert set(store.view()) == {str(original), url}
    assert store.path.stat().st_mode & 0o777 == 0o600
    assert client.post(f"{BASE}/artifacts/removed", json={"restore": [url, "/never/removed"]}).json()["changed"] == 1
    assert set(store.view()) == {str(original)}


@pytest.mark.parametrize("body", [
    {}, [], {"remove": []}, {"remove": "/a"}, {"remove": [""]}, {"remove": [7]}, {"remove": ["/a\x00b"]},
    {"remove": ["/a"], "restore": ["/a"]}, {"remove": [f"/{n}" for n in range(201)]},
])
def test_a_bad_removal_changes_nothing(client, tmp_path, body):
    assert client.post(f"{BASE}/artifacts/removed", json=body).status_code == 400
    assert pins.RemovedStore(tmp_path / "home").view() == {}


def test_an_artifact_is_one_record_however_its_path_is_written(tmp_path):
    clock = Clock()
    store = pins.RemovedStore(tmp_path, clock=clock)
    store.change({"remove": ["/w/report/"]})
    store.change({"remove": ["/w/report"]})
    assert set(store.view()) == {"/w/report"}
    assert store.change({"restore": ["/w/report/"]}) == {"changed": 1}
    assert store.view() == {}
    # Two records an earlier version wrote: the later removal holds, and one Put Back clears it.
    store.path.write_text(json.dumps({"version": 1, "removed": {"/w/a": 20, "/w/a/": 10, "https://e.com/": 5, "https://e.com": 6}}))
    assert store.view() == {"/w/a": 20, "https://e.com/": 5, "https://e.com": 6}
    store.change({"restore": ["/w/a"]})
    assert set(store.view()) == {"https://e.com/", "https://e.com"}


def test_an_undo_leaves_what_an_earlier_removal_did(tmp_path):
    times = iter((100.0, 200.0, 300.0))
    store = pins.RemovedStore(tmp_path, clock=lambda: next(times))
    assert store.change({"remove": ["/w/a/"]}) == {"changed": 1}
    answer = store.change({"remove": ["/w/a/", "/w/b"]})
    assert answer == {"changed": 1, "was": {"/w/a/": 100.0}}
    assert store.view() == {"/w/a": 200.0, "/w/b": 200.0}
    store.change({"restore": ["/w/a/", "/w/b"], "was": answer["was"]})
    assert store.view() == {"/w/a": 100.0}
    # It only goes back, never makes a removal, and a "was" it can't read is none.
    assert store.change({"restore": ["/w/a", "/w/c"], "was": {"/w/a": 900.0, "/w/c": 5.0}}) == {"changed": 0}
    assert store.view() == {"/w/a": 100.0}
    assert store.change({"restore": ["/w/a"], "was": {"/w/a": 10 ** 400}}) == {"changed": 1}
    assert store.view() == {}
    store.change({"remove": ["/w/a"]})
    store.change({"restore": ["/w/a"], "was": ["/w/a"]})
    assert store.view() == {}


@pytest.mark.parametrize("escaped", [False, True])
def test_whatever_a_removal_could_send_its_undo_can(client, tmp_path, escaped):
    def post(body):
        text = json.dumps(body, ensure_ascii=False)
        return client.post(f"{BASE}/artifacts/removed", content=(text.replace("/", "\\/") if escaped else text).encode(),
                           headers={"content-type": "application/json"})

    ids = [f"/{n:03}" + "/a" * 2_040 for n in range(200)]
    assert post({"remove": ids}).json()["changed"] == 200
    was = post({"remove": ids}).json()["was"]
    assert len(was) == 200
    earlier = {key: at - 50 for key, at in was.items()}
    assert post({"restore": ids, "was": earlier}).json()["changed"] == 200
    assert pins.RemovedStore(tmp_path / "home").view() == earlier
    assert post({"restore": ids}).json()["changed"] == 200
    # A removal is held to what it was: a larger one could never be undone.
    wide = [f"/{n:03}" + "\u00e9" * 4_000 for n in range(200)]
    assert post({"remove": wide}).status_code == 413
    assert pins.RemovedStore(tmp_path / "home").view() == {}


def test_a_path_no_answer_can_carry_is_refused_not_a_crash(client, tmp_path):
    _hermes = {"headers": {"content-type": "application/json"}}
    body = '{"ids": ["\\udc80", "/a"]}'
    assert client.post(f"{BASE}/artifacts/files/check", content=body, **_hermes).status_code == 400
    body = '{"files": [{"id": "\\udc80", "version": "1:2:3:4:5"}]}'
    assert client.post(f"{BASE}/artifacts/files/delete", content=body, **_hermes).status_code == 400


def test_removals_stop_at_the_limit_and_a_corrupt_file_hides_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(pins, "MAX_REMOVED", 2)
    store = pins.RemovedStore(tmp_path, clock=Clock())
    store.change({"remove": ["/a", "/b"]})
    with pytest.raises(pins.PinError) as exc:
        store.change({"remove": ["/c"]})
    assert exc.value.code == "too_many" and set(store.view()) == {"/a", "/b"}
    assert store.change({"remove": ["/a"]})["changed"] == 0  # again: only its time moves
    store.path.write_text("{not json")
    assert store.view() == {}


def test_delete_from_host_deletes_the_file_and_leaves_its_saved_copy(client, tmp_path):
    original, other = tmp_path / "page.html", tmp_path / "other.html"
    original.write_text("<p>hi</p>")
    other.write_text("mine")
    kept = pathlib.Path(client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(original)}).json()["pin"]["kept_path"])

    checked = _check(client, original)
    assert checked[0]["path"] == str(original.resolve())
    assert checked[0]["size"] == 9 and checked[0]["link"] is False
    assert original.exists()  # a check changes nothing
    assert _delete(client, checked) == ["deleted"]
    assert not original.exists() and other.read_text() == "mine"

    row = client.get(f"{BASE}/artifacts/pins").json()["pins"][0]
    assert row["exists"] is False and row["kept_path"] == str(kept) and kept.read_text() == "<p>hi</p>"
    assert _delete(client, checked) == ["gone"]


@pytest.mark.parametrize("change", ["edited", "replaced"])
def test_a_file_that_changed_since_the_check_stays(client, tmp_path, change):
    file, fine = tmp_path / "a.txt", tmp_path / "b.txt"
    file.write_text("one")
    fine.write_text("two")
    checked = _check(client, file, fine)
    if change == "edited":
        info = file.stat()
        file.write_text("ONE")  # the same length, its old date put back
        os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns))
    else:
        (tmp_path / "new.txt").write_text("one")
        os.replace(tmp_path / "new.txt", file)
    # And one that can't go never stops the rest.
    assert _delete(client, checked) == ["changed", "deleted"]
    assert file.exists() and not fine.exists()


def test_a_link_goes_itself_though_hermes_reads_it_as_its_target(client, tmp_path, monkeypatch):
    _hermes_file_routes(monkeypatch, agent_fs_path=_follows_links)
    secret, real = tmp_path / ".env", tmp_path / "real.txt"
    secret.write_text("TOKEN=1")
    real.write_text("keep me")
    links = [tmp_path / name for name in ("note.txt", "link.txt", "dangling.txt")]
    for link, target in zip(links, (secret, real, tmp_path / "gone.txt")):
        link.symlink_to(target)

    checked = _check(client, *links)
    assert [file["path"] for file in checked] == [str(tmp_path.resolve() / link.name) for link in links]
    assert all(file["link"] is True and "size" not in file for file in checked)
    assert _delete(client, checked) == ["deleted"] * 3
    assert not any(link.is_symlink() for link in links)
    assert secret.read_text() == "TOKEN=1" and real.read_text() == "keep me"


def test_what_a_delete_refuses(client, tmp_path):
    folder, secret = tmp_path / "dir", tmp_path / ".env"
    folder.mkdir()
    secret.write_text("TOKEN=1")
    original = tmp_path / "a.txt"
    original.write_text("a")
    kept = client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(original)}).json()["pin"]["kept_path"]
    paths = [folder, secret, kept, tmp_path / "gone.txt", "relative.txt"]
    refused = ["not_file", "protected", "saved_copy", "gone", "failed"]
    assert [file["refused"] for file in _check(client, *paths)] == refused
    # Asked for anyway, without a check.
    assert _delete(client, [{"id": str(path), "version": "1:2:3"} for path in paths]) == refused
    assert folder.is_dir() and secret.exists() and pathlib.Path(kept).is_file()


def test_a_hosted_installs_folder_holds(client, tmp_path, monkeypatch):
    allowed, outside = tmp_path / "files", tmp_path / "elsewhere"
    (allowed / ".git").mkdir(parents=True)
    outside.mkdir()
    (allowed / ".git" / "HEAD").write_text("ref")
    (allowed / "in.txt").write_text("in")
    (outside / "out.txt").write_text("out")
    (outside / "link.txt").symlink_to(allowed / "in.txt")  # leads in, but sits outside
    _hermes_file_routes(monkeypatch, locked_root=str(allowed), agent_fs_path=_follows_links)
    checked = _check(client, allowed / ".git" / "HEAD", outside / "out.txt", outside / "link.txt", allowed / "in.txt")
    assert [file.get("refused") for file in checked] == ["protected", "outside", "outside", None]
    assert _delete(client, checked[3:]) == ["deleted"]
    assert (outside / "link.txt").is_symlink() and (outside / "out.txt").exists()


def test_a_sandboxes_file_is_deleted_where_the_host_keeps_it(client, tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    (mount / "out").mkdir(parents=True)
    (mount / "out" / "report.pdf").write_text("pdf")
    (mount / "real.pdf").write_text("keep")
    (mount / "out" / "link.pdf").symlink_to("../real.pdf")

    def agent_fs_path(path, profile_home=None):
        text = str(path)
        return pathlib.Path(str(mount) + text[len("/workspace"):]).resolve() if text.startswith("/workspace") \
            else pathlib.Path(text).resolve()

    _hermes_file_routes(monkeypatch, agent_fs_path=agent_fs_path)
    checked = _check(client, "/workspace/out/report.pdf", "/workspace/out/link.pdf")
    assert [file["path"] for file in checked] == [str(mount.resolve() / "out" / name) for name in ("report.pdf", "link.pdf")]
    assert _delete(client, checked) == ["deleted", "deleted"]
    assert (mount / "real.pdf").read_text() == "keep" and os.listdir(mount / "out") == []


@pytest.mark.parametrize("route, body", [
    ("check", {}), ("check", {"ids": []}), ("check", {"ids": "/a"}), ("check", {"ids": [f"/{n}" for n in range(101)]}),
    ("delete", {"files": [{"id": "/a"}]}), ("delete", {"files": [{"id": "/a", "version": "x; rm"}]}),
    ("delete", {"files": ["/a"]}), ("delete", []),
])
def test_a_bad_delete_is_refused(client, route, body):
    assert client.post(f"{BASE}/artifacts/files/{route}", json=body).status_code == 400


def test_capabilities_list_both_acts():
    assert {"artifact-remove", "artifact-delete"} <= set(api.capabilities.ROUTE_CAPABILITIES)


def test_route_refuses_a_bad_row(client):
    answer = client.post(f"{BASE}/artifacts/pins", json={"item": {"kind": "nope"}})
    assert answer.status_code == 400


def test_a_saved_ssh_profiles_file_is_not_called_gone(tmp_path, monkeypatch):
    # notifier#1362: the file is on the profile's SSH machine, so neither
    # saving nor listing it may answer that it is gone.
    _hermes_file_routes(monkeypatch, backend=object())
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path / "home")
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    remote = "/srv/app/report.pdf"

    saved = client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(remote)}).json()["pin"]
    assert saved["not_kept"] == "remote"
    assert "exists" not in saved and "size" not in saved and "kept_path" not in saved

    listed = client.get(f"{BASE}/artifacts/pins").json()["pins"][0]
    assert "exists" not in listed and "size" not in listed
    assert listed["not_kept"] == "remote"


def test_a_saved_sandbox_files_size_is_read_where_the_host_keeps_it(tmp_path, monkeypatch):
    # notifier#1362: a container path is statted at the host mount it names,
    # so a saved row keeps the real exists/size the Folder's copy reads.
    host = tmp_path / "sandbox"
    (host / "workspace" / "out").mkdir(parents=True)
    (host / "workspace" / "out" / "report.pdf").write_bytes(b"12345")

    def agent_fs_path(path, profile_home=None):
        text = str(path)
        return pathlib.Path(str(host) + text) if text.startswith("/workspace/") else pathlib.Path(text)

    _hermes_file_routes(monkeypatch, agent_fs_path=agent_fs_path)
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path / "home")
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)

    saved = client.post(f"{BASE}/artifacts/pins",
                        json={"item": _file_row("/workspace/out/report.pdf")}).json()["pin"]
    assert saved["exists"] is True and saved["size"] == 5
    assert saved["kept_path"]
    listed = client.get(f"{BASE}/artifacts/pins").json()["pins"][0]
    assert listed["exists"] is True and listed["size"] == 5


def test_capabilities_list_artifact_pins():
    assert "artifact-pins" in api.capabilities.ROUTE_CAPABILITIES


def test_a_hosted_picture_is_saved_by_its_url(tmp_path):
    store = pins.PinStore(tmp_path, clock=Clock())
    row = {**_link_row("https://cdn.example.com/cat.png"), "kind": "image", "name": "cat.png"}
    saved = store.save({"item": row})["pin"]
    assert saved["kind"] == "image" and saved["url"] == "https://cdn.example.com/cat.png"
    assert "kept_path" not in saved and "exists" not in saved
    assert store.remove("https://cdn.example.com/cat.png") == {"removed": True}


def test_a_secret_file_is_saved_without_a_copy(tmp_path):
    secret = tmp_path / ".env"
    secret.write_text("TOKEN=1")
    link = tmp_path / "notes.txt"
    link.symlink_to(secret)
    store = pins.PinStore(tmp_path / "home", clock=Clock(),
                          sensitive=lambda path: path.endswith(".env"))
    assert store.save({"item": _file_row(secret)})["pin"]["not_kept"] == "sensitive"
    assert store.save({"item": _file_row(link)})["pin"]["not_kept"] == "sensitive", "checked where it leads too"
    assert not (tmp_path / "home" / pins.COPY_DIR).exists()


def test_a_save_that_lost_a_race_removes_only_its_own_copy(tmp_path):
    original = tmp_path / "a.txt"
    original.write_text("one")
    store = pins.PinStore(tmp_path / "home", clock=Clock())
    first = store._copy(str(original), str(original))[0]
    second = store._copy(str(original), str(original))[0]
    assert pathlib.Path(first).parent != pathlib.Path(second).parent
    store._remove_copy({"copy": second})
    assert pathlib.Path(first).read_text() == "one"


def test_copies_in_flight_count_against_the_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(pins, "MAX_TOTAL_COPY_BYTES", 15)
    store = pins.PinStore(tmp_path / "home", clock=Clock())
    (tmp_path / "b.txt").write_bytes(b"x" * 10)
    monkeypatch.setitem(pins._reserved, str(store.copies), 10)
    assert store.save({"item": _file_row(tmp_path / "b.txt")})["pin"]["not_kept"] == "no_room"


def test_a_long_name_fits_with_its_extension():
    name = pins._safe_name("é" * 200 + ".pdf")
    assert name.endswith(".pdf")
    assert len(name.encode("utf-8")) <= pins.MAX_COPY_NAME_BYTES
    assert pins._safe_name(".env") == "_.env"


def test_a_copy_a_crash_cut_short_is_swept(tmp_path):
    clock = Clock(now=100_000.0)
    store = pins.PinStore(tmp_path / "home", clock=clock)
    stale = store.copies / "abc-123"
    stale.mkdir(parents=True)
    temporary = stale / ".big.mov.tmp"
    temporary.write_bytes(b"x" * 10)
    os.utime(temporary, (1_000.0, 1_000.0))
    assert store._copies_size() == 0
    assert not stale.exists()


def test_a_finished_copy_named_tmp_is_never_swept(tmp_path):
    original = tmp_path / "render.tmp"
    original.write_bytes(b"x" * 10)
    clock = Clock()
    store = pins.PinStore(tmp_path / "home", clock=clock)
    kept = pathlib.Path(store.save({"item": _file_row(original)})["pin"]["kept_path"])
    os.utime(kept, (1.0, 1.0))
    clock.now = 1_000_000.0
    assert store._copies_size() == 10
    assert kept.exists()


def test_a_running_copys_temporary_counts_by_its_reservation_only(tmp_path):
    store = pins.PinStore(tmp_path / "home", clock=Clock(now=0.0))
    running = store.copies / "abc-123"
    running.mkdir(parents=True)
    (running / ".big.mov.tmp").write_bytes(b"x" * 10)
    assert store._copies_size() == 0
    assert running.exists()


def test_a_stray_temporary_at_the_root_never_sweeps_the_store(tmp_path):
    original = tmp_path / "a.txt"
    original.write_text("one")
    clock = Clock(now=100_000.0)
    store = pins.PinStore(tmp_path / "home", clock=clock)
    kept = pathlib.Path(store.save({"item": _file_row(original)})["pin"]["kept_path"])
    stray = store.copies / ".stray.tmp"
    stray.write_bytes(b"x")
    os.utime(stray, (1_000.0, 1_000.0))
    store._copies_size()
    assert kept.exists()


def test_a_hosted_install_copies_nothing_past_its_folder(client, tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    (root / "in.md").write_text("in")
    (tmp_path / "outside.md").write_text("out")
    (root / "link.md").symlink_to(tmp_path / "outside.md")
    _hermes_file_routes(monkeypatch, locked_root=root)

    def save(path):
        return client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(path)}).json()["pin"]

    assert pathlib.Path(save(root / "in.md")["kept_path"]).read_text() == "in"
    assert save(tmp_path / "outside.md")["not_kept"] == "outside"
    assert save(root / "link.md")["not_kept"] == "outside", "a link inside to a file outside is outside"


def test_an_ssh_profiles_file_is_saved_without_a_copy(client, tmp_path, monkeypatch):
    (tmp_path / "same-name.md").write_text("this host's, not the profile's")
    _hermes_file_routes(monkeypatch, backend=object())
    pin = client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(tmp_path / "same-name.md")}).json()["pin"]
    assert pin["not_kept"] == "remote" and "kept_path" not in pin


def test_without_hermes_routing_nothing_is_copied(client, tmp_path, monkeypatch):
    (tmp_path / "a.md").write_text("x")
    monkeypatch.delitem(sys.modules, "hermes_cli.web_routers.files")
    pin = client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(tmp_path / "a.md")}).json()["pin"]
    assert "kept_path" not in pin


def test_saves_past_both_copy_slots_are_turned_away_and_slots_come_back(client, tmp_path):
    original = tmp_path / "a.md"
    original.write_text("x")
    slots = api.workspace._artifact_pins_slots
    assert slots.acquire(blocking=False) and slots.acquire(blocking=False)
    try:
        assert client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(original)}).status_code == 503
    finally:
        slots.release()
        slots.release()
    assert client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(original)}).status_code == 200
    # Both free again: the save gave its slot back exactly once.
    assert slots.acquire(blocking=False) and slots.acquire(blocking=False)
    slots.release()
    slots.release()
    with pytest.raises(ValueError):
        slots.release()


def test_views_run_on_workers_of_their_own_and_a_fifth_at_once_is_turned_away(client):
    # #1406 review: a view can wait on a profile's SSH machine, so it never holds the shared workers.
    slots = api.workspace._artifact_pins_view_slots
    for _ in range(4):
        assert slots.acquire(blocking=False)
    try:
        answer = client.get(f"{BASE}/artifacts/pins")
        assert answer.status_code == 503 and "reading saved" in answer.json()["detail"]
    finally:
        for _ in range(4):
            slots.release()
    assert client.get(f"{BASE}/artifacts/pins").status_code == 200
    for _ in range(4):
        assert slots.acquire(blocking=False)
    for _ in range(4):
        slots.release()
    with pytest.raises(ValueError):
        slots.release()


def test_a_file_that_grows_while_it_copies_is_not_kept(tmp_path, monkeypatch):
    original = tmp_path / "log.txt"
    original.write_bytes(b"x" * 20)
    real_stat = os.stat

    def stale_stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if str(path) == str(original):
            values = list(info)
            values[6] = 10  # st_size, as it was before it grew
            return os.stat_result(values)
        return info

    monkeypatch.setattr(pins.os, "stat", stale_stat)
    store = pins.PinStore(tmp_path / "home", clock=Clock())
    assert store.save({"item": _file_row(original)})["pin"]["not_kept"] == "changing"
    assert list(store.copies.iterdir()) == []
    assert pins._reserved == {}


def test_a_row_that_fails_to_write_takes_its_copy_with_it(tmp_path, monkeypatch):
    original = tmp_path / "a.txt"
    original.write_text("one")
    store = pins.PinStore(tmp_path / "home", clock=Clock())

    def fail(encoded):
        raise OSError("disk full")

    monkeypatch.setattr(store, "_save", fail)
    with pytest.raises(OSError):
        store.save({"item": _file_row(original)})
    assert list(store.copies.iterdir()) == []


def test_a_path_that_is_not_text_is_refused_before_anything_is_reserved(tmp_path):
    store = pins.PinStore(tmp_path / "home", clock=Clock())
    with pytest.raises(pins.PinError):
        store.save({"item": _file_row(str(tmp_path) + "/bad\udcff.txt")})
    assert pins._reserved == {}


def test_a_docker_profiles_file_is_copied_from_where_the_host_keeps_it(client, tmp_path, monkeypatch):
    host = tmp_path / "sandbox" / "workspace"
    host.mkdir(parents=True)
    (host / "out.csv").write_text("from the sandbox")

    def mapped(path, profile_home=None):
        return pathlib.Path(str(path).replace("/workspace", str(host), 1))

    _hermes_file_routes(monkeypatch, agent_fs_path=mapped)
    pin = client.post(f"{BASE}/artifacts/pins", json={"item": _file_row("/workspace/out.csv")}).json()["pin"]
    assert pathlib.Path(pin["kept_path"]).read_text() == "from the sandbox"


def test_a_mapping_that_fails_saves_without_a_copy(client, tmp_path, monkeypatch):
    (tmp_path / "a.md").write_text("x")

    def broken(path, profile_home=None):
        raise RuntimeError("no sandbox")

    _hermes_file_routes(monkeypatch, agent_fs_path=broken)
    answer = client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(tmp_path / "a.md")})
    assert answer.status_code == 200 and answer.json()["pin"]["not_kept"] == "unreadable"


def test_a_source_gone_before_its_copy_leaves_no_descriptor(tmp_path, monkeypatch):
    source = str(tmp_path / "gone.txt")
    target = tmp_path / "copy.tmp"
    # Other threads can open or close descriptors in the same test worker.
    local_os = types.SimpleNamespace(**vars(os))
    local_os.open = lambda *args, **kwargs: pytest.fail("Opened the copy before its source")
    monkeypatch.setattr(pins, "os", local_os)
    with pytest.raises(FileNotFoundError) as error:
        pins._copy_at_most(source, target, 10)
    assert error.value.filename == source
    assert not target.exists()


def test_a_row_whose_private_mode_fails_leaves_the_store_and_takes_its_copy(tmp_path, monkeypatch):
    # Nothing that can fail runs after the store file is replaced (issue
    # 813): a failure before it leaves the store as it was, the row's
    # copy goes, and the save raises.
    first = tmp_path / "a.txt"
    first.write_text("one")
    second = tmp_path / "b.txt"
    second.write_text("two")
    store = pins.PinStore(tmp_path / "home", clock=Clock())
    kept = pathlib.Path(store.save({"item": _file_row(first)})["pin"]["kept_path"])
    before = store.path.read_bytes()
    real_chmod = pathlib.Path.chmod

    def chmod(self, mode, *args, **kwargs):
        if self.name.startswith(f".{store.path.name}."):
            raise OSError("chmod refused")
        return real_chmod(self, mode, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "chmod", chmod)
    with pytest.raises(OSError):
        store.save({"item": _file_row(second)})
    assert store.path.read_bytes() == before
    assert [path for path in store.copies.rglob("*") if path.is_file()] == [kept]
    assert not list(store.path.parent.glob(f".{store.path.name}.*.tmp"))


def test_a_path_that_cannot_be_resolved_is_outside_not_unreadable(tmp_path, monkeypatch):
    # Only the mapping's failure reads as unreadable (issue 813): a path the
    # boundary check can't resolve can't be shown inside the folder.
    root = tmp_path / "root"
    root.mkdir()
    _hermes_file_routes(monkeypatch, locked_root=root)
    source = api.workspace._pin_source(None)
    assert source(str(root / "in.md")) == (str(root / "in.md"), None)
    real_realpath = os.path.realpath

    def realpath(path, *args, **kwargs):
        if str(path).endswith("odd.md"):
            raise ValueError("can't resolve")
        return real_realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", realpath)
    assert source(str(root / "odd.md")) == (None, "outside")


def test_a_saved_ssh_profiles_original_is_checked_on_its_machine(tmp_path, monkeypatch):
    # notifier issue 1372: the Saved list asks the profile's machine once for every original.
    import subprocess

    class Machine:
        calls = 0
        down = False

        def normalize(self, text):
            return text

        def _execute(self, command, *, stdin_data=None, timeout=None):
            Machine.calls += 1
            if Machine.down:
                raise TimeoutError("no answer")
            done = subprocess.run(["sh", "-c", command], input=stdin_data, capture_output=True, text=True,
                                  timeout=timeout or 30)
            return {"output": done.stdout + done.stderr, "returncode": done.returncode}

    machine = tmp_path / "machine"
    machine.mkdir()
    (machine / "report.pdf").write_bytes(b"12345")
    _hermes_file_routes(monkeypatch, backend=Machine())
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path / "home")
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    for name in ("report.pdf", "gone.pdf"):
        assert client.post(f"{BASE}/artifacts/pins", json={"item": _file_row(str(machine / name))}).status_code == 200
    Machine.calls = 0
    pins = {pin["name"]: pin for pin in client.get(f"{BASE}/artifacts/pins").json()["pins"]}
    assert Machine.calls == 1
    assert pins["report.pdf"]["exists"] is True and pins["report.pdf"]["size"] == 5
    assert pins["gone.pdf"]["exists"] is False
    Machine.down = True
    pins = client.get(f"{BASE}/artifacts/pins").json()["pins"]
    assert all("exists" not in pin and "size" not in pin for pin in pins)
