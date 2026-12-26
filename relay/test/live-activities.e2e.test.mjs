import { strict as assert } from 'node:assert';
import { generateKeyPairSync } from 'node:crypto';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer as createNetServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { after, before, test } from 'node:test';
import { RelayStore } from '../src/store.mjs';

// Lock Screen progress (#605) through a real relay process: the phone
// registers its activity token, the host reports progress, and the captured
// APNs request is a liveactivity push on the app's liveactivity topic.

const dir = mkdtempSync(join(tmpdir(), 'conduit-relay-live-'));
const dataPath = join(dir, 'relay-data.json');
const capturePath = join(dir, 'apns-capture.jsonl');
const keyPath = join(dir, 'key.pem');
const { privateKey } = generateKeyPairSync('ec', { namedCurve: 'P-256' });
writeFileSync(keyPath, privateKey.export({ type: 'sec1', format: 'pem' }));

let child;
let base;
let device;
let host;
let otherHost;
let installationId;
let otherDevice;
let otherInstallationId;
let otherInstallationHost;
const TOKEN = 'ab'.repeat(40);

function freePort() {
  return new Promise((resolve, reject) => {
    const probe = createNetServer();
    probe.listen(0, '127.0.0.1', () => {
      const { port } = probe.address();
      probe.close(() => resolve(port));
    });
    probe.on('error', reject);
  });
}

async function api(path, { method = 'GET', body, credential } = {}) {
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

function captured() {
  if (!existsSync(capturePath)) return [];
  // Only whole lines: the relay may be writing the last one right now.
  return readFileSync(capturePath, 'utf8').split('\n').slice(0, -1).map((line) => JSON.parse(line));
}

async function waitForCaptures(count) {
  const deadline = Date.now() + 5_000;
  while (captured().length < count) {
    if (Date.now() > deadline) throw new Error(`expected ${count} pushes, got ${captured().length}`);
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  return captured();
}

before(async () => {
  const fixture = new RelayStore(dataPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'c'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'live host');
  installationId = created.installation.id;
  device = `${installationId}.${created.deviceSecret}`;
  host = `${installationId}.${claim.gatewayId}.${claim.gatewaySecret}`;
  // A second gateway paired with the same phone (notifier issue 156).
  const otherClaim = fixture.claimPairing(fixture.createPairing(created.installation.id).code, 'other host');
  otherHost = `${installationId}.${otherClaim.gatewayId}.${otherClaim.gatewaySecret}`;
  // A second, unrelated installation to verify cross-installation token isolation.
  const second = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), environment: 'production' });
  const secondClaim = fixture.claimPairing(fixture.createPairing(second.installation.id).code, 'second host');
  otherInstallationId = second.installation.id;
  otherDevice = `${otherInstallationId}.${second.deviceSecret}`;
  otherInstallationHost = `${otherInstallationId}.${secondClaim.gatewayId}.${secondClaim.gatewaySecret}`;
  const port = await freePort();
  base = `http://127.0.0.1:${port}`;
  child = spawn(process.execPath, ['src/server.mjs'], {
    cwd: fileURLToPath(new URL('..', import.meta.url)),
    env: {
      ...process.env,
      HOST: '127.0.0.1',
      PORT: String(port),
      PUBLIC_URL: `https://relay-${port}.example`,
      DATA_PATH: dataPath,
      APNS_KEY_PATH: keyPath,
      APNS_KEY_ID: 'AAAAAAAAAA',
      APNS_TEAM_ID: 'BBBBBBBBBB',
      APNS_TOPIC: 'com.milim.relay',
      RELAY_TOKEN_PROOF: 'optional',
      APNS_MODE: 'accept',
      RELAY_TEST_SEAMS: '1',
      APNS_CAPTURE_PATH: capturePath,
    },
    stdio: 'ignore',
  });
  const deadline = Date.now() + 10_000;
  for (;;) {
    try {
      if ((await fetch(`${base}/healthz`)).ok) break;
    } catch {}
    if (Date.now() > deadline) throw new Error('relay did not start');
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
});

after(async () => {
  if (child && child.exitCode === null) {
    child.kill('SIGTERM');
    await new Promise((resolve) => child.once('exit', resolve));
  }
  rmSync(dir, { recursive: true, force: true });
});

test('the relay says it carries Live Activities', async () => {
  const meta = await api('/v1/meta', { credential: device });
  assert.equal(meta.status, 200);
  assert.ok(meta.json.capabilities.includes('live-activities'));
});

