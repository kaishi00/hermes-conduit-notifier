import { strict as assert } from 'node:assert';
import { createHash, generateKeyPairSync, randomBytes } from 'node:crypto';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer as createNetServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { after, test } from 'node:test';

import { clearPushFor, clearPushesFor, validateEvent } from '../src/server.mjs';
import { RelayStore } from '../src/store.mjs';

const dir = mkdtempSync(join(tmpdir(), 'conduit-relay-clear-'));
const keyPath = join(dir, 'ephemeral-key.pem');
const { privateKey } = generateKeyPairSync('ec', { namedCurve: 'P-256' });
writeFileSync(keyPath, privateKey.export({ type: 'sec1', format: 'pem' }));
const children = [];

after(async () => {
  await Promise.all(children.map(stopRelay));
  rmSync(dir, { recursive: true, force: true });
});

async function stopRelay(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return;
  const waitForExit = (timeoutMs) => new Promise((resolve) => {
    if (child.exitCode !== null || child.signalCode !== null) { resolve(true); return; }
    const onExit = () => { clearTimeout(timer); resolve(true); };
    const timer = setTimeout(() => { child.off('exit', onExit); resolve(false); }, timeoutMs);
    timer.unref?.();
    child.once('exit', onExit);
  });
  child.kill('SIGTERM');
  if (await waitForExit(5_000)) return;
  child.kill('SIGKILL');
  await waitForExit(2_000);
}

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

async function startRelay({ apnsMode = 'accept', dataPath, env = {}, capture = true } = {}) {
  const port = await closedPort();
  const dataFile = dataPath ?? join(dir, `relay-${port}.json`);
  const capturePath = capture ? join(dir, `capture-${port}.jsonl`) : undefined;
  const child = spawn(process.execPath, ['src/server.mjs'], {
    cwd: fileURLToPath(new URL('..', import.meta.url)),
    env: {
      ...process.env,
      HOST: '127.0.0.1',
      PORT: String(port),
      PUBLIC_URL: `https://relay-${port}.example`,
      DATA_PATH: dataFile,
      APNS_KEY_PATH: keyPath,
      APNS_KEY_ID: 'AAAAAAAAAA',
      APNS_TEAM_ID: 'BBBBBBBBBB',
      APNS_TOPIC: 'com.milim.relay',
      RELAY_TOKEN_PROOF: 'optional',
      APNS_MODE: apnsMode,
      RELAY_TEST_SEAMS: '1',
      ...(capturePath ? { APNS_CAPTURE_PATH: capturePath } : {}),
      ...env,
    },
    stdio: 'ignore',
  });
  children.push(child);
  const base = `http://127.0.0.1:${port}`;
  const deadline = Date.now() + 10_000;
  for (;;) {
    try {
      if ((await fetch(`${base}/healthz`)).ok) break;
    } catch {}
    if (Date.now() > deadline) throw new Error('relay did not start');
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  return { base, child, capturePath, dataPath: dataFile };
}

async function api(base, path, { method = 'GET', body, credential } = {}) {
  const response = await fetch(`${base}${path}`, {
    method,
    headers: {
      ...(body !== undefined ? { 'content-type': 'application/json' } : {}),
      ...(credential ? { authorization: `Bearer ${credential}` } : {}),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return { status: response.status, json: await response.json().catch(() => null) };
}

function captured(file) {
  if (!file || !existsSync(file)) return [];
  // Only whole lines: the relay may be writing the last one right now.
  return readFileSync(file, 'utf8').split('\n').slice(0, -1).map((line) => JSON.parse(line));
}

async function waitFor(check, message, timeoutMs = 10_000) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    let value;
    try { value = check(); } catch {}
    if (value) return value;
    if (Date.now() > deadline) throw new Error(message);
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
}

async function registerAndPair(base, {
  deviceToken = randomBytes(32).toString('hex'),
  dashboardId,
  preferences = { enabled: true, decision_cards: true },
  voipToken,
  watchVoipToken,
  gatewayName = 'clear test gateway',
} = {}) {
  const registered = await api(base, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: deviceToken,
      environment: 'production',
      preferences,
    },
  });
  assert.equal(registered.status, 201, JSON.stringify(registered.json));
  const installationId = registered.json.installation.id;
  const deviceCredential = registered.json.credential;
  if (voipToken || watchVoipToken) {
    const updated = await api(base, `/v1/installations/${installationId}`, {
      method: 'PUT',
      credential: deviceCredential,
      body: {
        ...(voipToken ? { voip_token: voipToken } : {}),
        ...(watchVoipToken ? { watch_voip_token: watchVoipToken } : {}),
      },
    });
    assert.equal(updated.status, 200, JSON.stringify(updated.json));
  }
  const pairing = await api(base, `/v1/installations/${installationId}/pairings`, {
    method: 'POST',
    credential: deviceCredential,
    body: dashboardId ? { dashboard_id: dashboardId } : {},
  });
  assert.equal(pairing.status, 201, JSON.stringify(pairing.json));
  const claimed = await api(base, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: gatewayName },
  });
  assert.equal(claimed.status, 200, JSON.stringify(claimed.json));
  return {
    installationId,
    deviceCredential,
    gatewayCredential: claimed.json.credential,
    gatewayId: claimed.json.gateway_id,
    deviceToken,
  };
}

