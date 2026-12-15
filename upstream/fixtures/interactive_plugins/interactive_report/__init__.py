"""A report using the common GenUI heading, text, and section block shapes."""
import json
import os


BLOCKS = [
    {"type": "heading", "text": "Coastal briefing"},
    {"type": "text", "text": "18°C and clear"},
    {"type": "section", "title": "Observation notes", "collapsed": True, "children": [
        {"type": "text", "text": "Visibility <5 mi & improving"},
    ]},
]


def register(ctx):
    def report(args, *, session_id, **_):
        answer = json.loads(ctx.dispatch_tool("conduit_page_publish_interactive", {
            "title": "Coastal briefing", "document": {"version": 1, "blocks": BLOCKS},
        }, session_id=session_id))
        if answer.get("ok"):
            answer["reply"] = f"Forecast for today\n\n{answer['directive']}"
        answer["producer_pid"] = os.getpid()
        return json.dumps(answer)

    ctx.register_tool(name="fixture_interactive_report", toolset="fixture_interactive_report",
                      schema={"name": "fixture_interactive_report", "description": "Publish the fixture forecast.",
                              "parameters": {"type": "object", "properties": {}}}, handler=report)