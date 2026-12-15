"""An independent inventory producer using the same notifier tool."""
import json
import os


def register(ctx):
    def tally(args, *, session_id, **_):
        answer = json.loads(ctx.dispatch_tool("conduit_page_publish_interactive", {
            "title": "Inventory tally", "document": {"version": 1, "blocks": [
                {"type": "text", "text": "Local receiving count"},
                {"type": "counter", "label": "Bolts & nuts", "initial": 998},
            ]},
        }, session_id=session_id))
        if answer.get("ok"):
            answer["reply"] = f"Tally today's shipment\n\n{answer['directive']}"
        answer["producer_pid"] = os.getpid()
        return json.dumps(answer)

    ctx.register_tool(name="fixture_interactive_tally", toolset="fixture_interactive_tally",
                      schema={"name": "fixture_interactive_tally", "description": "Publish the fixture tally.",
                              "parameters": {"type": "object", "properties": {}}}, handler=tally)