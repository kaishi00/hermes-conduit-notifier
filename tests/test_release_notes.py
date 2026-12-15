"""scripts/release_notes.py: change notes become the next plugin version after
a merge (.github/workflows/release.yml), and a PR that edits the version
itself fails CI."""

import datetime
import importlib.util
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("release_notes", ROOT / "scripts" / "release_notes.py")
release_notes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_notes)

CHANGELOG = """# Conduit plugin changelog

Intro text.

## 1.4.2 (2026-12-01)

### Fixes

- An older fix.
"""
MANIFEST = {"name": "conduit_push", "version": "1.4.2", "tab": {"path": "/conduit"}}
TODAY = datetime.date(2026, 12, 12)


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "dashboard").mkdir()
    (tmp_path / "changes").mkdir()
    (tmp_path / "plugin.yaml").write_text("name: conduit_push\nmanifest_version: 1\nversion: 1.4.2\nkind: standalone\n")
    (tmp_path / "dashboard" / "manifest.json").write_text(json.dumps(MANIFEST, indent=2) + "\n")
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    shutil.copy(ROOT / "changes" / "README.md", tmp_path / "changes" / "README.md")
    return tmp_path


def note(repo, name, text):
    (repo / "changes" / name).write_text(text)


def test_no_notes_releases_nothing(repo):
    assert release_notes.release(repo, TODAY) is None
    assert (repo / "CHANGELOG.md").read_text() == CHANGELOG


def test_fixes_make_a_patch_with_its_entry_on_top(repo):
    note(repo, "a.md", "### Fixes\n\n- Calls ring again.\n")
    assert release_notes.release(repo, TODAY) == "1.4.3"
    assert "version: 1.4.3\n" in (repo / "plugin.yaml").read_text()
    manifest = json.loads((repo / "dashboard" / "manifest.json").read_text())
    assert manifest["version"] == "1.4.3" and manifest["tab"] == {"path": "/conduit"}
    log = (repo / "CHANGELOG.md").read_text()
    assert log.startswith("# Conduit plugin changelog\n\nIntro text.\n\n## 1.4.3 (2026-12-12)\n\n"
                          "### Fixes\n\n- Calls ring again.\n\n## 1.4.2 (2026-12-01)")
    assert not (repo / "changes" / "a.md").exists()
    assert (repo / "changes" / "README.md").exists()


def test_new_and_improved_makes_a_minor_and_notes_merge_by_section(repo):
    note(repo, "b.md", "### New and improved\n\n- Studio answers notes.\n")
    note(repo, "a.md", "### Security\n\n- Tokens stay sealed.\n\n### Fixes\n\n- A long fix\n  that wraps.\n")
    note(repo, "c.md", "### Fixes\n\n- Another fix.\n")
    assert release_notes.release(repo, TODAY) == "1.5.0"
    log = (repo / "CHANGELOG.md").read_text()
    top = log[log.index("## 1.5.0"):log.index("## 1.4.2")]
    assert top == ("## 1.5.0 (2026-12-12)\n\n### Security\n\n- Tokens stay sealed.\n\n"
                   "### Fixes\n\n- A long fix\n  that wraps.\n- Another fix.\n\n"
                   "### New and improved\n\n- Studio answers notes.\n\n")
    assert release_notes.note_files(repo) == []


def test_the_real_changelog_stays_readable_after_a_release(tmp_path):
    for path in ("plugin.yaml", "CHANGELOG.md", "dashboard/manifest.json", "changes/README.md"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / path, tmp_path / path)
    note(tmp_path, "x.md", "### Fixes\n\n- Something.\n")
    version = release_notes.release(tmp_path, TODAY)
    log = (tmp_path / "CHANGELOG.md").read_text()
    assert log.index(f"## {version} (2026-12-12)") < log.index("\n## ", log.index(f"## {version}") + 1)
    assert release_notes.yaml_version((tmp_path / "plugin.yaml").read_text()) == version
    assert release_notes.manifest_version((tmp_path / "dashboard" / "manifest.json").read_text()) == version


