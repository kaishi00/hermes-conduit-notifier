"""Unit tests for live card frame history ring (live_frame_store) and
local media-uri normalization polish (Windows ~\\ paths, overlong local note)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import card_schema  # noqa: E402
import live_frame_store  # noqa: E402


_PNG_1 = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24 + b"frame1"


def test_windows_home_relative_backslash_paths_and_overlong_local_note():
    notes: list[str] = []
    cards = card_schema.normalize_cards([
        {
            "type": "media",
            "title": "Win home",
            "source": {"name": "Host"},
            "media": [
                {"kind": "image", "url": r"MEDIA:~\screenshots\shot.png"},
                {"kind": "image", "url": r"~\images\frame (1).jpg"},
                {"kind": "image", "url": r"MEDIA:~\..\outside\nope.png"},
                {"kind": "image", "url": "MEDIA:/" + ("a" * 510) + ".png"},
            ],
        }
    ], notes)
    assert len(cards) == 1
    assert [item["url"] for item in cards[0]["media"]] == [
        "MEDIA:~/screenshots/shot.png",
        "MEDIA:~/images/frame (1).jpg",
    ]
    assert any("over 500 characters" in note for note in notes), notes


def test_live_frame_ring_survives_in_place_overwrites_and_caps_at_max(tmp_path):
    home = tmp_path / "hermes"
    shot = home / "screenshots" / "current.png"
    shot.parent.mkdir(parents=True, exist_ok=True)

    # Write 14 frames overwriting the exact same path in place.
    ring = []
    for idx in range(1, 15):
        payload = b"\x89PNG\r\n\x1a\n" + f"step-{idx:02d}-".encode() + (b"x" * idx)
        shot.write_bytes(payload)
        ring = live_frame_store.record_frame(
            hermes_home=home,
            session_id="sess-1",
            live_name="browser-run",
            source_path=shot,
            mtime_ms=1_000_000 + idx * 1000,
            max_bytes=16 * 1024 * 1024,
            label=f"Step {idx}",
            now=1_734_365_000 + idx * 10,
        )

    assert len(ring) == live_frame_store.MAX_FRAMES
    assert [frame["label"] for frame in ring] == [f"Step {idx}" for idx in range(3, 15)]

    # Verify every archived frame still holds its original distinct bytes on disk.
    paths = [Path(card_schema.local_media_path(frame["url"])) for frame in ring]
    assert len(set(paths)) == live_frame_store.MAX_FRAMES
    for offset, path in enumerate(paths, start=3):
        assert path.is_file()
        assert f"step-{offset:02d}-".encode() in path.read_bytes()

    # Evicted frames (1 and 2) were removed from disk.
    scope_dir = paths[0].parent
    archived_pngs = list(scope_dir.glob("*.png"))
    assert len(archived_pngs) == live_frame_store.MAX_FRAMES


def test_live_frame_ring_deduplicates_unchanged_source_and_updates_label(tmp_path):
    home = tmp_path / "hermes"
    shot = home / "screenshots" / "same.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(_PNG_1)

    r1 = live_frame_store.record_frame(
        hermes_home=home, session_id="s1", live_name="screen",
        source_path=shot, mtime_ms=5000, max_bytes=1024 * 1024, label="First label", now=100,
    )
    r2 = live_frame_store.record_frame(
        hermes_home=home, session_id="s1", live_name="screen",
        source_path=shot, mtime_ms=5000, max_bytes=1024 * 1024, label="Updated label", now=105,
    )
    assert len(r1) == 1
    assert len(r2) == 1
    assert r2[0]["label"] == "Updated label"