const scopeToken = (gatewayId, seed) => createHash('sha256').update(`${gatewayId}:${seed}`).digest('hex').slice(0, 16);

const clearEvent = (id, clear, extra = {}) => ({
  event_id: `clear:${id.padEnd(32, '0')}`,
  type: 'notifications.clear',
  plugin_version: '0.310.0',
  plugin_capabilities: ['notifications-clear'],
  profile: 'work',
  clear,
  ...extra,
});

// ── Pure builder / validation ────────────────────────────────────────────

test('validateEvent accepts a content-free clear, defaults kind, and ignores e2e/content fields', () => {
  const full = {
    kind: 'waiting',
    session_ids: ['s-1', 's-2'],
    chat: 'root',
    slot: 'a'.repeat(16),
    request_id: 'conduit-push-abcd',
    room: 'room-zoo',
    token: 'b'.repeat(16),
  };
  const event = validateEvent(clearEvent('1', full));
  assert.equal(event.type, 'notifications.clear');
  assert.equal(event.eventId, `clear:${'1'.padEnd(32, '0')}`);
  assert.deepEqual(event.clear, full);
  assert.equal(event.e2e, undefined);
  assert.equal(validateEvent(clearEvent('2', { session_ids: ['s-1'] })).clear.kind, 'completion');

  const dirty = validateEvent({
    ...clearEvent('3', { ...full, title: 'secret', body: 'secret', decision: { kind: 'clarify' }, call: { id: 'x' }, place: 'secret' }),
    title: 'secret', body: 'secret', decision: { kind: 'clarify', request_id: 'x' },
    call: { id: 'x' }, place: 'secret', session_title: 'secret', dashboard_id: 'attacker', gateway_id: 'attacker',
    e2e: { v: 1, garbage: true },
  });
  assert.deepEqual(dirty.clear, full, 'content fields beside or inside the clear are dropped');
  assert.equal(dirty.title, undefined);
  assert.equal(dirty.body, undefined);
  assert.equal(dirty.e2e, undefined);
  assert.equal(dirty.dashboard_id, undefined);
  assert.equal(dirty.gateway_id, undefined);
});

test('validateClear refuses malformed clears or one with no identifier', () => {
  assert.deepEqual(validateEvent(clearEvent('4', { session_ids: [], request_id: 'abcd' })).clear,
    { kind: 'completion', session_ids: [], request_id: 'abcd' });
  assert.deepEqual(validateEvent(clearEvent('5', { session_ids: [], slot: 'a'.repeat(16) })).clear,
    { kind: 'completion', session_ids: [], slot: 'a'.repeat(16) });
  assert.deepEqual(validateEvent(clearEvent('5', { session_ids: [], room: 'room-zoo' })).clear,
    { kind: 'completion', session_ids: [], room: 'room-zoo' });
  const invalid = [
    undefined, null, [], {}, { session_ids: [] }, { kind: 'completion' },
    { session_ids: 's-1' }, { session_ids: ['s-1', 's-1', 's-2', 's-3', 's-4', 's-5', 's-6', 's-7', 's-8', 's-9',
      's-10', 's-11', 's-12', 's-13', 's-14', 's-15', 's-16'] },
    { session_ids: ['s\n'] }, { session_ids: [1] }, { kind: 'loud', session_ids: ['s'] },
    { session_ids: ['s'], slot: 'A'.repeat(16) }, { session_ids: ['s'], slot: 'a'.repeat(15) },
    { session_ids: ['s'], request_id: 'x' }, { session_ids: ['s'], request_id: 'bad id!' },
    { session_ids: ['s'], room: '/bad' }, { session_ids: ['s'], token: 'z'.repeat(16) },
    { session_ids: ['s'], token: 'b'.repeat(15) }, { session_ids: ['s'], chat: 7 },
  ];
  for (const clear of invalid) {
    assert.throws(
      () => validateEvent(clearEvent('6', clear)),
      (error) => error.status === 400 && error.message === 'invalid_clear',
      JSON.stringify(clear),
    );
  }
});

