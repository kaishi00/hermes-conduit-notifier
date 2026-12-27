// Starts real relay processes for the tests. Outside test/, where `node --test`
// would run this file as a test of its own.
import { spawn } from 'node:child_process';
import { createServer } from 'node:net';
import { fileURLToPath } from 'node:url';

const given = new Set();

// A loopback port nothing listens on, and none this process was given before:
// the system may hand one out again before its relay has started.
export async function freePort() {
  for (;;) {
    const port = await new Promise((resolve, reject) => {
      const probe = createServer();
      probe.on('error', reject);
      probe.listen(0, '127.0.0.1', () => {
        const { port: free } = probe.address();
        probe.close(() => resolve(free));
      });
    });
    if (given.has(port)) continue;
    given.add(port);
    return port;
  }
}

// The relay on `port`, once it says itself that it listens. /healthz can't
// tell: another test's relay on that port answers it too, and the tests then
// talk to that one until it stops (notifier issue 2050). A relay that ends
// first fails the start at once, with what it wrote. Its JSON log lines are
// collected in `child.logs`.
export async function startRelay(port, env, { timeoutMs = 10_000 } = {}) {
  const child = spawn(process.execPath, ['src/server.mjs'], {
    // fileURLToPath: URL.pathname yields "/C:/…" on Windows, which spawn
    // rejects; the file-path form works on every platform.
    cwd: fileURLToPath(new URL('..', import.meta.url)),
    env: { ...process.env, HOST: '127.0.0.1', PORT: String(port), PUBLIC_URL: `https://relay-${port}.example`, ...env },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  child.logs = [];
  let stderr = '';
  child.stderr.on('data', (chunk) => { stderr = (stderr + chunk).slice(-2_000); });
  await new Promise((resolve, reject) => {
    const fail = (why) => {
      child.kill('SIGKILL');
      reject(new Error(`the relay on port ${port} ${why}: ${stderr.trim() || 'it wrote no error'}`));
    };
    const timer = setTimeout(() => fail(`did not start in ${timeoutMs} ms`), timeoutMs);
    // 'close', not 'exit': everything it wrote has arrived by then.
    const ended = (code, signal) => { clearTimeout(timer); fail(`ended before it listened (${signal ?? code})`); };
    child.once('close', ended);
    for (const stream of [child.stdout, child.stderr]) {
      let pending = '';
      stream.setEncoding('utf8');
      stream.on('data', (chunk) => {
        const lines = (pending + chunk).split('\n');
        pending = lines.pop();
        for (const line of lines) {
          let entry;
          try { entry = JSON.parse(line); } catch { continue; }
          child.logs.push(entry);
          if (entry?.message === 'Conduit push relay listening') { clearTimeout(timer); child.off('close', ended); resolve(); }
        }
      });
    }
  });
  return child;
}
