import base64
import contextlib
import importlib.util
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import time
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["CONDUIT_TESTS_NO_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants

_spec = importlib.util.spec_from_file_location("conduit_workspace_files_test", ROOT / "workspace_files.py")
wf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wf)

_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_workspace", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "project"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "guide.md").write_text("# Guide\nGrouping videos by topic\n")
    (root / "notes.txt").write_text("nothing here\n")
    (root / ".env").write_text("SECRET=1\n")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "dep.js").write_text("grouping videos\n")
    (tmp_path / "outside.txt").write_text("grouping videos\n")
    return root


def ws():
    return wf.LocalWorkspace()


def names(listing):
    return [entry["name"] for entry in listing["entries"]]


# --- Reading -------------------------------------------------------------------


def test_a_listing_has_folders_first_with_sizes_and_dates_and_leaves_secrets_out(tree):
    listing = ws().list_dir(str(tree), str(tree))
    assert names(listing) == ["docs", "notes.txt"]
    notes = listing["entries"][1]
    assert notes["size"] == len("nothing here\n") and notes["mtime"] > 0 and notes["isDirectory"] is False
    assert listing["entries"][0]["size"] is None


def test_a_path_outside_the_root_is_refused(tree):
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().list_dir(str(tree), str(tree.parent))
    assert exc.value.status == 403
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().list_dir(str(tree), str(tree / "docs" / ".." / ".."))
    assert exc.value.status == 403


def test_a_symlink_out_of_the_root_is_refused(tree):
    (tree / "escape").symlink_to(tree.parent)
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().list_dir(str(tree), str(tree / "escape"))
    assert exc.value.status == 403
    with pytest.raises(wf.WorkspaceError):
        ws().move(str(tree), str(tree / "notes.txt"), str(tree / "escape"), "notes.txt")


def test_search_finds_names_and_lines_inside_files(tree):
    found = ws().search(str(tree), "grouping", contents=True)
    assert [m["path"] for m in found["matches"]] == [str(tree / "docs" / "guide.md")]
    line = found["matches"][0]["lines"][0]
    assert line["line"] == 2 and line["text"] == "Grouping videos by topic"
    assert (line["matchStart"], line["matchLength"]) == (0, len("grouping"))
    by_name = ws().search(str(tree), "GUIDE", contents=False)
    assert [entry["name"] for entry in by_name["names"]] == ["guide.md"] and by_name["matches"] == []


def test_search_never_reads_secrets_or_skipped_folders(tree):
    found = ws().search(str(tree), "secret", contents=True)
    assert found["matches"] == [] and found["names"] == []
    assert ws().search(str(tree), "dep", contents=False)["names"] == []


def test_a_long_line_is_trimmed_around_its_match(tree):
    (tree / "long.txt").write_text("x" * 500 + "needle" + "y" * 500 + "\n")
    line = ws().search(str(tree), "needle", contents=True)["matches"][0]["lines"][0]
    assert len(line["text"]) <= wf.SNIPPET_CHARS + 2
    assert line["text"][line["matchStart"]:line["matchStart"] + 6] == "needle"


def test_a_search_out_of_time_says_so(tree):
    ticks = iter(range(0, 10_000, 5))
    workspace = wf.LocalWorkspace(clock=lambda: next(ticks))
    assert workspace.search(str(tree), "grouping", contents=True)["truncated"] is True


@pytest.fixture
def crowded(tmp_path):
    """A file one folder down, beside folders that each hold more, deeper."""
    (tmp_path / "near").mkdir()
    (tmp_path / "near" / "note.txt").write_text("needle\n")
    # On both sides of it by name, so either listing order meets a big one first.
    for name in ("a-big", "z-big"):
        deep = tmp_path / name / "one" / "two"
        deep.mkdir(parents=True)
        for number in range(10):
            (deep / f"{number}.txt").write_text("hay\n")
    return tmp_path


@pytest.fixture(params=[False, True], ids=["listed", "listed-backwards"])
def listing_order(request, monkeypatch):
    """Folders listed in either order: a disk promises none."""
    scandir = os.scandir

    @contextlib.contextmanager
    def ordered(path):
        with scandir(path) as scan:
            yield iter(sorted(scan, key=lambda item: item.name, reverse=request.param))

    monkeypatch.setattr(wf.os, "scandir", ordered)


def test_a_search_out_of_files_has_looked_near_the_root_first(crowded, listing_order, monkeypatch):
    monkeypatch.setattr(wf, "SEARCH_MAX_FILES", 5)
    found = ws().search(str(crowded), "needle", contents=True)
    assert [match["name"] for match in found["matches"]] == ["note.txt"] and found["truncated"] is True


def test_a_search_out_of_time_has_looked_near_the_root_first(crowded, listing_order):
    # A slow disk: each entry looked at takes a second of the eight.
    ticks = iter(range(10_000))
    found = wf.LocalWorkspace(clock=lambda: next(ticks)).search(str(crowded), "needle", contents=True)
    assert [match["name"] for match in found["matches"]] == ["note.txt"] and found["truncated"] is True


def test_recent_out_of_files_has_looked_near_the_root_first(crowded, listing_order, monkeypatch):
    monkeypatch.setattr(wf, "SEARCH_MAX_FILES", 5)
    recent = ws().recent(str(crowded))
    assert "note.txt" in [entry["name"] for entry in recent["entries"]] and recent["truncated"] is True


def test_a_search_with_room_still_reaches_every_level(crowded, listing_order):
    found = ws().search(str(crowded), "hay", contents=True)
    assert len(found["matches"]) == 20 and found["truncated"] is False


def test_recent_files_come_newest_first(tree):
    os.utime(tree / "notes.txt", (1_000, 1_000))
    os.utime(tree / "docs" / "guide.md", (2_000, 2_000))
    recent = ws().recent(str(tree))["entries"]
    assert [entry["name"] for entry in recent] == ["guide.md", "notes.txt"]


# --- Changing ------------------------------------------------------------------


def test_new_folders_and_files_never_replace_anything(tree):
    ws().mkdir(str(tree), str(tree), "drafts")
    assert (tree / "drafts").is_dir()
    entry = ws().new_file(str(tree), str(tree / "drafts"), "todo.md", "- one\n")["entry"]
    assert entry["path"] == str(tree / "drafts" / "todo.md") and (tree / "drafts" / "todo.md").read_text() == "- one\n"
    for call in (lambda: ws().mkdir(str(tree), str(tree), "drafts"),
                 lambda: ws().new_file(str(tree), str(tree / "drafts"), "todo.md")):
        with pytest.raises(wf.WorkspaceError) as exc:
            call()
        assert exc.value.status == 409


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "../x", "a\\b", "x" * 300])
def test_a_name_is_one_path_component(tree, name):
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().mkdir(str(tree), str(tree), name)
    assert exc.value.status == 400


def test_secrets_cant_be_created_or_touched(tree):
    with pytest.raises(wf.WorkspaceError):
        ws().new_file(str(tree), str(tree), ".env.local")
    with pytest.raises(wf.WorkspaceError):
        ws().delete(str(tree), str(tree / ".env"))
    with pytest.raises(wf.WorkspaceError):
        ws().move(str(tree), str(tree / "notes.txt"), str(tree), ".env")
    assert (tree / ".env").exists() and (tree / "notes.txt").exists()


def test_a_save_refuses_a_file_changed_since_it_was_read(tree):
    target = tree / "notes.txt"
    read_at = target.stat().st_mtime
    entry = ws().save(str(tree), str(target), "edited\n", read_at)["entry"]
    assert target.read_text() == "edited\n"
    os.utime(target, (read_at + 50, read_at + 50))
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().save(str(tree), str(target), "lost\n", entry["mtime"])
    assert exc.value.status == 409 and target.read_text() == "edited\n"


def test_a_save_keeps_the_files_mode(tree):
    target = tree / "run.sh"
    target.write_text("echo hi\n")
    target.chmod(0o755)
    ws().save(str(tree), str(target), "echo bye\n", None)
    assert target.stat().st_mode & 0o777 == 0o755
    assert sorted(os.listdir(tree)) == sorted([".env", "docs", "node_modules", "notes.txt", "run.sh"])


def test_rename_and_move_refuse_to_replace_unless_asked(tree):
    ws().move(str(tree), str(tree / "notes.txt"), str(tree), "renamed.txt")
    assert (tree / "renamed.txt").exists() and not (tree / "notes.txt").exists()
    ws().move(str(tree), str(tree / "renamed.txt"), str(tree / "docs"), "renamed.txt")
    assert (tree / "docs" / "renamed.txt").exists()
    (tree / "other.txt").write_text("other\n")
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().move(str(tree), str(tree / "other.txt"), str(tree / "docs"), "renamed.txt")
    assert exc.value.status == 409 and (tree / "other.txt").exists()
    ws().move(str(tree), str(tree / "other.txt"), str(tree / "docs"), "renamed.txt", overwrite=True)
    assert (tree / "docs" / "renamed.txt").read_text() == "other\n"


def test_a_folder_cant_move_inside_itself_and_the_root_cant_move(tree):
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().move(str(tree), str(tree / "docs"), str(tree / "docs"), "docs")
    assert exc.value.status == 400
    with pytest.raises(wf.WorkspaceError):
        ws().move(str(tree), str(tree), str(tree / "docs"), "moved")


def test_duplicates_take_the_next_free_copy_name(tree):
    first = ws().duplicate(str(tree), str(tree / "docs" / "guide.md"))["entry"]
    second = ws().duplicate(str(tree), str(tree / "docs" / "guide.md"))["entry"]
    assert (first["name"], second["name"]) == ("guide copy.md", "guide copy 2.md")
    folder = ws().duplicate(str(tree), str(tree / "docs"))["entry"]
    assert folder["name"] == "docs copy" and (tree / "docs copy" / "guide.md").exists()


def test_a_copy_pasted_in_another_folder_keeps_its_name_when_free(tree):
    (tree / "out").mkdir()
    first = ws().duplicate(str(tree), str(tree / "docs" / "guide.md"), str(tree / "out"))["entry"]
    second = ws().duplicate(str(tree), str(tree / "docs" / "guide.md"), str(tree / "out"))["entry"]
    assert (first["name"], second["name"]) == ("guide.md", "guide copy.md")
    (tree / "docs" / ".env").write_text("SECRET=1\n")
    folder = ws().duplicate(str(tree), str(tree / "docs"), str(tree / "out"))["entry"]
    assert folder["path"] == str((tree / "out" / "docs").resolve())
    assert sorted(os.listdir(tree / "out" / "docs")) == ["guide.md"], "secrets stay out of a pasted copy"
    (tree / "alias").symlink_to(tree / "docs")
    for target, status in ((tree / "docs", 400), (tree / "alias", 400), (tree / "notes.txt", 400), (tree / "gone", 404)):
        with pytest.raises(wf.WorkspaceError) as exc:
            ws().duplicate(str(tree), str(tree / "docs"), str(target))
        assert exc.value.status == status, target
    (tree / "elsewhere").mkdir()
    (tree / "docs" / "out-link").symlink_to(tree / "elsewhere")
    landed = ws().duplicate(str(tree), str(tree / "docs"), str(tree / "docs" / "out-link"))["entry"]
    assert landed["name"] == "docs" and (tree / "elsewhere" / "docs" / "guide.md").exists(), \
        "a link in the folder to somewhere else is somewhere else"


def test_ssh_pastes_a_copy_in_another_folder(tree):
    remote = ssh(tree)
    root = str(tree.resolve())
    (tree / "out").mkdir()
    copy = remote.duplicate(root, str(tree / "docs"), str(tree / "out"))["entry"]
    assert copy["name"] == "docs" and (tree / "out" / "docs" / "guide.md").exists()
    again = remote.duplicate(root, str(tree / "notes.txt"), str(tree / "out"))["entry"]
    assert again["name"] == "notes.txt"
    assert remote.duplicate(root, str(tree / "notes.txt"), str(tree / "out"))["entry"]["name"] == "notes copy.txt"
    (tree / "alias").symlink_to(tree / "docs")
    with pytest.raises(wf.WorkspaceError) as exc:
        remote.duplicate(root, str(tree / "docs"), str(tree / "alias"))
    assert exc.value.status == 400 and not (tree / "docs" / "docs").exists(), "a link to itself is itself"
    for target, status in ((tree / "docs" , 400), (tree / "gone", 404), (tree / "notes.txt", 400)):
        with pytest.raises(wf.WorkspaceError) as exc:
            remote.duplicate(root, str(tree / "docs"), str(target))
        assert exc.value.status == status, target
    (tree / "elsewhere").mkdir()
    (tree / "docs" / "out-link").symlink_to(tree / "elsewhere")
    landed = remote.duplicate(root, str(tree / "docs"), str(tree / "docs" / "out-link"))["entry"]
    assert landed["name"] == "docs" and (tree / "elsewhere" / "docs" / "guide.md").exists(), \
        "a link in the folder to somewhere else is somewhere else"


