import { strict as assert } from 'node:assert';
import { generateKeyPairSync } from 'node:crypto';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { createServer as createNetServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createServer as createHttp2Server } from 'node:http2';
import { after, afterEach, before, test } from 'node:test';

import { ApnsClient } from '../src/apns.mjs';

// Transport-level tests for the REAL ApnsClient — no APNS_MODE stub, no
// mocking of send(). The APNS_MODE seams bypass ApnsClient entirely, so a
// connection-level ClientHttp2Session failure (the shape that used to crash
// the whole relay as an unhandled 'error' event) was never exercised. Here
// the client talks to actual endpoints: a released loopback port (real
// connection refusal → session 'error') and a real local HTTP/2 server
// (success and APNs-style rejection responses).

const dir = mkdtempSync(join(tmpdir(), 'conduit-apns-'));
const keyPath = join(dir, 'ephemeral-key.pem');
const { privateKey } = generateKeyPairSync('ec', { namedCurve: 'P-256' });
writeFileSync(keyPath, privateKey.export({ type: 'sec1', format: 'pem' }));

after(() => rmSync(dir, { recursive: true, force: true }));

// Each client keeps its HTTP/2 session open between sends (#560); close
// them after every test so the test servers can finish.
const clients = [];
afterEach(() => { for (const apns of clients.splice(0)) apns.close(); });

function client(origin, timings = {}) {
  const apns = new ApnsClient({ keyPath, keyId: 'AAAAAAAAAA', teamId: 'BBBBBBBBBB', topic: 'com.milim.relay', origin, ...timings });
  clients.push(apns);
  return apns;
}

const notification = { payload: { aps: { alert: { title: 't', body: 'b' } } } };

// Reserve a loopback port and release it: connecting there must be refused,
// which surfaces as a genuine session-level 'error' inside http2.connect.
function closedPort() {
  return new Promise((resolve, reject) => {
    const probe = createNetServer();
    probe.listen(0, '127.0.0.1', () => {
      const port = probe.address().port;
      probe.close(() => resolve(port));
    });
    probe.on('error', reject);
  });
}

function startH2Server(handler) {
  return new Promise((resolve, reject) => {
    const server = createHttp2Server();
    server.on('stream', handler);
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => resolve({ server, origin: `http://127.0.0.1:${server.address().port}` }));
  });
}

test('a real connection-level session error rejects send() exactly once and the process survives', async () => {
  const { server, origin } = await startH2Server((stream) => {
    // Accept the stream, then tear the SERVER session down ungracefully
    // while the request is in flight (destroying the h2 session, NOT the
    // raw socket — Node forbids socket manipulation through a live session).
    // The client sees BOTH a stream error and a session error for this one
    // send, which is exactly the double-settlement shape the settle-once
    // guard exists for.
    stream.session.destroy();
  });
  const apns = client(origin);
  try {
    await assert.rejects(
      apns.send('a'.repeat(64), notification),
      (error) => {
        // The rejected promise is the ONLY failure surface the server sees;
        // assert it is a real error, not a hang or a synthetic value.
        assert.ok(error instanceof Error);
        return true;
      },
    );
    // Reaching this line at all is the regression proof: before the session
    // 'error' handler existed, an unhandled 'error' event terminated the
    // entire Node process. A second send proves the client and process are
    // still healthy and settle-once did not wedge the promise machinery.
    await assert.rejects(apns.send('b'.repeat(64), notification), Error);
  } finally {
    server.close();
    server.closeAllConnections?.();
  }
});

test('a refused connection surfaces as a rejected send() without crashing the process', async () => {
  const port = await closedPort();
  const apns = client(`https://127.0.0.1:${port}`);
  await assert.rejects(apns.send('c'.repeat(64), notification), (error) => {
    assert.ok(error instanceof Error);
    return true;
  });
  // Still alive: another send against another dead port fails the same way.
  const port2 = await closedPort();
  await assert.rejects(client(`https://127.0.0.1:${port2}`).send('d'.repeat(64), notification), Error);
});

