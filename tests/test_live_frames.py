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


def test_live_frame_ring_records_same_size_same_mtime_content_change(tmp_path):
    """Coarse-mtime filesystems may repeat mtime_ms on rapid same-size
    overwrites; SHA-256 dedup must still record both distinct frames."""
    home = tmp_path / "hermes"
    shot = home / "screenshots" / "counter.png"
    shot.parent.mkdir(parents=True, exist_ok=True)

    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"counter=001")
    r1 = live_frame_store.record_frame(
        hermes_home=home, session_id="s1", live_name="screen",
        source_path=shot, mtime_ms=5000, max_bytes=1024 * 1024, label="Tick 1", now=100,
    )
    # Overwrite with identical byte length and identical mtime_ms, different content.
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"counter=002")
    r2 = live_frame_store.record_frame(
        hermes_home=home, session_id="s1", live_name="screen",
        source_path=shot, mtime_ms=5000, max_bytes=1024 * 1024, label="Tick 2", now=100,
    )
    assert len(r1) == 1
    assert len(r2) == 2
    assert [frame["label"] for frame in r2] == ["Tick 1", "Tick 2"]
    assert Path(card_schema.local_media_path(r2[0]["url"])).read_bytes().endswith(b"001")
    assert Path(card_schema.local_media_path(r2[1]["url"])).read_bytes().endswith(b"002")


def test_prune_old_cards_respects_ttl_mtime_fallback_and_max_cards(tmp_path, monkeypatch):
    import json
    import os

    root = tmp_path / "ring-root"
    root.mkdir()
    now = 1_734_400_000.0

    # 1. Expired via updated_at (> 7 days old) -> evicted.
    expired_meta = root / "expired_meta"
    expired_meta.mkdir()
    (expired_meta / live_frame_store.META).write_text(
        json.dumps({"seq": 1, "updated_at": now - live_frame_store.KEEP_S - 10, "frames": []})
    )

    # 2. Expired via filesystem mtime fallback (missing updated_at) -> evicted.
    expired_fallback = root / "expired_fallback"
    expired_fallback.mkdir()
    old_ts = now - live_frame_store.KEEP_S - 20
    os.utime(expired_fallback, (old_ts, old_ts))

    # 3. Fresh via filesystem mtime fallback (missing updated_at) -> survives TTL.
    fresh_fallback = root / "fresh_fallback"
    fresh_fallback.mkdir()
    recent_ts = now - 60
    os.utime(fresh_fallback, (recent_ts, recent_ts))

    # 4. Three fresh scopes plus the current keep_key; tighten MAX_CARDS to 3 so
    # the oldest fresh scope is evicted while keep_key and the 2 freshest survive.
    monkeypatch.setattr(live_frame_store, "MAX_CARDS", 3)
    oldest_fresh = root / "oldest_fresh"
    oldest_fresh.mkdir()
    (oldest_fresh / live_frame_store.META).write_text(
        json.dumps({"seq": 1, "updated_at": now - 500, "frames": []})
    )
    newest_fresh = root / "newest_fresh"
    newest_fresh.mkdir()
    (newest_fresh / live_frame_store.META).write_text(
        json.dumps({"seq": 1, "updated_at": now - 10, "frames": []})
    )
    keep_dir = root / "active_keep"
    keep_dir.mkdir()
    # Even if keep_dir's on-disk meta looks old, keep_key must never be pruned.
    (keep_dir / live_frame_store.META).write_text(
        json.dumps({"seq": 1, "updated_at": now - live_frame_store.KEEP_S - 100, "frames": []})
    )

    live_frame_store._prune_old_cards(root, now, keep_key="active_keep")

    surviving = {p.name for p in root.iterdir() if p.is_dir()}
    assert surviving == {"active_keep", "newest_fresh", "fresh_fallback"}


def test_duplicate_live_strips_frames_from_demoted_card():
    frame = {"url": "MEDIA:/tmp/a.png", "mtime": 100}
    cards = card_schema.normalize_cards([
        {
            "type": "media",
            "title": "First",
            "source": {"name": "Host"},
            "live": "agent-screen",
            "media": [{"kind": "image", "url": "MEDIA:/tmp/b.png", "mtime": 200}],
            "frames": [frame, {"url": "MEDIA:/tmp/b.png", "mtime": 200}],
        },
        {
            "type": "media",
            "title": "Second duplicate",
            "source": {"name": "Host"},
            "live": "agent-screen",
            "media": [{"kind": "image", "url": "MEDIA:/tmp/c.png", "mtime": 300}],
            "frames": [frame, {"url": "MEDIA:/tmp/c.png", "mtime": 300}],
        },
        {
            "type": "composed",
            "title": "First composed",
            "live": "composed-screen",
            "sections": [{"items": [{"kind": "image", "url": "MEDIA:/tmp/b.png", "mtime": 200}]}],
            "frames": [frame, {"url": "MEDIA:/tmp/b.png", "mtime": 200}],
        },
        {
            "type": "composed",
            "title": "Second composed duplicate",
            "live": "composed-screen",
            "sections": [{"items": [{"kind": "image", "url": "MEDIA:/tmp/c.png", "mtime": 300}]}],
            "frames": [frame, {"url": "MEDIA:/tmp/c.png", "mtime": 300}],
        },
    ])
    assert len(cards) == 4
    assert cards[0].get("live") == "agent-screen"
    assert len(cards[0].get("frames", [])) == 2
    assert "live" not in cards[1]
    assert "frames" not in cards[1]
    assert cards[2].get("live") == "composed-screen"
    assert len(cards[2].get("frames", [])) == 2
    assert "live" not in cards[3]
    assert "frames" not in cards[3]