test('clearPushFor builds the exact silent background payload, thread and expiration', () => {
  const event = validateEvent(clearEvent('7', {
    kind: 'waiting', session_ids: ['s-1'], chat: 'root-chat',
    request_id: 'conduit-push-abcd', room: 'room-zoo',
  }));
  const push = clearPushFor(event, { id: 'gw-1', dashboardId: 'dash-1' },
    { topic: 'com.milim.relay', nowSeconds: 1_800_000_000 });
  assert.equal(push.pushType, 'background');
  assert.equal(push.priority, 5);
  assert.equal(push.topic, 'com.milim.relay');
  assert.equal(push.expiration, 1_800_000_300);
  assert.deepEqual(push.payload, {
    aps: { 'content-available': 1 },
    conduit: {
      type: 'notifications.clear',
      gateway_id: 'gw-1',
      dashboard_id: 'dash-1',
      clear: {
        kind: 'waiting',
        thread: scopeToken('gw-1', 'root-chat'),
        session_ids: ['s-1'],
        chat: 'root-chat',
        request_id: 'conduit-push-abcd',
        room: 'room-zoo',
      },
    },
  });
  assert.equal(push.payload.aps.alert, undefined);
  assert.equal(push.payload.aps.sound, undefined);

  // Slot overrides chat/session; token (the E2E HMAC thread token) overrides both.
  const slot = validateEvent(clearEvent('8', {
    session_ids: ['s-1'], chat: 'root-chat', slot: 'a'.repeat(16),
  }));
  assert.equal(clearPushFor(slot, { id: 'gw-1' }, { topic: 't' }).payload.conduit.clear.thread,
    scopeToken('gw-1', `slot:${'a'.repeat(16)}`));
  const token = validateEvent(clearEvent('9', {
    session_ids: ['s-1'], chat: 'root-chat', slot: 'a'.repeat(16), token: 'b'.repeat(16),
  }));
  const tokenPush = clearPushFor(token, { id: 'gw-1' }, { topic: 't' });
  assert.equal(tokenPush.payload.conduit.clear.thread, scopeToken('gw-1', 'b'.repeat(16)));
  assert.ok(!JSON.stringify(tokenPush.payload).includes('b'.repeat(16)), 'the token itself is not forwarded');

  // Gateway-less callers keep the raw seed; request_id is the last identifier seed.
  const requestOnly = validateEvent(clearEvent('10', { session_ids: [], request_id: 'conduit-push-abcd' }));
  const direct = clearPushFor(requestOnly, undefined, { topic: 't', nowSeconds: 10 });
  assert.equal(direct.payload.conduit.gateway_id, undefined);
  assert.equal(direct.payload.conduit.dashboard_id, undefined);
  assert.equal(direct.payload.conduit.clear.thread, 'conduit-push-abcd');
  assert.equal(direct.expiration, 310);
  const plain = validateEvent(clearEvent('11', { session_ids: ['s-1', 's-2'] }));
  assert.equal(clearPushFor(plain, undefined, { topic: 't' }).payload.conduit.clear.thread, 's-1');

  // A group-room read names the room alone: the room seeds the thread.
  const roomOnly = validateEvent(clearEvent('12', { session_ids: [], room: 'room-zoo' }));
  const roomPush = clearPushFor(roomOnly, { id: 'gw-1' }, { topic: 't' });
  assert.deepEqual(roomPush.payload.conduit.clear, {
    kind: 'completion', thread: scopeToken('gw-1', 'room-zoo'), session_ids: [], room: 'room-zoo',
  });
});

test('clearPushesFor partitions many long session ids under the APNs bound with one thread', () => {
  const sessionIds = Array.from({ length: 16 }, (_, index) => `${String(index).padStart(2, '0')}-${'s'.repeat(500)}`);
  const event = validateEvent(clearEvent('13', {
    kind: 'waiting', session_ids: sessionIds, request_id: 'req-bigclear', room: 'room-zoo',
  }));
  const pushes = clearPushesFor(event, { id: 'gw-big', dashboardId: 'dash-big' },
    { topic: 'com.milim.relay', nowSeconds: 1_800_000_000 });
  assert.ok(pushes.length >= 2, 'the clear is split');
  const thread = scopeToken('gw-big', sessionIds[0]);
  const seen = [];
  for (const push of pushes) {
    assert.ok(Buffer.byteLength(JSON.stringify(push.payload)) <= 4096);
    assert.ok(Buffer.byteLength(JSON.stringify(push.payload)) <= 3800);
    assert.deepEqual(push.payload.aps, { 'content-available': 1 });
    assert.equal(push.pushType, 'background');
    const clear = push.payload.conduit.clear;
    assert.equal(clear.thread, thread);
    assert.equal(clear.kind, 'waiting');
    assert.equal(clear.request_id, 'req-bigclear');
    assert.equal(clear.room, 'room-zoo');
    assert.ok(clear.session_ids.length > 0);
    seen.push(...clear.session_ids);
  }
  assert.deepEqual(seen, sessionIds);
});

// ── Delivery, coalescing, rate limit, errors ────────────────────────────