def test_delete_removes_files_and_folders_but_never_the_root(tree):
    ws().delete(str(tree), str(tree / "docs"))
    assert not (tree / "docs").exists()
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().delete(str(tree), str(tree))
    assert exc.value.status == 400 and tree.exists()


def test_deleting_a_link_leaves_what_it_points_to(tree):
    (tree / "link").symlink_to(tree / "docs")
    ws().delete(str(tree), str(tree / "link"))
    assert not (tree / "link").exists() and (tree / "docs" / "guide.md").exists()


def test_uploads_land_whole_and_ask_before_replacing(tree):
    ws().upload(str(tree), str(tree / "docs"), "photo.bin", b"\x00\x01")
    assert (tree / "docs" / "photo.bin").read_bytes() == b"\x00\x01"
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().upload(str(tree), str(tree / "docs"), "photo.bin", b"new")
    assert exc.value.status == 409
    ws().upload(str(tree), str(tree / "docs"), "photo.bin", b"new", overwrite=True)
    assert (tree / "docs" / "photo.bin").read_bytes() == b"new"
    assert [n for n in os.listdir(tree / "docs") if "conduit" in n] == []


def test_a_resolver_maps_agent_paths_to_this_host(tree):
    mapped = wf.LocalWorkspace(resolve=lambda raw: raw.replace("/workspace", str(tree), 1))
    assert names(mapped.list_dir("/workspace", "/workspace/docs")) == ["guide.md"]


def test_saves_and_uploads_never_write_through_a_planted_link(tree):
    local = wf.LocalWorkspace()
    root = str(tree.resolve())
    victim = tree.parent / "victim.txt"
    victim.write_text("keep\n")
    for pid in (os.getpid(),):
        (tree / f".notes.txt.conduit-{pid}").symlink_to(victim)
    local.save(root, str(tree / "notes.txt"), "new\n", None)
    local.upload(root, root, "u.txt", b"up")
    assert victim.read_text() == "keep\n" and (tree / "notes.txt").read_text() == "new\n"
    assert not [name for name in os.listdir(tree) if name.startswith(".conduit-")]
    assert (tree / "u.txt").stat().st_mode & 0o777 == 0o666 & ~_umask()


def _umask():
    mask = os.umask(0)
    os.umask(mask)
    return mask


def test_a_name_search_cut_short_says_so(tree, monkeypatch):
    monkeypatch.setattr(wf, "SEARCH_MAX_RESULTS", 2)
    for number in range(4):
        (tree / f"match{number}.log").write_text("")
    found = wf.LocalWorkspace().search(str(tree), "match", contents=False)
    assert len(found["names"]) == 2 and found["truncated"] is True


def test_a_locked_install_keeps_roots_inside_its_folder(tree):
    local = wf.LocalWorkspace(boundary=str(tree / "docs"))
    with pytest.raises(wf.WorkspaceError) as exc:
        local.list_dir(str(tree), str(tree))
    assert exc.value.status == 403
    assert names(local.list_dir(str(tree / "docs"), str(tree / "docs"))) == ["guide.md"]


def test_a_very_long_path_is_refused(tree):
    with pytest.raises(wf.WorkspaceError) as exc:
        wf.LocalWorkspace().list_dir("/" + "a" * 5000, "/")
    assert exc.value.status == 400


# --- SSH -----------------------------------------------------------------------


class _LocalShell:
    """Hermes' SSH adapter, its commands run by this machine's sh."""

    def __init__(self, cwd):
        self.cwd = str(cwd)

    def normalize(self, path):
        import posixpath
        raw = str(path).strip()
        if not raw.startswith("/"):
            raw = posixpath.join(self.cwd, raw)
        return posixpath.normpath(raw)

    def _execute(self, command, *, stdin_data=None, timeout=None):
        done = subprocess.run(["sh", "-c", command], input=stdin_data, capture_output=True, text=True,
                              cwd=self.cwd, timeout=timeout or 30)
        return {"output": done.stdout + done.stderr, "returncode": done.returncode}


def ssh(tree):
    return wf.SshWorkspace(_LocalShell(tree))


def test_ssh_lists_searches_and_changes_files_the_same_way(tree):
    remote = ssh(tree)
    root = str(tree.resolve())
    listing = remote.list_dir(root, root)
    assert names(listing) == ["docs", "notes.txt"] and listing["entries"][1]["size"] == len("nothing here\n")
    found = remote.search(root, "grouping", contents=True)
    assert [m["path"] for m in found["matches"]] == [str(tree / "docs" / "guide.md")]
    assert found["matches"][0]["lines"][0]["line"] == 2
    assert [entry["name"] for entry in remote.search(root, "guide", contents=False)["names"]] == ["guide.md"]
    remote.mkdir(root, root, "drafts")
    remote.new_file(root, str(tree / "drafts"), "a b.md", "hello\n")
    assert (tree / "drafts" / "a b.md").read_text() == "hello\n"
    with pytest.raises(wf.WorkspaceError) as exc:
        remote.new_file(root, str(tree / "drafts"), "a b.md", "again\n")
    assert exc.value.status == 409
    remote.move(root, str(tree / "drafts" / "a b.md"), root, "moved.md")
    assert (tree / "moved.md").exists()
    assert remote.duplicate(root, str(tree / "moved.md"))["entry"]["name"] == "moved copy.md"
    remote.upload(root, root, "data.bin", b"\x00\xff")
    assert (tree / "data.bin").read_bytes() == b"\x00\xff"
    remote.upload(root, root, "empty.bin", b"")
    assert (tree / "empty.bin").read_bytes() == b""
    remote.delete(root, str(tree / "drafts"))
    assert not (tree / "drafts").exists()


class _PrivateNormalizeShell:
    """Hermes' SSH adapter before 9d4724c (2026-11-11): normalize was _normalize."""

    def __init__(self, cwd):
        self._shell = _LocalShell(cwd)
        self._normalize = self._shell.normalize
        self._execute = self._shell._execute


def test_ssh_reads_paths_through_the_adapters_normalize_old_or_new(tree):
    # Hermes renamed SshWorkspaceFs._normalize to normalize; the Folder tab
    # failed with "'SshWorkspaceFs' object has no attribute '_normalize'".
    root = str(tree.resolve())
    for shell in (_LocalShell(tree), _PrivateNormalizeShell(tree)):
        listing = wf.SshWorkspace(shell).list_dir(root, root)
        assert names(listing) == ["docs", "notes.txt"]
    assert not hasattr(_LocalShell(tree), "_normalize")


def test_an_adapter_without_normalize_is_a_refused_path_not_a_crash(tree):
    class _NoNormalize:
        _execute = _LocalShell(tree)._execute

    with pytest.raises(wf.WorkspaceError) as exc:
        wf.SshWorkspace(_NoNormalize()).list_dir(str(tree), str(tree))
    assert exc.value.status == 400


def test_ssh_refuses_paths_outside_and_stale_saves(tree):
    remote = ssh(tree)
    root = str(tree.resolve())
    with pytest.raises(wf.WorkspaceError) as exc:
        remote.list_dir(root, str(tree.parent))
    assert exc.value.status == 403
    (tree / "escape").symlink_to(tree.parent)
    with pytest.raises(wf.WorkspaceError):
        remote.mkdir(root, str(tree / "escape"), "x")
    assert not (tree.parent / "x").exists()
    target = tree / "notes.txt"
    os.utime(target, (5_000, 5_000))
    with pytest.raises(wf.WorkspaceError) as exc:
        remote.save(root, str(target), "lost\n", 4_000)
    assert exc.value.status == 409 and target.read_text() == "nothing here\n"
    remote.save(root, str(target), "kept\n", 5_000)
    assert target.read_text() == "kept\n"
    with pytest.raises(wf.WorkspaceError):
        remote.delete(root, root)


def test_ssh_refuses_links_that_lead_out_of_the_root(tree):
    remote = ssh(tree)
    root = str(tree.resolve())
    (tree / "escape").symlink_to(tree.parent)
    (tree / "leak.txt").symlink_to(tree.parent / "outside.txt")
    for call in (lambda: remote.list_dir(root, str(tree / "escape")),
                 lambda: remote.duplicate(root, str(tree / "escape")),
                 lambda: remote.duplicate(root, str(tree / "leak.txt")),
                 lambda: remote.save(root, str(tree / "leak.txt"), "x", None)):
        with pytest.raises(wf.WorkspaceError) as exc:
            call()
        assert exc.value.status == 403
    assert (tree.parent / "outside.txt").read_text() == "grouping videos\n"
    assert not any(name.startswith("escape copy") or name.startswith("leak copy") for name in os.listdir(tree))


def test_ssh_duplicate_leaves_secrets_out_and_keeps_modes(tree):
    remote = ssh(tree)
    root = str(tree.resolve())
    (tree / "docs" / ".env").write_text("SECRET=1\n")
    copy = remote.duplicate(root, str(tree / "docs"))["entry"]["path"]
    assert sorted(os.listdir(copy)) == ["guide.md"]
    script = tree / "run.sh"
    script.write_text("echo hi\n")
    script.chmod(0o755)
    remote.save(root, str(script), "echo bye\n", None)
    assert script.stat().st_mode & 0o777 == 0o755
    assert not [name for name in os.listdir(tree) if name.startswith(".conduit-")]


def test_ssh_says_a_missing_folder_or_file_is_missing(tree):
    remote = ssh(tree)
    root = str(tree.resolve())
    for call in (lambda: remote.mkdir(root, str(tree / "gone"), "x"),
                 lambda: remote.upload(root, str(tree / "gone"), "x", b"1"),
                 lambda: remote.save(root, str(tree / "gone.txt"), "x", 5_000)):
        with pytest.raises(wf.WorkspaceError) as exc:
            call()
        assert exc.value.status == 404


def test_ssh_search_reads_colons_in_paths(tree):
    (tree / "a:1:b.txt").write_text("needle\n")
    found = ssh(tree).search(str(tree.resolve()), "needle", contents=True)
    assert [m["name"] for m in found["matches"]] == ["a:1:b.txt"]


def test_listings_show_a_link_out_of_the_root_as_the_link_itself(tree):
    (tree / "big").mkdir()
    (tree.parent / "secret_dir").mkdir()
    (tree / "away").symlink_to(tree.parent / "secret_dir")
    (tree / "leak.txt").symlink_to(tree.parent / "outside.txt")
    (tree / "near").symlink_to(tree / "docs")
    root = str(tree.resolve())
    for listing in (ws().list_dir(root, root), ssh(tree).list_dir(root, root)):
        rows = {entry["name"]: entry for entry in listing["entries"]}
        assert rows["away"]["isDirectory"] is False
        assert rows["leak.txt"]["size"] != len("grouping videos\n")
        assert rows["near"]["isDirectory"] is True


def test_moving_a_folder_onto_a_file_or_back_is_a_conflict(tree):
    (tree / "folder").mkdir()
    for workspace in (ws(), ssh(tree)):
        root = str(tree.resolve())
        with pytest.raises(wf.WorkspaceError) as exc:
            workspace.move(root, str(tree / "folder"), root, "notes.txt", overwrite=True)
        assert exc.value.status == 409
        with pytest.raises(wf.WorkspaceError) as exc:
            workspace.move(root, str(tree / "notes.txt"), root, "folder", overwrite=True)
        assert exc.value.status == 409
    assert (tree / "notes.txt").read_text() == "nothing here\n" and (tree / "folder").is_dir()


def test_ssh_save_onto_a_folder_says_only_files_are_edited(tree):
    with pytest.raises(wf.WorkspaceError) as exc:
        ssh(tree).save(str(tree.resolve()), str(tree / "docs"), "x", None)
    assert exc.value.status == 400


def test_ssh_never_reads_or_copies_secrets_in_any_case(tree):
    remote = ssh(tree)
    root = str(tree.resolve())
    (tree / "docs" / ".ENV").write_text("grouping SECRET\n")
    (tree / "docs" / ".Env.local").write_text("grouping SECRET\n")
    (tree / "docs" / ".SSH").mkdir()
    (tree / "docs" / ".SSH" / "key").write_text("grouping SECRET\n")
    found = remote.search(root, "secret", contents=True)
    assert found["matches"] == []
    copy = remote.duplicate(root, str(tree / "docs"))["entry"]["path"]
    assert sorted(os.listdir(copy)) == ["guide.md"]


def test_a_link_to_a_secret_under_an_innocent_name_stays_out(tree):
    (tree / "innocent.txt").symlink_to(tree / ".env")
    (tree / ".ssh").mkdir()
    (tree / "keys").symlink_to(tree / ".ssh")
    root = str(tree.resolve())
    for listing in (ws().list_dir(root, root), ssh(tree).list_dir(root, root)):
        assert "innocent.txt" not in names(listing) and "keys" not in names(listing)