@pytest.mark.parametrize("text, problem", [
    ("- No section.\n", "outside a section"),
    ("### Changes\n\n- Unknown section.\n", "sections are"),
    ("### Fixes\n\n", "no changes"),
    ("### Fixes\n- One.\n### Fixes\n- Two.\n", "comes once"),
    ("### Fixes\n\nSome prose.\n", "unexpected line"),
    ("### Fixes\n\n### New and improved\n\n- One.\n", "Fixes is empty"),
    ("## 1.0.0 (2026-01-01)\n\n### Fixes\n\n- Heading too.\n", "unexpected line"),
    ("### Fixes\n\n- A change\n  - with a sub-point.\n", "sub-point"),
])
def test_a_note_conduit_cant_read_is_refused(repo, text, problem):
    note(repo, "bad.md", text)
    with pytest.raises(release_notes.NoteError, match=problem):
        release_notes.release(repo, TODAY)
    assert (repo / "CHANGELOG.md").read_text() == CHANGELOG


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(repo), "PATH": "/usr/bin:/bin"})


@pytest.fixture
def git_repo(repo):
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


def test_a_pr_with_a_note_passes_the_check(git_repo, capsys):
    note(git_repo, "fix.md", "### Fixes\n\n- Calls ring again.\n")
    assert release_notes.main(["--root", str(git_repo), "check", "--base", "HEAD"]) == 0
    assert "1 change note" in capsys.readouterr().out


@pytest.mark.parametrize("stray", ["note.txt", "sub/note.md"])
def test_a_note_that_would_never_ship_fails_the_check(git_repo, capsys, stray):
    (git_repo / "changes" / stray).parent.mkdir(exist_ok=True)
    (git_repo / "changes" / stray).write_text("### Fixes\n\n- Lost.\n")
    assert release_notes.main(["--root", str(git_repo), "check", "--base", "HEAD"]) == 1
    assert "would never ship" in capsys.readouterr().err


@pytest.mark.parametrize("edit, says", [
    (lambda r: (r / "plugin.yaml").write_text((r / "plugin.yaml").read_text().replace("1.4.2", "1.4.3")),
     "plugin.yaml's version changed"),
    (lambda r: (r / "dashboard" / "manifest.json").write_text(
        (r / "dashboard" / "manifest.json").read_text().replace("1.4.2", "1.5.0")),
     "manifest.json's version changed"),
    (lambda r: (r / "CHANGELOG.md").write_text(
        CHANGELOG.replace("## 1.4.2", "## 1.4.3 (2026-12-12)\n\n### Fixes\n\n- Mine.\n\n## 1.4.2")),
     "CHANGELOG.md has a new entry"),
    (lambda r: (r / "CHANGELOG.md").write_text(CHANGELOG.split("## 1.4.2")[0]),
     "CHANGELOG.md lost an entry"),
])
def test_a_pr_that_bumps_the_version_fails_the_check(git_repo, capsys, edit, says):
    edit(git_repo)
    assert release_notes.main(["--root", str(git_repo), "check", "--base", "HEAD"]) == 1
    err = capsys.readouterr().err
    assert says in err and "add a note in changes/" in err


def test_fixing_an_old_changelog_line_is_not_a_version_edit(git_repo):
    (git_repo / "CHANGELOG.md").write_text(CHANGELOG.replace("An older fix.", "An older fix, reworded."))
    assert release_notes.main(["--root", str(git_repo), "check", "--base", "HEAD"]) == 0


def test_a_bad_note_fails_the_check(git_repo, capsys):
    note(git_repo, "bad.md", "Just prose.\n")
    assert release_notes.main(["--root", str(git_repo), "check", "--base", "HEAD"]) == 1
    assert "changes/bad.md" in capsys.readouterr().err