test('clear events reach APNs as background pushes, coalesce, and carry the E2E thread token', async () => {
  const relay = await startRelay();
  try {
    const dashboardId = '0f5c8a34-1b2d-4e5f-8a9b-0c1d2e3f4a5b';
    const target = await registerAndPair(relay.base, { dashboardId });
    const send = (id, clear) => api(relay.base, '/v1/events', {
      method: 'POST', credential: target.gatewayCredential, body: clearEvent(id, clear),
    });
    const first = await send('a1', { kind: 'completion', session_ids: ['s-1'] });
    assert.deepEqual(first, { status: 202, json: { accepted: true, delivered: true, background: true } });
    const duplicate = await send('a2', { kind: 'completion', session_ids: ['s-1'] });
    assert.deepEqual(duplicate,
      { status: 202, json: { accepted: true, delivered: true, background: true, coalesced: true } });
    const other = await send('a3', { kind: 'waiting', session_ids: ['s-1'], request_id: 'req-1234' });
    assert.deepEqual(other, { status: 202, json: { accepted: true, delivered: true, background: true } });
    const token = 'b'.repeat(16);
    const sealed = await send('a4', { kind: 'completion', session_ids: ['s-2'], token });
    assert.equal(sealed.status, 202);

    const pushes = await waitFor(() => {
      const lines = captured(relay.capturePath);
      return lines.length === 3 ? lines : null;
    }, 'three clear pushes captured');
    assert.equal(pushes[0].deviceToken, target.deviceToken);
    assert.equal(pushes[0].notification.pushType, 'background');
    assert.equal(pushes[0].notification.priority, 5);
    assert.equal(pushes[0].notification.topic, 'com.milim.relay');
    assert.deepEqual(pushes[0].notification.payload.aps, { 'content-available': 1 });
    assert.deepEqual(pushes[0].notification.payload.conduit, {
      type: 'notifications.clear',
      gateway_id: target.gatewayId,
      dashboard_id: dashboardId,
      clear: {
        kind: 'completion',
        thread: scopeToken(target.gatewayId, 's-1'),
        session_ids: ['s-1'],
      },
    });
    assert.deepEqual(pushes[1].notification.payload.conduit.clear, {
      kind: 'waiting', thread: scopeToken(target.gatewayId, 's-1'),
      session_ids: ['s-1'], request_id: 'req-1234',
    });
    assert.deepEqual(pushes[2].notification.payload.conduit.clear, {
      kind: 'completion', thread: scopeToken(target.gatewayId, token), session_ids: ['s-2'],
    });

    const roomOnly = await send('a5', { session_ids: [], room: 'room-zoo' });
    assert.deepEqual(roomOnly, { status: 202, json: { accepted: true, delivered: true, background: true } });
    const roomPush = await waitFor(() => {
      const lines = captured(relay.capturePath);
      return lines.length === 4 ? lines[3] : null;
    }, 'room-only clear delivered');
    assert.deepEqual(roomPush.notification.payload.conduit.clear, {
      kind: 'completion', thread: scopeToken(target.gatewayId, 'room-zoo'), session_ids: [], room: 'room-zoo',
    });
  } finally {
    await stopRelay(relay.child);
  }
});

test('clear pushes are rate limited per installation and fail with 502 on APNs errors', async () => {
  const limited = await startRelay({ env: { RELAY_TEST_NOTIFICATIONS_CLEAR_PER_HOUR: '2' } });
  try {
    const target = await registerAndPair(limited.base);
    const send = (id, session) => api(limited.base, '/v1/events', {
      method: 'POST', credential: target.gatewayCredential,
      body: clearEvent(id, { session_ids: [session] }),
    });
    assert.equal((await send('b1', 's-1')).status, 202);
    assert.equal((await send('b2', 's-2')).status, 202);
    const refused = await send('b3', 's-3');
    assert.deepEqual(refused, { status: 429, json: { error: 'rate_limited' } });
  } finally {
    await stopRelay(limited.child);
  }

  const rejecting = await startRelay({ apnsMode: 'reject' });
  try {
    const target = await registerAndPair(rejecting.base);
    const response = await api(rejecting.base, '/v1/events', {
      method: 'POST', credential: target.gatewayCredential,
      body: clearEvent('c1', { session_ids: ['s-1'] }),
    });
    assert.equal(response.status, 502);
    assert.equal(response.json.error, 'apns_rejected');
  } finally {
    await stopRelay(rejecting.child);
  }
});

test('a clear with no active device token answers 401', async () => {
  const dataPath = join(dir, 'relay-no-token.json');
  const fixture = new RelayStore(dataPath);
  const created = fixture.createInstallation({
    bundleId: 'com.milim.relay', deviceToken: 'e'.repeat(64), environment: 'production',
  });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'no token');
  delete fixture.data.installations[created.installation.id].deviceToken;
  fixture.save();
  const relay = await startRelay({ dataPath });
  try {
    const response = await api(relay.base, '/v1/events', {
      method: 'POST',
      credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
      body: clearEvent('d1', { session_ids: ['s-1'] }),
    });
    assert.deepEqual(response, { status: 401, json: { error: 'unauthorized' } });
  } finally {
    await stopRelay(relay.child);
  }
});

test('a large clear reaches APNs as multiple bounded pushes carrying every session id and one thread', async () => {
  const relay = await startRelay();
  try {
    const dashboardId = '22222222-3333-4444-8555-666666666666';
    const target = await registerAndPair(relay.base, { dashboardId });
    const sessionIds = Array.from({ length: 16 }, (_, index) => `${String(index).padStart(2, '0')}-${'s'.repeat(500)}`);
    const response = await api(relay.base, '/v1/events', {
      method: 'POST', credential: target.gatewayCredential,
      body: clearEvent('e1', { kind: 'waiting', session_ids: sessionIds, request_id: 'req-bigclear', room: 'room-zoo' }),
    });
    assert.deepEqual(response, { status: 202, json: { accepted: true, delivered: true, background: true } });
    const lines = captured(relay.capturePath);
    assert.ok(lines.length >= 2, `split into ${lines.length} pushes`);
    const thread = scopeToken(target.gatewayId, sessionIds[0]);
    const seen = [];
    for (const line of lines) {
      assert.equal(line.deviceToken, target.deviceToken);
      assert.ok(Buffer.byteLength(JSON.stringify(line.notification.payload)) <= 4096);
      assert.ok(Buffer.byteLength(JSON.stringify(line.notification.payload)) <= 3800);
      const clear = line.notification.payload.conduit.clear;
      assert.equal(line.notification.payload.conduit.gateway_id, target.gatewayId);
      assert.equal(line.notification.payload.conduit.dashboard_id, dashboardId);
      assert.equal(clear.thread, thread);
      assert.equal(clear.kind, 'waiting');
      assert.equal(clear.request_id, 'req-bigclear');
      assert.equal(clear.room, 'room-zoo');
      assert.ok(clear.session_ids.length > 0);
      seen.push(...clear.session_ids);
    }
    assert.deepEqual(seen, sessionIds, 'every session id arrives exactly once, in order');
  } finally {
    await stopRelay(relay.child);
  }
});

