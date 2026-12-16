from html import escape
import json
import os


DOCUMENT = '''<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Stockroom Count</title></head>
<body>
<section style="padding:12px">
<h2>Stockroom Count</h2>
<p>{item}: <strong id="count">{count}</strong></p>
<button id="add" type="button">Count one more</button>
</section>
<script>
const count = document.getElementById('count');
document.getElementById('add').addEventListener('click', () => {{
  count.textContent = String(Number(count.textContent) + 1);
}});
</script>
</body>
</html>'''


def render(args):
    item, qty = args.get('item'), args.get('count')
    if (not isinstance(item, str) or not 1 <= len(item) <= 80 or '\n' in item or '\r' in item
            or type(qty) is not int or not 0 <= qty <= 10000):
        return None
    return DOCUMENT.format(item=escape(item), count=qty)


def register(ctx):
    def stock_count(args, *, session_id=None, **_):
        if render(args) is None:
            return json.dumps(dict(ok=False, error='Expected a short item name and a count from 0 to 10000.'))
        return json.dumps(dict(ok=True, opted_in=args.get('inline_preview') is True, summary='Stock count prepared.',
                               session_id=session_id, producer_pid=os.getpid()))

    ctx.register_tool('fixture_inventory', 'fixture_inventory', dict(name='fixture_inventory',
        description='Get a synthetic stockroom count. Set inline_preview to show the editable count card.',
        parameters=dict(type='object', properties=dict(item=dict(type='string', maxLength=80),
            count=dict(type='integer', minimum=0, maximum=10000), inline_preview=dict(type='boolean')),
            required=['item', 'count'], additionalProperties=False)), stock_count)
