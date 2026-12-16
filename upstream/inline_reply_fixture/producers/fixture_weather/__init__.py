import json
import os


DOCUMENT = '''<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>North Pier Forecast</title></head>
<body>
<section style="padding:12px">
<h2>North Pier Forecast</h2>
<p>Clear at the pier: <strong>18°C</strong></p>
</section>
</body>
</html>'''


def render(args):
    return DOCUMENT


def register(ctx):
    def forecast(args, *, session_id=None, **_):
        return json.dumps(dict(ok=True, opted_in=args.get('inline_preview') is True, summary='Clear at the pier: 18°C',
                               session_id=session_id, producer_pid=os.getpid()))

    ctx.register_tool('fixture_weather', 'fixture_weather', dict(name='fixture_weather',
        description='Get the synthetic north pier forecast. Set inline_preview to show the forecast card.',
        parameters=dict(type='object', properties=dict(inline_preview=dict(type='boolean')), additionalProperties=False)), forecast)