def test_a_secret_is_refused_whether_or_not_it_is_there(tree):
    for path in (tree / ".env", tree / ".envrc"):
        with pytest.raises(wf.WorkspaceError) as exc:
            ws().list_dir(str(tree), str(path))
        assert exc.value.status == 403


def test_a_file_link_is_duplicated_as_a_link(tree):
    (tree / "link.txt").symlink_to(tree / "notes.txt")
    copy = ws().duplicate(str(tree), str(tree / "link.txt"))["entry"]["path"]
    assert os.path.islink(copy)


class _BsdShell(_LocalShell):
    """A remote without realpath or readlink -f, as an older macOS."""

    def _execute(self, command, *, stdin_data=None, timeout=None):
        shim = ('realpath() { return 1; }\n'
                'readlink() { [ "$1" = -f ] && return 1; command readlink "$@"; }\n')
        return super()._execute(shim + command, stdin_data=stdin_data, timeout=timeout)


def test_ssh_follows_links_without_realpath(tree):
    remote = wf.SshWorkspace(_BsdShell(tree))
    root = str(tree.resolve())
    (tree / "docs" / "near.md").symlink_to("../notes.txt")
    (tree / "leak.txt").symlink_to(tree.parent / "outside.txt")
    remote.save(root, str(tree / "docs" / "near.md"), "through\n", None)
    assert (tree / "notes.txt").read_text() == "through\n" and (tree / "docs" / "near.md").is_symlink()
    with pytest.raises(wf.WorkspaceError) as exc:
        remote.save(root, str(tree / "leak.txt"), "x", None)
    assert exc.value.status == 403


def test_ssh_refuses_a_link_to_a_secret_inside_the_root(tree):
    remote = ssh(tree)
    root = str(tree.resolve())
    (tree / "innocent.txt").symlink_to(tree / ".env")
    (tree / ".ssh").mkdir()
    (tree / "keys").symlink_to(tree / ".ssh")
    for call in (lambda: remote.save(root, str(tree / "innocent.txt"), "x", None),
                 lambda: remote.mkdir(root, str(tree / "keys"), "x"),
                 lambda: remote.new_file(root, str(tree / "keys"), "authorized_keys", "x")):
        with pytest.raises(wf.WorkspaceError) as exc:
            call()
        assert exc.value.status == 403
    assert (tree / ".env").read_text() == "SECRET=1\n" and os.listdir(tree / ".ssh") == []


def test_ssh_new_files_never_replace_one_that_appears_meanwhile(tree):
    remote = ssh(tree)
    root = str(tree.resolve())
    remote._write(root, str(tree / "fresh.txt"), b"one", create=True)
    assert (tree / "fresh.txt").read_text() == "one"
    original = remote._run

    def racing(script, **kwargs):
        if "mv -n" in script:
            (tree / "raced.txt").write_text("theirs")
        return original(script, **kwargs)

    remote._run = racing
    with pytest.raises(wf.WorkspaceError) as exc:
        remote._write(root, str(tree / "raced.txt"), b"mine", create=True)
    assert exc.value.status == 409 and (tree / "raced.txt").read_text() == "theirs"
    assert not [name for name in os.listdir(tree) if name.startswith(".conduit-")]


def test_ssh_stops_listing_a_huge_folder_at_the_cap(tree, monkeypatch):
    monkeypatch.setattr(wf, "MAX_ENTRIES", 3)
    for index in range(10):
        (tree / f"f{index}.txt").write_text("x")
    root = str(tree.resolve())
    listing = ssh(tree).list_dir(root, root)
    assert len(listing["entries"]) == 3 and listing["truncated"] is True


def test_search_never_reads_through_a_link(tree):
    (tree / "docs" / "swapped.md").symlink_to(tree.parent / "outside.txt")
    assert wf._search_file(str(tree / "docs" / "swapped.md"), "grouping") == []


# The limit counts whole seconds, so a walk gets up to one less than it says: with
# 1, the second could turn before the first folder is read.
SHORT_WALK_S = 2


class _Tools(_LocalShell):
    """A remote where some commands are the test's own scripts, ahead of the real ones."""

    def __init__(self, cwd, bin_dir, **tools):
        super().__init__(cwd)
        self.log = bin_dir / "log"
        self.log.write_text("")
        self.bin = bin_dir
        for name, script in tools.items():
            real = shutil.which(name)
            (bin_dir / name).write_text(f"#!/bin/sh\nlog={shlex.quote(str(self.log))}; real={shlex.quote(real)}\n{script}\n")
            (bin_dir / name).chmod(0o755)

    def _execute(self, command, *, stdin_data=None, timeout=None):
        return super()._execute(f"PATH={shlex.quote(str(self.bin))}:$PATH\n{command}", stdin_data=stdin_data, timeout=timeout)


@pytest.fixture
def tools(tmp_path_factory):
    folder = tmp_path_factory.mktemp("bin")
    return lambda tree, **scripts: _Tools(tree, folder, **scripts)


def _names(rows):
    return sorted(row["name"] for row in rows)


def test_ssh_recent_reads_thousands_of_files_with_a_few_commands(tmp_path, tools):
    # A command for each file took longer than Hermes waits, so a large folder had no Recently Changed at all.
    for index in range(3000):
        (tmp_path / f"{index}.txt").write_text("x")
    os.utime(tmp_path / "7.txt", (4_000_000_000, 4_000_000_000))
    shell = tools(tmp_path, stat='echo x >> "$log"; exec "$real" "$@"')
    recent = wf.SshWorkspace(shell).recent(str(tmp_path.resolve()))
    assert recent["entries"][0]["name"] == "7.txt" and recent["entries"][0]["mtime"] == 4_000_000_000
    assert len(recent["entries"]) == wf.RECENT_LIMIT and recent["truncated"] is False
    assert len(shell.log.read_text().split()) < 100


def test_ssh_recent_out_of_files_has_looked_near_the_root_first(crowded, monkeypatch):
    monkeypatch.setattr(wf, "SEARCH_MAX_FILES", 5)
    recent = ssh(crowded).recent(str(crowded.resolve()))
    assert "note.txt" in _names(recent["entries"]) and recent["truncated"] is True
    # The one past the cap says that there's more; it isn't listed, newest or not.
    monkeypatch.setattr(wf, "SEARCH_MAX_FILES", 1)
    assert _names(ssh(crowded).recent(str(crowded.resolve()))["entries"]) == ["note.txt"]
    monkeypatch.setattr(wf, "SEARCH_MAX_FILES", 21)  # every file there is
    recent = ssh(crowded).recent(str(crowded.resolve()))
    assert len(recent["entries"]) == 21 and recent["truncated"] is False


def test_ssh_search_past_the_cap_keeps_the_names_nearest_the_root(crowded, monkeypatch):
    monkeypatch.setattr(wf, "SEARCH_MAX_RESULTS", 1)
    found = ssh(crowded).search(str(crowded.resolve()), ".txt", contents=False)
    assert _names(found["names"]) == ["note.txt"] and found["truncated"] is True


@pytest.mark.parametrize("needle, near", [("needle", ["note.txt"]), ("nowhere", [])])
def test_ssh_search_out_of_time_sends_what_it_has_and_says_so(crowded, tools, monkeypatch, needle, near):
    # The files deeper down take longer than the walk has.
    monkeypatch.setattr(wf, "SSH_WALK_TIME_S", SHORT_WALK_S)
    shell = tools(crowded, grep='case "$*" in */two/*) exec sleep 30;; esac; exec "$real" "$@"')
    started = time.monotonic()
    found = wf.SshWorkspace(shell).search(str(crowded.resolve()), needle, contents=True)
    assert _names(found["matches"]) == near and found["truncated"] is True
    assert time.monotonic() - started < 10


def test_ssh_search_reads_a_huge_file_after_the_ones_beside_it(tmp_path, tools, monkeypatch):
    monkeypatch.setattr(wf, "SSH_WALK_TIME_S", SHORT_WALK_S)
    monkeypatch.setattr(wf, "SEARCH_MAX_FILE_BYTES", 1024)
    for index in range(10):
        (tmp_path / f"{index}.txt").write_text("needle\n")
    (tmp_path / "huge.log").write_text("needle\n" * 1000)
    root = str(tmp_path.resolve())
    slow = tools(tmp_path, grep='case "$*" in *huge.log*) exec sleep 30;; esac; exec "$real" "$@"')
    found = wf.SshWorkspace(slow).search(root, "needle", contents=True)
    assert len(found["matches"]) == 10 and found["truncated"] is True
    found = ssh(tmp_path).search(root, "needle", contents=True)
    assert len(found["matches"]) == 11 and found["truncated"] is False


def test_ssh_name_search_and_recent_out_of_time_say_so(crowded, tools, monkeypatch):
    monkeypatch.setattr(wf, "SSH_WALK_TIME_S", SHORT_WALK_S)
    remote = wf.SshWorkspace(tools(crowded, find='case "$*" in */one/two*) exec sleep 30;; esac; exec "$real" "$@"'))
    root = str(crowded.resolve())
    found = remote.search(root, "note", contents=False)
    assert _names(found["names"]) == ["note.txt"] and found["truncated"] is True
    nothing = remote.search(root, "nowhere", contents=False)
    assert nothing["names"] == [] and nothing["truncated"] is True
    recent = remote.recent(root)
    assert _names(recent["entries"]) == ["note.txt"] and recent["truncated"] is True


@pytest.mark.parametrize("command", ["stat", "readlink"])
def test_ssh_name_search_leaves_out_only_the_name_whose_file_hangs(tmp_path, tools, monkeypatch, command):
    monkeypatch.setattr(wf, "SSH_ROW_TIME_S", 2)
    for name in ("hit1.txt", "hit2.txt", "hit3.txt"):
        (tmp_path / name).write_text("x")
    if command == "readlink":
        (tmp_path / "hit2.txt").unlink()
        (tmp_path / "hit2.txt").symlink_to("hit1.txt")
    hangs = 'case "$*" in */hit2.txt*) exec sleep 30;; esac; exec "$real" "$@"'
    shell = tools(tmp_path, **{command: hangs}, **({"realpath": "exit 1"} if command == "readlink" else {}))
    started = time.monotonic()
    found = wf.SshWorkspace(shell).search(str(tmp_path.resolve()), "hit", contents=False)
    assert _names(found["names"]) == ["hit1.txt", "hit3.txt"] and found["truncated"] is True
    assert time.monotonic() - started < 10


def test_ssh_recent_keeps_what_it_read_before_a_file_that_hangs(tmp_path, tools, monkeypatch):
    monkeypatch.setattr(wf, "SSH_WALK_TIME_S", SHORT_WALK_S)
    for name in ("1.txt", "2.txt", "3.txt", "slow.txt"):
        (tmp_path / name).write_text("x")
    # As GNU's stat does: what it read waits for the end, unless stdbuf asked for each line as it comes.
    shell = tools(tmp_path, stat='case "$*" in */slow.txt*) ;; *) exec "$real" "$@";; esac\n'
                  'shift 3; read=\nfor f; do case $f in */slow.txt) continue;; esac\n'
                  'l=$("$real" -c "%Y %s %n//" -- "$f"); if [ "${_STDBUF_O:-}" = L ]; then echo "$l"; else read="$read$l"; fi; done\n'
                  'exec sleep 30')
    recent = wf.SshWorkspace(shell).recent(str(tmp_path.resolve()))
    assert _names(recent["entries"]) == ["1.txt", "2.txt", "3.txt"] and recent["truncated"] is True


def test_ssh_links_to_secrets_never_fill_a_search_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(wf, "SEARCH_MAX_RESULTS", 3)
    (tmp_path / "Keys" / ".SSH").mkdir(parents=True)
    (tmp_path / "Keys" / ".SSH" / "work").write_text("x")
    (tmp_path / ".Env.Local").write_text("x")
    for index in range(10):
        (tmp_path / f"hit{index}").symlink_to(("Keys/.SSH/work", ".Env.Local", "Keys/.SSH")[index % 3])
    (tmp_path / "deeper").mkdir()
    (tmp_path / "deeper" / "hit.txt").write_text("x")
    found = ssh(tmp_path).search(str(tmp_path.resolve()), "hit", contents=False)
    assert _names(found["names"]) == ["hit.txt"] and found["truncated"] is False


