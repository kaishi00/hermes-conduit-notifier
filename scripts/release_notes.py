#!/usr/bin/env python3
"""Change notes in, plugin versions out.

A pull request never edits the plugin version. It adds a note in changes/
(changes/README.md has the format) and .github/workflows/release.yml turns
the notes on main into the next version after it merges: plugin.yaml and
dashboard/manifest.json take the new number, the notes become its entry on
top of CHANGELOG.md, and the notes go. A note with a New and improved line
makes a minor version, one with only Fixes or Security a patch. Two PRs
used to pick the same next number and then conflict on the same three
lines; separate note files can't.

    release_notes.py release            fold the notes into the next version
                                        (prints it; prints nothing if there
                                        are no notes)
    release_notes.py check --base REF   a PR's checks: no version edits since
                                        REF, every note readable

Standard library only: CI runs it before installing anything.
"""

import argparse
import datetime
import json
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
NOTES = "changes"
SECTIONS = ["Security", "Fixes", "New and improved"]
YAML_VERSION = re.compile(r"^(version:[ \t]*)[\"']?([0-9]+\.[0-9]+\.[0-9]+)[\"']?[ \t]*$", re.MULTILINE)
MANIFEST_VERSION = re.compile(r"(\"version\"\s*:\s*\")([^\"]*)(\")")
HEADING = re.compile(r"^## ([0-9]+\.[0-9]+\.[0-9]+) \(", re.MULTILINE)
HOW = (f"A PR never edits the plugin version: add a note in {NOTES}/ instead "
       f"({NOTES}/README.md), and the version, the manifest and CHANGELOG.md follow "
       "on their own once it merges.")


class NoteError(ValueError):
    pass


def note_files(root=ROOT):
    """The notes in changes/. Anything else there (a folder, a .txt) would
    never ship, so it's refused rather than skipped."""
    folder = pathlib.Path(root) / NOTES
    if not folder.is_dir():
        return []
    stray = sorted(path.name for path in folder.iterdir()
                   if not (path.is_file() and path.suffix == ".md"))
    if stray:
        raise NoteError(f"{NOTES}/ holds only notes, one <topic>.md per PR, directly in it: "
                        f"{', '.join(stray)} would never ship")
    return sorted(path for path in folder.glob("*.md") if path.name != "README.md")


def parse_note(text, name="note"):
    """{section: [lines]} for one note, in SECTIONS order. A line starts with
    `- `; a change may wrap onto lines indented two spaces."""
    sections = {}
    current = None
    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            continue
        if line.startswith("### "):
            current = line[4:].strip()
            if current not in SECTIONS:
                raise NoteError(f"{name}: sections are {', '.join(SECTIONS)}; got {current!r}")
            if current in sections:
                raise NoteError(f"{name}: {current} comes once")
            sections[current] = []
        elif line.startswith("- ") and line[2:].strip():
            if current is None:
                raise NoteError(f"{name}: a change outside a section: {line!r}. "
                                f"Start with ### Fixes, ### New and improved or ### Security")
            sections[current].append(line.rstrip())
        elif line.startswith("  ") and line.lstrip().startswith("- "):
            raise NoteError(f"{name}: {line!r} is a sub-point, which Conduit can't show: "
                            "make it a change of its own")
        elif line.startswith("  ") and current and sections[current]:
            sections[current][-1] += "\n" + line.rstrip()
        else:
            raise NoteError(f"{name}: unexpected line {line!r}: a note holds ### sections "
                            "and `- ` lines, as a CHANGELOG.md entry does")
    if not any(sections.values()):
        raise NoteError(f"{name} has no changes")
    empty = [section for section, lines in sections.items() if not lines]
    if empty:
        raise NoteError(f"{name}: {', '.join(empty)} is empty: leave it out")
    return sections


def read_notes(root=ROOT):
    """[(path, sections)], every note checked."""
    found, problems = [], []
    for path in note_files(root):
        name = f"{NOTES}/{path.name}"
        try:
            found.append((path, parse_note(path.read_text(encoding="utf-8"), name)))
        except NoteError as error:
            problems.append(str(error))
        except UnicodeDecodeError as error:
            problems.append(f"{name} can't be read as UTF-8 text: {error}")
        except OSError as error:
            problems.append(f"{name} can't be read: {error}")
    if problems:
        raise NoteError("\n".join(problems))
    return found


def next_version(version, sections):
    major, minor, patch = (int(part) for part in version.split("."))
    if sections.get("New and improved"):
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def merged(notes):
    """The notes' lines, one {section: [lines]} in SECTIONS order."""
    out = {}
    for _, sections in notes:
        for section in SECTIONS:
            out.setdefault(section, []).extend(sections.get(section, []))
    return {section: lines for section, lines in out.items() if lines}


def entry(version, date, sections):
    parts = [f"## {version} ({date})", ""]
    for section in SECTIONS:
        if sections.get(section):
            parts += [f"### {section}", "", *sections[section], ""]
    return "\n".join(parts) + "\n"


def with_entry(changelog, text):
    """CHANGELOG.md with `text` above its newest entry."""
    found = HEADING.search(changelog)
    if not found:
        return changelog.rstrip("\n") + "\n\n" + text
    return changelog[:found.start()] + text + changelog[found.start():]