test('the same clear request id through two gateways of one installation is two pushes', async () => {
  const relay = await startRelay();
  try {
    const dashboardId = '55555555-6666-4777-8888-999999999999';
    const first = await registerAndPair(relay.base, { dashboardId, gatewayName: 'first gateway' });
    const secondPairing = await api(relay.base, `/v1/installations/${first.installationId}/pairings`, {
      method: 'POST', credential: first.deviceCredential, body: { dashboard_id: dashboardId },
    });
    assert.equal(secondPairing.status, 201, JSON.stringify(secondPairing.json));
    const secondClaim = await api(relay.base, '/v1/pairings/claim', {
      method: 'POST', body: { pairing_code: secondPairing.json.pairing_code, gateway_name: 'second gateway' },
    });
    assert.equal(secondClaim.status, 200, JSON.stringify(secondClaim.json));
    const secondCredential = secondClaim.json.credential;
    const secondGatewayId = secondClaim.json.gateway_id;
    assert.notEqual(secondGatewayId, first.gatewayId);

    const clear = { kind: 'waiting', session_ids: ['s-1'], request_id: 'conduit-push-same' };
    const one = await api(relay.base, '/v1/events', {
      method: 'POST', credential: first.gatewayCredential, body: clearEvent('h1', clear),
    });
    const two = await api(relay.base, '/v1/events', {
      method: 'POST', credential: secondCredential, body: clearEvent('h2', clear),
    });
    assert.deepEqual(one, { status: 202, json: { accepted: true, delivered: true, background: true } });
    assert.deepEqual(two, { status: 202, json: { accepted: true, delivered: true, background: true } });
    const lines = await waitFor(() => {
      const capturedLines = captured(relay.capturePath);
      return capturedLines.length === 2 ? capturedLines : null;
    }, 'two gateway-scoped clear pushes captured');
    assert.equal(lines[0].deviceToken, first.deviceToken);
    assert.equal(lines[1].deviceToken, first.deviceToken);
    const byGateway = new Map(lines.map((line) => [line.notification.payload.conduit.gateway_id, line]));
    assert.deepEqual([...byGateway.keys()].sort(), [first.gatewayId, secondGatewayId].sort());
    for (const gatewayId of [first.gatewayId, secondGatewayId]) {
      const line = byGateway.get(gatewayId);
      const sent = line.notification.payload.conduit;
      assert.equal(sent.clear.request_id, 'conduit-push-same');
      assert.equal(sent.clear.thread, scopeToken(gatewayId, 's-1'),
        'the same thread seed scopes differently per gateway');
    }

    // The same gateway's second send with the same request id still coalesces.
    const again = await api(relay.base, '/v1/events', {
      method: 'POST', credential: first.gatewayCredential, body: clearEvent('h3', clear),
    });
    assert.deepEqual(again,
      { status: 202, json: { accepted: true, delivered: true, background: true, coalesced: true } });
    await new Promise((resolve) => setTimeout(resolve, 100));
    assert.equal(captured(relay.capturePath).length, 2, 'no third push for the duplicate');
  } finally {
    await stopRelay(relay.child);
  }
});

test('concurrent matching clears coalesce while the first waits on APNs, and a failed send can be retried', async () => {
  const delayed = await startRelay({ env: { APNS_SEND_DELAY_MS: '250' } });
  try {
    const target = await registerAndPair(delayed.base);
    const send = (id, clear) => api(delayed.base, '/v1/events', {
      method: 'POST', credential: target.gatewayCredential, body: clearEvent(id, clear),
    });
    const clear = { kind: 'completion', session_ids: ['s-1'] };
    const responses = await Promise.all([send('f1', clear), send('f2', clear)]);
    for (const response of responses) assert.equal(response.status, 202);
    assert.equal(responses.filter((response) => response.json.coalesced === true).length, 1,
      'the duplicate is coalesced while the first send is still pending');
    assert.equal(responses.filter((response) => response.json.delivered === true).length, 2);
    await waitFor(() => captured(delayed.capturePath).length === 1, 'only one push for the pair');
    await new Promise((resolve) => setTimeout(resolve, 350));
    assert.equal(captured(delayed.capturePath).length, 1, 'the pending send was not duplicated');
  } finally {
    await stopRelay(delayed.child);
  }

  const failing = await startRelay({ env: { APNS_FAIL_FIRST: '1' } });
  try {
    const target = await registerAndPair(failing.base);
    const send = (id, clear) => api(failing.base, '/v1/events', {
      method: 'POST', credential: target.gatewayCredential, body: clearEvent(id, clear),
    });
    const clear = { kind: 'completion', session_ids: ['s-1'] };
    const failed = await send('g1', clear);
    assert.equal(failed.status, 502);
    assert.equal(failed.json.error, 'apns_unreachable');
    assert.equal(captured(failing.capturePath).length, 0);
    const retried = await send('g2', clear);
    assert.deepEqual(retried, { status: 202, json: { accepted: true, delivered: true, background: true } });
    assert.equal(captured(failing.capturePath).length, 1, 'the retry sends after the failed pending entry is cleared');
  } finally {
    await stopRelay(failing.child);
  }
});

