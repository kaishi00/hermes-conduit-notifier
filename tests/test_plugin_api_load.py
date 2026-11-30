"""Hermes may run dashboard/plugin_api.py on several threads at once.

A gateway that serves several profiles gives each other profile's plugin a
plugin host of its own, and that host loads the plugin's routes on the first
request it gets, on that request's thread, with nothing held while it loads
(Hermes ``plugin_host_child.op_asgi``). Conduit opens with several requests
at once, so after every gateway start the host ran this file a few times
together under one module name, each run threw out the package the others
were halfway through, and the first requests for that profile came back 502:
"No module named '...conduit_push.api'; ... is not a package", or a module
"has no attribute" a name another had not set yet (Eric's host, 2026-11-29).
"""

from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path

import pytest

PLUGIN_API = Path(__file__).resolve().parent.parent / "dashboard" / "plugin_api.py"
# The name Hermes gives the file in a plugin host and on the dashboard.
NAME = "hermes_dashboard_plugin_conduit_push"


def _run_file():
    """What Hermes does with the file on a request's thread."""
    spec = importlib.util.spec_from_file_location(NAME, PLUGIN_API)
    module = importlib.util.module_from_spec(spec)
    sys.modules[NAME] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def clean():
    def forget():
        for key in [key for key in sys.modules if key == NAME or key.startswith(f"{NAME}.")]:
            del sys.modules[key]
        # The loads' lock and count, which keep the last package made: a fresh pair starts at none.
        sys.modules.pop("conduit_push_dashboard_api_loads", None)

    forget()
    yield
    forget()


def test_requests_that_arrive_together_on_a_new_plugin_host_all_get_the_routes(clean):
    together = threading.Barrier(6)
    loaded, failed = [], []

    def first_request():
        together.wait(timeout=30)
        try:
            loaded.append(_run_file())
        except BaseException as exc:  # noqa: BLE001 - whatever the load raised is the finding
            failed.append(repr(exc))

    threads = [threading.Thread(target=first_request) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=300)
    assert not failed, failed
    assert len(loaded) == 6
    # One set of modules for all of them: one router, one core, whichever run Hermes keeps.
    assert len({id(module.router) for module in loaded}) == 1
    assert len({id(module.core) for module in loaded}) == 1
    assert loaded[0].router is sys.modules[f"{NAME}.api"].router


def test_a_later_load_still_gets_fresh_modules(clean):
    """Hermes loading the plugin anew (after an update) runs the new files, not the ones it had."""
    first = _run_file()
    second = _run_file()
    assert second.core is not first.core and second.router is not first.router
    assert sys.modules[f"{NAME}.api.core"] is second.core


def test_a_load_that_fails_leaves_the_next_one_to_load_for_itself(clean, monkeypatch):
    real = importlib.util.spec_from_file_location
    broken = {"once": True}

    def spec_from_file_location(name, location=None, **kwargs):
        if name == f"{NAME}.api" and broken.pop("once", False):
            raise ImportError("the disk hiccuped")
        return real(name, location, **kwargs)

    monkeypatch.setattr(importlib.util, "spec_from_file_location", spec_from_file_location)
    with pytest.raises(ImportError):
        _run_file()
    assert f"{NAME}.api" not in sys.modules
    assert _run_file().router is sys.modules[f"{NAME}.api"].router