test('a real 200 APNs response resolves exactly once with ok:true', async () => {
  const { server, origin } = await startH2Server((stream) => {
    stream.respond({ ':status': 200, 'content-type': 'application/json' });
    stream.end('{}');
  });
  try {
    const result = await client(origin).send('e'.repeat(64), notification);
    assert.deepEqual(result, { ok: true, status: 200, reason: null });
  } finally {
    server.close();
    server.closeAllConnections?.();
  }
});

test('a real APNs rejection response resolves with ok:false and the reason', async () => {
  const { server, origin } = await startH2Server((stream) => {
    stream.respond({ ':status': 403, 'content-type': 'application/json' });
    stream.end(JSON.stringify({ reason: 'BadDeviceToken' }));
  });
  try {
    const result = await client(origin).send('f'.repeat(64), notification);
    assert.deepEqual(result, { ok: false, status: 403, reason: 'BadDeviceToken' });
  } finally {
    server.close();
    server.closeAllConnections?.();
  }
});

test('a call goes out as a VoIP push on the voip topic with its expiration; others stay alerts', async () => {
  const seen = [];
  const { server, origin } = await startH2Server((stream, headers) => {
    seen.push(headers);
    stream.respond({ ':status': 200, 'content-type': 'application/json' });
    stream.end('{}');
  });
  try {
    await client(origin).send('e'.repeat(64), { payload: { conduit: {} }, pushType: 'voip', topic: 'com.milim.relay.voip', expiration: 1_800_000_300 });
    await client(origin).send('e'.repeat(64), notification);
    assert.equal(seen[0]['apns-push-type'], 'voip');
    assert.equal(seen[0]['apns-topic'], 'com.milim.relay.voip');
    assert.equal(seen[0]['apns-expiration'], '1800000300');
    assert.equal(seen[1]['apns-push-type'], 'alert');
    assert.equal(seen[1]['apns-topic'], 'com.milim.relay');
    assert.equal(seen[1]['apns-expiration'], undefined);
    assert.equal(seen[1]['apns-priority'], '10');
    await client(origin).send('e'.repeat(64), { payload: { aps: { 'content-available': 1 } }, pushType: 'background', priority: 5 });
    assert.equal(seen[2]['apns-push-type'], 'background');
    assert.equal(seen[2]['apns-priority'], '5', 'a background push must go at priority 5');
  } finally {
    server.close();
    server.closeAllConnections?.();
  }
});

// Guard the default origin so the DI seam cannot silently change production.
test('the default origin is production APNs', () => {
  const apns = new ApnsClient({ keyPath, keyId: 'AAAAAAAAAA', teamId: 'BBBBBBBBBB', topic: 'com.milim.relay' });
  assert.equal(apns.origin, 'https://api.push.apple.com');
});

test('sends share one HTTP/2 session: a burst and later sends open it once (#560)', async () => {
  const sessions = new Set();
  const { server, origin } = await startH2Server((stream) => {
    sessions.add(stream.session);
    stream.respond({ ':status': 200, 'content-type': 'application/json' });
    stream.end('{}');
  });
  try {
    const apns = client(origin);
    const burst = await Promise.all(Array.from({ length: 5 }, (_, index) => apns.send(String(index).repeat(64), notification)));
    assert.ok(burst.every((result) => result.ok));
    assert.deepEqual(await apns.send('a'.repeat(64), notification), { ok: true, status: 200, reason: null });
    assert.equal(apns.connects, 1, 'six sends, one connect');
    assert.equal(sessions.size, 1);
  } finally {
    server.close();
  }
});

test('after APNs sends GOAWAY the next push connects again and goes through', async () => {
  const { server, origin } = await startH2Server((stream) => {
    stream.respond({ ':status': 200, 'content-type': 'application/json' });
    stream.end('{}');
    stream.session.goaway();
  });
  try {
    const apns = client(origin);
    assert.equal((await apns.send('a'.repeat(64), notification)).ok, true);
    await new Promise((resolve) => setTimeout(resolve, 50));
    assert.equal((await apns.send('b'.repeat(64), notification)).ok, true);
    assert.equal(apns.connects, 2);
  } finally {
    server.close();
  }
});