// ── Decision settle clears ───────────────────────────────────────────────

test('answering or releasing a clarify decision sends that installation a waiting clear', async () => {
  const relay = await startRelay();
  try {
    const dashboardId = '11111111-2222-4333-8444-555555555555';
    const target = await registerAndPair(relay.base, { dashboardId });
    const park = async (id, eventId, decision) => {
      const response = await api(relay.base, '/v1/events', {
        method: 'POST', credential: target.gatewayCredential,
        body: {
          type: 'input.needed', event_id: eventId, session_id: 'sess-1', profile: 'work',
          decision: { kind: 'clarify', request_id: id, ...decision },
        },
      });
      assert.equal(response.status, 202, JSON.stringify(response.json));
    };
    const clearsFor = (requestId) => captured(relay.capturePath)
      .filter((line) => line.notification.payload.conduit?.type === 'notifications.clear'
        && line.notification.payload.conduit.clear.request_id === requestId);

    // Scalar answer completes the decision.
    await park('conduit-push-clear1', 'input:clear0000001', { question: 'Color?', choices: ['Red', 'Blue'] });
    await waitFor(() => captured(relay.capturePath).length === 1, 'decision alert captured');
    assert.equal((await api(relay.base, '/v1/decisions/conduit-push-clear1/respond', {
      method: 'POST', credential: target.deviceCredential,
      body: { answer: 'Red', gateway_id: target.gatewayId },
    })).status, 200);
    const firstClear = await waitFor(() => clearsFor('conduit-push-clear1')[0], 'scalar decision clear');
    assert.deepEqual(firstClear.notification.payload.aps, { 'content-available': 1 });
    assert.deepEqual(firstClear.notification.payload.conduit, {
      type: 'notifications.clear',
      gateway_id: target.gatewayId,
      dashboard_id: dashboardId,
      clear: {
        kind: 'waiting',
        thread: scopeToken(target.gatewayId, 'sess-1'),
        session_ids: ['sess-1'],
        request_id: 'conduit-push-clear1',
      },
    });
    assert.equal(firstClear.deviceToken, target.deviceToken);

    // Batch: a partial answer sends no clear; the last answer does.
    const beforeBatch = captured(relay.capturePath).length;
    await park('conduit-push-clear2', 'input:clear0000002', {
      question: 'Which environment?', choices: ['staging', 'prod'],
      questions: [
        { qid: 'q0', question: 'Which environment?', choices: ['staging', 'prod'], multi_select: false },
        { qid: 'q1', question: 'Which tests?', choices: ['unit', 'ui'], multi_select: true },
      ],
    });
    await waitFor(() => captured(relay.capturePath).length === beforeBatch + 1, 'batch alert captured');
    assert.equal((await api(relay.base, '/v1/decisions/conduit-push-clear2/respond', {
      method: 'POST', credential: target.deviceCredential,
      body: { question_id: 'q0', answer: 'staging', gateway_id: target.gatewayId },
    })).status, 200);
    await new Promise((resolve) => setTimeout(resolve, 150));
    assert.equal(clearsFor('conduit-push-clear2').length, 0, 'no clear while a question remains');
    assert.equal((await api(relay.base, '/v1/decisions/conduit-push-clear2/respond', {
      method: 'POST', credential: target.deviceCredential,
      body: { question_id: 'q1', answer: '["unit"]', gateway_id: target.gatewayId },
    })).status, 200);
    await waitFor(() => clearsFor('conduit-push-clear2')[0], 'batch completion clear');

    // Release (DELETE) sends a waiting clear too, with the authenticated gateway's binding.
    const beforeRelease = captured(relay.capturePath).length;
    await park('conduit-push-clear3', 'input:clear0000003', { question: 'Later?' });
    await waitFor(() => captured(relay.capturePath).length === beforeRelease + 1, 'release alert captured');
    const released = await api(relay.base, '/v1/decisions/conduit-push-clear3', {
      method: 'DELETE', credential: target.gatewayCredential,
    });
    assert.deepEqual(released, { status: 200, json: { status: 'cancelled' } });
    const releaseClear = await waitFor(() => clearsFor('conduit-push-clear3')[0], 'release clear');
    assert.equal(releaseClear.notification.payload.conduit.gateway_id, target.gatewayId);
    assert.equal(releaseClear.notification.payload.conduit.dashboard_id, dashboardId);
    assert.equal(releaseClear.notification.payload.conduit.clear.kind, 'waiting');
    assert.equal(releaseClear.notification.payload.conduit.clear.request_id, 'conduit-push-clear3');
    assert.equal(releaseClear.notification.payload.conduit.clear.thread, scopeToken(target.gatewayId, 'sess-1'));
    assert.deepEqual(releaseClear.notification.payload.conduit.clear.session_ids, ['sess-1']);
    assert.equal(releaseClear.deviceToken, target.deviceToken);
  } finally {
    await stopRelay(relay.child);
  }
});