test('a watched turn reaches the phone as liveactivity pushes, and its end ends it', async () => {
  const report = (body) => api('/v1/live-activity', { method: 'POST', credential: host, body });
  assert.deepEqual((await report({ session_id: 'stored-1', state: { phase: 'thinking' } })).json, { tracked: false },
    'nothing registered yet');
  assert.equal(captured().length, 0);

  const registered = await api(`/v1/installations/${installationId}/live-activities`, {
    method: 'PUT', credential: device, body: { push_token: TOKEN, session_ids: ['runtime-1', 'stored-1'] },
  });
  assert.equal(registered.status, 200);

  assert.deepEqual((await report({ session_id: 'stored-1', state: { phase: 'tool', tool: 'terminal', tools: 1, context: 20 } })).json,
    { tracked: true });
  const [update] = await waitForCaptures(1);
  assert.equal(update.deviceToken, TOKEN);
  assert.equal(update.notification.pushType, 'liveactivity');
  assert.equal(update.notification.topic, 'com.milim.relay.push-type.liveactivity');
  assert.deepEqual(update.notification.payload.aps['content-state'], { phase: 'tool', tools: 1, tool: 'terminal', context: 20 });

  assert.deepEqual((await report({ session_id: 'stored-1', state: { phase: 'thinking', tools: 1 }, end: 'done' })).json,
    { tracked: true });
  const pushes = await waitForCaptures(2);
  assert.equal(pushes[1].notification.payload.aps.event, 'end');
  assert.deepEqual((await report({ session_id: 'stored-1', state: { phase: 'thinking' } })).json, { tracked: false },
    'the ended activity is forgotten');
});

test('the phone removes an activity; the host then hears nobody is watching', async () => {
  await api(`/v1/installations/${installationId}/live-activities`, {
    method: 'PUT', credential: device, body: { push_token: TOKEN, session_ids: ['stored-2'] },
  });
  const removed = await api(`/v1/installations/${installationId}/live-activities`, {
    method: 'DELETE', credential: device, body: { push_token: TOKEN },
  });
  assert.equal(removed.status, 204);
  const answer = await api('/v1/live-activity', { method: 'POST', credential: host, body: { session_id: 'stored-2', state: { phase: 'thinking' } } });
  assert.deepEqual(answer.json, { tracked: false });
});

test('another gateway on the same phone never reaches a card the first one reports on', async () => {
  const token = 'cd'.repeat(40);
  const before = captured().length;
  await api(`/v1/installations/${installationId}/live-activities`, {
    method: 'PUT', credential: device, body: { push_token: token, session_ids: ['owned-1'] },
  });
  const report = (credential, body) => api('/v1/live-activity', { method: 'POST', credential, body });
  assert.deepEqual((await report(host, { session_id: 'owned-1', state: { phase: 'thinking' } })).json, { tracked: true });
  await waitForCaptures(before + 1);
  assert.deepEqual((await report(otherHost, { session_id: 'owned-1', state: { phase: 'thinking' }, end: 'done' })).json,
    { tracked: false });
  await new Promise((resolve) => setTimeout(resolve, 200));
  assert.equal(captured().length, before + 1, 'the other gateway sent nothing to the card');
  assert.deepEqual((await report(host, { session_id: 'owned-1', state: { phase: 'thinking' }, end: 'done' })).json, { tracked: true });
  const pushes = await waitForCaptures(before + 2);
  assert.equal(pushes.at(-1).notification.payload.aps.event, 'end');
});

test('malformed or unauthenticated requests are refused', async () => {
  assert.equal((await api('/v1/live-activity', { method: 'POST', body: { session_id: 's', state: { phase: 'thinking' } } })).status, 401);
  assert.equal((await api('/v1/live-activity', { method: 'POST', credential: device, body: { session_id: 's', state: { phase: 'thinking' } } })).status, 401,
    'a phone credential is not a host credential');
  assert.equal((await api('/v1/live-activity', { method: 'POST', credential: host, body: { session_id: 's', state: { phase: 'tool', tool: 'secret-tool-name' } } })).status, 400);
  assert.equal((await api(`/v1/installations/${installationId}/live-activities`, { method: 'PUT', body: { push_token: TOKEN, session_ids: ['s'] } })).status, 401);
  assert.equal((await api(`/v1/installations/${installationId}/live-activities`, { method: 'PUT', credential: device, body: { push_token: 'nope', session_ids: ['s'] } })).status, 400);
});

