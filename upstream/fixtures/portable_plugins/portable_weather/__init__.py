"""Independent synthetic producer: a weather report as an HTML document."""
import json
import os


def register(ctx):
    def report(args, *, session_id, **_):
        answer = json.loads(ctx.dispatch_tool("conduit_page_publish_portable", {
            "title": "Weather briefing",
            "html": ('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Weather briefing</title>'
                     '<style>strong { color: navy }</style></head><body><main>'
                     '<h1>Weather briefing</h1><p><strong>18°C</strong> and clear</p></main></body></html>'),
        }, session_id=session_id))
        if answer.get("ok"):
            answer["reply"] = f"Forecast for today\n\n{answer['directive']}"
        answer["producer_pid"] = os.getpid()
        return json.dumps(answer)

    ctx.register_tool(name="fixture_weather_report", toolset="fixture_weather",
                      schema={"name": "fixture_weather_report", "description": "Publish today's fixture forecast.",
                              "parameters": {"type": "object", "properties": {}}}, handler=report)