def test_the_check_reports_a_version_edit_and_a_bad_note_together(git_repo, capsys):
    (git_repo / "plugin.yaml").write_text((git_repo / "plugin.yaml").read_text().replace("1.4.2", "1.4.3"))
    note(git_repo, "bad.md", "Just prose.\n")
    assert release_notes.main(["--root", str(git_repo), "check", "--base", "HEAD"]) == 1
    err = capsys.readouterr().err
    assert "plugin.yaml's version changed" in err and "changes/bad.md" in err


def test_a_note_that_isnt_utf8_is_named(git_repo, capsys):
    (git_repo / "changes" / "latin.md").write_bytes("### Fixes\n\n- Caf\xe9.\n".encode("latin-1"))
    assert release_notes.main(["--root", str(git_repo), "check", "--base", "HEAD"]) == 1
    assert "changes/latin.md can't be read" in capsys.readouterr().err


@pytest.mark.parametrize("gone", ["dashboard/manifest.json", "CHANGELOG.md"])
def test_a_version_edit_still_shows_when_a_later_file_is_gone(git_repo, capsys, gone):
    (git_repo / "plugin.yaml").write_text((git_repo / "plugin.yaml").read_text().replace("1.4.2", "1.4.3"))
    (git_repo / gone).unlink()
    assert release_notes.main(["--root", str(git_repo), "check", "--base", "HEAD"]) == 1
    err = capsys.readouterr().err
    assert "plugin.yaml's version changed" in err and f"{gone} can't be read" in err


@pytest.mark.parametrize("broken", ["{\"version\": ", "[1, 2]", "{}", "{\"version\": 3}"])
def test_a_broken_manifest_is_a_problem_not_a_crash(git_repo, capsys, broken):
    """#1542: a manifest that isn't a JSON object with a version is reported
    with the rest."""
    (git_repo / "plugin.yaml").write_text((git_repo / "plugin.yaml").read_text().replace("1.4.2", "1.4.3"))
    (git_repo / "dashboard" / "manifest.json").write_text(broken)
    assert release_notes.main(["--root", str(git_repo), "check", "--base", "HEAD"]) == 1
    err = capsys.readouterr().err
    assert "plugin.yaml's version changed" in err
    assert "dashboard/manifest.json isn't" in err or "dashboard/manifest.json has no version" in err


def test_a_release_with_a_broken_manifest_fails_cleanly(repo, capsys):
    note(repo, "a.md", "### Fixes\n\n- Calls ring again.\n")
    (repo / "dashboard" / "manifest.json").write_text("{")
    assert release_notes.main(["--root", str(repo), "release"]) == 1
    assert "dashboard/manifest.json isn't valid JSON" in capsys.readouterr().err
    assert (repo / "plugin.yaml").read_text().count("1.4.2") == 1  # nothing written


def test_a_release_with_no_manifest_fails_cleanly(repo, capsys):
    note(repo, "a.md", "### Fixes\n\n- Calls ring again.\n")
    (repo / "dashboard" / "manifest.json").unlink()
    assert release_notes.main(["--root", str(repo), "release"]) == 1
    assert "dashboard/manifest.json can't be read" in capsys.readouterr().err
    assert (repo / "plugin.yaml").read_text().count("1.4.2") == 1


def test_a_note_that_cant_be_opened_isnt_called_bad_utf8(git_repo, capsys, monkeypatch):
    note(git_repo, "locked.md", "### Fixes\n\n- Mine.\n")
    read_text = pathlib.Path.read_text

    def refuse(path, *args, **kwargs):
        if path.name == "locked.md":
            raise PermissionError("Permission denied")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", refuse)
    assert release_notes.main(["--root", str(git_repo), "check", "--base", "HEAD"]) == 1
    err = capsys.readouterr().err
    assert "changes/locked.md can't be read: Permission denied" in err and "UTF-8" not in err


def test_annotation_text_is_escaped(capsys):
    release_notes._errors(["50%0A done"])
    assert capsys.readouterr().err == "::error::50%250A done\n"
