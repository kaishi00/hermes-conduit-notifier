"""Guest files against real Hermes: the bot reads an uploaded PDF, and the
owner's relay pairing file is never offered to the guest.

The plugin's own suite stubs Hermes, so it checks the read_file exemption and
the root-file offer rule only against those stubs. Here Hermes' real plugin
loader registers the plugin's pre_tool_call hook in a child process with a
scratch HERMES_HOME: a guest turn's read_file reaches the uploaded PDF through
Hermes' own tool path, while conduit-push.json stays unreadable and no offer
is made for it. Run with Hermes' own Python, as the rest of upstream/ is.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from conftest import COPY_IGNORE, PLUGIN, ROOT

PROBE = r"""
import base64, hashlib, importlib.util, json, sys, types, zlib
from pathlib import Path

root, home = Path(sys.argv[1]), Path(sys.argv[2])
package = types.ModuleType("probe_conduit")
package.__path__ = [str(root)]
sys.modules["probe_conduit"] = package

def load(name):
    spec = importlib.util.spec_from_file_location(f"probe_conduit.{name}", root / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module

for name in ("sealing", "room_identity", "room_envelope", "room_mailbox", "guest_protocol", "room_links",
             "sqlite_journal", "room_copies", "room_files_link", "guest_lane", "guest_ledger", "guest_files"):
    load(name)
ledger_module = sys.modules["probe_conduit.guest_ledger"]
files_module = sys.modules["probe_conduit.guest_files"]

now = 1780000000
guests_dir = home / "conduit-guests"
guests_dir.mkdir(parents=True, exist_ok=True)
(guests_dir / "guests.json").write_text(json.dumps({
    "v": 1,
    "guests": {"g_ayaka": {"name": "Ayaka", "mode": "shared", "bots": ["default"], "cap": None,
                            "created": now, "revoked": None, "devices": []}},
    "invites": {},
}), encoding="utf-8")

# A small valid PDF (ReportLab) whose page carries text any extractor or raw read can see.
report_pdf = zlib.decompress(base64.b64decode(
    "eNqFVMlS20AQvesrOlAOdhVGu2UnYApv4DKLwSZsZhlLY3uIPSNGowRyyA8kt9zzrWnJBhSgCh006mXe9Hvdmly30Sqaa7aW+/P71184oqGQapcMYZtyKomiAWAGBMKPZ5QryIuQ8kjE0qcFzQQDxPBWW1/X9JYJFppHWrWqUR4kbisTrpGItgQC6Dt0+o0q5hPQm9wXAeNj0E8Y3+IRe3bskxmFBFTvxUP1EKLRx7c5XzCCWJmj7MxRdQxhqRF4ST2g79GAkZq4hwu0DSiZFngVCy5B7xKZcCrN847onFcEKZ+kWHMe6Urh96hCAD0RQ+/TeyTSnpExrS3W+mJtwyWWhWBCoXi4Xe9LwlPIxK/BI4EuJmcIOBkCSWhPBJh0HNF9wRfZ0WOhc4A6UWQqxhkMN4OxFauJkJAnXPCHmYijAu6QlCgmeCOpLN/4ZBkWimEZpmt4VrlouCuGsfKY93Jzhz58FzKIII8GVvceCGoWxD5FlOeZSsTbZUNJ5AMUYZCZpUGhkGqDzb6lPo5ZzKOQ+mzEaIBgfaamNHGq5CP1SBKGOJx6i0yjrJCl/yYhTpuodxgWfgF2qt9ltgVRZquXHWc2VVg8dnyrV2+3y26D+mlLWlMkvjAQaZfysZqAaboJUKRQupm2TcLDidHcaK0ax4Mduz8I98/6V4edr5vKr7a7q59Plo/NK8tmk25z73qzfuJ02j22/uHCu1k+qF3fxeGpd7T/UX7IG51Co3rckUunVlkNTm9WrLsv5wcb5/lIP7lZW9L984mX985+VpHC4vAFmXtJR5oBZc14eqDkurYLI3jylXDA0wh/9uGv8dJnViqvfPYbeU7JeOXzrNdneOVMnpKETalMVW83QLtYtyvEdeySHziVwHSI5zlDj5Stil0OvErJdarvZ1xqucxdNn77LisWIWA4Ai9uNSyDjwS46W2GP7JQ4My/e+wHRUXTRhOpUokrZVfL5ZoHLe0fiyB81g=="))
pdf = report_pdf

folder = "20261219-" + "a" * 32
uploaded = files_module.files_root(home) / folder / "report.pdf"
uploaded.parent.mkdir(parents=True, exist_ok=True)
uploaded.write_bytes(bytes(pdf))

ledger = ledger_module.Ledger(home)
ledger.add_upload(folder, "g_ayaka", "report.pdf", len(pdf), hashlib.sha256(bytes(pdf)).hexdigest())
session_id = "api_guest_probe"
ledger.add_chat(ledger_module.Chat(session_id, "default", "g_ayaka", "shared", now))
ledger.set_upload_chat(folder, session_id)
ledger.begin("turn-1", "g_ayaka", session_id, "default")

secret = home / "conduit-push.json"
secret.write_text(json.dumps({"credential": "s" * 32, "installation_id": "probe"}), encoding="utf-8")

# Real Hermes loads the plugin (registering its pre_tool_call hook) from this home.
from hermes_cli.plugins import discover_plugins
discover_plugins(force=True)
from model_tools import handle_function_call

read = handle_function_call("read_file", {"path": str(uploaded)}, task_id=session_id,
                            session_id=session_id, turn_id="hermes-turn-1")
secret_read = handle_function_call("read_file", {"path": str(secret)}, task_id=session_id,
                                   session_id=session_id, turn_id="hermes-turn-1")

guest = types.SimpleNamespace(id="g_ayaka", mode="shared", bots=("default",), active=True)
chat = ledger.chat(session_id)
files = files_module.GuestFiles(home, ledger)
pdf_offer = files.offer(guest, str(uploaded), chat=chat, chat_id=session_id, bot="default")
secret_offer = files.offer(guest, str(secret), chat=chat, chat_id=session_id, bot="default")
print(json.dumps({"read": read, "secret_read": secret_read, "pdf_offer": pdf_offer,
                  "secret_offer": secret_offer}))
"""


def _run(tmp_path: Path) -> dict:
    home = tmp_path / "home"
    shutil.copytree(ROOT, home / "plugins" / PLUGIN, ignore=COPY_IGNORE)
    (home / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": [PLUGIN]}}))
    env = {**os.environ, "HERMES_HOME": str(home), "NO_COLOR": "1",
           "HERMES_DISABLE_LAZY_INSTALLS": "1"}
    out = subprocess.run([sys.executable, "-c", PROBE, str(ROOT), str(home)], env=env,
                         capture_output=True, text=True, timeout=180, cwd=tmp_path)
    assert out.returncode == 0, out.stderr[-4000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_the_bot_reads_an_uploaded_pdf_and_conduit_push_json_gets_no_offer(tmp_path: Path) -> None:
    """Hermes gives a refused read no error code, so this matches the
    refusal's words. If it fails on a new Hermes with ``secret_read`` still a
    refusal, only the words changed: update them here, the plugin is fine."""
    result = _run(tmp_path)
    # The guest turn's read_file reaches its uploaded PDF through real Hermes.
    assert "Guest report body 12345" in result["read"], result["read"]
    assert "can't reach that folder" not in result["read"], result["read"]
    # The owner's pairing file is blocked for the guest turn and never offered.
    assert "can't reach that folder" in result["secret_read"], result["secret_read"]
    assert result["pdf_offer"] and result["pdf_offer"]["name"] == "report.pdf", result["pdf_offer"]
    assert result["secret_offer"] is None, result["secret_offer"]


# Media in each home, beside what must stay: the real validator and Hermes' own list of folders decide.
MEDIA_PROBE = PROBE.split("now = 1780000000")[0] + r"""
import os
from gateway.platforms import base

Chat = sys.modules["probe_conduit.guest_ledger"].Chat
files_module = sys.modules["probe_conduit.guest_files"]
ledger = sys.modules["probe_conduit.guest_ledger"].Ledger(home)
files = files_module.GuestFiles(home, ledger)
guest = types.SimpleNamespace(id="g_ayaka", mode="private", bots=("default", "rei"), active=True)
out = {"folders": [list(files_module.MEDIA_FOLDERS), list(base._MEDIA_DELIVERY_CACHE_SUBDIRS)], "offered": {}}
for bot, at in (("default", home), ("rei", home / "profiles" / "rei")):
    ledger.add_chat(Chat("c_" + bot, bot, "g_ayaka", "private", 1))
    for name in [f"{folder}/made.png" for folder in files_module.MEDIA_FOLDERS] + ["other/a.png", "documents/.env"]:
        path = at / "cache" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"made up")
        os.utime(path, (1, 1))  # not fresh: Hermes' strict mode lets a fresh file through anywhere
        real, info = os.path.realpath(path), path.stat()
        entry = files.offer(guest, str(path), chat=ledger.chat("c_" + bot))
        old = ledger.put_offer("g_ayaka", real, info.st_size, info.st_mtime_ns, path.name, "image/png", bot=bot,
                               chat="c_" + bot, ino=info.st_ino, dev=info.st_dev)
        out["offered"][f"{bot}:{name}"] = [entry is not None, files.still_shown(guest, old)]
print(json.dumps(out))
"""


@pytest.mark.parametrize("strict", ["0", "1"])
def test_guests_get_the_media_hermes_delivers_and_nothing_else_of_a_cache(tmp_path: Path, strict: str) -> None:
    """If the folders differ on a new Hermes, look at what the new one holds before adding it to MEDIA_FOLDERS."""
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HERMES_HOME": str(home), "HERMES_MEDIA_DELIVERY_STRICT": strict}
    ran = subprocess.run([sys.executable, "-c", MEDIA_PROBE, str(ROOT), str(home)], env=env,
                         capture_output=True, text=True, timeout=180, cwd=tmp_path)
    assert ran.returncode == 0, ran.stderr[-4000:]
    out = json.loads(ran.stdout.strip().splitlines()[-1])
    ours, hermes = out["folders"]
    assert ours == hermes
    for name, answers in out["offered"].items():
        assert answers == [name.endswith("/made.png")] * 2, name
