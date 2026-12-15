"""Compile bounded page data to HTML with one notifier-owned JS runtime.

Producer bytes appear only as an escaped text node. Never interpolate them into
script, CSS, markup, URL, event, selector, or bridge contexts.
"""
from __future__ import annotations

import json
from html import escape

from .page_store import PageError

MAX_BLOCKS = 32  # total, including the children of any section
MAX_TEXT = 1024  # characters per string
MAX_COUNT = 999

# The existing viewers add their own inline sizing, keyboard and storage scripts.
# Keep those working; the compiler (not unsafe-inline) excludes producer scripts.
_POLICY = (
    "default-src 'none'; script-src 'unsafe-inline'; script-src-attr 'none'; "
    "style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
)
_STYLE = """
main { max-width: 48rem; margin: auto; padding: 1rem; overflow-wrap: anywhere; }
main p { white-space: pre-wrap; }
main section { border: 1px solid var(--border, #888); border-radius: .5rem; margin-block: .75rem; padding: .75rem; }
main button { font: inherit; margin: .25rem; padding: .45em .7em; }
"""
_RUNTIME = """(() => {
  'use strict';
  const source = document.getElementById('portable-data');
  const {blocks} = JSON.parse(source.textContent);
  source.remove();
  const add = (parent, tag, text) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    parent.append(node);
    return node;
  };
  const button = (parent, label, click) => {
    const node = add(parent, 'button', label);
    node.type = 'button';
    node.addEventListener('click', click);
    return node;
  };
  const draw = (parent, block) => {
    switch (block.type) {
      case 'heading': add(parent, 'h2', block.text); break;
      case 'text': add(parent, 'p', block.text); break;
      case 'section': {
        const section = add(parent, 'section');
        const heading = add(section, 'h2');
        const toggle = button(heading, block.title, () => show(!body.hidden));
        const body = add(section, 'div');
        const show = collapsed => {
          body.hidden = collapsed;
          toggle.setAttribute('aria-expanded', String(!collapsed));
        };
        block.children.forEach(child => draw(body, child));
        show(block.collapsed);
        break;
      }
      case 'counter': {
        const group = add(parent, 'section');
        add(group, 'h2', block.label);
        const output = add(group, 'output');
        let count = block.initial;
        const update = () => {
          output.textContent = String(count);
          increment.disabled = count >= __MAX_COUNT__;
        };
        const increment = button(group, 'Increment', () => {
          if (count < __MAX_COUNT__) count += 1;
          update();
        });
        button(group, 'Reset', () => { count = block.initial; update(); });
        update();
        break;
      }
    }
  };
  const root = document.getElementById('portable-root');
  blocks.forEach(block => draw(root, block));
})();""".replace('__MAX_COUNT__', str(MAX_COUNT))


def _invalid(note: str) -> PageError:
    return PageError('invalid', note)


def _shape(value: object, *keys: str) -> dict:
    if type(value) is not dict or value.keys() != set(keys):
        raise _invalid('Interactive objects require exactly: ' + ', '.join(keys))
    return value


def _text(value: object) -> str:
    if type(value) is not str or not 0 < len(value) <= MAX_TEXT or not value.strip() or '\x00' in value:
        raise _invalid(f'Interactive text must be nonblank, at most {MAX_TEXT} characters, with no NUL')
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise _invalid('Interactive text must be UTF-8') from None
    return value


def interactive_document(value: object) -> str:
    """Validate the closed v1 schema and assemble a fresh self-contained page."""
    doc = _shape(value, 'version', 'blocks')
    if type(doc['version']) is not int or doc['version'] != 1:
        raise _invalid('Interactive document version must be 1')
    remaining = MAX_BLOCKS

    def blocks(items: object, *, children: bool = False) -> list[dict]:
        nonlocal remaining
        if type(items) is not list or not 0 < len(items) <= remaining:
            raise _invalid(f'Interactive documents require 1–{MAX_BLOCKS} total blocks')
        remaining -= len(items)
        result = []
        for item in items:
            kind = item.get('type') if type(item) is dict else None
            if kind in ('heading', 'text'):
                item = _shape(item, 'type', 'text')
                result.append({'type': kind, 'text': _text(item['text'])})
            elif kind == 'section' and not children:
                item = _shape(item, 'type', 'title', 'collapsed', 'children')
                if type(item['collapsed']) is not bool:
                    raise _invalid('Interactive section collapsed must be a boolean')
                result.append({'type': kind, 'title': _text(item['title']), 'collapsed': item['collapsed'],
                               'children': blocks(item['children'], children=True)})
            elif kind == 'counter' and not children:
                item = _shape(item, 'type', 'label', 'initial')
                if type(item['initial']) is not int or not 0 <= item['initial'] <= MAX_COUNT:
                    raise _invalid(f'Interactive counter initial must be an integer from 0 to {MAX_COUNT}')
                result.append({'type': kind, 'label': _text(item['label']), 'initial': item['initial']})
            else:
                raise _invalid('Unsupported interactive block; section children are heading or text only')
        return result

    data = escape(json.dumps({'blocks': blocks(doc['blocks'])}, separators=(',', ':')), quote=False)
    return (f'<!doctype html><html><head><meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{_POLICY}">'
            f'<style>{_STYLE}</style></head><body><main id="portable-root"></main>'
            f'<noscript><p>This page needs JavaScript to show its controls.</p></noscript>'
            f'<div hidden id="portable-data">{data}</div><script>{_RUNTIME}</script></body></html>')
