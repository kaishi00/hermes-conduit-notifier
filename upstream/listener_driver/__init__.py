"""Test-only: writes each session boundary hook to $HERMES_HOME/boundary-hooks.log,
a JSON line each, for upstream/test_gateway_listener.py to read."""

import json
import os

KEPT = ("session_id", "old_session_id", "new_session_id", "reason", "platform")


def register(ctx):
    def recorder(hook):
        def record(**kwargs):
            with open(os.path.join(os.environ["HERMES_HOME"], "boundary-hooks.log"), "a") as log:
                log.write(json.dumps({"hook": hook, **{key: kwargs.get(key) for key in KEPT}}) + "\n")
        return record

    for hook in ("on_session_finalize", "on_session_reset"):
        ctx.register_hook(hook, recorder(hook))