def test_ssh_content_search_reads_nothing_past_its_limit(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("hay\n")
    root = str(tmp_path.resolve())
    line = f"{root}/a.txt\0" + "1:hay"
    # All of the match but its last letter is within the limit.
    monkeypatch.setattr(wf, "SEARCH_MAX_OUTPUT_BYTES", len(line) - 1)
    found = ssh(tmp_path).search(root, "hay", contents=True)
    assert found["matches"] == [] and found["truncated"] is True
    monkeypatch.setattr(wf, "SEARCH_MAX_OUTPUT_BYTES", len(line))
    found = ssh(tmp_path).search(root, "hay", contents=True)
    assert _names(found["matches"]) == ["a.txt"] and found["truncated"] is True


def test_ssh_links_to_a_secret_folder_itself_never_fill_a_search_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(wf, "SEARCH_MAX_RESULTS", 3)
    (tmp_path / "Keys" / ".SSH").mkdir(parents=True)
    for index in range(10):
        (tmp_path / f"hit{index}").symlink_to("Keys/.SSH")
    (tmp_path / "deeper").mkdir()
    (tmp_path / "deeper" / "hit.txt").write_text("x")
    found = ssh(tmp_path).search(str(tmp_path.resolve()), "hit", contents=False)
    assert _names(found["names"]) == ["hit.txt"] and found["truncated"] is False


def test_ssh_name_search_lists_a_link_into_a_folder_named_like_a_secret_file(tmp_path):
    (tmp_path / ".env.d").mkdir()
    (tmp_path / ".env.d" / "real.txt").write_text("x")
    (tmp_path / "hit-link").symlink_to(".env.d/real.txt")
    (tmp_path / "hit-file").write_text("x")
    found = ssh(tmp_path).search(str(tmp_path.resolve()), "hit", contents=False)
    assert _names(found["names"]) == ["hit-file", "hit-link"] and found["truncated"] is False


@pytest.mark.parametrize("builtin", ["[", "cd"])
@pytest.mark.skipif(shutil.which("bash") is None, reason="only bash lets a function stand in for [")
def test_ssh_name_search_leaves_out_only_the_link_whose_target_hangs(tmp_path, monkeypatch, builtin):
    monkeypatch.setattr(wf, "SSH_ROW_TIME_S", 2)
    (tmp_path / "far").mkdir()
    for name in ("hit1.txt", "hit3.txt"):
        (tmp_path / name).write_text("x")
    (tmp_path / "hit2").symlink_to("far")
    # The shell's own checks, as on a mount whose server is gone.
    hangs = {"[": '[() { case "$1 $2" in "-d "*/hit2) exec sleep 30;; esac; builtin [ "$@"; }\n',
             "cd": 'cd() { case "$*" in */hit2) exec sleep 30;; esac; builtin cd "$@"; }\n'}[builtin]
    shell = ssh(tmp_path)
    run = shell._fs._execute
    monkeypatch.setattr(shell._fs, "_execute", lambda script, **kw: run(f"exec bash -c {shlex.quote(hangs + script)}", **kw))
    started = time.monotonic()
    found = shell.search(str(tmp_path.resolve()), "hit", contents=False)
    assert _names(found["names"]) == ["hit1.txt", "hit3.txt"] and found["truncated"] is True
    assert time.monotonic() - started < 10


def test_ssh_content_search_never_matches_a_character_its_limit_cut(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("\u00e9 \ufffd\n", encoding="utf-8")
    root = str(tmp_path.resolve())
    monkeypatch.setattr(wf, "SEARCH_MAX_OUTPUT_BYTES", len(f"{root}/a.txt\0" + "1:") + 1)
    found = ssh(tmp_path).search(root, "\ufffd", contents=True)
    assert found["matches"] == [] and found["truncated"] is True


@pytest.mark.parametrize("quick", [True, False])
def test_ssh_search_with_a_grep_that_knows_no_null_stops_at_a_file_that_hangs(tmp_path, tools, monkeypatch, quick):
    monkeypatch.setattr(wf, "SSH_WALK_TIME_S", SHORT_WALK_S)
    (tmp_path / "deeper").mkdir()
    (tmp_path / "near.txt").write_text("needle\n")
    (tmp_path / "deeper" / "slow.txt").write_text("needle\n")
    shell = tools(tmp_path, grep='for a; do case $a in --null|-*I*) exit 2;; esac; done\n'
                  f'case "$*" in {"-qiF" if quick else "-inF"}*/slow.txt) echo $$ >> "$log"; exec sleep 30;; esac; exec "$real" "$@"')
    started = time.monotonic()
    found = wf.SshWorkspace(shell).search(str(tmp_path.resolve()), "needle", contents=True)
    assert _names(found["matches"]) == ["near.txt"] and found["truncated"] is True
    assert time.monotonic() - started < 10
    for pid in shell.log.read_text().split():  # nothing is left waiting there
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)


def test_ssh_search_and_recent_open_nothing_in_a_folder_that_holds_keys(tmp_path, tools):
    keys = tmp_path / ".ssh"
    keys.mkdir()
    (keys / "secrets").write_text("needle\n")
    shell = tools(tmp_path, find='echo find >> "$log"; exec "$real" "$@"')
    remote = wf.SshWorkspace(shell)
    found, recent = remote.search(str(keys.resolve()), "needle", contents=True), remote.recent(str(keys.resolve()))
    assert found["names"] == found["matches"] == recent["entries"] == [] and shell.log.read_text() == ""
    assert _names(remote.search(str(tmp_path.resolve()), "s", contents=False)["names"]) == [] and shell.log.read_text()


def _rows(workspace, folder, needle="hit"):
    """The paths of a search by name, one inside files and Recently Changed."""
    root = str(folder)
    found, recent = workspace.search(root, needle, contents=True), workspace.recent(root)
    assert found["truncated"] is recent["truncated"] is False
    return [{row["path"] for row in rows} for rows in (found["names"], found["matches"], recent["entries"])]


@pytest.mark.parametrize("name, beside", [("a\x01b", "a\nb"), ("a\nb", "a\x01b"), ("a\x01", "a\n"), ("\x01\n", "\n\x01")])
def test_ssh_searches_the_folder_opened_and_not_one_named_almost_the_same(tmp_path, name, beside):
    for folder in (name, beside):
        (tmp_path / folder / "deeper").mkdir(parents=True)
        (tmp_path / folder / "deeper" / "hit.txt").write_text("hit\n")
    # Opened itself, then from the folder above.
    assert _rows(ssh(tmp_path), tmp_path.resolve() / name) == [{str(tmp_path.resolve() / name / "deeper" / "hit.txt")}] * 3
    both = {str(tmp_path.resolve() / folder / "deeper" / "hit.txt") for folder in (name, beside)}
    assert _rows(ssh(tmp_path), tmp_path.resolve()) == [both] * 3


@pytest.mark.parametrize("codes", [range(1, 128), range(128, 256)], ids=["ascii", "two-bytes"])
def test_ssh_searches_folders_with_any_character_in_their_name(tmp_path, codes):
    files = {str(tmp_path.resolve() / f"a{chr(code)}b" / "hit.txt") for code in codes if chr(code) != "/"}
    for path in files:
        os.mkdir(os.path.dirname(path))
        pathlib.Path(path).write_text("hit\n")
    names, matches, recent = _rows(ssh(tmp_path), tmp_path.resolve())
    assert names == matches == files and len(recent) == wf.RECENT_LIMIT and recent < files


def test_ssh_search_says_it_is_cut_only_when_something_listed_is_left_out(tmp_path, monkeypatch):
    # Secrets aren't listed, so they neither fill the list nor cut it: by name, and by where a link leads.
    monkeypatch.setattr(wf, "SEARCH_MAX_RESULTS", 3)
    (tmp_path / "deeper").mkdir()
    for index in range(8):
        (tmp_path / f".env.{index}").write_text("")
    for index in range(3):
        (tmp_path / f"env-link{index}").symlink_to(".env.1")
        (tmp_path / "deeper" / f"env{index}.md").write_text("x")
    root = str(tmp_path.resolve())
    found = ssh(tmp_path).search(root, "env", contents=False)
    assert _names(found["names"]) == ["env0.md", "env1.md", "env2.md"] and found["truncated"] is False
    (tmp_path / "deeper" / "env3.md").write_text("x")
    found = ssh(tmp_path).search(root, "env", contents=False)
    assert len(found["names"]) == 3 and found["truncated"] is True


def test_ssh_recent_counts_files_and_not_the_lines_of_their_names(tmp_path, monkeypatch):
    for name in ("one\ntwo\nthree.txt", "four\n.txt", "five.txt"):
        (tmp_path / name).write_text("x")
    for cap, cut in ((2, True), (3, False), (4, False)):
        monkeypatch.setattr(wf, "SEARCH_MAX_FILES", cap)
        recent = ssh(tmp_path).recent(str(tmp_path.resolve()))
        assert len(recent["entries"]) == min(cap, 3) and recent["truncated"] is cut, cap


@pytest.mark.parametrize("folder_takes", [0, 14, 18, 24])
def test_ssh_a_slow_machine_leaves_time_to_answer(tree, folder_takes):
    """What finding the folder took comes off the walks, so a request is over
    before the dashboard gives up on it (30 s), however much of it each uses."""
    now, steps = [0.0], []

    class Slow(_LocalShell):
        def _execute(self, command, *, stdin_data=None, timeout=None):
            done = super()._execute(command, stdin_data=stdin_data, timeout=timeout)
            walk = re.search(r"end=\$\(\(\$\(date \+%s\) \+ (\d+)\)\)", command)
            now[0] += int(walk[1]) if walk else folder_takes
            if walk:
                steps.append(int(walk[1]))
                assert int(walk[1]) + wf.SSH_WALK_SLACK_S <= timeout and now[0] + wf.SSH_WALK_SLACK_S <= 30
            return done

    root = str(tree.resolve())
    for call, walks in ((lambda remote: remote.search(root, "guide", contents=False), 1),
                        (lambda remote: remote.search(root, "grouping", contents=True), 2),
                        (lambda remote: remote.recent(root), 1)):
        now[0], steps[:] = 0.0, []
        call(wf.SshWorkspace(Slow(tree), clock=lambda: now[0]))
        assert len(steps) == walks and min(steps) >= 1 and (folder_takes or steps == [wf.SSH_WALK_TIME_S] * walks)


def test_ssh_with_no_time_left_says_that_it_did_not_look(tree):
    ticks = iter([0.0])
    remote = wf.SshWorkspace(_LocalShell(tree), clock=lambda: next(ticks, 27.0))
    found = remote.search(str(tree.resolve()), "guide", contents=True)
    assert found["names"] == found["matches"] == [] and found["truncated"] is True


@pytest.mark.parametrize("hangs, cut", [("exec sleep 30", True), ("exit 0", False)])
def test_ssh_recent_stopped_inside_a_line_lists_no_file_that_isnt_there(tmp_path, tools, monkeypatch, hangs, cut):
    monkeypatch.setattr(wf, "SSH_WALK_TIME_S", SHORT_WALK_S)
    (tmp_path / "deeper").mkdir()
    (tmp_path / "near.txt").write_text("x")
    (tmp_path / "deeper" / "slow.txt").write_text("x")
    shell = tools(tmp_path, stat='case "$*" in */slow.txt*) printf "9 1 /half/of-a-na"; ' + hangs + ';; esac; exec "$real" "$@"')
    recent = wf.SshWorkspace(shell).recent(str(tmp_path.resolve()))
    assert _names(recent["entries"]) == ["near.txt"] and recent["truncated"] is cut


def test_ssh_searches_a_machine_with_the_tools_of_macos(crowded, tools):
    """Its stat takes -f and not -c, and an older one's base64 -D and not -d."""
    shell = tools(
        crowded,
        stat='case $1 in -c) echo "stat: illegal option -- c" >&2; exit 1;; esac\n'
             '[ "$1" = -f ] || exit 1; format=$(printf %s "$2" | sed "s/%m/%Y/; s/%z/%s/; s/%N/%n/"); shift 2; exec "$real" -c "$format" "$@"',
        base64='case ${1:-} in -d) echo "base64: invalid option -- d" >&2; exit 64;; -D) exec "$real" -d;; esac; exec "$real" "$@"')
    os.utime(crowded / "near" / "note.txt", (4_000_000_000, 4_000_000_000))
    remote, root = wf.SshWorkspace(shell), str(crowded.resolve())
    recent = remote.recent(root)
    assert recent["entries"][0] == ws().recent(root)["entries"][0] and recent["entries"][0]["mtime"] == 4_000_000_000
    assert len(recent["entries"]) == 21 and recent["truncated"] is False
    found = remote.search(root, "note", contents=False)
    assert found["names"][0]["size"] == 7 and found["names"][0]["mtime"] == 4_000_000_000
    assert _names(remote.search(root, "needle", contents=True)["matches"]) == ["note.txt"]


def test_ssh_whole_searches_find_what_this_host_finds(crowded):
    root = str(crowded.resolve())
    (crowded / "a-big" / "two\nlines").mkdir()
    (crowded / "a-big" / "two\nlines" / "hay\n.txt").write_text("hay: 1:2\n")
    (crowded / "z-big" / " -hay 'q\" $(x) *").write_text("x\nhay\nHAY\n")
    for needle in ("hay", "needle", "txt", "*", "nowhere"):
        here, there = ws().search(root, needle, True), ssh(crowded).search(root, needle, True)
        for rows in ("names", "matches"):
            assert sorted(row["path"] for row in here[rows]) == sorted(row["path"] for row in there[rows]), needle
        assert sorted(str(row["lines"]) for row in here["matches"]) == sorted(str(row["lines"]) for row in there["matches"])
        assert here["truncated"] is there["truncated"] is False
    assert ssh(crowded).search(root, "txt", contents=False)["names"][0]["name"] == "note.txt"  # nearest first


def test_ssh_content_search_cut_by_its_size_says_so(crowded, monkeypatch):
    monkeypatch.setattr(wf, "SEARCH_MAX_OUTPUT_BYTES", 200)
    found = ssh(crowded).search(str(crowded.resolve()), "hay", contents=True)
    assert 0 < len(found["matches"]) < 20 and found["truncated"] is True


def test_ssh_searches_inside_files_with_a_grep_that_knows_no_null(crowded, tools):
    # BusyBox's (Alpine, routers): a search there answered that nothing matched.
    (crowded / "near" / "photo.bin").write_bytes(b"\0needle\n")
    shell = tools(crowded, grep='for a; do case $a in --null|-*I*) echo "grep: unrecognized option" >&2; exit 2;; esac; done; exec "$real" "$@"')
    found = wf.SshWorkspace(shell).search(str(crowded.resolve()), "needle", contents=True)
    assert _names(found["matches"]) == ["note.txt"] and found["matches"][0]["lines"][0]["line"] == 1
    assert found["truncated"] is False


def test_ssh_name_search_leaves_out_a_link_to_a_secret(tree):
    (tree / "innocent-notes.txt").symlink_to(tree / ".env")
    found = ssh(tree).search(str(tree.resolve()), "notes", contents=False)
    assert [entry["name"] for entry in found["names"]] == ["notes.txt"]


def test_ssh_duplicate_finds_a_free_name_past_the_listing_cap(tree, monkeypatch):
    monkeypatch.setattr(wf, "MAX_ENTRIES", 1)
    (tree / "notes copy.txt").write_text("taken")
    copy = ssh(tree).duplicate(str(tree.resolve()), str(tree / "notes.txt"))["entry"]["name"]
    assert copy == "notes copy 2.txt" and (tree / "notes copy.txt").read_text() == "taken"


def test_moving_a_link_moves_the_link(tree):
    (tree / "link.txt").symlink_to(tree / "notes.txt")
    ws().move(str(tree), str(tree / "link.txt"), str(tree / "docs"), "moved.txt")
    assert os.path.islink(tree / "docs" / "moved.txt") and (tree / "notes.txt").is_file()


class _OldMacShell(_LocalShell):
    """A remote whose base64 decodes only with -D, as an older macOS."""

    def _execute(self, command, *, stdin_data=None, timeout=None):
        shim = 'base64() { if [ "$1" = -d ]; then return 64; elif [ "$1" = -D ]; then command base64 -d; else command base64 "$@"; fi; }\n'
        return super()._execute(shim + command, stdin_data=stdin_data, timeout=timeout)


def test_ssh_writes_on_a_mac_whose_base64_wants_capital_d(tree):
    remote = wf.SshWorkspace(_OldMacShell(tree))
    root = str(tree.resolve())
    remote.new_file(root, root, "mac.txt", "hello\n")
    assert (tree / "mac.txt").read_text() == "hello\n"


def test_an_upload_over_a_script_keeps_its_mode(tree):
    script = tree / "run.sh"
    script.write_text("echo hi\n")
    script.chmod(0o755)
    ws().upload(str(tree), str(tree), "run.sh", b"echo bye\n", overwrite=True)
    assert script.stat().st_mode & 0o777 == 0o755 and script.read_text() == "echo bye\n"


def test_ssh_name_search_is_cut_only_past_the_cap(tree, monkeypatch):
    monkeypatch.setattr(wf, "SEARCH_MAX_RESULTS", 2)
    (tree / "a-hit.txt").write_text("x")
    (tree / "b-hit.txt").write_text("x")
    root = str(tree.resolve())
    found = ssh(tree).search(root, "hit", contents=False)
    assert len(found["names"]) == 2 and found["truncated"] is False
    (tree / "c-hit.txt").write_text("x")
    found = ssh(tree).search(root, "hit", contents=False)
    assert len(found["names"]) == 2 and found["truncated"] is True


def test_ssh_content_search_never_reads_through_a_link(tree):
    (tree / "docs" / "away.txt").symlink_to(tree.parent / "outside.txt")
    (tree / "docs" / "innocent.txt").symlink_to(tree / ".env")
    root = str(tree.resolve())
    for needle in ("grouping videos", "SECRET"):
        found = ssh(tree).search(root, needle, contents=True)
        assert all(not m["path"].endswith(("away.txt", "innocent.txt")) for m in found["matches"]), found


def test_a_link_out_of_the_root_isnt_moved_on_either_backend(tree):
    (tree / "away").symlink_to(tree.parent / "outside.txt")
    root = str(tree.resolve())
    for workspace in (ws(), ssh(tree)):
        with pytest.raises(wf.WorkspaceError) as exc:
            workspace.move(root, str(tree / "away"), root, "renamed")
        assert exc.value.status == 403
    assert (tree / "away").is_symlink()


def test_a_move_across_disks_keeps_links_and_never_moves_into_a_folder(tree, monkeypatch):
    (tree / "link.txt").symlink_to(tree / "notes.txt")
    real_rename = wf._rename_no_replace
    calls = []

    def across(source, target):
        if not calls:
            calls.append(target)
            raise OSError(18, "Invalid cross-device link")
        return real_rename(source, target)

    monkeypatch.setattr(wf, "_rename_no_replace", across)
    ws().move(str(tree), str(tree / "link.txt"), str(tree / "docs"), "moved.txt")
    assert os.path.islink(tree / "docs" / "moved.txt")
    calls.clear()
    (tree / "docs" / "taken").mkdir()
    real_lexists = os.path.lexists
    monkeypatch.setattr(wf.os.path, "lexists", lambda p: False if p.endswith("taken") else real_lexists(p))
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().move(str(tree), str(tree / "notes.txt"), str(tree / "docs"), "taken")
    assert exc.value.status == 409 and (tree / "notes.txt").is_file() and os.listdir(tree / "docs" / "taken") == []


def test_a_move_across_disks_copies_a_link_as_a_link_and_leaves_nothing_behind(tree, monkeypatch):
    (tree / "link.txt").symlink_to(tree / "notes.txt")
    real_rename, real_no_replace = os.rename, wf._rename_no_replace
    first = []

    def no_replace(source, target):
        if not first:
            first.append(target)
            raise OSError(18, "Invalid cross-device link")
        return real_no_replace(source, target)

    def rename(source, target):  # shutil.move's own rename: copy it, as across disks
        if ".conduit-" in str(target) or ".conduit-" in str(source):
            raise OSError(18, "Invalid cross-device link")
        return real_rename(source, target)

    monkeypatch.setattr(wf, "_rename_no_replace", no_replace)
    monkeypatch.setattr(os, "rename", rename)
    ws().move(str(tree), str(tree / "link.txt"), str(tree / "docs"), "moved.txt")
    assert os.path.islink(tree / "docs" / "moved.txt") and not os.path.lexists(tree / "link.txt")
    assert (tree / "notes.txt").is_file() and not [n for n in os.listdir(tree / "docs") if n.startswith(".conduit-")]
    first.clear()
    monkeypatch.setattr(wf, "_rename_no_replace", lambda source, target: (
        first.append(target), (_ for _ in ()).throw(OSError(18, "x") if len(first) == 1 else PermissionError(13, "no"))))
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().move(str(tree), str(tree / "notes.txt"), str(tree / "docs"), "kept.txt")
    assert exc.value.status == 403 and (tree / "notes.txt").is_file()
    assert not [n for n in os.listdir(tree / "docs") if n.startswith(".conduit-")]


def test_a_move_across_disks_that_copies_only_part_says_where_the_part_is(tree, monkeypatch):
    (tree / "docs" / "part").mkdir()
    (tree / "docs" / "part" / "a.txt").write_text("a")
    monkeypatch.setattr(wf, "_rename_no_replace", lambda source, target: (_ for _ in ()).throw(OSError(18, "x")))

    def half(source, target):
        os.mkdir(target)
        pathlib.Path(target, "a.txt").write_text("a")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(wf.shutil, "move", half)
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().move(str(tree), str(tree / "docs" / "part"), str(tree), "part")
    left = [n for n in os.listdir(tree) if n.startswith(".conduit-")]
    assert exc.value.status == 500 and left and left[0] in str(exc.value)
    assert (tree / "docs" / "part" / "a.txt").is_file()
    wf.shutil.rmtree(tree / left[0])

    def none(source, target):
        os.mkdir(target)
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(wf.shutil, "move", none)
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().move(str(tree), str(tree / "docs" / "part"), str(tree), "part")
    assert exc.value.status == 403 and not [n for n in os.listdir(tree) if n.startswith(".conduit-")]

    def a_file(source, target):
        pathlib.Path(target).write_text("")
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(wf.shutil, "move", a_file)
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().move(str(tree), str(tree / "docs" / "part" / "a.txt"), str(tree), "a.txt")
    assert exc.value.status == 403 and not [n for n in os.listdir(tree) if n.startswith(".conduit-")]


def test_a_move_across_disks_replaces_with_a_link_to_a_folder_when_asked(tree, monkeypatch):
    (tree / "folder-link").symlink_to(tree / "docs")
    (tree / "taken.txt").write_text("old")
    real_replace = os.replace
    first = []

    def replace(source, target):
        if not first:
            first.append(target)
            raise OSError(18, "Invalid cross-device link")
        return real_replace(source, target)

    monkeypatch.setattr(os, "replace", replace)
    ws().move(str(tree), str(tree / "folder-link"), str(tree), "taken.txt", overwrite=True)
    assert os.path.islink(tree / "taken.txt") and not os.path.lexists(tree / "folder-link")


def test_deleting_a_secret_name_is_refused_whether_or_not_it_is_there(tree):
    for workspace in (ws(), ssh(tree)):
        with pytest.raises(wf.WorkspaceError) as exc:
            workspace.delete(str(tree.resolve()), str(tree / "id_rsa"))
        assert exc.value.status == 403


def test_ssh_deletes_a_link_to_a_secret_but_not_the_secret(tree):
    (tree / "innocent.txt").symlink_to(tree / ".env")
    ssh(tree).delete(str(tree.resolve()), str(tree / "innocent.txt"))
    assert not os.path.lexists(tree / "innocent.txt") and (tree / ".env").read_text() == "SECRET=1\n"


# --- Routes --------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(api.workspace, "_workspace_files", lambda: wf)
    monkeypatch.setattr(api.workspace, "_workspace_module", wf)
    monkeypatch.setattr(api.workspace, "_workspace", lambda profile: wf.LocalWorkspace())
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_routes_list_search_and_change(tree, client):
    root = str(tree)
    listing = client.get(f"{BASE}/workspace/list", params={"root": root}).json()
    assert listing["ok"] is True and names(listing) == ["docs", "notes.txt"]
    found = client.get(f"{BASE}/workspace/search", params={"root": root, "q": "grouping"}).json()
    assert len(found["matches"]) == 1
    assert client.get(f"{BASE}/workspace/recent", params={"root": root}).json()["entries"]
    made = client.post(f"{BASE}/workspace/new-file", json={"root": root, "path": root, "name": "n.md"}).json()
    assert made["entry"]["name"] == "n.md"
    data = base64.b64encode(b"bytes").decode()
    client.post(f"{BASE}/workspace/upload", json={"root": root, "path": root, "name": "u.bin", "data": data})
    assert (tree / "u.bin").read_bytes() == b"bytes"
    client.post(f"{BASE}/workspace/delete", json={"root": root, "path": str(tree / "u.bin")})
    empty = client.post(f"{BASE}/workspace/upload", json={"root": root, "path": root, "name": ".gitkeep", "data": ""})
    assert empty.status_code == 200 and empty.json()["entry"]["size"] == 0
    assert (tree / ".gitkeep").read_bytes() == b""
    missing = client.post(f"{BASE}/workspace/upload", json={"root": root, "path": root, "name": "m"})
    assert missing.status_code == 400 and missing.json()["detail"] == "data is required"
    assert not (tree / "u.bin").exists()


def test_routes_say_why_they_refuse(tree, client):
    root = str(tree)
    outside = client.get(f"{BASE}/workspace/list", params={"root": root, "path": str(tree.parent)})
    assert outside.status_code == 403 and outside.json()["detail"] == "That's outside this workspace"
    assert client.post(f"{BASE}/workspace/delete", json={"root": root}).status_code == 400
    assert client.post(f"{BASE}/workspace/explode", json={"root": root}).status_code == 404
    pasted = client.post(f"{BASE}/workspace/duplicate", json={"root": root, "path": str(tree / "notes.txt"),
                                                            "to": str(tree / "docs")}).json()
    assert pasted["entry"]["name"] == "notes.txt" and (tree / "docs" / "notes.txt").exists()
    assert client.post(f"{BASE}/workspace/duplicate", json={"root": root, "path": str(tree / "notes.txt"),
                                                            "to": ""}).status_code == 400
    mistyped = client.post(f"{BASE}/workspace/duplicate", json={"root": root, "path": str(tree / "notes.txt"), "to": 42})
    assert mistyped.status_code == 400 and mistyped.json()["detail"] == "to must be a folder's path"
    bad = client.post(f"{BASE}/workspace/upload", json={"root": root, "path": root, "name": "x", "data": "%%%"})
    assert bad.status_code == 400
    stale = client.post(f"{BASE}/workspace/save", json={"root": root, "path": str(tree / "notes.txt"),
                                                         "content": "x", "expected_mtime": 1})
    assert stale.status_code == 409
    nan = client.post(f"{BASE}/workspace/save", content='{"root": "%s", "path": "%s", "content": "x", '
                      '"expected_mtime": NaN}' % (root, tree / "notes.txt"),
                      headers={"Content-Type": "application/json"})
    assert nan.status_code == 400 and (tree / "notes.txt").read_text() == "nothing here\n"


def test_without_hermes_routing_the_routes_refuse(monkeypatch):
    monkeypatch.setattr(api.workspace, "_workspace_files", lambda: wf)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_routers.files", None)
    with pytest.raises(api.core.TokenError) as exc:
        api.workspace._workspace(None)
    assert exc.value.status == 501


def test_the_capability_is_listed():
    assert "workspace-files" in api.capabilities.ROUTE_CAPABILITIES


def test_a_search_given_up_on_frees_its_slot_only_once_it_ends(tree, client, monkeypatch):
    import threading
    release = threading.Event()
    started = threading.Event()

    class Slow(wf.LocalWorkspace):
        def search(self, *args, **kwargs):
            started.set()
            release.wait(5)
            return {"names": [], "matches": [], "truncated": False}

    monkeypatch.setattr(api.workspace, "_workspace", lambda profile: Slow())
    monkeypatch.setattr(api.workspace, "WORKSPACE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(api.workspace, "_workspace_walks", threading.BoundedSemaphore(1))
    assert client.get(f"{BASE}/workspace/search", params={"root": str(tree), "q": "x"}).status_code == 504
    assert started.is_set()
    # The walk is still running: a second one waits its turn.
    assert client.get(f"{BASE}/workspace/search", params={"root": str(tree), "q": "x"}).status_code == 503
    release.set()
    for _ in range(50):
        if api.workspace._workspace_walks.acquire(blocking=False):
            api.workspace._workspace_walks.release()
            break
        time.sleep(0.05)
    else:
        raise AssertionError("the walk never gave its slot back")


def test_a_flood_is_turned_away_before_its_body_is_read(tree, client, monkeypatch):
    read = []
    original = api.core._read_json_body

    async def counting(request, limit):
        read.append(limit)
        return await original(request, limit)

    monkeypatch.setattr(api.core, "_read_json_body", counting)
    monkeypatch.setattr(api.workspace, "_workspace_limiter",
                        api.core._MintLimiter(1, 60.0, message="Too many file requests; try again shortly"))
    body = {"root": str(tree), "path": str(tree), "name": "a"}
    assert client.post(f"{BASE}/workspace/mkdir", json=body).status_code == 200
    assert client.post(f"{BASE}/workspace/mkdir", json={**body, "name": "b"}).status_code == 429
    assert len(read) == 1


# --- Notifier issue 834 ----------------------------------------------------------


def _hermes_files(monkeypatch, policy):
    files = types.ModuleType("hermes_cli.web_routers.files")
    files._fs_backend = lambda profile: None
    files._fs_profile_home = lambda profile: None
    files._is_sensitive_path = lambda path: False
    monkeypatch.setitem(sys.modules, "hermes_cli.web_routers.files", files)
    server_files = types.ModuleType("hermes_cli.web_server_files")
    if policy is not None:
        server_files._managed_files_policy = policy
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_files", server_files)


def test_a_files_policy_hermes_cant_read_refuses_rather_than_lifting_the_limit(tree, monkeypatch):
    monkeypatch.setattr(api.workspace, "_workspace_files", lambda: wf)

    def unreadable(*args, **kwargs):
        raise OSError("policy file unreadable")

    _hermes_files(monkeypatch, unreadable)
    degraded = api.core._plugin_package_module("degraded")
    monkeypatch.setitem(sys.modules, degraded._HOLDER, types.ModuleType(degraded._HOLDER))
    with pytest.raises(api.core.TokenError) as exc:
        api.workspace._workspace(None)
    assert exc.value.status == 503
    # Conduit's plugin page says so (the capabilities route's `degraded`), until the policy reads again.
    assert degraded.current() == ["workspace-files"]
    # Neither a tapped file name nor a saved artifact's copy reads a file meanwhile.
    assert api.workspace._host_file_check(None)(str(tree / "notes.txt")) is False
    assert api.workspace._pin_source(None)(str(tree / "notes.txt")) == (None, "unreadable")
    # A policy whose answer has another shape is as unknown.
    _hermes_files(monkeypatch, lambda *a, **k: object())
    with pytest.raises(api.core.TokenError):
        api.workspace._workspace(None)
    _hermes_files(monkeypatch, lambda *a, **k: types.SimpleNamespace(locked_root=tree))
    api.workspace._workspace(None)
    assert degraded.current() == []


def test_a_hermes_from_before_the_files_policy_or_with_no_locked_folder_has_no_limit(tree, monkeypatch):
    monkeypatch.delenv("HERMES_DASHBOARD_FILES_ROOT", raising=False)
    monkeypatch.setattr(api.workspace, "_workspace_files", lambda: wf)
    _hermes_files(monkeypatch, None)
    assert names(api.workspace._workspace(None).list_dir(str(tree), str(tree))) == ["docs", "notes.txt"]
    _hermes_files(monkeypatch, lambda *a, **k: types.SimpleNamespace(locked_root=None))
    assert api.workspace._host_file_check(None)(str(tree / "notes.txt")) is True
    _hermes_files(monkeypatch, lambda *a, **k: types.SimpleNamespace(locked_root=tree / "docs"))
    with pytest.raises(wf.WorkspaceError) as exc:
        api.workspace._workspace(None).list_dir(str(tree), str(tree))
    assert exc.value.status == 403


def test_managed_boundary_falls_back_to_web_server_and_fails_closed_when_env_root_is_set(tree, monkeypatch):
    monkeypatch.setattr(api.workspace, "_workspace_files", lambda: wf)
    _hermes_files(monkeypatch, None)
    degraded = api.core._plugin_package_module("degraded")
    monkeypatch.setitem(sys.modules, degraded._HOLDER, types.ModuleType(degraded._HOLDER))

    # Pre-split Hermes (e.g. Farm) keeps _managed_files_policy on hermes_cli.web_server.
    web_server = types.ModuleType("hermes_cli.web_server")
    web_server._managed_files_policy = lambda *a, **k: types.SimpleNamespace(locked_root=tree / "docs")
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", web_server)
    monkeypatch.setenv("HERMES_DASHBOARD_FILES_ROOT", str(tree / "docs"))
    with pytest.raises(wf.WorkspaceError) as exc:
        api.workspace._workspace(None).list_dir(str(tree), str(tree))
    assert exc.value.status == 403
    assert degraded.current() == []

    # When neither web_server_files nor web_server exposes _managed_files_policy,
    # HERMES_DASHBOARD_FILES_ROOT must fail closed (degraded + 503) rather than lift the limit.
    monkeypatch.delitem(sys.modules, "hermes_cli.web_server", raising=False)
    with pytest.raises(api.core.TokenError) as exc:
        api.workspace._workspace(None)
    assert exc.value.status == 503
    assert "hermes_cli.web_server" not in sys.modules
    assert degraded.current() == ["workspace-files"]
    assert api.workspace._host_file_check(None)(str(tree / "notes.txt")) is False
    assert api.workspace._pin_source(None)(str(tree / "notes.txt")) == (None, "unreadable")

    # Clearing HERMES_DASHBOARD_FILES_ROOT on an older Hermes clears the degraded flag too.
    monkeypatch.delenv("HERMES_DASHBOARD_FILES_ROOT", raising=False)
    assert api.workspace._managed_boundary() is None
    assert degraded.current() == []
    assert "hermes_cli.web_server" not in sys.modules


def test_a_save_refuses_an_edit_that_landed_while_it_was_writing(tree, monkeypatch):
    target = tree / "notes.txt"
    read_at = target.stat().st_mtime
    write_temp = wf._write_temp

    def edited_meanwhile(folder, data):
        temp = write_temp(folder, data)
        target.write_text("the agent's edit\n")
        os.utime(target, (read_at, read_at))  # even with the date it had
        return temp

    monkeypatch.setattr(wf, "_write_temp", edited_meanwhile)
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().save(str(tree), str(target), "mine\n", read_at)
    assert exc.value.status == 409 and target.read_text() == "the agent's edit\n"
    assert not [name for name in os.listdir(tree) if name.startswith(".conduit-")]


def test_a_copy_never_lands_on_a_file_that_appeared_meanwhile(tree, monkeypatch):
    copy2 = wf.shutil.copy2

    def taken_meanwhile(source, target, **kwargs):
        (tree / "notes copy.txt").write_text("someone else's\n")
        return copy2(source, target, **kwargs)

    monkeypatch.setattr(wf.shutil, "copy2", taken_meanwhile)
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().duplicate(str(tree), str(tree / "notes.txt"))
    assert exc.value.status == 409 and (tree / "notes copy.txt").read_text() == "someone else's\n"
    assert not [name for name in os.listdir(tree) if name.startswith(".conduit-")]


def test_a_change_that_outlasts_its_wait_says_it_may_still_finish(tree, client, monkeypatch):
    import threading
    release = threading.Event()

    class Slow(wf.LocalWorkspace):
        def mkdir(self, *args, **kwargs):
            release.wait(5)
            return super().mkdir(*args, **kwargs)

    monkeypatch.setattr(api.workspace, "_workspace", lambda profile: Slow())
    monkeypatch.setattr(api.workspace, "WORKSPACE_TIMEOUT_S", 0.2)
    late = client.post(f"{BASE}/workspace/mkdir", json={"root": str(tree), "path": str(tree), "name": "late"})
    release.set()
    assert late.status_code == 504 and "may still finish" in late.json()["detail"]


def test_a_folder_copy_that_fails_or_finds_its_name_taken_removes_nothing_it_didnt_make(tree, monkeypatch):
    copytree = wf.shutil.copytree

    def taken_meanwhile(source, target, **kwargs):
        (tree / "docs copy").mkdir()
        (tree / "docs copy" / "theirs.md").write_text("someone else's\n")
        return copytree(source, target, **kwargs)

    monkeypatch.setattr(wf.shutil, "copytree", taken_meanwhile)
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().duplicate(str(tree), str(tree / "docs"))
    assert exc.value.status == 409
    assert os.listdir(tree / "docs copy") == ["theirs.md"]
    assert not [name for name in os.listdir(tree) if name.startswith(".conduit-")]


def test_an_ssh_save_refuses_an_edit_made_in_the_same_second_while_it_was_writing(tree, monkeypatch):
    target = tree / "notes.txt"
    read_at = target.stat().st_mtime
    workspace = ssh(tree)
    run = workspace._run

    def edited_meanwhile(script, **kwargs):
        # As the new text is written beside the file: an edit with the same whole-second date.
        marker = 'chmod "${m:-'
        if marker not in script:
            return run(script, **kwargs)
        edit = f"printf 'the agent'\\''s edit\\n' > \"$t\"; touch -d @{int(read_at)} \"$t\" 2>/dev/null || true\n"
        return run(script.replace(marker, edit + marker, 1), **kwargs)

    monkeypatch.setattr(workspace, "_run", edited_meanwhile)
    with pytest.raises(wf.WorkspaceError) as exc:
        workspace.save(str(tree.resolve()), str(target.resolve()), "mine\n", read_at)
    assert exc.value.status == 409 and target.read_text() == "the agent's edit\n"
    assert not [name for name in os.listdir(tree) if name.startswith(".conduit-")]


def test_an_ssh_folder_copy_is_made_out_of_sight_and_never_lands_on_a_name_taken_meanwhile(tree, monkeypatch):
    workspace = ssh(tree)
    run = workspace._run

    def taken_meanwhile(script, **kwargs):
        marker = 'mv -n -- "$d/c" "$t"'
        if marker not in script:
            return run(script, **kwargs)
        # Right before the copy lands: someone else's folder under its name.
        taken = 'mkdir -- "$t" && echo theirs > "$t/theirs.md"\n'
        landing = 'if [ -e "$t" ] || [ -L "$t" ]; then rm -rf -- "$d"'
        assert landing in script
        return run(script.replace(landing, taken + landing, 1), **kwargs)

    monkeypatch.setattr(workspace, "_run", taken_meanwhile)
    with pytest.raises(wf.WorkspaceError) as exc:
        workspace.duplicate(str(tree.resolve()), str((tree / "docs").resolve()))
    assert exc.value.status == 409
    assert os.listdir(tree / "docs copy") == ["theirs.md"]
    assert not [name for name in os.listdir(tree) if name.startswith(".conduit-")]


def test_an_ssh_copy_isnt_swallowed_by_a_folder_that_appears_as_it_lands(tree, monkeypatch):
    workspace = ssh(tree)
    run = workspace._run

    def taken_at_the_move(script, **kwargs):
        # After the last look at the name, before the move: mv would put the copy inside their folder.
        landing = 'mv -n -- "$d/c" "$t" 2>/dev/null\n'
        if landing not in script:
            return run(script, **kwargs)
        return run(script.replace(landing, 'mkdir -- "$t" && echo theirs > "$t/theirs.md"\n' + landing, 1), **kwargs)

    monkeypatch.setattr(workspace, "_run", taken_at_the_move)
    for source, copy in (("docs", "docs copy"), ("notes.txt", "notes copy.txt")):
        with pytest.raises(wf.WorkspaceError) as exc:
            workspace.duplicate(str(tree.resolve()), str((tree / source).resolve()))
        assert exc.value.status == 409
        assert os.listdir(tree / copy) == ["theirs.md"]
    assert not [name for name in os.listdir(tree) if name.startswith(".conduit-")]


def test_an_ssh_copy_of_a_name_with_a_line_break_lands(tree):
    (tree / "two\nlines.txt").write_text("both\n")
    made = ssh(tree).duplicate(str(tree.resolve()), str((tree / "two\nlines.txt").resolve()))["entry"]
    assert made["name"] == "two\nlines copy.txt" and (tree / "two\nlines copy.txt").read_text() == "both\n"
    assert not [name for name in os.listdir(tree) if name.startswith(".conduit-")]


def test_a_save_refuses_an_edit_of_the_same_length_with_its_old_date_put_back(tree, monkeypatch):
    target = tree / "notes.txt"
    before = target.stat()
    write_temp = wf._write_temp

    def edited_meanwhile(folder, data):
        temp = write_temp(folder, data)
        time.sleep(0.02)  # past the clock tick the file was made in
        with open(target, "r+") as handle:
            handle.write("edited here!\n")  # in place, as long as it was
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        return temp

    monkeypatch.setattr(wf, "_write_temp", edited_meanwhile)
    with pytest.raises(wf.WorkspaceError) as exc:
        ws().save(str(tree), str(target), "mine\n", before.st_mtime)
    assert exc.value.status == 409 and target.read_text() == "edited here!\n"


def test_a_search_that_never_ran_gives_its_slot_back(tree, client, monkeypatch):
    import threading

    def missing():
        raise api.core.TokenError(503, "Workspace files aren't installed on this host")

    monkeypatch.setattr(api.workspace, "_workspace_files", missing)
    monkeypatch.setattr(api.workspace, "_workspace_walks", threading.BoundedSemaphore(1))
    for _ in range(3):
        answer = client.get(f"{BASE}/workspace/search", params={"root": str(tree), "q": "x"})
        assert answer.status_code == 503 and "installed" in answer.json()["detail"]


def test_ssh_sizes_answers_a_whole_page_in_one_step(tree):
    # notifier issue 1372: any name survives (spaces, quotes, non-ASCII), a folder or a missing
    # path answers None, and a machine that doesn't answer gives None for the whole page.
    odd = tree / "it's a résumé.pdf"
    odd.write_bytes(b"1234")
    calls = []
    shell = _LocalShell(tree)

    class Counting:
        normalize = shell.normalize

        def _execute(self, command, **kwargs):
            calls.append(kwargs.get("timeout"))
            return shell._execute(command, **kwargs)

    sizes = wf.SshWorkspace(Counting()).sizes([str(odd), str(tree / "docs"), str(tree / "gone.txt"), str(odd)])
    assert sizes == {str(odd): 4, str(tree / "docs"): None, str(tree / "gone.txt"): None}
    assert calls == [wf.SSH_FOLDER_CHECK_TIMEOUT_S]
    assert wf.SshWorkspace(Counting()).sizes([]) == {} and len(calls) == 1

    class Down:
        normalize = shell.normalize

        def _execute(self, command, **kwargs):
            return {"output": "", "returncode": 255}

    assert wf.SshWorkspace(Down()).sizes([str(odd)]) is None


def test_ssh_sizes_reads_home_paths_links_and_trailing_newlines_as_the_host_would(tree, monkeypatch):
    # #1406 review: ~ is the SSH machine's home, a link answers its file's size (os.stat
    # follows it too), and a name ending in a newline is checked as itself.
    monkeypatch.setenv("HOME", str(tree))
    (tree / "report.pdf").write_bytes(b"123456")
    (tree / "link.pdf").symlink_to(tree / "report.pdf")
    (tree / "ends\n").write_bytes(b"12")
    sizes = ssh(tree).sizes(["~/report.pdf", str(tree / "link.pdf"), str(tree / "ends\n"),
                             str(tree / "report.pdf\n")])
    assert sizes == {"~/report.pdf": 6, str(tree / "link.pdf"): 6, str(tree / "ends\n"): 2,
                     str(tree / "report.pdf\n"): None}


def test_ssh_sizes_leaves_what_it_cant_resolve_unknown(tree):
    # #1406 review: a name that isn't UTF-8, or another account's ~name/..., is left out
    # (unknown) instead of failing the page or reading as gone.
    (tree / "ok.pdf").write_bytes(b"123")
    sizes = ssh(tree).sizes([str(tree / "ok.pdf"), str(tree / "caf\udce9.pdf"), "~nobody/report.pdf"])
    assert sizes == {str(tree / "ok.pdf"): 3}
    assert ssh(tree).sizes(["~nobody/report.pdf"]) == {}


# --- Repository folders and Conduit's own files ----------------------------------


@pytest.mark.parametrize("vcs_dir", [".git", ".hg", ".svn"])
def test_a_hosted_workspace_keeps_repository_folders_out(tree, vcs_dir):
    root = str(tree)
    hosted = wf.LocalWorkspace(boundary=str(tree))
    (tree / vcs_dir / "hooks").mkdir(parents=True)
    cfg = tree / vcs_dir / "config"
    cfg.write_text("[core]\n\trepositoryformatversion = 0\n")
    for op in (
        lambda: hosted.list_dir(root, str(tree / vcs_dir)),
        lambda: hosted.save(root, str(cfg), "[core]\n\thooksPath = /tmp\n", None),
        lambda: hosted.upload(root, str(tree / vcs_dir / "hooks"), "pre-commit", b"#!/bin/sh\n", overwrite=True),
        lambda: hosted.new_file(root, str(tree / vcs_dir), "HEAD", "ref: refs/heads/main\n"),
        lambda: hosted.mkdir(root, str(tree / vcs_dir), "evil"),
        lambda: hosted.move(root, str(tree / "notes.txt"), str(tree / vcs_dir), "config", overwrite=True),
        lambda: hosted.delete(root, str(cfg)),
    ):
        with pytest.raises(wf.WorkspaceError) as exc:
            op()
        assert exc.value.status == 403
    # Cannot create a fresh VCS directory either.
    sub = tree / "docs"
    with pytest.raises(wf.WorkspaceError) as exc:
        hosted.mkdir(root, str(sub), vcs_dir)
    assert exc.value.status == 403


def test_a_personal_host_still_edits_its_repository_folder(tree):
    root = str(tree)
    cfg = tree / ".git" / "config"
    cfg.parent.mkdir()
    cfg.write_text("[core]\n")
    ws().save(root, str(cfg), "[core]\n\tbare = false\n", None)
    assert cfg.read_text() == "[core]\n\tbare = false\n"


@pytest.mark.parametrize("secret_file", [
    "conduit-push.json", "conduit-local-live.json", "dashboard-forward.key",
    "conduit-health.sqlite3", "conduit-location.sqlite3", "conduit-phone.sqlite3",
    "conduit-inbox.sqlite3", "conduit-health.sqlite3-wal", "conduit-inbox.sqlite3-shm",
])
def test_conduit_secret_and_db_files_are_refused(tree, secret_file):
    root = str(tree)
    target = tree / secret_file
    target.write_text("secret\n")
    assert secret_file not in names(ws().list_dir(root, root))
    for op in (
        lambda: ws().save(root, str(target), "tampered\n", None),
        lambda: ws().upload(root, root, secret_file, b"tampered", overwrite=True),
        lambda: ws().move(root, str(tree / "notes.txt"), root, secret_file, overwrite=True),
        lambda: ws().delete(root, str(target)),
    ):
        with pytest.raises(wf.WorkspaceError) as exc:
            op()
        assert exc.value.status == 403
    assert target.read_text() == "secret\n"


@pytest.mark.parametrize("secret_dir", ["conduit-push-devices", "conduit-rooms", "conduit-studio", "conduit-pc"])
def test_conduit_secret_directories_are_refused(tree, secret_dir):
    root = str(tree)
    (tree / secret_dir).mkdir()
    item = tree / secret_dir / "device.json"
    item.write_text("{}\n")
    assert secret_dir not in names(ws().list_dir(root, root))
    for op in (
        lambda: ws().root(str(tree / secret_dir)),
        lambda: ws().list_dir(root, str(tree / secret_dir)),
        lambda: ws().save(root, str(item), "{}", None),
        lambda: ws().upload(root, str(tree / secret_dir), "new.json", b"{}", overwrite=True),
        lambda: ws().mkdir(root, str(tree / "docs"), secret_dir),
    ):
        with pytest.raises(wf.WorkspaceError) as exc:
            op()
        assert exc.value.status == 403


def test_hosted_uppercase_repository_folder_and_ssh_duplicate_sidecars_are_refused(tree):
    hosted = wf.LocalWorkspace(boundary=str(tree))
    (tree / ".GIT").mkdir()
    with pytest.raises(wf.WorkspaceError) as exc:
        hosted.list_dir(str(tree), str(tree / ".GIT"))
    assert exc.value.status == 403
    assert wf.default_sensitive(str(tree / "CONDUIT-PUSH.JSON-WAL")) is True
    assert wf.default_sensitive(str(tree / "notes.db-wal")) is False
    (tree / "docs" / "conduit-push.json-wal").write_text("wal-bytes\n")
    (tree / "docs" / "conduit-phone.sqlite3-shm").write_text("shm-bytes\n")
    copied = ssh(tree).duplicate(str(tree.resolve()), str((tree / "docs").resolve()))["entry"]
    assert sorted(os.listdir(copied["path"])) == ["guide.md"]


# --- A link is the link (Hermes' resolver answers its target) ----------------------


def _as_hermes_reads(tree):
    return wf.LocalWorkspace(lambda raw: os.path.realpath(os.path.expanduser(raw)))


def test_deleting_moving_and_duplicating_a_link_leave_its_file_alone(tree):
    folder, root = _as_hermes_reads(tree), str(tree)
    kept = (tree / "notes.txt").read_text()
    for name in ("gone.txt", "moved.txt", "copied.txt"):
        (tree / name).symlink_to(tree / "notes.txt")
    folder.delete(root, str(tree / "gone.txt"))
    folder.move(root, str(tree / "moved.txt"), str(tree / "docs"), "moved.txt")
    folder.duplicate(root, str(tree / "copied.txt"))
    assert not (tree / "gone.txt").is_symlink() and not (tree / "moved.txt").is_symlink()
    assert (tree / "docs" / "moved.txt").is_symlink() and (tree / "copied copy.txt").is_symlink()
    assert (tree / "notes.txt").read_text() == kept and not (tree / "notes.txt").is_symlink()
    # A plain file goes as before.
    folder.delete(root, str(tree / "notes.txt"))
    assert not (tree / "notes.txt").exists()


def test_a_path_hermes_reads_as_another_file_deletes_nothing(tree):
    folder = wf.LocalWorkspace(lambda raw: str(tree / "notes.txt") if raw.startswith("/box/") else raw)
    with pytest.raises(wf.WorkspaceError) as exc:
        folder.delete(str(tree), "/box/other.txt")
    assert exc.value.status == 409 and (tree / "notes.txt").exists()


# --- Artifacts: Delete from Host on an SSH machine --------------------------------


def _agreed(checked):
    return [{"id": file["id"], "version": file["version"]} for file in checked if "version" in file]


@pytest.mark.parametrize("shell", [_LocalShell, _BsdShell])
def test_ssh_checks_and_deletes_artifacts_as_this_host_does(tree, shell):
    remote, real = wf.SshWorkspace(shell(tree)), tree.resolve()
    odd = tree / "it's $(a) \"b\" \t c.txt"
    odd.write_text("12345")
    (tree / "link.txt").symlink_to(tree / "notes.txt")
    (tree / "dangling.txt").symlink_to(tree / "nowhere")
    (tree / wf.SAVED_COPIES_DIR).mkdir()
    (tree / wf.SAVED_COPIES_DIR / "a.txt").write_text("copy")
    ids = [str(tree / name) for name in (odd.name, "link.txt", "dangling.txt", "docs", ".env", "gone.txt",
                                         f"{wf.SAVED_COPIES_DIR}/a.txt", "nofolder/x.txt")] + ["relative.txt"]
    checked = remote.check_artifacts(ids)["files"]
    assert [file["id"] for file in checked] == ids
    assert [file.get("refused") for file in checked] == [None, None, None, "not_file", "protected", "gone",
                                                         "saved_copy", "gone", "failed"]
    assert checked[0]["path"] == str(real / odd.name) and checked[0]["size"] == 5 and checked[0]["link"] is False
    assert checked[1]["path"] == str(real / "link.txt") and checked[1]["link"] is True
    done = remote.delete_artifacts(_agreed(checked))["results"]
    assert [result["status"] for result in done] == ["deleted"] * 3
    assert not odd.exists() and not (tree / "link.txt").is_symlink() and (tree / "notes.txt").exists()
    assert (tree / ".env").exists() and (tree / "docs").is_dir() and (tree / wf.SAVED_COPIES_DIR / "a.txt").exists()


def test_ssh_keeps_a_file_replaced_before_or_during_the_delete(tree):
    remote = ssh(tree)
    first, second = tree / "a.txt", tree / "b.txt"
    first.write_text("one")
    second.write_text("two")
    agreed = _agreed(remote.check_artifacts([str(first), str(second)])["files"])
    (tree / "new").write_text("one")
    os.replace(tree / "new", first)
    execute = remote._fs._execute

    def racing(command, **kwargs):
        if "rm -f" in command:
            (tree / "new").write_text("two")
            os.replace(tree / "new", second)
        return execute(command, **kwargs)

    remote._fs._execute = racing
    assert [result["status"] for result in remote.delete_artifacts(agreed)["results"]] == ["changed", "changed"]
    assert first.exists() and second.exists()


def test_an_ssh_machine_that_never_answers_leaves_the_result_unknown(tree):
    remote = ssh(tree)
    (tree / "a.txt").write_text("one")
    agreed = _agreed(remote.check_artifacts([str(tree / "a.txt")])["files"])
    execute = remote._fs._execute

    def lost(command, **kwargs):
        answer = execute(command, **kwargs)
        if "rm -f" in command:
            raise TimeoutError
        return answer

    remote._fs._execute = lost
    assert remote.delete_artifacts(agreed)["results"] == [{"id": str(tree / "a.txt"), "status": "unknown"}]


# --- Names that end in a space or a line break ------------------------------------
# Hermes trims a path before it looks, and $(...) drops the line breaks that end
# what it prints: either way the name left is another file's.


def _as_hermes_trims(raw):
    return os.path.realpath(os.path.expanduser(raw.strip()))


def _twins(tree, tail):
    """A folder whose name ends in ``tail``, beside one with the same name without it."""
    own, twin = tree / f"box{tail}", tree / "box"
    for folder in (own, twin):
        (folder / "sub").mkdir(parents=True)
        (folder / "a.txt").write_text(folder.name)
        (folder / "sub" / "b.txt").write_text(folder.name)
    return own, twin


def _files(folder):
    return {str(path.relative_to(folder)): path.read_text() if path.is_file() else None for path in folder.rglob("*")}


def _workspace(tree, kind):
    return wf.LocalWorkspace(_as_hermes_trims) if kind == "local" else wf.SshWorkspace(kind(tree))


@pytest.mark.parametrize("above", [False, True])
@pytest.mark.parametrize("tail", ["\n", "\n\n", " "])
@pytest.mark.parametrize("kind", ["local", _LocalShell, _BsdShell])
def test_every_change_stays_in_the_folder_named_not_the_one_beside_it(tree, kind, tail, above):
    own, twin = _twins(tree, tail)
    before, folder = _files(twin), _workspace(tree, kind)
    root, at = str(tree if above else own), str(own)
    assert {entry["path"] for entry in folder.list_dir(root, at)["entries"]} \
        == {str(own.resolve() / "a.txt"), str(own.resolve() / "sub")}
    folder.save(root, f"{at}/a.txt", "edited", None)
    folder.new_file(root, at, "new.txt", "n")
    folder.upload(root, at, "up.bin", b"u")
    folder.mkdir(root, at, "made")
    folder.duplicate(root, f"{at}/a.txt")
    folder.duplicate(root, f"{at}/sub")
    folder.move(root, f"{at}/new.txt", f"{at}/made", "moved.txt")
    folder.delete(root, f"{at}/sub")
    assert _files(own) == {"a.txt": "edited", "a copy.txt": "edited", "up.bin": "u", "made": None,
                           "made/moved.txt": "n", "sub copy": None, "sub copy/b.txt": own.name}
    checked = folder.check_artifacts([f"{at}/a.txt"])["files"]
    assert checked[0]["path"] == str(own.resolve() / "a.txt")
    assert folder.delete_artifacts(_agreed(checked))["results"][0]["status"] == "deleted"
    assert not (own / "a.txt").exists() and _files(twin) == before


@pytest.mark.parametrize("tail", ["\n", " "])
@pytest.mark.parametrize("kind", ["local", _LocalShell, _BsdShell])
def test_a_file_whose_name_ends_in_a_space_goes_itself_never_the_one_without_it(tree, kind, tail):
    folder, root = _workspace(tree, kind), str(tree)
    twin = tree / "plan.txt"
    twin.write_text("keep")
    for name in ("one", "two", "three", "four"):
        (tree / f"{name}.txt{tail}").write_text(name)
        (tree / f"{name}.txt").write_text("keep")
    folder.delete(root, f"{tree}/one.txt{tail}")
    folder.move(root, f"{tree}/two.txt{tail}", str(tree / "docs"), "two.txt")
    folder.duplicate(root, f"{tree}/three.txt{tail}", str(tree / "docs"))
    checked = folder.check_artifacts([f"{tree}/four.txt{tail}"])["files"]
    assert checked[0]["path"] == f"{tree.resolve()}/four.txt{tail}" and checked[0]["size"] == len("four")
    assert folder.delete_artifacts(_agreed(checked))["results"][0]["status"] == "deleted"
    assert [(tree / f"{name}.txt{tail}").exists() for name in ("one", "two", "three", "four")] == [False, False, True, False]
    assert {(tree / f"{name}.txt").read_text() for name in ("one", "two", "three", "four")} == {"keep"}
    assert (tree / "docs" / "two.txt").read_text() == "two"
    # Without a file of its own, the name is gone: never the other one.
    with pytest.raises(wf.WorkspaceError) as exc:
        folder.delete(root, f"{twin}{tail}")
    assert exc.value.status == 404 and twin.read_text() == "keep"
    assert folder.check_artifacts([f"{twin}{tail}"])["files"] == [{"id": f"{twin}{tail}", "refused": "gone"}]


@pytest.mark.parametrize("tail", [" ", "\t", "\n"])
@pytest.mark.parametrize("kind", ["local", _LocalShell])
def test_a_file_hermes_reads_as_another_is_never_saved_over(tree, kind, tail):
    # Hermes' file route trims, so the text on screen is notes.txt's.
    own = tree / f"notes.txt{tail}"
    own.write_text("mine")
    with pytest.raises(wf.WorkspaceError) as exc:
        _workspace(tree, kind).save(str(tree), str(own), "nothing here\n", own.stat().st_mtime)
    assert "a space, tab or line break" in str(exc.value)
    assert exc.value.status == 409 and own.read_text() == "mine" and (tree / "notes.txt").read_text() == "nothing here\n"


@pytest.mark.parametrize("kind", ["local", _LocalShell])
def test_a_secrets_name_with_a_space_after_it_is_still_refused(tree, kind):
    secret = tree / ".env "
    secret.write_text("KEY=1")
    folder = _workspace(tree, kind)
    with pytest.raises(wf.WorkspaceError) as exc:
        folder.duplicate(str(tree), str(secret))
    assert exc.value.status == 403
    assert folder.check_artifacts([str(secret)])["files"] == [{"id": str(secret), "refused": "protected"}]


@pytest.mark.parametrize("shell", [_LocalShell, _BsdShell])
def test_ssh_follows_a_link_into_a_folder_whose_name_ends_in_a_line_break(tree, shell):
    own, twin = _twins(tree, "\n")
    before = _files(twin)
    (own / "sub" / "to-file").symlink_to("../a.txt")
    (own / "sub" / "to-folder").symlink_to(own)
    (own / "out").symlink_to(twin / "a.txt")
    remote = wf.SshWorkspace(shell(tree))
    remote.save(str(own), f"{own}/sub/to-file", "through", None)
    remote.new_file(str(own), f"{own}/sub/to-folder", "in.txt", "i")
    assert (own / "a.txt").read_text() == "through" and (own / "in.txt").read_text() == "i"
    # The folder beside it isn't inside this one.
    with pytest.raises(wf.WorkspaceError) as exc:
        remote.save(str(own), f"{own}/out", "lost", None)
    assert exc.value.status == 403 and _files(twin) == before


def test_moving_or_duplicating_a_link_from_outside_the_folder_is_refused(tree):
    folder, root = _as_hermes_reads(tree), str(tree / "docs")
    link = tree / "outside-link"
    link.symlink_to(tree / "docs" / "guide.md")
    before = _files(tree / "docs")
    for change in (lambda: folder.move(root, str(link), root, "moved.md"), lambda: folder.duplicate(root, str(link))):
        with pytest.raises(wf.WorkspaceError) as exc:
            change()
        assert exc.value.status == 403
    assert link.is_symlink() and _files(tree / "docs") == before
    # The same file by its own path still moves.
    folder.move(root, str(tree / "docs" / "guide.md"), root, "moved.md")
    assert (tree / "docs" / "moved.md").exists()


def test_a_slow_ssh_delete_still_answers_within_its_request(tree, monkeypatch):
    remote, target = ssh(tree), tree / "a.txt"
    target.write_text("one")
    agreed = _agreed(remote.check_artifacts([str(target)])["files"])
    execute, clock, asked = remote._fs._execute, [100.0], []
    monkeypatch.setattr(wf.time, "monotonic", lambda: clock[0])

    def slow(command, **kwargs):
        asked.append(("rm -f" in command, kwargs["timeout"]))
        clock[0] += took
        return execute(command, **kwargs)

    remote._fs._execute = slow
    # Held up past its own limit (another command had the connection): nothing is sent to delete.
    took = 20
    assert remote.delete_artifacts(agreed)["results"] == [{"id": str(target), "status": "failed"}]
    assert target.exists() and [deleting for deleting, _ in asked] == [False]
    asked.clear()
    took = 11
    assert remote.delete_artifacts(agreed)["results"] == [{"id": str(target), "status": "deleted"}]
    assert [deleting for deleting, _ in asked] == [False, True] and took + asked[1][1] < 30


def test_an_ssh_machine_that_cant_be_asked_deletes_nothing_and_says_so(tree):
    remote, target = ssh(tree), tree / "a.txt"
    target.write_text("one")
    agreed = _agreed(remote.check_artifacts([str(target)])["files"])
    remote._fs._execute = lambda command, **kwargs: {"output": "", "returncode": 255}
    assert remote.delete_artifacts(agreed)["results"] == [{"id": str(target), "status": "failed"}]
    assert target.exists()


@pytest.mark.parametrize("tail", ["\n", " "])
@pytest.mark.parametrize("kind", ["local", _LocalShell])
def test_a_move_that_keeps_the_name_keeps_it_whole(tree, kind, tail):
    folder, root, name = _workspace(tree, kind), str(tree), f"plan.txt{tail}"
    for where in (tree, tree / "docs"):
        (where / "plan.txt").write_text("keep")
    (tree / name).write_text("mine")
    # Onto itself, then into another folder: never over the one without the space.
    folder.move(root, str(tree / name), root, name, overwrite=True)
    assert (tree / name).read_text() == "mine" and (tree / "plan.txt").read_text() == "keep"
    folder.move(root, str(tree / name), str(tree / "docs"), name, overwrite=True)
    assert (tree / "docs" / name).read_text() == "mine" and (tree / "docs" / "plan.txt").read_text() == "keep"
    # A name typed by a person is still trimmed.
    folder.move(root, str(tree / "docs" / name), root, " new.txt ")
    assert (tree / "new.txt").read_text() == "mine"


def test_a_deep_path_of_names_that_end_in_a_space_is_just_not_there(tree):
    with pytest.raises(wf.WorkspaceError) as exc:
        _workspace(tree, "local").delete(str(tree), str(tree) + "/d " * 1200)
    assert exc.value.status in (403, 404)
