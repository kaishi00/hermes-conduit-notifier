"""Independent synthetic producer: a stock count as an HTML fragment."""
import json
import os
from html import escape


def register(ctx):
    def report(args, *, session_id, **_):
        item = escape(args["item"])
        count = args["count"]
        answer = json.loads(ctx.dispatch_tool("conduit_page_publish_portable", {
            "title": "Inventory snapshot",
            "description": "Stock count from the fixture inventory producer",
            "html": (f'<table><caption>Stock count</caption><tbody><tr><th>{item}</th>'
                     f'<td>{count}</td></tr></tbody></table>'),
        }, session_id=session_id))
        if answer.get("ok"):
            answer["reply"] = f"Inventory for {args['item']}\n\n{answer['directive']}"
        answer["producer_pid"] = os.getpid()
        return json.dumps(answer)

    ctx.register_tool(name="fixture_inventory_report", toolset="fixture_inventory",
                      schema={"name": "fixture_inventory_report", "description": "Publish a fixture stock count.",
                              "parameters": {"type": "object", "properties": {"item": {"type": "string"},
                                             "count": {"type": "integer"}}, "required": ["item", "count"]}},
                      handler=report)