def yaml_version(text):
    found = YAML_VERSION.search(text)
    if not found:
        raise NoteError("plugin.yaml has no `version: X.Y.Z` line")
    return found.group(2)


def manifest_version(text, where="dashboard/manifest.json"):
    try:
        data = json.loads(text)
    except ValueError as error:
        raise NoteError(f"{where} isn't valid JSON: {error}") from None
    if not isinstance(data, dict):
        raise NoteError(f"{where} isn't a JSON object")
    version = data.get("version")
    if not isinstance(version, str) or not version:
        raise NoteError(f"{where} has no version string")
    return version


def release(root=ROOT, today=None):
    """Fold the notes into the next version and remove them. Returns the
    version, or None when there are no notes."""
    root = pathlib.Path(root)
    notes = read_notes(root)
    if not notes:
        return None
    sections = merged(notes)
    plugin_yaml = _read(root, "plugin.yaml")
    version = next_version(yaml_version(plugin_yaml), sections)
    manifest = _read(root, "dashboard/manifest.json")
    manifest_version(manifest)
    new_manifest = MANIFEST_VERSION.sub(lambda m: m.group(1) + version + m.group(3), manifest, count=1)
    if manifest_version(new_manifest) != version:
        raise NoteError("dashboard/manifest.json's top-level version didn't take the new number")
    date = (today or datetime.datetime.now(datetime.timezone.utc).date()).isoformat()
    changelog = _read(root, "CHANGELOG.md")

    (root / "plugin.yaml").write_text(
        YAML_VERSION.sub(lambda m: m.group(1) + version, plugin_yaml, count=1), encoding="utf-8")
    (root / "dashboard" / "manifest.json").write_text(new_manifest, encoding="utf-8")
    (root / "CHANGELOG.md").write_text(with_entry(changelog, entry(version, date, sections)), encoding="utf-8")
    for path, _ in notes:
        path.unlink()
    return version


def _at(ref, path, root):
    try:
        return subprocess.run(["git", "show", f"{ref}:{path}"], cwd=root, check=True,
                              capture_output=True, text=True).stdout
    except subprocess.CalledProcessError:
        return None


def _read(root, path):
    try:
        return (root / path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise NoteError(f"{path} can't be read: {error}") from None


def version_edits(root, base):
    """What a PR changed in the version lines since `base`, as messages, each
    followed by HOW. A file that can't be read is named among them, so an edit
    already found still shows when a later file is gone."""
    root = pathlib.Path(root)
    problems = []
    old_yaml, old_manifest, old_log = (_at(base, path, root) for path in
                                       ("plugin.yaml", "dashboard/manifest.json", "CHANGELOG.md"))
    if old_yaml is None:
        raise NoteError(f"can't read plugin.yaml at {base}")

    def now(path):
        try:
            return _read(root, path)
        except NoteError as error:
            problems.append(str(error))
            return None

    was, yaml_now = yaml_version(old_yaml), now("plugin.yaml")
    if yaml_now is not None and yaml_version(yaml_now) != was:
        problems.append(f"plugin.yaml's version changed ({was} to {yaml_version(yaml_now)}). {HOW}")
    if old_manifest is not None and (manifest_now := now("dashboard/manifest.json")) is not None:
        try:
            was_m = manifest_version(old_manifest, f"dashboard/manifest.json at {base}")
            now_m = manifest_version(manifest_now)
        except NoteError as error:
            problems.append(str(error))
        else:
            if now_m != was_m:
                problems.append(f"dashboard/manifest.json's version changed ({was_m} to {now_m}). {HOW}")
    if old_log is not None and (log_now := now("CHANGELOG.md")) is not None:
        old_versions, versions = HEADING.findall(old_log), HEADING.findall(log_now)
        old_set, now_set = set(old_versions), set(versions)
        added = [v for v in versions if v not in old_set]
        if added:
            problems.append(f"CHANGELOG.md has a new entry ({', '.join(added)}). {HOW}")
        gone = [v for v in old_versions if v not in now_set]
        if gone:
            problems.append(f"CHANGELOG.md lost an entry ({', '.join(gone)}): Conduit shows "
                            f"it to hosts still below that version. {HOW}")
    return problems


def _errors(lines):
    """GitHub annotations, on stderr so the release workflow's $(...) doesn't
    swallow them. A workflow command's text escapes %, CR and LF."""
    for line in lines:
        text = line.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::error::{text}", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("release")
    check = sub.add_parser("check")
    check.add_argument("--base", required=True, help="the PR's base commit")
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args(argv)
    if args.command == "release":
        try:
            version = release(args.root)
        except NoteError as error:
            _errors(str(error).splitlines())
            return 1
        if version:
            print(version)
        return 0
    # Every problem at once: the version edits and the notes.
    problems, notes = [], []
    try:
        problems = version_edits(args.root, args.base)
    except NoteError as error:
        problems = str(error).splitlines()
    try:
        notes = read_notes(args.root)
    except NoteError as error:
        problems += str(error).splitlines()
    if problems:
        _errors(problems)
        return 1
    print(f"No version edits; {len(notes)} change note(s) readable.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
