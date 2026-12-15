// Usage: PLAYWRIGHT_MODULE=... node upstream/interactive_browser.mjs EXPORT_DIR CONDUIT_DESKTOP_SRC
// Chromium, not a native client. Desktop framing transcribes PagePreview.tsx
// and uses its actual pages.ts CSP, storage and trailing scripts. Route stubs
// model rehosting/authenticated transport; all unexpected URLs are aborted.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import vm from 'node:vm';

const [exportsDir, desktop] = process.argv.slice(2);
const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const source = await readFile(join(desktop, 'src/main/pages.ts'), 'utf8');
const frameSource = await readFile(join(desktop, 'src/renderer/src/components/PagePreview.tsx'), 'utf8');
const frameSandbox = frameSource.match(/sandbox="([^"\n]+)"/)[1];
const piece = (name, end) => {
  const lead = `${name} =`;
  const start = source.indexOf(lead);
  const stop = source.indexOf(end, start + lead.length);
  assert.ok(start >= 0 && stop > start, name);
  return vm.runInNewContext(source.slice(start + lead.length, stop).trim(), {}, { timeout: 500 });
};
const desktopPolicy = piece('PAGE_POLICY', '\n\n/** Reports');
const storage = piece('STORAGE_SCRIPT', '\n\nconst pages');
const trailing = piece('HEIGHT_SCRIPT', '\n\n/**\n * A web link') +
  piece('LINK_SCRIPT', '\n\n/**\n * Escape pressed') +
  piece('ESCAPE_SCRIPT', '\n\n/**\n * `window.hermes`');
const origin = 'http://127.0.0.1:8799';
const records = {};
for (const id of ['interactive_report', 'interactive_tally']) {
  const html = await readFile(join(exportsDir, id + '.html'));
  const meta = JSON.parse(await readFile(join(exportsDir, id + '.json'), 'utf8'));
  assert.equal(createHash('sha256').update(html).digest('hex'), meta.sha256);
  records[id] = { html, meta };
}
// Both producers carry exactly the same executable bytes.
const script = html => html.toString().match(/<script>([\s\S]*?)<\/script>/g);
assert.equal(script(records.interactive_report.html).length, 1);
assert.deepEqual(script(records.interactive_report.html), script(records.interactive_tally.html));
const browser = await chromium.launch({ headless: true,
  ...(process.env.CHROMIUM_EXECUTABLE ? { executablePath: process.env.CHROMIUM_EXECUTABLE } : {}) });
try {
  for (const mode of ['desktop-frame', 'endpoint']) {
    for (const [id, { html, meta }] of Object.entries(records)) {
      // Both wrappers have an opaque origin (verified below); Playwright's
      // serviceWorkers:'block' itself reads the API there and throws.
      const context = await browser.newContext();
      try {
        const page = await context.newPage();
        const errors = [], unexpected = [], messages = [];
        let heights = 0;
        page.on('pageerror', err => errors.push(err.message));
        await page.exposeBinding('fixtureMessage', (_, event) => {
          if (event?.conduitPageHeight > 0) heights++;
          if (event?.conduitPageStorage) messages.push(event);
        });
        await page.addInitScript(() => {
          if (window === parent) addEventListener('message', event => {
            if (event.source === document.querySelector('iframe')?.contentWindow) window.fixtureMessage(event.data);
          });
        });
        await context.route('**/*', route => {
          const url = route.request().url();
          if (url === `${origin}/outer` && mode === 'desktop-frame') {
            return route.fulfill({ contentType: 'text/html',
              body: `<!doctype html><iframe title="Portable page" sandbox="${frameSandbox}" src="/frame"></iframe>` });
          }
          if (url === `${origin}/frame`) return route.fulfill({ contentType: 'text/html',
            headers: { 'Content-Security-Policy': mode === 'desktop-frame' ? desktopPolicy : meta.csp },
            body: mode === 'desktop-frame' ? html.toString().replace('<head>', '<head>' + storage) + trailing : html });
          unexpected.push(url);
          return route.abort();
        });
        const target = mode === 'desktop-frame' ? page.frameLocator('iframe') : page;
        const open = () => page.goto(`${origin}/${mode === 'desktop-frame' ? 'outer' : 'frame'}`);
        await open();
        assert.equal(await target.locator('main').evaluate(() => self.origin), 'null');
        if (id === 'interactive_report') {
          const toggle = target.getByRole('button', { name: 'Observation notes' });
          const detail = target.getByText('Visibility <5 mi & improving', { exact: true });
          await target.getByRole('heading', { name: 'Coastal briefing' }).waitFor({ state: 'visible' });
          assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
          assert.equal(await detail.isVisible(), false);
          await toggle.click();
          await detail.waitFor({ state: 'visible' });
          assert.equal(await toggle.getAttribute('aria-expanded'), 'true');
          await toggle.press('Enter');
          assert.equal(await detail.isVisible(), false);
          await toggle.click();
          await open();
          assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
          await detail.waitFor({ state: 'attached' });
          assert.equal(await detail.isVisible(), false);
        } else {
          const output = target.locator('output');
          const inc = target.getByRole('button', { name: 'Increment' });
          const reset = target.getByRole('button', { name: 'Reset' });
          await target.getByRole('heading', { name: 'Bolts & nuts' }).waitFor({ state: 'visible' });
          assert.equal(await output.innerText(), '998');
          await inc.click();
          assert.equal(await output.innerText(), '999');
          assert.equal(await inc.isDisabled(), true);
          await reset.click();
          assert.equal(await output.innerText(), '998');
          assert.equal(await inc.isEnabled(), true);
          await inc.click();
          await open();
          assert.equal(await output.innerText(), '998');
        }
        assert.deepEqual(messages, []);
        assert.deepEqual(unexpected, []);
        assert.deepEqual(errors, []);
        if (mode === 'desktop-frame') assert.ok(heights > 0, 'client height reporter still runs');
        console.log(`PASS Chromium ${browser.version()} ${mode}/${id}: interaction, reopen reset, ` +
                    `opaque origin, 0 storage messages, 0 unexpected requests, 0 page errors`);
      } finally {
        await context.close();
      }
    }
  }
} finally {
  await browser.close();
}
