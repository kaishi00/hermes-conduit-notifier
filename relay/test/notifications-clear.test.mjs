import { strict as assert } from 'node:assert';
import { createHash, generateKeyPairSync, randomBytes } from 'node:crypto';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer as createNetServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { after, test } from 'node:test';

import { clearPushFor, validateEvent } from '../src/server.mjs';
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
  return readFileSync(file, 'utf8').trim().split('\n').filter(Boolean).map((line) => JSON.parse(line));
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
        thread: scopeToken(target.gatewayId, 'conduit-push-clear1'),
        session_ids: [],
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
    assert.equal(releaseClear.deviceToken, target.deviceToken);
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