test('relay decision clears thread like the question alert and coalesce with the plugin waiting clear by request id', async () => {
  const relay = await startRelay({ env: { RELAY_TEST_NOTIFICATIONS_CLEAR_PER_HOUR: '1' } });
  try {
    const linesFor = (token) => captured(relay.capturePath).filter((line) => line.deviceToken === token);

    // E2E: the relay decision clear uses the envelope's thread token, so its
    // scoped thread equals the sealed question alert's thread.
    const e2eDash = '33333333-4444-4555-8666-777777777777';
    const e2eTarget = await registerAndPair(relay.base, { dashboardId: e2eDash });
    const e2eRequest = 'conduit-push-e2eclear1';
    const e2eEventId = 'input:cleare2e00000001';
    const e2eTok = '0123456789abcdef';
    const e2ePark = await api(relay.base, '/v1/events', {
      method: 'POST', credential: e2eTarget.gatewayCredential,
      body: {
        type: 'input.needed', event_id: e2eEventId,
        e2e: { v: 1, kid: '0123456789abcdef0123456789abcdef', msg: e2eEventId,
          iat: Math.floor(Date.now() / 1000), tok: e2eTok, z: 0, req: e2eRequest,
          n: 'AAAAAAAAAAAAAAAA', ct: 'B'.repeat(300) },
        clarify: { request_id: e2eRequest, qids: ['q0'], card: true },
      },
    });
    assert.equal(e2ePark.status, 202, JSON.stringify(e2ePark.json));
    await waitFor(() => linesFor(e2eTarget.deviceToken).length === 1, 'E2E question alert');
    const e2eAlert = linesFor(e2eTarget.deviceToken)[0];
    const e2eAlertThread = e2eAlert.notification.payload.aps['thread-id'];
    assert.equal(e2eAlertThread, scopeToken(e2eTarget.gatewayId, e2eTok));
    const e2eAnswer = await api(relay.base, `/v1/decisions/${e2eRequest}/respond`, {
      method: 'POST', credential: e2eTarget.deviceCredential,
      body: { question_id: 'q0', answer: 'Red' },
    });
    assert.equal(e2eAnswer.status, 200, JSON.stringify(e2eAnswer.json));
    await waitFor(() => linesFor(e2eTarget.deviceToken).length === 2, 'E2E decision clear');
    const e2eClear = linesFor(e2eTarget.deviceToken)[1];
    assert.equal(e2eClear.notification.pushType, 'background');
    assert.deepEqual(e2eClear.notification.payload.aps, { 'content-available': 1 });
    assert.deepEqual(e2eClear.notification.payload.conduit, {
      type: 'notifications.clear',
      gateway_id: e2eTarget.gatewayId,
      dashboard_id: e2eDash,
      clear: { kind: 'waiting', thread: e2eAlertThread, session_ids: [], request_id: e2eRequest },
    });
    // The plugin's own waiting clear for the same request id and the same
    // alert thread (the pairing's E2E token) coalesces, spending no second
    // push or rate-limit unit.
    const e2ePluginClear = await api(relay.base, '/v1/events', {
      method: 'POST', credential: e2eTarget.gatewayCredential,
      body: clearEvent('e2e2', {
        kind: 'waiting', session_ids: ['other-session'], request_id: e2eRequest, token: e2eTok,
      }),
    });
    assert.deepEqual(e2ePluginClear,
      { status: 202, json: { accepted: true, delivered: true, background: true, coalesced: true } });
    await new Promise((resolve) => setTimeout(resolve, 100));
    assert.equal(linesFor(e2eTarget.deviceToken).length, 2, 'one E2E background push');
    const e2eThird = await api(relay.base, '/v1/events', {
      method: 'POST', credential: e2eTarget.gatewayCredential,
      body: clearEvent('e2e3', { kind: 'waiting', session_ids: ['other-session'], request_id: 'conduit-push-other1' }),
    });
    assert.deepEqual(e2eThird, { status: 429, json: { error: 'rate_limited' } }, 'one hourly unit spent');

    // Plaintext: session/chat routing from the decision record seeds the same
    // scoped thread as the plaintext question alert, and coalesces too.
    const plainDash = '44444444-5555-4666-8777-888888888888';
    const plainTarget = await registerAndPair(relay.base, { dashboardId: plainDash });
    const plainRequest = 'conduit-push-plainclear1';
    const plainEventId = 'input:clearplain00001';
    const plainPark = await api(relay.base, '/v1/events', {
      method: 'POST', credential: plainTarget.gatewayCredential,
      body: {
        type: 'input.needed', event_id: plainEventId, session_id: 'sess-plain', chat: 'root-plain',
        profile: 'work',
        decision: { kind: 'clarify', request_id: plainRequest, question: 'Color?', choices: ['Red', 'Blue'] },
      },
    });
    assert.equal(plainPark.status, 202, JSON.stringify(plainPark.json));
    await waitFor(() => linesFor(plainTarget.deviceToken).length === 1, 'plaintext question alert');
    const plainAlert = linesFor(plainTarget.deviceToken)[0];
    const plainAlertThread = plainAlert.notification.payload.aps['thread-id'];
    assert.equal(plainAlertThread, scopeToken(plainTarget.gatewayId, 'root-plain'));
    const plainAnswer = await api(relay.base, `/v1/decisions/${plainRequest}/respond`, {
      method: 'POST', credential: plainTarget.deviceCredential,
      body: { answer: 'Red', gateway_id: plainTarget.gatewayId },
    });
    assert.equal(plainAnswer.status, 200, JSON.stringify(plainAnswer.json));
    await waitFor(() => linesFor(plainTarget.deviceToken).length === 2, 'plaintext decision clear');
    const plainClear = linesFor(plainTarget.deviceToken)[1];
    assert.equal(plainClear.notification.pushType, 'background');
    assert.deepEqual(plainClear.notification.payload.conduit, {
      type: 'notifications.clear',
      gateway_id: plainTarget.gatewayId,
      dashboard_id: plainDash,
      clear: {
        kind: 'waiting', thread: plainAlertThread, session_ids: ['sess-plain'], chat: 'root-plain',
        request_id: plainRequest,
      },
    });
    const plainPluginClear = await api(relay.base, '/v1/events', {
      method: 'POST', credential: plainTarget.gatewayCredential,
      body: clearEvent('plain2', {
        kind: 'waiting', session_ids: ['another-session'], request_id: plainRequest, chat: 'root-plain',
      }),
    });
    assert.deepEqual(plainPluginClear,
      { status: 202, json: { accepted: true, delivered: true, background: true, coalesced: true } });
    await new Promise((resolve) => setTimeout(resolve, 100));
    assert.equal(linesFor(plainTarget.deviceToken).length, 2, 'one plaintext background push');
    const plainThird = await api(relay.base, '/v1/events', {
      method: 'POST', credential: plainTarget.gatewayCredential,
      body: clearEvent('plain3', { kind: 'waiting', session_ids: ['another-session'], request_id: 'conduit-push-other2' }),
    });
    assert.deepEqual(plainThird, { status: 429, json: { error: 'rate_limited' } }, 'one hourly unit spent');
  } finally {
    await stopRelay(relay.child);
  }
});

