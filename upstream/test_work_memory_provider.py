"""What Conduit puts in a workstream's own chat reaches the memory provider as Conduit's (room_memory, notifier #1957).

A workstream's brief and what the bot passes on to it are user messages to Hermes, so its memory provider got them with
no author and kept them as things the user said. The probe loads the plugin as Hermes does, keeps made-up sends in its
Work registry, and gives Hermes' own MemoryManager a provider that records what reaches it. The turns go through Hermes'
own code: the user row it stages, the row it makes of words added to a running turn, and the sync after the turn.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict

import yaml

from conftest import COPY_IGNORE, PLUGIN, ROOT, _hermes_bin

PROBE = r"""
import json, sys, types
from pathlib import Path
from hermes_cli import plugins as manager
manager.discover_plugins()
plugin = lambda name: next(module for key, module in sys.modules.items() if key.endswith("conduit_push." + name))
tool, stores = plugin("work_tool"), plugin("work_store")
from hermes_constants import get_hermes_home
home, chat = Path(get_hermes_home()), "sess_worker"
store = stores.Store(home)
work = store.add("workstream", title="Login page")
store.update(work.ref, session_id=chat)
brief = "You're working on a task for Furina, who coordinates the user's work in their Bot Chat.\n\nTask:\nCheck it."
note = tool.FOLLOW_UP.format(bot="Furina", text="Check the cache too.")
store.outbox_add(work.ref, "start", "key", brief)
store.outbox_add(work.ref, "send", chat, note)

from agent.memory_manager import MemoryManager
from agent.memory_provider import MemoryProvider
seen = []
def said(rows): return [m["content"] for m in rows or [] if m.get("role") == "user"]
class Recording(MemoryProvider):
    name = "recording"
    def is_available(self): return True
    def initialize(self, session_id, **kwargs): pass
    def get_tool_schemas(self): return []
    def prefetch(self, query, *, session_id=""): return ""
    def sync_turn(self, user_content, assistant_content, *, session_id="", messages=None, turn_author=None):
        seen.append(["turn", user_content, (turn_author or {}).get("name"), said(messages)])
    def on_session_end(self, messages): seen.append(["end", said(messages)])
    def on_pre_compress(self, messages): seen.append(["compress", said(messages)]); return ""

memory = MemoryManager()
memory.add_provider(Recording())
memory.initialize_all(session_id=chat, hermes_home=str(home), platform="cli")

from agent import turn_context
from agent.prompt_builder import steer_user_row
from run_agent import AIAgent
agent = types.SimpleNamespace(_memory_manager=memory, session_id=chat, _turn_author=None, _pending_cli_user_message=None)
def turn(history, text, sent_by, *added):
    row, _ = turn_context._stage_turn_user_message(agent, text, None, None, None, None, {"submission_id": sent_by})
    history += [row, *(steer_user_row(words) for words in added), {"role": "assistant", "content": "Done."}]
    AIAgent._sync_external_memory_for_turn(agent, original_user_message=text, final_response="Done.", interrupted=False,
                                           messages=history)
    memory.flush_pending(timeout=30)
ours, theirs, history = "conduit-plugin-" + "a" * 32, "app-1", []
turn(history, brief, ours)
turn(history, note, ours)
turn(history, "Look at Safari", theirs, note)
turn(history, note, theirs)  # a paste
turn(history, brief, ours, note + "\nNo, Firefox")
# The files Hermes puts after a message, with what the user added after them.
from agent.context_references import preprocess_context_references
work_dir = home / "files"
(work_dir / "src").mkdir(parents=True)
(work_dir / "a.md").write_text("# Größe\n\n```\ncode\n```\n\n日本語のメモ\n")
(work_dir / "src" / "main.py").write_text("print(1)\n")
(work_dir / "b.bin").write_bytes(bytes(range(256)) * 4)
naming = tool.FOLLOW_UP.format(bot="Furina", text="Read @file:a.md @folder:src @file:b.bin @file:gone.md")
store.outbox_add(work.ref, "send", chat, naming)
expanded = preprocess_context_references(naming, cwd=work_dir, context_length=200000, allowed_root=work_dir).message
assert expanded.startswith(naming) and len(expanded) > len(naming) + 80, expanded
guard = plugin("room_memory")
sent = guard._sent_here(memory)
files = [guard._persons_part(expanded + after, sent, False) for after in ("", "\n\nUse Firefox", "\nok")]
memory.on_pre_compress(history)
memory.on_session_end(history)
print(json.dumps([brief, note, seen, files]))
"""


def _run(tmp_path: Path) -> Any:
    home = tmp_path / "home"
    shutil.copytree(ROOT, home / "plugins" / PLUGIN, ignore=COPY_IGNORE)
    (home / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": [PLUGIN]}}))
    python = Path(_hermes_bin()).resolve().parent / "python"
    env: Dict[str, str] = {**os.environ, "HERMES_HOME": str(home), "NO_COLOR": "1"}
    out = subprocess.run([str(python), "-c", PROBE], env=env, capture_output=True, text=True, timeout=180,
                         cwd=tmp_path)
    assert out.returncode == 0, out.stderr[-4000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_a_workstreams_brief_and_follow_ups_are_not_the_users(tmp_path: Path) -> None:
    brief, note, seen, files = _run(tmp_path)
    assert files == ["", "Use Firefox", "ok"]
    mixed = seen[4][3][-1]  # the row keeps the wrapper Hermes put around words added to a turn
    assert "\nNo, Firefox\n" in mixed and "coordinates" not in mixed
    assert seen == [
        ["turn", brief, "Conduit", [brief]],
        ["turn", note, "Conduit", [note]],
        ["turn", "Look at Safari", None, ["Look at Safari"]],
        ["turn", note, None, ["Look at Safari", note]],  # pasted by the user: Hermes kept that they sent it
        ["turn", "No, Firefox", None, ["Look at Safari", note, mixed]],
        ["compress", ["Look at Safari", note, mixed]],
        ["end", ["Look at Safari", note, mixed]],
    ]
