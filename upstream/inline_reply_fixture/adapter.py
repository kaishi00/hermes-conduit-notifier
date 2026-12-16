"""Synthetic harness adapter. Not imported, registered or configured by the notifier.

The harness copies this file into a disposable plugin directory next to an
admission table containing its own random AIAgent task IDs. It never carries
admission out of real clients, turns, session rows, model text or tool args.
"""
from dataclasses import dataclass
import json
from pathlib import Path
from threading import Lock


@dataclass
class _Turn:
    task_id: str
    document: str | None = None


class FixtureTurns:
    def __init__(self, admissions, renderers):
        self._admissions = dict(admissions)
        self._renderers = dict(renderers)
        self._active = {}
        self._lock = Lock()

    def begin(self, *, task_id=None, session_id=None, turn_id=None, platform=None,
              parent_session_id=None, **_):
        if (not isinstance(task_id, str) or not task_id or not isinstance(session_id, str)
                or not session_id or not isinstance(turn_id, str) or not turn_id):
            return
        if platform != 'api_server' or parent_session_id:
            return
        with self._lock:
            admission = self._admissions.pop(task_id, None)
            if admission == [session_id, 'private_chat']:
                self._active[(session_id, turn_id)] = _Turn(task_id)

    def observe(self, *, task_id=None, session_id=None, turn_id=None, tool_name=None,
                args=None, status=None, **_):
        if status != 'ok' or not isinstance(args, dict) or args.get('inline_preview') is not True:
            return
        render = self._renderers.get(tool_name)
        if render is None:
            return
        with self._lock:
            turn = self._active.get((session_id, turn_id))
            if turn is None or turn.task_id != task_id or turn.document is not None:
                return
            document = render(args)
            if (isinstance(document, str) and document.startswith('<!doctype html>\n')
                    and document.endswith('\n</html>') and len(document.encode()) <= 64 * 1024):
                turn.document = document

    def end(self, *, session_id=None, turn_id=None, **_):
        with self._lock:
            return self._active.pop((session_id, turn_id), None)

    def finish(self, rewritten, *, response_text=None, platform=None, **event):
        turn = self.end(**event)
        reply = rewritten if rewritten is not None else response_text
        if (platform != 'api_server' or turn is None or turn.document is None
                or not isinstance(reply, str) or not reply.strip()):
            return rewritten
        return turn.document + '\n\n' + reply


def wrap_hooks(namespace):
    """Wrap the disposable copy's own callbacks before its normal registration."""
    from .producers.fixture_inventory import render as inventory
    from .producers.fixture_weather import render as weather

    admissions = Path(__file__).with_name('_inline_admissions.json')
    turns = FixtureTurns(json.loads(admissions.read_text()), {
        'fixture_inventory': inventory, 'fixture_weather': weather,
    })
    start = namespace['_pre_llm_call']
    tool = namespace['_post_tool_call']
    transform = namespace['_transform_llm_output']
    end = namespace['_post_llm_call']

    def before(**event):
        result = start(**event)
        turns.begin(**event)
        return result

    def after_tool(**event):
        tool(**event)
        turns.observe(**event)

    def final(**event):
        return turns.finish(transform(**event), **event)

    def after_turn(**event):
        turns.end(**event)
        return end(**event)

    namespace.update(_pre_llm_call=before, _post_tool_call=after_tool,
                     _transform_llm_output=final, _post_llm_call=after_turn)