test('a kept session that broke before its next push is retried once on a fresh one', async () => {
  // The server answers each session's first stream and drops the session on
  // its second: the shape of a kept connection that died between pushes.
  const answered = new WeakSet();
  const { server, origin } = await startH2Server((stream) => {
    if (answered.has(stream.session)) {
      stream.session.destroy();
      return;
    }
    answered.add(stream.session);
    stream.respond({ ':status': 200, 'content-type': 'application/json' });
    stream.end('{}');
  });
  try {
    const apns = client(origin);
    assert.equal((await apns.send('a'.repeat(64), notification)).ok, true);
    assert.deepEqual(await apns.send('b'.repeat(64), notification), { ok: true, status: 200, reason: null });
    assert.equal(apns.connects, 2, 'one retry on a fresh session');
  } finally {
    server.close();
  }
});

test('a kept session whose ping goes unanswered is retired, and the next push connects again', async () => {
  const { server, origin } = await startH2Server((stream) => {
    stream.respond({ ':status': 200, 'content-type': 'application/json' });
    stream.end('{}');
  });
  try {
    const apns = client(origin, { pingIntervalMs: 20, pingTimeoutMs: 20 });
    assert.equal((await apns.send('a'.repeat(64), notification)).ok, true);
    const kept = apns.session;
    // A ping that never comes back: the shape of a connection a NAT dropped.
    kept.ping = () => true;
    await new Promise((resolve) => setTimeout(resolve, 120));
    assert.equal(apns.session, null, 'the silent session was retired');
    assert.ok(kept.destroyed);
    assert.equal((await apns.send('b'.repeat(64), notification)).ok, true);
    assert.equal(apns.connects, 2);
  } finally {
    server.close();
  }
});

test('a kept session with no push for the idle time is closed though pings keep it busy', async () => {
  const { server, origin } = await startH2Server((stream) => {
    stream.respond({ ':status': 200, 'content-type': 'application/json' });
    stream.end('{}');
  });
  try {
    const apns = client(origin, { pingIntervalMs: 20, idleCloseMs: 60 });
    assert.equal((await apns.send('a'.repeat(64), notification)).ok, true);
    const kept = apns.session;
    await new Promise((resolve) => setTimeout(resolve, 150));
    assert.equal(apns.session, null);
    assert.ok(kept.closed);
  } finally {
    server.close();
  }
});

test('a burst larger than Node\'s listener limit shares the session without a warning', async () => {
  const warnings = [];
  const onWarning = (warning) => warnings.push(warning.name);
  process.on('warning', onWarning);
  const { server, origin } = await startH2Server((stream) => {
    setTimeout(() => {
      stream.respond({ ':status': 200, 'content-type': 'application/json' });
      stream.end('{}');
    }, 20);
  });
  try {
    const apns = client(origin);
    const results = await Promise.all(Array.from({ length: 30 }, (_, index) => apns.send(String(index % 10).repeat(64), notification)));
    assert.ok(results.every((result) => result.ok));
    assert.equal(apns.connects, 1);
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(warnings.filter((name) => name === 'MaxListenersExceededWarning'), []);
  } finally {
    process.off('warning', onWarning);
    server.close();
  }
});

test('when a shared session breaks, only the push APNs had not answered is sent again', async () => {
  // Two pushes share a kept session: APNs has answered the first one's
  // headers (its body still coming) and not the second when the session
  // fails, which reaches both sends with one error.
  let firstSession = null;
  const seen = [];
  const { server, origin } = await startH2Server((stream, headers) => {
    seen.push(headers[':path']);
    if (firstSession && stream.session !== firstSession) {
      stream.respond({ ':status': 200, 'content-type': 'application/json' });
      stream.end('{}');
      return;
    }
    firstSession ??= stream.session;
    if (headers[':path'].endsWith('a'.repeat(64))) stream.respond({ ':status': 200, 'content-type': 'application/json' });
  });
  try {
    const apns = client(origin);
    // Open the session first so both pushes go on a kept one.
    const session = apns.currentSession();
    const sends = Promise.allSettled([
      apns.send('a'.repeat(64), notification),
      apns.send('b'.repeat(64), notification),
    ]);
    while (seen.length < 2) await new Promise((resolve) => setTimeout(resolve, 5));
    await new Promise((resolve) => setTimeout(resolve, 30));
    session.emit('error', new Error('connection reset'));
    session.destroy();
    const [answered, unanswered] = await sends;
    assert.equal(answered.status, 'rejected');
    assert.equal(answered.reason.apnsAnswered, true);
    assert.deepEqual(unanswered.value, { ok: true, status: 200, reason: null }, 'never answered: sent again on a fresh session');
    assert.equal(seen.filter((path) => path.endsWith('a'.repeat(64))).length, 1, 'answered: never sent again');
    assert.equal(seen.filter((path) => path.endsWith('b'.repeat(64))).length, 2);
  } finally {
    server.close();
  }
});