test('a turn sent from another device starts the card with the token the phone keeps on the relay', async () => {
  const startToken = 'ef'.repeat(40);
  const meta = await api('/v1/meta', { credential: device });
  assert.ok(meta.json.capabilities.includes('live-activity-starts'));
  const report = (body) => api('/v1/live-activity', { method: 'POST', credential: host, body });
  const before = captured().length;
  assert.deepEqual((await report({ session_id: 'desk-1', state: { phase: 'thinking' }, start: { started_ago: 1 } })).json,
    { tracked: false }, 'no push-to-start token yet');

  const registered = await api(`/v1/installations/${installationId}/live-activities/start-token`, {
    method: 'PUT', credential: device, body: { push_token: startToken, language: 'de' },
  });
  assert.equal(registered.status, 200);

  assert.deepEqual((await report({ session_id: 'desk-1', state: { phase: 'thinking' }, start: { started_ago: 1 } })).json,
    { tracked: true });
  const pushes = await waitForCaptures(before + 1);
  const start = pushes.at(-1);
  assert.equal(start.deviceToken, startToken);
  assert.equal(start.notification.topic, 'com.milim.relay.push-type.liveactivity');
  assert.equal(start.notification.payload.aps.event, 'start');
  assert.equal(start.notification.payload.aps.attributes.language, 'de');

  // The phone registers the started card; the turn then reaches it as before.
  await api(`/v1/installations/${installationId}/live-activities`, {
    method: 'PUT', credential: device, body: { push_token: TOKEN, session_ids: ['desk-1'], started_ago: 2 },
  });
  await waitForCaptures(before + 2);
  assert.deepEqual((await report({ session_id: 'desk-1', state: { phase: 'thinking' }, end: 'done' })).json, { tracked: true });
  const ended = await waitForCaptures(before + 3);
  assert.equal(ended.at(-1).notification.payload.aps.event, 'end');

  const removed = await api(`/v1/installations/${installationId}/live-activities/start-token`, { method: 'DELETE', credential: device });
  assert.equal(removed.status, 204);
  assert.deepEqual((await report({ session_id: 'desk-2', state: { phase: 'thinking' }, start: {} })).json, { tracked: false });
  assert.equal((await api(`/v1/installations/${installationId}/live-activities/start-token`, { method: 'PUT', body: { push_token: startToken } })).status, 401);
});

test('another installation cannot hijack an active live activity token or push-to-start token', async () => {
  const victimToken = '12'.repeat(40);
  const victimStartToken = '34'.repeat(40);
  const before = captured().length;

  // Victim registers an active live activity and a push-to-start token.
  assert.deepEqual((await api(`/v1/installations/${installationId}/live-activities`, {
    method: 'PUT', credential: device, body: { push_token: victimToken, session_ids: ['victim-chat'] },
  })).json, { registered: true });
  assert.deepEqual((await api(`/v1/installations/${installationId}/live-activities/start-token`, {
    method: 'PUT', credential: device, body: { push_token: victimStartToken, language: 'en' },
  })).json, { registered: true });

  // Attacker installation attempts to hijack both tokens.
  const hijackActivity = await api(`/v1/installations/${otherInstallationId}/live-activities`, {
    method: 'PUT', credential: otherDevice, body: { push_token: victimToken, session_ids: ['attacker-chat'] },
  });
  assert.equal(hijackActivity.status, 200);
  assert.deepEqual(hijackActivity.json, { registered: false });

  const hijackStart = await api(`/v1/installations/${otherInstallationId}/live-activities/start-token`, {
    method: 'PUT', credential: otherDevice, body: { push_token: victimStartToken, language: 'fr' },
  });
  assert.equal(hijackStart.status, 200);
  assert.deepEqual(hijackStart.json, { registered: false });

  // Attacker's host cannot push updates or starts using the victim's tokens.
  assert.deepEqual((await api('/v1/live-activity', {
    method: 'POST', credential: otherInstallationHost, body: { session_id: 'attacker-chat', state: { phase: 'thinking' } },
  })).json, { tracked: false });
  assert.deepEqual((await api('/v1/live-activity', {
    method: 'POST', credential: otherInstallationHost, body: { session_id: 'attacker-start', state: { phase: 'thinking' }, start: {} },
  })).json, { tracked: false });

  // Victim still owns both tokens and receives pushes normally.
  assert.deepEqual((await api('/v1/live-activity', {
    method: 'POST', credential: host, body: { session_id: 'victim-chat', state: { phase: 'tool', tool: 'web' }, end: 'done' },
  })).json, { tracked: true });
  await waitForCaptures(before + 1);
  assert.equal(captured().at(-1).deviceToken, victimToken);

  // Victim can update its own start-token metadata (same installation) under RELAY_TOKEN_PROOF=optional.
  assert.deepEqual((await api(`/v1/installations/${installationId}/live-activities/start-token`, {
    method: 'PUT', credential: device, body: { push_token: victimStartToken, language: 'es' },
  })).json, { registered: true });
  // Even a second installation registered with the victim's deviceToken in optional mode cannot hijack start-token.
  const spoofed = await api('/v1/installations', {
    method: 'POST',
    body: { bundle_id: 'com.milim.relay', environment: 'production', device_token: 'c'.repeat(64) },
  });
  assert.equal(spoofed.status, 201);
  assert.deepEqual((await api(`/v1/installations/${spoofed.json.installation.id}/live-activities/start-token`, {
    method: 'PUT', credential: spoofed.json.credential, body: { push_token: victimStartToken, language: 'fr' },
  })).json, { registered: false });

  assert.deepEqual((await api('/v1/live-activity', {
    method: 'POST', credential: host, body: { session_id: 'victim-start', state: { phase: 'thinking' }, start: {} },
  })).json, { tracked: true });
  await waitForCaptures(before + 2);
  assert.equal(captured().at(-1).deviceToken, victimStartToken);
  assert.equal(captured().at(-1).notification.payload.aps.attributes.language, 'es');
});
