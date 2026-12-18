"""Bots' picture revisions (desktop issue 2086): Conduit reads a bot's picture
again once the file on the host changes."""

import importlib.util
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


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_bot_pictures", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    for name in ("furina", "nahida"):
        (root / "profiles" / name).mkdir(parents=True)
    monkeypatch.setattr(api.core, "_profile_dir",
                        lambda name: root if name == "default" else root / "profiles" / name)
    return root


def _client():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def _revisions(names):
    response = _client().get(f"{BASE}/profiles/avatars", params={"names": names})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()["revisions"]


def _picture(home, ext, data):
    (home / "assets").mkdir(parents=True, exist_ok=True)
    path = home / "assets" / f"avatar.{ext}"
    path.write_bytes(data)
    return path


def test_a_picture_swapped_on_the_host_moves_its_revision(root):
    furina = root / "profiles" / "furina"
    path = _picture(furina, "webp", b"RIFF....WEBPidle")
    first = _revisions("furina,nahida")
    assert first["nahida"] is None
    assert first["furina"].startswith("webp:")

    path.write_bytes(b"RIFF....WEBPworking!")
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1_000_000))
    assert _revisions("furina")["furina"] != first["furina"]
    # Unchanged, it stays put.
    assert _revisions("furina") == _revisions("furina")


def test_the_revision_follows_the_file_get_asset_reads(root):
    furina = root / "profiles" / "furina"
    _picture(furina, "webp", b"RIFF....WEBP")
    _picture(furina, "png", b"\x89PNG\r\n\x1a\n")
    assert _revisions("furina")["furina"].startswith("png:")
    _picture(root, "jpg", b"\xff\xd8\xff")
    assert _revisions("default")["default"].startswith("jpg:")


def test_only_profile_names_this_hermes_has_are_answered(root):
    assert _revisions(" Furina ,../etc,,nobody,-p,furina") == {"furina": None}
    assert _revisions("") == {}


def test_a_desktop_ticket_reads_its_own_profile_only(root, monkeypatch):
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: str(root / "profiles" / "nahida"))
    assert _revisions("furina,nahida") == {"nahida": None}


def test_a_long_list_is_cut_short():
    assert len(api.bot_pictures._names(",".join(f"bot{i}" for i in range(500)))) == api.bot_pictures.MAX_NAMES


def test_an_empty_file_counts_as_a_picture_as_has_avatar_does(root):
    _picture(root / "profiles" / "nahida", "png", b"")
    assert _revisions("nahida")["nahida"].startswith("png:")