test('a push left unanswered past the send timeout retires the session and the next connects again', async () => {
  let held = true;
  const { server, origin } = await startH2Server((stream) => {
    if (held) { held = false; return; }
    stream.respond({ ':status': 200, 'content-type': 'application/json' });
    stream.end('{}');
  });
  try {
    const apns = client(origin, { sendTimeoutMs: 50 });
    await assert.rejects(apns.send('a'.repeat(64), notification), /timed out/);
    assert.equal(apns.session, null);
    assert.equal((await apns.send('b'.repeat(64), notification)).ok, true);
    assert.equal(apns.connects, 2);
  } finally {
    server.close();
  }
});

test('JWT cache age uses monotonic time so backward wall-clock jumps still rotate at 50 minutes', () => {
  let monoNs = 1_000_000_000n;
  let wallMs = 1_800_000_000_000;
  const apns = client('https://api.push.apple.com', {
    monoNow: () => monoNs,
    wallNow: () => wallMs,
  });
  const first = apns.authorizationToken();
  // Wall clock jumps backward by two hours while monotonic time advances 49m.
  wallMs -= 2 * 60 * 60 * 1000;
  monoNs += 49n * 60n * 1_000_000_000n;
  assert.equal(apns.authorizationToken(), first, 'still within 50 monotonic minutes');
  // One more monotonic minute crosses the 50m threshold despite the backward wall jump.
  monoNs += 60n * 1_000_000_000n;
  const second = apns.authorizationToken();
  assert.notEqual(second, first, 'rotates after 50 monotonic minutes regardless of NTP jump');
});

test('403 ExpiredProviderToken clears the cached JWT and retries once with a fresh token', async () => {
  const seenAuth = [];
  const { server, origin } = await startH2Server((stream, headers) => {
    seenAuth.push(headers.authorization);
    if (seenAuth.length === 1) {
      stream.respond({ ':status': 403, 'content-type': 'application/json' });
      stream.end(JSON.stringify({ reason: 'ExpiredProviderToken' }));
      return;
    }
    stream.respond({ ':status': 200, 'content-type': 'application/json' });
    stream.end('{}');
  });
  try {
    let wallMs = 1_800_000_000_000;
    const apns = client(origin, { wallNow: () => { wallMs += 1000; return wallMs; } });
    const result = await apns.send('a'.repeat(64), notification);
    assert.deepEqual(result, { ok: true, status: 200, reason: null });
    assert.equal(seenAuth.length, 2);
    assert.notEqual(seenAuth[0], seenAuth[1], 'retried with a freshly minted JWT');
  } finally {
    server.close();
  }
});

test('persistent 403 ExpiredProviderToken retries only once', async () => {
  let attempts = 0;
  const { server, origin } = await startH2Server((stream) => {
    attempts += 1;
    stream.respond({ ':status': 403, 'content-type': 'application/json' });
    stream.end(JSON.stringify({ reason: 'ExpiredProviderToken' }));
  });
  try {
    const apns = client(origin);
    const result = await apns.send('b'.repeat(64), notification);
    assert.deepEqual(result, { ok: false, status: 403, reason: 'ExpiredProviderToken' });
    assert.equal(attempts, 2, 'initial attempt plus at most one retry');
  } finally {
    server.close();
  }
});