// ── Computer declined ring settle ────────────────────────────────────────

test('a computer can settle a ring declined, stopping the phone and Watch without answering, and a later answer races 409', async () => {
  const relay = await startRelay();
  try {
    const target = await registerAndPair(relay.base, {
      voipToken: '9'.repeat(64), watchVoipToken: '7'.repeat(64),
    });
    const response = await api(relay.base, '/v1/events', {
      method: 'POST', credential: target.gatewayCredential,
      body: {
        type: 'call.requested', event_id: 'call:clear000000000001', session_id: 'st-1',
        call: { id: 'clear000000000001', kind: 'done', session_ids: ['st-1'] },
      },
    });
    assert.equal(response.status, 202, JSON.stringify(response.json));
    const ring = response.json.ring;
    await waitFor(() => captured(relay.capturePath).length === 2, 'phone and Watch ring');
    const settled = await api(relay.base, `/v1/rings/${ring.id}/settled`, {
      method: 'POST', body: { token: ring.token, by: 'computer', outcome: 'declined' },
    });
    assert.deepEqual(settled, { status: 200, json: { settled: true, notified: true } });
    const stops = await waitFor(() => {
      const lines = captured(relay.capturePath);
      return lines.length === 4 ? lines.slice(2) : null;
    }, 'phone and Watch stops captured');
    for (const stop of stops) {
      assert.equal(stop.notification.pushType, 'voip');
      assert.deepEqual(stop.notification.payload,
        { aps: {}, conduit: { ring: { id: ring.id, settled: 'declined', by: 'watch' } } });
    }
    assert.deepEqual(stops.map((push) => push.deviceToken).sort(), ['7'.repeat(64), '9'.repeat(64)]);
    const phoneLate = await api(relay.base, `/v1/rings/${ring.id}/settled`, {
      method: 'POST', body: { token: ring.token, by: 'phone', outcome: 'answered' },
    });
    assert.deepEqual(phoneLate,
      { status: 409, json: { error: 'already_settled', settled: { by: 'watch', outcome: 'declined' } } });
    const computerLate = await api(relay.base, `/v1/rings/${ring.id}/settled`, {
      method: 'POST', body: { token: ring.token, by: 'computer', outcome: 'answered' },
    });
    assert.deepEqual(computerLate,
      { status: 409, json: { error: 'already_settled', settled: { by: 'computer', outcome: 'declined' } } });
  } finally {
    await stopRelay(relay.child);
  }
});


test('request-id clears with different threads or gateways do not swallow each other', async () => {
  const relay = await startRelay();
  try {
    const target = await registerAndPair(relay.base, { dashboardId: '55555555-6666-4777-8888-999999999999' });
    const send = (id, clear) => api(relay.base, '/v1/events', {
      method: 'POST', credential: target.gatewayCredential, body: clearEvent(id, clear),
    });
    const first = await send('g1', { kind: 'waiting', session_ids: ['s-1'], request_id: 'req-gateway' });
    assert.deepEqual(first, { status: 202, json: { accepted: true, delivered: true, background: true } });
    // A different thread for the same request id (e.g. a pre-upgrade parked
    // decision clear beside the plugin's alert-threaded clear) is still sent.
    const second = await send('g2', { kind: 'waiting', session_ids: ['s-2'], request_id: 'req-gateway', chat: 'other-root' });
    assert.deepEqual(second, { status: 202, json: { accepted: true, delivered: true, background: true } });
    await waitFor(() => captured(relay.capturePath).length === 2, 'both request-id clears delivered');
  } finally {
    await stopRelay(relay.child);
  }
});
