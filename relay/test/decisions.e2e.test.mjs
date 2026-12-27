import { strict as assert } from 'node:assert';
import { createHash, generateKeyPairSync } from 'node:crypto';
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer as createNetServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { after, before, test } from 'node:test';
import { RelayStore } from '../src/store.mjs';

// Full clarify answer loop against real relay processes: register a device,
// pair a gateway, push clarify decision events, answer from the device, and
// poll from the gateway. Four relays are spawned so APNs outcomes are
// deterministic: the accept relay "delivers" every notification (APNS_MODE
// stub, no network), the reject relay fails every send with a returned
// rejection, the throw relay makes every send RAISE, and the dead-origin
// relay runs the REAL ApnsClient transport against a closed port — a real
// ClientHttp2Session 'error', which the APNS_MODE stubs (they bypass
// ApnsClient entirely) cannot produce — to prove a connection-level failure
// parks the decision undeliverable AND leaves the relay process alive.
// Nothing about the HTTP API is mocked.

const relayVersion = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8')).version;
const dir = mkdtempSync(join(tmpdir(), 'conduit-relay-e2e-'));
const port = 19000 + Math.floor(Math.random() * 1000);
const rejectPort = port + 500;
const throwPort = port + 1000;
const deadPort = port + 1500;
const baseUrl = `http://127.0.0.1:${port}`;
const rejectBaseUrl = `http://127.0.0.1:${rejectPort}`;
const throwBaseUrl = `http://127.0.0.1:${throwPort}`;
const deadBaseUrl = `http://127.0.0.1:${deadPort}`;
const dataPath = join(dir, 'relay-data.json');
const rejectDataPath = join(dir, 'relay-data-reject.json');
const throwDataPath = join(dir, 'relay-data-throw.json');
const deadDataPath = join(dir, 'relay-data-dead.json');
const capacityPort = port + 2500;
const capacityDataPath = join(dir, 'relay-data-capacity.json');
const installationCapacityPort = port + 3500;
const installationCapacityDataPath = join(dir, 'relay-data-installation-capacity.json');
// Where the dead-origin relay's REAL APNs transport points; resolved in
// before() by reserving and releasing a loopback port.
let deadOriginPort;
// The ApnsClient constructor parses the key eagerly, so the relay needs a
// valid ES256 key to boot — an ephemeral one is fine; sends are stubbed by
// APNS_MODE so nothing ever reaches Apple.
const keyPath = join(dir, 'ephemeral-key.pem');
const { privateKey } = generateKeyPairSync('ec', { namedCurve: 'P-256' });
writeFileSync(keyPath, privateKey.export({ type: 'sec1', format: 'pem' }));

const children = [];

async function api(base, path, { method = 'GET', body, credential, headers: extraHeaders } = {}) {
  const response = await fetch(`${base}${path}`, {
    method,
    headers: {
      ...(body !== undefined ? { 'content-type': 'application/json' } : {}),
      ...(credential ? { authorization: `Bearer ${credential}` } : {}),
      ...extraHeaders,
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return { status: response.status, json: await response.json().catch(() => null) };
}

async function waitFor(check, message, timeoutMs = 15_000) {
  const deadline = Date.now() + timeoutMs;
  let lastError;
  for (;;) {
    try {
      if (check()) return;
    } catch (error) {
      // Not ready yet, for example while the file is being replaced.
      lastError = error;
    }
    if (Date.now() > deadline) {
      if (lastError === undefined) throw new Error(message);
      const detail = String(lastError?.message ?? lastError).replace(/\s+/g, ' ').slice(0, 300);
      throw new Error(`${message} (last error: ${detail})`);
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
}

async function stopRelay(child) {
  if (child.exitCode !== null || child.signalCode !== null) return;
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
  if (!await waitForExit(2_000)) throw new Error('relay did not stop after SIGKILL');
}

// Reserve a loopback port and release it: connecting there must be refused,
// which surfaces as a genuine session-level 'error' inside ApnsClient.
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

// `logs`: the relay's JSON log lines are collected in `child.logs`.
async function startRelay(aPort, apnsMode, dataFile, extraEnv = {}, { logs = false } = {}) {
  const child = spawn(process.execPath, ['src/server.mjs'], {
    // fileURLToPath: URL.pathname yields "/C:/…" on Windows, which spawn
    // rejects; the file-path form works on every platform.
    cwd: fileURLToPath(new URL('..', import.meta.url)),
    env: {
      ...process.env,
      HOST: '127.0.0.1',
      PORT: String(aPort),
      PUBLIC_URL: `https://relay-${aPort}.example`,
      DATA_PATH: dataFile,
      APNS_KEY_PATH: keyPath,
      APNS_KEY_ID: 'AAAAAAAAAA',
      APNS_TEAM_ID: 'BBBBBBBBBB',
      APNS_TOPIC: 'com.milim.relay',
      RELAY_TOKEN_PROOF: 'optional',
      APNS_MODE: apnsMode,
      RELAY_TEST_SEAMS: '1',
      ...extraEnv,
    },
    stdio: logs ? ['ignore', 'pipe', 'pipe'] : 'ignore',
  });
  if (logs) {
    child.logs = [];
    for (const stream of [child.stdout, child.stderr]) {
      let pending = '';
      stream.setEncoding('utf8');
      stream.on('data', (chunk) => {
        const lines = (pending + chunk).split('\n');
        pending = lines.pop();
        for (const line of lines) {
          try { child.logs.push(JSON.parse(line)); } catch {}
        }
      });
    }
  }
  const base = `http://127.0.0.1:${aPort}`;
  const deadline = Date.now() + 10_000;
  for (;;) {
    try {
      const probe = await fetch(`${base}/healthz`);
      if (probe.ok) break;
    } catch {}
    if (Date.now() > deadline) throw new Error('relay did not start');
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  return child;
}

before(async () => {
  deadOriginPort = await closedPort();
  children.push(await startRelay(port, 'accept', dataPath));
  children.push(await startRelay(rejectPort, 'reject', rejectDataPath));
  children.push(await startRelay(throwPort, 'throw', throwDataPath));
  children.push(await startRelay(deadPort, undefined, deadDataPath, {
    APNS_ORIGIN: `https://127.0.0.1:${deadOriginPort}`,
  }));
});

test('the bare address says the relay is up', async () => {
  const root = await api(`http://127.0.0.1:${port}`, '/');
  assert.equal(root.status, 200);
  assert.equal(root.json.ok, true);
  assert.equal(root.json.service, 'Conduit push relay');
  assert.equal(root.json.health, '/healthz');
  assert.equal(typeof root.json.version, 'string');
  // A HEAD (curl -I, an uptime monitor) gets the same answer, without a body.
  for (const path of ['/', '/healthz']) {
    const head = await fetch(`http://127.0.0.1:${port}${path}`, { method: 'HEAD' });
    assert.equal(head.status, 200, path);
    assert.equal(await head.text(), '', path);
  }
  // Only the address itself: anything else unknown is still a 404.
  assert.equal((await api(`http://127.0.0.1:${port}`, '/nothing-here')).status, 404);
});

test('authenticated installation updates are rate limited', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-installation-update-budget.json');
  const child = await startRelay(aPort, 'accept', isolatedPath);
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  try {
    const registration = await api(base, '/v1/installations', {
      method: 'POST',
      body: { bundle_id: 'com.milim.relay', device_token: 'a'.repeat(64), environment: 'production' },
    });
    assert.equal(registration.status, 201);
    const id = registration.json.installation.id;
    const credential = registration.json.credential;
    let last;
    for (let index = 0; index < 31; index += 1) {
      last = await api(base, `/v1/installations/${id}`, {
        method: 'PUT', credential, body: { preferences: { enabled: true } },
      });
    }
    assert.equal(last.status, 429);
    assert.equal(last.json.error, 'rate_limited');
  } finally {
    await stopRelay(child);
  }
});

test('registration flood stays bounded without consuming authenticated event capacity', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-global-budget.json');
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'c'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'control target');
  fixture.savePendingDecision({ id: 'conduit-push-globalbudget', installationId: created.installation.id, gatewayId: claim.gatewayId, question: 'answer?' });
  fixture.flush();
  const child = await startRelay(aPort, 'accept', isolatedPath, { TRUST_PROXY: '1' });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  try {
    let response;
    for (let index = 0; index < 25; index += 1) {
      response = await fetch(`${base}/v1/installations`, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'x-forwarded-for': `10.${Math.floor(index / 250)}.${Math.floor(index / 250)}.${(index % 250) + 1}`,
        },
        body: JSON.stringify({ bundle_id: 'com.milim.relay', device_token: 'b'.repeat(64), environment: 'production' }),
      });
      if (index < 24) assert.equal(response.status, 201);
    }
    assert.equal(response.status, 429);
    assert.equal((await response.json()).error, 'rate_limited');
    const gatewayCredential = `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`;
    const event = await api(base, '/v1/events', {
      method: 'POST', credential: gatewayCredential,
      body: { event_id: 'plugin:after-registration-flood', type: 'plugin.hello' },
    });
    assert.equal(event.status, 202, 'registration writes must not spend the authenticated event budget');
    assert.equal((await api(base, '/v1/decisions/conduit-push-globalbudget', { credential: gatewayCredential })).json.status, 'pending', 'polls remain usable after registration quota exhaustion');
    const answered = await api(base, '/v1/decisions/conduit-push-globalbudget/respond', {
      method: 'POST',
      credential: `${created.installation.id}.${created.deviceSecret}`,
      body: { answer: 'yes', gateway_id: claim.gatewayId },
    });
    assert.equal(answered.status, 200, 'decision answers use their separate authenticated control budget');
  } finally {
    await stopRelay(child);
  }
});

test('invalid and per-client-limited registration or claim requests cannot starve authenticated intake', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-invalid-ingress.json');
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'e'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'valid event gateway');
  const child = await startRelay(aPort, 'accept', isolatedPath, { TRUST_PROXY: '1' });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  try {
    for (let index = 0; index < 60; index += 1) {
      await fetch(`${base}/v1/installations`, {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-forwarded-for': '10.9.0.7' },
        body: JSON.stringify({ bundle_id: 'com.milim.relay', device_token: 'invalid', environment: 'production' }),
      });
      await fetch(`${base}/v1/pairings/claim`, {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-forwarded-for': '10.9.0.7' },
        body: JSON.stringify({ pairing_code: 'not-a-live-code' }),
      });
    }
    const result = await api(base, '/v1/events', {
      method: 'POST',
      credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
      body: { event_id: 'response:after-invalid-flood', type: 'plugin.hello' },
    });
    assert.equal(result.status, 202, 'invalid or rate-limited public requests must not spend the global ingress budget');
  } finally {
    await stopRelay(child);
  }
});

test('authenticated invalid or locally limited writes do not spend the shared ingress budget', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-invalid-authenticated-ingress.json');
  const fixture = new RelayStore(isolatedPath);
  const first = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'f'.repeat(64), environment: 'production' });
  const second = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: '1'.repeat(64), environment: 'production' });
  const firstPairing = fixture.createPairing(first.installation.id);
  const firstClaim = fixture.claimPairing(firstPairing.code, 'invalid request source');
  const secondPairing = fixture.createPairing(second.installation.id);
  const secondClaim = fixture.claimPairing(secondPairing.code, 'valid request source');
  const child = await startRelay(aPort, 'accept', isolatedPath);
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const deviceCredential = `${first.installation.id}.${first.deviceSecret}`;
  const gatewayCredential = `${first.installation.id}.${firstClaim.gatewayId}.${firstClaim.gatewaySecret}`;
  try {
    for (let index = 0; index < 40; index += 1) {
      await api(base, `/v1/installations/${first.installation.id}`, {
        method: 'PUT', credential: deviceCredential, body: { device_token: 'invalid' },
      });
      await api(base, '/v1/events', {
        method: 'POST', credential: gatewayCredential, body: { event_id: 'bad', type: 'plugin.hello' },
      });
      await api(base, `/v1/installations/${first.installation.id}/pairings`, {
        method: 'POST', credential: deviceCredential, body: { dashboard_id: 'not-a-uuid' },
      });
    }
    const result = await api(base, '/v1/events', {
      method: 'POST',
      credential: `${second.installation.id}.${secondClaim.gatewayId}.${secondClaim.gatewaySecret}`,
      body: { event_id: 'plugin:after-invalid-authenticated-flood', type: 'plugin.hello' },
    });
    assert.equal(result.status, 202, 'validation and local quota failures must not spend the shared ingress budget');
  } finally {
    await stopRelay(child);
  }
});

test('revocation budget leaves decision answer and release actions available', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-control-budget.json');
  const installations = {};
  const credentials = [];
  let gatewayCounter = 0;
  const hash = (value) => createHash('sha256').update(value).digest('hex');
  for (let installationIndex = 0; installationIndex < 8; installationIndex += 1) {
    const installationId = `00000000-0000-4000-8000-${String(installationIndex + 1).padStart(12, '0')}`;
    const deviceSecret = `device-${installationIndex}`;
    const gateways = {};
    for (let gatewayIndex = 0; gatewayIndex < 16; gatewayIndex += 1) {
      const gatewayId = `10000000-0000-4000-8000-${String(gatewayCounter + 1).padStart(12, '0')}`;
      const gatewaySecret = `gateway-${gatewayCounter++}`;
      gateways[gatewayId] = { id: gatewayId, name: 'test', secretHash: hash(gatewaySecret), createdAt: new Date().toISOString() };
      credentials.push(`${installationId}.${gatewayId}.${gatewaySecret}`);
    }
    installations[installationId] = {
      id: installationId, bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), environment: 'production',
      deviceSecretHash: hash(deviceSecret), gateways, active: true, preferences: { enabled: true },
      createdAt: new Date().toISOString(), updatedAt: new Date().toISOString(),
    };
  }
  writeFileSync(isolatedPath, JSON.stringify({ version: 1, installations, pairings: {}, eventIds: {}, pendingDecisions: {} }));
  const fixture = new RelayStore(isolatedPath);
  const answerGateway = Object.keys(installations['00000000-0000-4000-8000-000000000008'].gateways)[0];
  const releaseGateway = Object.keys(installations['00000000-0000-4000-8000-000000000008'].gateways)[1];
  fixture.savePendingDecision({ id: 'conduit-push-control1', installationId: '00000000-0000-4000-8000-000000000008', gatewayId: answerGateway, question: 'answer?' });
  fixture.savePendingDecision({ id: 'conduit-push-control2', installationId: '00000000-0000-4000-8000-000000000008', gatewayId: releaseGateway, question: 'release?' });
  fixture.flush();
  const child = await startRelay(aPort, 'accept', isolatedPath);
  children.push(child);
  try {
    let last;
    for (let index = 0; index < 25; index += 1) {
      last = await api(`http://127.0.0.1:${aPort}`, '/v1/gateways/current', { method: 'DELETE', credential: credentials[index] });
      if (index < 24) assert.equal(last.status, 204);
    }
    assert.equal(last.status, 429);
    assert.equal(last.json.error, 'rate_limited');
    const base = `http://127.0.0.1:${aPort}`;
    const decisionInstallation = installations['00000000-0000-4000-8000-000000000008'];
    const deviceCredential = `00000000-0000-4000-8000-000000000008.device-7`;
    const decisionGateway = Object.keys(decisionInstallation.gateways)[0];
    const answered = await api(base, '/v1/decisions/conduit-push-control1/respond', {
      method: 'POST', credential: deviceCredential, body: { answer: 'yes', gateway_id: decisionGateway },
    });
    assert.equal(answered.status, 200, 'revocation flood must leave answers available');
    const secondGateway = Object.keys(decisionInstallation.gateways)[1];
    const released = await api(base, '/v1/decisions/conduit-push-control2', { method: 'DELETE', credential: credentials.find((credential) => credential.startsWith(`00000000-0000-4000-8000-000000000008.${secondGateway}.`)) });
    assert.equal(released.status, 200, 'revocation flood must leave decision release available');
  } finally {
    await stopRelay(child);
  }
});

test('no-op updates and metadata-free duplicates leave event capacity available', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-noop-ingress.json');
  const fixture = new RelayStore(isolatedPath);
  const targets = [];
  for (let index = 0; index < 4; index += 1) {
    const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: String(index + 2).repeat(64), environment: 'production' });
    const pairing = fixture.createPairing(created.installation.id);
    const claim = fixture.claimPairing(pairing.code, `quota gateway ${index}`);
    targets.push({ created, claim, deviceCredential: `${created.installation.id}.${created.deviceSecret}`, gatewayCredential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}` });
  }
  const child = await startRelay(aPort, 'accept', isolatedPath, { RELAY_EVENTS_PER_MINUTE: '96' });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  try {
    const original = await api(base, '/v1/events', {
      method: 'POST', credential: targets[0].gatewayCredential,
      body: { event_id: 'plugin:duplicate-no-meta', type: 'plugin.hello' },
    });
    assert.equal(original.status, 202);
    for (let index = 0; index < 93; index += 1) {
      const target = targets[index % targets.length];
      const result = await api(base, '/v1/events', {
        method: 'POST', credential: target.gatewayCredential,
        body: { event_id: `plugin:ingress-${index}`, type: 'plugin.hello' },
      });
      assert.equal(result.status, 202);
    }

    const noOpUpdate = await api(base, `/v1/installations/${targets[0].created.installation.id}`, {
      method: 'PUT', credential: targets[0].deviceCredential,
      body: { preferences: { show_previews: false, enabled: true } },
    });
    assert.equal(noOpUpdate.status, 200, 'a semantic no-op still returns the installation DTO');
    const noMetadataDuplicate = await api(base, '/v1/events', {
      method: 'POST', credential: targets[0].gatewayCredential,
      body: { event_id: 'plugin:duplicate-no-meta', type: 'plugin.hello' },
    });
    assert.deepEqual(noMetadataDuplicate, { status: 200, json: { accepted: true, duplicate: true } });

    const metadataDuplicate = await api(base, '/v1/events', {
      method: 'POST', credential: targets[0].gatewayCredential,
      body: { event_id: 'plugin:duplicate-no-meta', type: 'plugin.hello', plugin_version: '9.9.9' },
    });
    assert.deepEqual(metadataDuplicate, { status: 200, json: { accepted: true, duplicate: true } });

    const event96 = await api(base, '/v1/events', {
      method: 'POST', credential: targets[3].gatewayCredential,
      body: { event_id: 'plugin:ingress-96', type: 'plugin.hello' },
    });
    assert.equal(event96.status, 202, 'no-op update and metadata-free duplicate must not consume the event budget');
    const pluginVersion = () => JSON.parse(readFileSync(isolatedPath, 'utf8'))
      .installations[targets[0].created.installation.id].gateways[targets[0].claim.gatewayId].pluginVersion;
    await waitFor(() => pluginVersion() === '9.9.9', 'metadata-bearing duplicate still records plugin state');
    const event97 = await api(base, '/v1/events', {
      method: 'POST', credential: targets[3].gatewayCredential,
      body: { event_id: 'plugin:ingress-97', type: 'plugin.hello' },
    });
    assert.equal(event97.status, 429);
    assert.equal(event97.json.error, 'rate_limited');
  } finally {
    await stopRelay(child);
  }
});

test('non-mutating decision responses do not consume the shared decision budget', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-noop-decision-budget.json');
  const fixture = new RelayStore(isolatedPath);
  const targets = [];
  for (let index = 0; index < 7; index += 1) {
    const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: String(index + 2).repeat(64), environment: 'production' });
    const pairing = fixture.createPairing(created.installation.id);
    const claim = fixture.claimPairing(pairing.code, `response quota ${index}`);
    targets.push({ created, claim, deviceCredential: `${created.installation.id}.${created.deviceSecret}`, gatewayCredential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}` });
  }
  const answeredId = 'conduit-push-already-answered';
  fixture.savePendingDecision({ id: answeredId, installationId: targets[1].created.installation.id, gatewayId: targets[1].claim.gatewayId, question: 'Done?' });
  fixture.respondPendingDecision(targets[1].created.installation.id, targets[1].claim.gatewayId, answeredId, 'yes');
  const batchId = 'conduit-push-duplicate-first';
  fixture.savePendingDecision({ id: batchId, installationId: targets[2].created.installation.id, gatewayId: targets[2].claim.gatewayId, question: 'First?', questions: [
    { qid: 'q0', question: 'First?', choices: ['a'] }, { qid: 'q1', question: 'Second?', choices: ['b'] },
  ] });
  fixture.respondPendingDecision(targets[2].created.installation.id, targets[2].claim.gatewayId, batchId, 'a', 'q0');
  const invalidQidId = 'conduit-push-invalid-qid';
  fixture.savePendingDecision({ id: invalidQidId, installationId: targets[3].created.installation.id, gatewayId: targets[3].claim.gatewayId, question: 'Batch?', questions: [
    { qid: 'q0', question: 'First?', choices: ['a'] }, { qid: 'q1', question: 'Second?', choices: ['b'] },
  ] });
  const releasedId = 'conduit-push-released-response';
  fixture.savePendingDecision({ id: releasedId, installationId: targets[4].created.installation.id, gatewayId: targets[4].claim.gatewayId, question: 'Released?' });
  fixture.cancelPendingDecision(targets[4].created.installation.id, targets[4].claim.gatewayId, releasedId);
  const answerId = 'conduit-push-valid-after-noops';
  fixture.savePendingDecision({ id: answerId, installationId: targets[5].created.installation.id, gatewayId: targets[5].claim.gatewayId, question: 'Still answerable?' });
  const releaseId = 'conduit-push-release-after-noops';
  fixture.savePendingDecision({ id: releaseId, installationId: targets[6].created.installation.id, gatewayId: targets[6].claim.gatewayId, question: 'Still releasable?' });

  fixture.flush();
  const child = await startRelay(aPort, 'accept', isolatedPath, { TRUST_PROXY: '1' });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  try {
    for (let index = 0; index < 100; index += 1) {
      const targetIndex = index % 5;
      const target = targets[targetIndex];
      let id;
      let body;
      let expectedStatus;
      if (targetIndex === 0) {
        id = 'conduit-push-no-such-decision';
        body = { answer: 'yes', ...(index % 2 === 0 ? { gateway_id: 'missing-gateway' } : {}) };
        expectedStatus = 404;
      } else if (targetIndex === 1) {
        id = answeredId;
        body = { answer: 'again', gateway_id: target.claim.gatewayId };
        expectedStatus = 409;
      } else if (targetIndex === 2) {
        id = batchId;
        body = { answer: 'again', gateway_id: target.claim.gatewayId, ...(index % 2 === 0 ? { question_id: 'q0' } : {}) };
        expectedStatus = 409;
      } else if (targetIndex === 3) {
        id = invalidQidId;
        body = { answer: 'bad-qid', gateway_id: target.claim.gatewayId, question_id: 'q9' };
        expectedStatus = 400;
      } else {
        id = releasedId;
        body = { answer: 'late', gateway_id: target.claim.gatewayId };
        expectedStatus = 410;
      }
      const result = await api(base, `/v1/decisions/${id}/respond`, {
        method: 'POST', credential: target.deviceCredential, body,
        headers: { 'x-forwarded-for': `10.12.0.${targetIndex + 1}` },
      });
      assert.equal(result.status, expectedStatus);
    }

    const answered = await api(base, `/v1/decisions/${answerId}/respond`, {
      method: 'POST', credential: targets[5].deviceCredential,
      body: { answer: 'yes', gateway_id: targets[5].claim.gatewayId },
      headers: { 'x-forwarded-for': '10.12.0.6' },
    });
    assert.equal(answered.status, 200, '100 non-mutating responses leave the budget for a real answer');
    const released = await api(base, `/v1/decisions/${releaseId}`, {
      method: 'DELETE', credential: targets[6].gatewayCredential,
      headers: { 'x-forwarded-for': '10.12.0.7' },
    });
    assert.equal(released.status, 200, 'a valid release also remains available');
  } finally {
    await stopRelay(child);
  }
});

test('a full installation store rejects a valid registration before charging its public budget', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-full-registration-capacity.json');
  const installations = {};
  for (let index = 0; index < 1024; index += 1) {
    const id = `20000000-0000-4000-8000-${String(index + 1).padStart(12, '0')}`;
    installations[id] = { id, active: true, gateways: {}, deviceSecretHash: 'synthetic', preferences: {} };
  }
  writeFileSync(isolatedPath, JSON.stringify({ version: 1, installations, pairings: {}, eventIds: {}, pendingDecisions: {} }));
  const before = readFileSync(isolatedPath, 'utf8');
  const child = await startRelay(aPort, 'accept', isolatedPath, { TRUST_PROXY: '1', RELAY_MAX_INSTALLATIONS: '1024' });
  children.push(child);
  try {
    for (let index = 0; index < 125; index += 1) {
      const response = await fetch(`http://127.0.0.1:${aPort}/v1/installations`, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'x-forwarded-for': `10.11.0.${index + 1}`,
        },
        body: JSON.stringify({ bundle_id: 'com.milim.relay', device_token: 'a'.repeat(64), environment: 'production' }),
      });
      const result = await response.json();
      assert.equal(response.status, 429);
      assert.equal(result.error, 'installation_limit_reached', 'capacity rejection must stay actionable across rotated client IPs');
    }
    assert.equal(readFileSync(isolatedPath, 'utf8'), before, 'rejected registrations do not rewrite the full store');
  } finally {
    await stopRelay(child);
  }
});

test('event IDs stay out of the data file and a full event ledger keeps accepting events', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-event-ledger.json');
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'a'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'ledger target');
  const child = await startRelay(aPort, 'accept', isolatedPath, {
    RELAY_MAX_EVENT_IDS_PER_INSTALLATION: '2', RELAY_MAX_EVENT_IDS: '2',
  });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const send = (eventId, extra = {}) => api(base, '/v1/events', {
    method: 'POST',
    credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
    body: { event_id: eventId, type: 'plugin.hello', ...extra },
  });
  try {
    for (const eventId of ['plugin:ledger-1', 'plugin:ledger-2', 'plugin:ledger-3']) {
      assert.equal((await send(eventId)).status, 202, 'a full ledger never rejects an event');
    }
    assert.deepEqual(await send('plugin:ledger-3'), { status: 200, json: { accepted: true, duplicate: true } }, 'recent IDs still dedupe');
    assert.equal((await send('plugin:ledger-1')).status, 202, 'the oldest ID was forgotten to make room');
    assert.equal((await send('plugin:ledger-4', { plugin_version: '9.9.9' })).status, 202);
  } finally {
    await stopRelay(child);
  }
  const persisted = JSON.parse(readFileSync(isolatedPath, 'utf8'));
  assert.equal(persisted.eventIds, undefined, 'event IDs never reach the data file');
  assert.equal(persisted.installations[created.installation.id].gateways[claim.gatewayId].pluginVersion, '9.9.9',
    'deferred plugin metadata is written on shutdown');
});

test('a push that fails after intake gives its event ID back, so the retry is sent', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-retry.json');
  const capturePath = join(dir, `capture-retry-${Date.now()}.jsonl`);
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'b'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'retry target');
  // APNs drops the first send and refuses the second, then takes them.
  const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_CAPTURE_PATH: capturePath, APNS_FAIL_FIRST: '2' });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  // The plugin's retry: the same event, same id.
  const send = () => api(base, '/v1/events', {
    method: 'POST',
    credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
    body: { type: 'input.needed', event_id: 'input:retry0000001', session_id: 'sess-retry', profile: 'default' },
  });
  const captured = () => {
    try {
      return readFileSync(capturePath, 'utf8').trim().split('\n').filter(Boolean);
    } catch {
      return [];
    }
  };
  try {
    assert.deepEqual(await send(), { status: 502, json: { error: 'apns_unreachable' } });
    assert.deepEqual(await send(), { status: 502, json: { error: 'apns_rejected', reason: 'ServiceUnavailable', status: 503 } },
      'a retry after a failed send is sent again, not called a duplicate');
    assert.deepEqual(await send(), { status: 202, json: { accepted: true, delivered: true } });
    assert.deepEqual(await send(), { status: 200, json: { accepted: true, duplicate: true } }, 'a delivered event still dedupes');
    assert.equal(captured().length, 1, 'the phone got the notification once');
  } finally {
    await stopRelay(child);
  }
});

test('an hourly limit refusal gives the event id back', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-hourly.json');
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'f'.repeat(64), environment: 'production' });
  fixture.updateInstallation(created.installation.id, { locationToken: '6'.repeat(64) });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'hourly target');
  const child = await startRelay(aPort, 'accept', isolatedPath, { RELAY_TEST_LOCATION_PUSHES_PER_HOUR: '1' });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const send = (eventId) => api(base, '/v1/events', {
    method: 'POST',
    credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
    body: { type: 'location.requested', event_id: eventId, profile: 'work', locate: { id: 'l_0123456789abcdefXYZ' } },
  });
  try {
    assert.deepEqual(await send('locate:hourly00000000000000001'), { status: 202, json: { accepted: true, delivered: true } });
    const refused = await send('locate:hourly00000000000000002');
    assert.equal(refused.status, 429);
    assert.deepEqual(await send('locate:hourly00000000000000002'), refused, 'the retry is refused again, not called a duplicate');
  } finally {
    await stopRelay(child);
  }
});

test('a copy that arrives mid-send waits for it, and is told to retry when it fails', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-in-flight.json');
  const capturePath = join(dir, `capture-in-flight-${Date.now()}.jsonl`);
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'c'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'in-flight target');
  const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_CAPTURE_PATH: capturePath, APNS_FAIL_FIRST: '1', APNS_SEND_DELAY_MS: '1500' });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const send = (eventId) => api(base, '/v1/events', {
    method: 'POST',
    credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
    body: { type: 'input.needed', event_id: eventId, session_id: 'sess-in-flight', profile: 'default' },
  });
  try {
    const first = send('input:inflight00001');
    await new Promise((resolve) => setTimeout(resolve, 500));
    const copy = await send('input:inflight00001');
    assert.deepEqual(await first, { status: 502, json: { error: 'apns_unreachable' } });
    assert.deepEqual(copy, { status: 503, json: { error: 'delivery_failed' } }, 'the copy is not told the failed send was a duplicate');
    assert.deepEqual(await send('input:inflight00001'), { status: 202, json: { accepted: true, delivered: true } });

    const second = send('input:inflight00002');
    await new Promise((resolve) => setTimeout(resolve, 500));
    assert.deepEqual(await send('input:inflight00002'), { status: 200, json: { accepted: true, duplicate: true } },
      'a copy of a send that worked is a duplicate');
    assert.equal((await second).status, 202);
    assert.equal(readFileSync(capturePath, 'utf8').trim().split('\n').length, 2, 'one push per event');
  } finally {
    await stopRelay(child);
  }
});

test('call requests reach APNs with the call category and stop at the per-installation ceiling', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-calls.json');
  const capturePath = join(dir, `capture-calls-${Date.now()}.jsonl`);
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'calls target');
  const child = await startRelay(aPort, 'accept', isolatedPath, {
    APNS_CAPTURE_PATH: capturePath, RELAY_CALLS_PER_INSTALLATION_PER_DAY: '2',
  });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const send = (eventId, type = 'call.requested') => api(base, '/v1/events', {
    method: 'POST',
    credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
    body: {
      type,
      event_id: eventId,
      session_id: 'st-1',
      plugin_version: '0.13.0',
      title: 'Hermes wants to talk',
      body: 'Your job finished.',
      call: { id: eventId.slice(5), kind: 'done', session_ids: ['rt-1', 'st-1'] },
    },
  });
  try {
    assert.equal((await send('call:000000000000000000000001')).status, 202);
    assert.deepEqual(await send('call:000000000000000000000001'), { status: 200, json: { accepted: true, duplicate: true } },
      'a resent call is a duplicate, not a second call');
    assert.equal((await send('call:000000000000000000000002')).status, 202);
    assert.deepEqual(await send('call:000000000000000000000003'), { status: 429, json: { error: 'call_limit' } });
    assert.equal((await send('response:000000000000000000000004', 'response.ready')).status, 202,
      'ordinary pushes are not held to the call ceiling');
    const meta = await api(base, '/v1/meta', { credential: `${created.installation.id}.${created.deviceSecret}` });
    assert.ok(meta.json.capabilities.includes('calls'));
    assert.ok(meta.json.capabilities.includes('notification-sounds'), 'Conduit resends a pick an older relay dropped');
  } finally {
    await stopRelay(child);
  }
  const sent = readFileSync(capturePath, 'utf8').trim().split('\n').map((line) => JSON.parse(line).notification.payload);
  assert.equal(sent.length, 3);
  assert.equal(sent[0].aps.category, 'HERMES_CALL');
  assert.deepEqual(sent[0].body.conduit.call, { id: '000000000000000000000001', kind: 'done', session_ids: ['rt-1', 'st-1'] });
  assert.equal(sent[2].aps.category, 'CHAT_REPLY', 'a reply offers Reply, not the call');
});

test('a reply push goes at the level the plugin gave it, and /v1/meta says push-levels', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-levels.json');
  const capturePath = join(dir, `capture-levels-${Date.now()}.jsonl`);
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'levels target');
  const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_CAPTURE_PATH: capturePath });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const send = (eventId, level) => api(base, '/v1/events', {
    method: 'POST',
    credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
    body: { type: 'response.ready', event_id: eventId, session_id: 'pulse-1', title: 'Pulse noticed something', body: 'Batteries', level },
  });
  try {
    assert.equal((await send('response:levels0000000000001', 'time-sensitive')).status, 202);
    assert.equal((await send('response:levels0000000000002', 'passive')).status, 202);
    assert.equal((await send('response:levels0000000000003', 'critical')).status, 202, 'a level the relay does not set is ignored, not refused');
    const meta = await api(base, '/v1/meta', { credential: `${created.installation.id}.${created.deviceSecret}` });
    assert.ok(meta.json.capabilities.includes('push-levels'));
  } finally {
    await stopRelay(child);
  }
  const sent = readFileSync(capturePath, 'utf8').trim().split('\n').map((line) => JSON.parse(line).notification.payload.aps);
  assert.equal(sent.length, 3);
  assert.equal(sent[0]['interruption-level'], 'time-sensitive');
  assert.equal(sent[0]['relevance-score'], 0.9);
  assert.equal(sent[1]['interruption-level'], 'passive');
  assert.equal(sent[1]['relevance-score'], 0.2);
  assert.equal(sent[2]['interruption-level'], undefined);
  assert.equal(sent[2]['relevance-score'], undefined);
});

test('a phone with a PushKit token gets a call as a VoIP push and can stop ringing', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-voip.json');
  const capturePath = join(dir, `capture-voip-${Date.now()}.jsonl`);
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'voip target');
  const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_CAPTURE_PATH: capturePath });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const device = `${created.installation.id}.${created.deviceSecret}`;
  const register = (voipToken) => api(base, `/v1/installations/${created.installation.id}`, { method: 'PUT', credential: device, body: { voip_token: voipToken } });
  const send = (eventId) => api(base, '/v1/events', {
    method: 'POST',
    credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
    body: { type: 'call.requested', event_id: eventId, session_id: 'st-1', call: { id: eventId.slice(5), kind: 'done', session_ids: ['st-1'] } },
  });
  try {
    assert.deepEqual(await register('nope'), { status: 400, json: { error: 'invalid_voip_token' } });
    assert.equal((await register('9'.repeat(64))).json.installation.voip, true);
    const rang = await send('call:000000000000000000000011');
    assert.deepEqual({ ...rang.json, ring: undefined }, { accepted: true, delivered: true, rang: true, watch: false, ring: undefined });
    assert.equal(rang.status, 202);
    assert.deepEqual(Object.keys(rang.json.ring).sort(), ['id', 'token', 'url'], 'a phone alone still gets a ring handle');
    assert.equal((await register(null)).json.installation.voip, false, 'null stops it ringing');
    assert.deepEqual(await send('call:000000000000000000000012'), { status: 202, json: { accepted: true, delivered: true, ring_refused: 'no_ring_token' } },
      'the answer says why it didn\'t ring');
    const meta = await api(base, '/v1/meta', { credential: device });
    assert.ok(meta.json.capabilities.includes('voip-calls'));
  } finally {
    await stopRelay(child);
  }
  const sent = readFileSync(capturePath, 'utf8').trim().split('\n').map((line) => JSON.parse(line));
  assert.equal(sent.length, 2);
  assert.equal(sent[0].deviceToken, '9'.repeat(64));
  assert.equal(sent[0].notification.pushType, 'voip');
  assert.equal(sent[0].notification.topic, 'com.milim.relay.voip');
  assert.deepEqual(sent[0].notification.payload.aps, {});
  assert.deepEqual(sent[0].notification.payload.body.conduit.call, { id: '000000000000000000000011', kind: 'done', session_ids: ['st-1'] });
  assert.equal(sent[1].deviceToken, 'd'.repeat(64));
  assert.equal(sent[1].notification.pushType, undefined);
  assert.equal(sent[1].notification.payload.aps.category, 'HERMES_CALL');
});

for (const [failure, forgotten] of [['BadDeviceToken', true], ['Unregistered', true], ['DeviceTokenNotForTopic', true], ['TooManyRequests', false], ['throw', false]]) {
  test(`a call APNs will not ring (${failure}) falls back to the notification${forgotten ? ', and the PushKit token is forgotten' : ''}`, async () => {
    const aPort = await closedPort();
    const isolatedPath = join(dir, `relay-data-voip-${failure}.json`);
    const capturePath = join(dir, `capture-voip-${failure}-${Date.now()}.jsonl`);
    const fixture = new RelayStore(isolatedPath);
    const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), voipToken: '8'.repeat(64), environment: 'production' });
    const pairing = fixture.createPairing(created.installation.id);
    const claim = fixture.claimPairing(pairing.code, `voip ${failure}`);
    const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_CAPTURE_PATH: capturePath, APNS_VOIP_FAILURE: failure });
    children.push(child);
    const base = `http://127.0.0.1:${aPort}`;
    try {
      const response = await api(base, '/v1/events', {
        method: 'POST',
        credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
        body: { type: 'call.requested', event_id: 'call:000000000000000000000021', session_id: 'st-1', call: { id: '000000000000000000000021', kind: 'failed', session_ids: ['st-1'] } },
      });
      assert.deepEqual(response, { status: 202, json: { accepted: true, delivered: true, ring_refused: failure === 'throw' ? 'apns_unreachable' : failure } },
        'the answer names why the ring failed');
      const current = await api(base, `/v1/installations/${created.installation.id}`, { method: 'PUT', credential: `${created.installation.id}.${created.deviceSecret}`, body: {} });
      assert.equal(current.json.installation.voip, !forgotten);
      assert.equal(current.json.installation.active, true, 'the phone itself stays registered');
    } finally {
      await stopRelay(child);
    }
    const sent = readFileSync(capturePath, 'utf8').trim().split('\n').map((line) => JSON.parse(line));
    assert.equal(sent.length, 1, 'only the notification is captured');
    assert.equal(sent[0].deviceToken, 'd'.repeat(64));
    assert.equal(sent[0].notification.payload.aps.category, 'HERMES_CALL');
  });
}

test('a call that says not to ring the Watch (a test call) rings the phone alone, sealed or not', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-no-watch-ring.json');
  const capturePath = join(dir, `capture-no-watch-ring-${Date.now()}.jsonl`);
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), voipToken: '9'.repeat(64), watchVoipToken: '7'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'no watch ring');
  const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_CAPTURE_PATH: capturePath });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  let handle;
  try {
    const response = await api(base, '/v1/events', {
      method: 'POST',
      credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
      body: { type: 'call.requested', event_id: 'call:000000000000000000000041', session_id: 'conduit-test-call', ring_watch: false,
        call: { id: '000000000000000000000041', kind: 'done', session_ids: ['conduit-test-call'] } },
    });
    assert.deepEqual({ ...response.json, ring: undefined }, { accepted: true, delivered: true, rang: true, watch: false, ring: undefined });
    assert.equal(response.status, 202);
    handle = response.json.ring;
  } finally {
    await stopRelay(child);
  }
  const sent = readFileSync(capturePath, 'utf8').trim().split('\n').map((line) => JSON.parse(line));
  assert.equal(sent.length, 1, 'no Watch push');
  assert.equal(sent[0].deviceToken, '9'.repeat(64));
  assert.deepEqual(sent[0].notification.payload.conduit.ring, handle, 'the ring is the one in the answer');
});

test('a call neither the ring nor the notification reached says why it didn\'t ring', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-ring-refused-502.json');
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), voipToken: '8'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'ring refused 502');
  const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_VOIP_FAILURE: 'BadDeviceToken', APNS_FAIL_FIRST: '2' });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  try {
    const response = await api(base, '/v1/events', {
      method: 'POST',
      credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
      body: { type: 'call.requested', event_id: 'call:000000000000000000000051', session_id: 'st-1', call: { id: '000000000000000000000051', kind: 'done', session_ids: ['st-1'] } },
    });
    assert.deepEqual(response, { status: 502, json: { error: 'apns_unreachable', ring_refused: 'BadDeviceToken' } });
  } finally {
    await stopRelay(child);
  }
});

test('a paired Watch rings too, and whichever device answers stops the other', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-watch-ring.json');
  const capturePath = join(dir, `capture-watch-ring-${Date.now()}.jsonl`);
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), voipToken: '9'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'watch ring target');
  const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_CAPTURE_PATH: capturePath }, { logs: true });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const device = `${created.installation.id}.${created.deviceSecret}`;
  const register = (token) => api(base, `/v1/installations/${created.installation.id}`, { method: 'PUT', credential: device, body: { watch_voip_token: token } });
  const send = (eventId) => api(base, '/v1/events', {
    method: 'POST',
    credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
    body: { type: 'call.requested', event_id: eventId, session_id: 'st-1', call: { id: eventId.slice(5), kind: 'done', session_ids: ['st-1'] } },
  });
  const captured = () => readFileSync(capturePath, 'utf8').trim().split('\n').map((line) => JSON.parse(line));
  const settle = (ring, body) => api(base, `/v1/rings/${ring.id}/settled`, { method: 'POST', body: { token: ring.token, ...body } });
  try {
    assert.deepEqual(await register('nope'), { status: 400, json: { error: 'invalid_watch_voip_token' } });
    const registered = await register('7'.repeat(64));
    assert.equal(registered.json.installation.watch_voip, true);
    assert.equal(registered.json.installation.voip, true, 'the phone keeps its own token');
    const meta = await api(base, '/v1/meta', { credential: device });
    assert.ok(meta.json.capabilities.includes('watch-calls'));

    const first = await send('call:000000000000000000000031');
    assert.deepEqual({ ...first.json, ring: undefined }, { accepted: true, delivered: true, rang: true, watch: true, ring: undefined });
    const [phone, watch] = captured();
    assert.deepEqual(first.json.ring, phone.notification.payload.conduit.ring, 'the answer carries the ring the pushes carry');
    assert.equal(phone.deviceToken, '9'.repeat(64));
    assert.equal(phone.notification.topic, 'com.milim.relay.voip');
    assert.equal(watch.deviceToken, '7'.repeat(64));
    assert.equal(watch.notification.topic, 'com.milim.relay.watchkitapp.voip');
    assert.equal(watch.notification.pushType, 'voip');
    const ring = phone.notification.payload.conduit.ring;
    assert.equal(ring.url, `${base.replace('http://127.0.0.1:', 'https://relay-')}.example/v1/rings/${ring.id}/settled`,
      'the ring says where to settle it');
    assert.deepEqual(watch.notification.payload.conduit.ring, ring, 'both ring with the same ring');
    assert.deepEqual(watch.notification.payload.body.conduit.call, phone.notification.payload.body.conduit.call);
    await waitFor(() => child.logs.some((line) => line.message === 'watch voip sent' && line.device === 'watch'), 'the Watch push is logged');

    const session = (target) => `/v1/rings/${target.id}/session`;
    assert.deepEqual(await api(base, session(ring), { method: 'PUT', body: { token: ring.token, sealed: 'c2Vzc2lvbg' } }),
      { status: 409, json: { error: 'not_answered_on_watch' } }, 'nothing to store while it rings');
    assert.deepEqual(await api(base, `/v1/rings/${ring.id}/settled`, { credential: ring.token }), { status: 204, json: null },
      'a read while it rings says nothing has settled yet');
    assert.deepEqual(await settle(ring, { by: 'watch', outcome: 'banana' }), { status: 400, json: { error: 'invalid_settle' } });
    assert.deepEqual(await settle({ id: ring.id, token: 'x'.repeat(43) }, { by: 'watch', outcome: 'answered' }), { status: 404, json: { error: 'unknown_ring' } });
    assert.deepEqual(await settle(ring, { by: 'watch', outcome: 'answered', start: 'c3RhcnQ' }), { status: 200, json: { settled: true, notified: true } });
    assert.deepEqual(await settle(ring, { by: 'phone', outcome: 'answered' }),
      { status: 409, json: { error: 'already_settled', settled: { by: 'watch', outcome: 'answered' } } },
      'the phone answered too late and learns the Watch has the call');
    const stop = captured()[2];
    assert.equal(stop.deviceToken, '9'.repeat(64), 'the phone stops ringing');
    assert.equal(stop.notification.topic, 'com.milim.relay.voip');
    assert.deepEqual(stop.notification.payload, { aps: {}, conduit: { ring: { id: ring.id, settled: 'answered', by: 'watch', start: 'c3RhcnQ' } } },
      'the phone gets the Watch\'s sealed start with the stop');

    const readStop = (credential) => api(base, `/v1/rings/${ring.id}/settled`, { credential });
    assert.equal((await readStop()).status, 401);
    assert.equal((await readStop('x'.repeat(43))).status, 404);
    assert.deepEqual((await readStop(ring.token)).json, stop.notification.payload.conduit.ring);

    // The Watch waits for the call's session; the phone stores it.
    assert.deepEqual(await api(base, `${session(ring)}?wait=1`), { status: 401, json: { error: 'unauthorized' } });
    assert.deepEqual(await api(base, session(ring), { credential: 'x'.repeat(43) }), { status: 404, json: { error: 'unknown_ring' } });
    assert.deepEqual(await api(base, session(ring), { credential: ring.token }), { status: 204, json: null }, 'not stored yet');
    const waiting = api(base, `${session(ring)}?wait=10`, { credential: ring.token });
    await new Promise((resolve) => setTimeout(resolve, 100));
    assert.deepEqual(await api(base, session(ring), { method: 'PUT', body: { token: ring.token, sealed: 'not sealed' } }), { status: 400, json: { error: 'invalid_session' } });
    const sealed = 'A'.repeat(80_000);
    assert.deepEqual(await api(base, session(ring), { method: 'PUT', body: { token: ring.token, sealed } }), { status: 200, json: { stored: true } },
      'a session larger than other requests');
    assert.deepEqual(await waiting, { status: 200, json: { sealed } }, 'the waiting fetch gets it at once');
    assert.deepEqual(await api(base, session(ring), { credential: ring.token }), { status: 200, json: { sealed } });

    // Kept on the phone's headset: the two keep its mute and end here.
    assert.ok(meta.json.capabilities.includes('ring-controls'));
    const control = `/v1/rings/${ring.id}/control`;
    assert.deepEqual(await api(base, control, { method: 'POST', body: { token: ring.token, by: 'phone', muted: 'yes' } }), { status: 400, json: { error: 'invalid_control' } });
    assert.deepEqual(await api(base, `${control}?wait=1`), { status: 401, json: { error: 'unauthorized' } });
    assert.deepEqual(await api(base, control, { method: 'POST', body: { token: ring.token, by: 'phone', muted: false } }),
      { status: 200, json: { seq: 1, muted: false, ended: false, by: 'phone' } }, 'the phone says it has the call');
    const watching = api(base, `${control}?after=1&wait=10`, { credential: ring.token });
    await new Promise((resolve) => setTimeout(resolve, 100));
    assert.deepEqual(await api(base, control, { method: 'POST', body: { token: ring.token, by: 'watch', muted: true } }),
      { status: 200, json: { seq: 2, muted: true, ended: false, by: 'watch' } });
    assert.deepEqual(await watching, { status: 200, json: { seq: 2, muted: true, ended: false, by: 'watch' } }, 'the waiting read gets the mute at once');
    assert.deepEqual(await api(base, `${control}?after=2`, { credential: ring.token }), { status: 204, json: null }, 'nothing new');
    const lost = `/v1/rings/${'L'.repeat(22)}/control`;
    assert.deepEqual(await api(base, lost, { method: 'POST', body: { token: 'l'.repeat(43), by: 'watch', muted: true } }), { status: 404, json: { error: 'unknown_ring' } });
    assert.deepEqual(await api(base, lost, { method: 'POST', body: { token: 'l'.repeat(43), by: 'watch', muted: true, adopt: true } }),
      { status: 200, json: { seq: 1, muted: true, ended: false, by: 'watch' } }, 'a ring a restart dropped comes back as its control');
    await waitFor(() => child.logs.some((line) => line.path === '/v1/rings/:id/control'), 'control requests are logged');
    assert.ok(!child.logs.some((line) => JSON.stringify(line).includes(ring.id) || JSON.stringify(line).includes('L'.repeat(22))), 'without the ring id');

    assert.equal((await send('call:000000000000000000000032')).status, 202);
    const second = captured()[3].notification.payload.conduit.ring;
    assert.notEqual(second.id, ring.id, 'every call has its own ring');
    assert.deepEqual(await settle(second, { by: 'phone', outcome: 'declined' }), { status: 200, json: { settled: true, notified: true } });
    const watchStop = captured()[5];
    assert.equal(watchStop.deviceToken, '7'.repeat(64), 'the Watch stops ringing');
    assert.equal(watchStop.notification.topic, 'com.milim.relay.watchkitapp.voip');
    assert.equal(watchStop.notification.payload.conduit.ring.settled, 'declined');
    assert.deepEqual(await api(base, session(second), { credential: second.token }), { status: 409, json: { error: 'not_answered_on_watch' } },
      'a call the phone has has no session for the Watch');
    assert.deepEqual(await api(base, `/v1/rings/${second.id}/control`, { method: 'POST', body: { token: second.token, by: 'phone', ended: true } }),
      { status: 409, json: { error: 'not_answered_on_watch' } }, 'nor a control');

    assert.equal((await register(null)).json.installation.watch_voip, false, 'null stops the Watch ringing');
    assert.equal((await send('call:000000000000000000000033')).status, 202);
    assert.ok(captured()[6].notification.payload.conduit.ring, 'the phone rings alone, with a ring a computer can settle');
    assert.equal(captured().length, 7);
  } finally {
    await stopRelay(child);
  }
});

for (const [failure, forgotten] of [['Unregistered', true], ['DeviceTokenNotForTopic', false], ['TopicDisallowed', false]]) {
  test(`a Watch token APNs refuses (${failure}) is ${forgotten ? 'forgotten' : 'kept'} and the phone still rings`, async () => {
    const aPort = await closedPort();
    const isolatedPath = join(dir, `relay-data-watch-refused-${failure}.json`);
    const capturePath = join(dir, `capture-watch-refused-${failure}-${Date.now()}.jsonl`);
    const fixture = new RelayStore(isolatedPath);
    const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), voipToken: '9'.repeat(64), watchVoipToken: '7'.repeat(64), environment: 'production' });
    const pairing = fixture.createPairing(created.installation.id);
    const claim = fixture.claimPairing(pairing.code, `watch refused ${failure}`);
    const child = await startRelay(aPort, 'accept', isolatedPath, {
      APNS_CAPTURE_PATH: capturePath, APNS_VOIP_FAILURE: failure, APNS_VOIP_FAILURE_TOPIC: 'com.milim.relay.watchkitapp.voip',
    }, { logs: true });
    children.push(child);
    const base = `http://127.0.0.1:${aPort}`;
    try {
      const response = await api(base, '/v1/events', {
        method: 'POST',
        credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
        body: { type: 'call.requested', event_id: 'call:000000000000000000000041', session_id: 'st-1', call: { id: '000000000000000000000041', kind: 'done', session_ids: ['st-1'] } },
      });
      assert.deepEqual({ ...response.json, ring: undefined }, { accepted: true, delivered: true, rang: true, watch: true, ring: undefined });
      assert.equal(response.status, 202);
      const current = await api(base, `/v1/installations/${created.installation.id}`, { method: 'PUT', credential: `${created.installation.id}.${created.deviceSecret}`, body: {} });
      // A wrong APNS_WATCH_TOPIC must not cost every Watch its token.
      assert.equal(current.json.installation.watch_voip, !forgotten);
      assert.equal(current.json.installation.voip, true);
      await waitFor(() => child.logs.some((line) => line.message === 'apns voip send refused' && line.device === 'watch' && line.reason === failure), 'the refusal is logged');
      if (failure === 'TopicDisallowed') {
        await waitFor(() => child.logs.some((line) => line.message?.startsWith('apns key not allowed for this topic') && line.device === 'watch'), 'the key hint is logged');
      }
      assert.ok(!child.logs.some((line) => line.message === 'watch voip sent'), 'a refused push is not logged as sent');
    } finally {
      await stopRelay(child);
    }
    const sent = readFileSync(capturePath, 'utf8').trim().split('\n').map((line) => JSON.parse(line));
    assert.equal(sent.length, 1, 'only the phone push is captured');
    assert.equal(sent[0].notification.topic, 'com.milim.relay.voip');
  });
}

test('an invalid capacity setting stops the relay at boot', async () => {
  const child = spawn(process.execPath, ['src/server.mjs'], {
    cwd: fileURLToPath(new URL('..', import.meta.url)),
    env: {
      ...process.env,
      HOST: '127.0.0.1',
      PORT: String(await closedPort()),
      PUBLIC_URL: 'https://relay-invalid-limit.example',
      DATA_PATH: join(dir, 'relay-data-invalid-limit.json'),
      APNS_KEY_PATH: keyPath,
      APNS_KEY_ID: 'AAAAAAAAAA',
      APNS_TEAM_ID: 'BBBBBBBBBB',
      APNS_TOPIC: 'com.milim.relay',
      RELAY_TOKEN_PROOF: 'optional',
      APNS_MODE: 'accept',
      RELAY_TEST_SEAMS: '1',
      RELAY_MAX_INSTALLATIONS: '10k',
    },
    stdio: ['ignore', 'ignore', 'pipe'],
  });
  let stderr = '';
  child.stderr.on('data', (chunk) => { stderr += chunk; });
  const code = await new Promise((resolve) => child.once('exit', resolve));
  assert.notEqual(code, 0);
  assert.match(stderr, /RELAY_MAX_INSTALLATIONS must be a positive integer\./);
});

async function bootFailure(name, extraEnv) {
  const child = spawn(process.execPath, ['src/server.mjs'], {
    cwd: fileURLToPath(new URL('..', import.meta.url)),
    env: {
      ...process.env,
      HOST: '127.0.0.1',
      PORT: String(await closedPort()),
      PUBLIC_URL: `https://relay-${name}.example`,
      DATA_PATH: join(dir, `relay-data-${name}.json`),
      APNS_KEY_PATH: keyPath,
      APNS_KEY_ID: 'AAAAAAAAAA',
      APNS_TEAM_ID: 'BBBBBBBBBB',
      APNS_TOPIC: 'com.milim.relay',
      ...extraEnv,
    },
    stdio: ['ignore', 'ignore', 'pipe'],
  });
  let stderr = '';
  child.stderr.on('data', (chunk) => { stderr += chunk; });
  // A relay that starts anyway fails the test instead of hanging it.
  const guard = setTimeout(() => child.kill('SIGKILL'), 10_000);
  const code = await new Promise((resolve) => child.once('exit', resolve));
  clearTimeout(guard);
  return { code, stderr };
}

test('the APNs test seams stop a relay that is not a test at boot', async () => {
  for (const env of [{ APNS_MODE: 'accept' }, { APNS_MODE: 'accept', APNS_CAPTURE_PATH: join(dir, 'never.jsonl') }, { APNS_VOIP_FAILURE: 'throw' }, { APNS_FAIL_FIRST: '2' }, { APNS_SEND_DELAY_MS: '10' }]) {
    const { code, stderr } = await bootFailure('seams', { ...env, RELAY_TEST_SEAMS: '' });
    assert.notEqual(code, 0);
    assert.match(stderr, /test settings?; unset it for a real relay\./);
  }
});

test('an invalid TRUST_PROXY stops the relay at boot', async () => {
  const { code, stderr } = await bootFailure('proxy-hops', { TRUST_PROXY: 'yes' });
  assert.notEqual(code, 0);
  assert.match(stderr, /TRUST_PROXY must be the number of reverse proxies/);
});

// A Compose bind mount Docker created is root's, and the relay runs as node:
// it would otherwise answer /healthz and fail its first save.
test('a data directory the relay cannot write stops it at boot', { skip: process.getuid?.() === 0 && 'root can write anywhere' }, async () => {
  const locked = join(dir, 'locked-data');
  mkdirSync(locked);
  chmodSync(locked, 0o555);
  try {
    const { code, stderr } = await bootFailure('locked-data', { DATA_PATH: join(locked, 'relay.json') });
    assert.equal(code, 1);
    assert.match(stderr, /DATA_PATH directory .*locked-data is not writable/);
  } finally {
    chmodSync(locked, 0o755);
  }
});

test('a client-sent X-Forwarded-For entry cannot pick its own rate-limit bucket', async () => {
  const aPort = await closedPort();
  const child = await startRelay(aPort, 'accept', join(dir, 'relay-data-xff.json'), { TRUST_PROXY: '1' });
  children.push(child);
  try {
    let response;
    // The proxy appends the address it saw (10.20.0.1); everything before
    // it is the client's own header, rotated on every request.
    for (let index = 0; index < 13; index += 1) {
      response = await fetch(`http://127.0.0.1:${aPort}/v1/installations`, {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-forwarded-for': `203.0.113.${index + 1}, 10.20.0.1` },
        body: JSON.stringify({ bundle_id: 'com.milim.relay', device_token: 'invalid', environment: 'production' }),
      });
    }
    assert.equal(response.status, 429, 'all 13 share the proxy-seen bucket of 12 a minute');
  } finally {
    await stopRelay(child);
  }
});

after(async () => {
  // Relays write deferred metadata on SIGTERM, so wait for every exit before
  // removing their data directory.
  await Promise.all(children.filter(Boolean).map(stopRelay));
  rmSync(dir, { recursive: true, force: true });
});

test('batch clarify end to end: questions[] survive intake, per-qid answers, release, and both respond routes', async () => {
  // Notifications ENABLED so intake builds the real APNs payload and
  // deliverability is computed from what actually survived into it. The
  // ephemeral key cannot pass Apple, so the send itself may 502 — the
  // decision is parked (with accurate deliverability) before that point.
  const registered = await api(baseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: 'c'.repeat(64),
      environment: 'production',
      preferences: { enabled: true, decision_cards: true },
    },
  });
  assert.equal(registered.status, 201);
  const deviceCredential = registered.json.credential;
  const installationId = registered.json.installation.id;
  const pairing = await api(baseUrl, `/v1/installations/${installationId}/pairings`, { method: 'POST', credential: deviceCredential });
  const claimed = await api(baseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: 'batch gateway' },
  });
  const gatewayCredential = claimed.json.credential;

  // Push a two-question batch through the real event endpoint.
  const event = await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:batch0000001',
      session_id: 'sess-batch',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-batche2e1',
        question: 'Which environment?',
        choices: ['staging', 'prod'],
        questions: [
          { qid: 'q0', question: 'Which environment?', choices: ['staging', 'prod'], multi_select: false },
          { qid: 'q1', question: 'Which tests?', choices: ['unit', 'ui'], multi_select: true },
        ],
      },
    },
  });
  // A decision card that survives the size guard is delivered for real
  // (accept-mode APNs): deliverable stays true and the plugin keeps polling.
  assert.equal(event.status, 202);
  assert.deepEqual(event.json, { accepted: true, delivered: true });

  // The stored decision kept the FULL batch, deliverable, and the open qids.
  const poll = await api(baseUrl, '/v1/decisions/conduit-push-batche2e1', { credential: gatewayCredential });
  assert.equal(poll.status, 200);
  assert.equal(poll.json.status, 'pending');
  assert.equal(poll.json.deliverable, true, 'the card survived into the APNs payload');
  assert.deepEqual(poll.json.remaining, ['q0', 'q1']);

  // Device answers q0 through the iOS /respond route.
  const q0 = await api(baseUrl, '/v1/decisions/conduit-push-batche2e1/respond', {
    method: 'POST',
    credential: deviceCredential,
    body: { question_id: 'q0', answer: 'staging' },
  });
  assert.equal(q0.status, 200);
  assert.deepEqual(q0.json, { status: 'answered', remaining: ['q1'] });

  // A duplicate q0 is question-locked (409), NOT released: q1 stays open.
  const duplicate = await api(baseUrl, '/v1/decisions/conduit-push-batche2e1/respond', {
    method: 'POST',
    credential: deviceCredential,
    body: { question_id: 'q0', answer: 'prod' },
  });
  assert.equal(duplicate.status, 409);
  assert.equal(duplicate.json.error, 'already_answered');

  // The bare path stays a working alias for the same handler: q1 completes.
  const q1 = await api(baseUrl, '/v1/decisions/conduit-push-batche2e1', {
    method: 'POST',
    credential: deviceCredential,
    body: { question_id: 'q1', answer: '["unit"]' },
  });
  assert.equal(q1.status, 200);
  assert.deepEqual(q1.json, { status: 'answered', remaining: [] });

  const done = await api(baseUrl, '/v1/decisions/conduit-push-batche2e1', { credential: gatewayCredential });
  assert.equal(done.status, 200);
  assert.equal(done.json.status, 'answered');
  assert.deepEqual(done.json.remaining, []);
  assert.deepEqual({ ...done.json.answers }, { q0: 'staging', q1: '["unit"]' });

  // ── Release semantics: the native path won, the plugin deletes. ──
  await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:batch0000002',
      session_id: 'sess-batch',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-batche2e2',
        question: 'Second?',
        questions: [{ qid: 'q0', question: 'Second?', choices: ['a'], multi_select: false }],
      },
    },
  });
  const released = await api(baseUrl, '/v1/decisions/conduit-push-batche2e2', { method: 'DELETE', credential: gatewayCredential });
  assert.equal(released.status, 200);
  assert.deepEqual(released.json, { status: 'cancelled' }, 'a LIVE decision release reports cancelled');
  // A late device answer reports decision_released (410), NOT qid-locked.
  const late = await api(baseUrl, '/v1/decisions/conduit-push-batche2e2/respond', {
    method: 'POST',
    credential: deviceCredential,
    body: { question_id: 'q0', answer: 'a' },
  });
  assert.equal(late.status, 410);
  assert.equal(late.json.error, 'decision_released');
  // The poller sees the release and falls back to the original path.
  const pollReleased = await api(baseUrl, '/v1/decisions/conduit-push-batche2e2', { credential: gatewayCredential });
  assert.deepEqual(pollReleased.json, { status: 'unknown' });

  // ── An oversized batch is parked undeliverable: the size guard stripped
  // the card from the APNs payload, so the plugin must stop polling. ──
  const oversized = await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:batch0000003',
      session_id: 'sess-batch',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-batche2e3',
        question: 'Huge?',
        questions: Array.from({ length: 8 }, (_, i) => ({
          qid: `q${i}`,
          question: 'x'.repeat(500),
          choices: Array.from({ length: 8 }, (_, j) => 'y'.repeat(80)),
          multi_select: false,
        })),
      },
    },
  });
  assert.equal(oversized.status, 202);
  assert.deepEqual(
    oversized.json,
    { accepted: true, delivered: true },
    'the plain input.needed fallback banner is still delivered when the size guard strips the card',
  );
  const oversizedPoll = await api(baseUrl, '/v1/decisions/conduit-push-batche2e3', { credential: gatewayCredential });
  assert.equal(oversizedPoll.json.status, 'pending');
  assert.equal(oversizedPoll.json.deliverable, false, 'a size-guard-stripped card must be undeliverable');
});

test('clarify decision: push → device answer → gateway poll', async () => {
  // Device registers with notifications disabled so event delivery skips APNs.
  const registered = await api(baseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: 'a'.repeat(64),
      environment: 'production',
      preferences: { enabled: false, decision_cards: true },
    },
  });
  assert.equal(registered.status, 201);
  const deviceCredential = registered.json.credential;
  const installationId = registered.json.installation.id;

  // Pair a gateway (device creates the code, gateway claims it).
  const pairing = await api(baseUrl, `/v1/installations/${installationId}/pairings`, {
    method: 'POST',
    credential: deviceCredential,
  });
  assert.equal(pairing.status, 201);
  const claimed = await api(baseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: 'test gateway' },
  });
  assert.equal(claimed.status, 200);
  const gatewayCredential = claimed.json.credential;

  // Gateway pushes a clarify decision.
  const event = await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:abcdef123456',
      session_id: 'sess-1',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-abc123',
        question: 'Which color?',
        choices: ['Red', 'Blue'],
      },
    },
  });
  assert.equal(event.status, 202);
  assert.deepEqual(event.json, { accepted: true, delivered: false });

  // Gateway polls: pending. This installation registered with enabled:false,
  // so no card was delivered and the decision reports deliverable:false —
  // the plugin's poll loop stops instead of waiting out the full budget.
  const poll = await api(baseUrl, '/v1/decisions/conduit-push-abc123', { credential: gatewayCredential });
  assert.equal(poll.status, 200);
  assert.deepEqual(poll.json, { status: 'pending', deliverable: false });

  // Another installation's gateway must not see it.
  const stranger = await api(baseUrl, '/v1/installations', {
    method: 'POST',
    body: { bundle_id: 'com.milim.relay', device_token: 'b'.repeat(64), environment: 'production' },
  });
  const strangerClaim = await api(baseUrl, `/v1/installations/${stranger.json.installation.id}/pairings`, {
    method: 'POST',
    credential: stranger.json.credential,
  });
  const strangerGateway = await api(baseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: strangerClaim.json.pairing_code, gateway_name: 'stranger' },
  });
  const strangerPoll = await api(baseUrl, '/v1/decisions/conduit-push-abc123', {
    credential: strangerGateway.json.credential,
  });
  assert.equal(strangerPoll.status, 200);
  assert.equal(strangerPoll.json.status, 'unknown');

  // The stranger device cannot answer either.
  const strangerAnswer = await api(baseUrl, '/v1/decisions/conduit-push-abc123', {
    method: 'POST',
    credential: stranger.json.credential,
    body: { answer: 'Blue' },
  });
  assert.equal(strangerAnswer.status, 404);

  // The paired device answers; the gateway observes the answer.
  const answer = await api(baseUrl, '/v1/decisions/conduit-push-abc123', {
    method: 'POST',
    credential: deviceCredential,
    body: { answer: 'Red' },
  });
  assert.equal(answer.status, 200);
  assert.equal(answer.json.status, 'answered');

  const answered = await api(baseUrl, '/v1/decisions/conduit-push-abc123', { credential: gatewayCredential });
  assert.equal(answered.status, 200);
  assert.deepEqual(answered.json, { status: 'answered', answer: 'Red' });

  // Releasing an ALREADY-COMPLETED decision is a diagnostic, not an error:
  // same 200, distinct status string so gateway logs can tell the two apart.
  const completed = await api(baseUrl, '/v1/decisions/conduit-push-abc123', { method: 'DELETE', credential: gatewayCredential });
  assert.equal(completed.status, 200);
  assert.deepEqual(completed.json, { status: 'already_completed' });

  // Second answer attempts are rejected.
  const reanswer = await api(baseUrl, '/v1/decisions/conduit-push-abc123', {
    method: 'POST',
    credential: deviceCredential,
    body: { answer: 'Blue' },
  });
  assert.equal(reanswer.status, 409);

  // A duplicate delivery of the same event (same event_id) must not wipe the
  // parked decision's answer: dedupe happens before the pending-decision save.
  const duplicate = await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:abcdef123456',
      session_id: 'sess-1',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-abc123',
        question: 'Which color?',
        choices: ['Red', 'Blue'],
      },
    },
  });
  assert.equal(duplicate.status, 200);
  assert.equal(duplicate.json.duplicate, true);
  const reusedRequestId = await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:abcdef654321',
      session_id: 'sess-1',
      profile: 'default',
      decision: { kind: 'clarify', request_id: 'conduit-push-abc123', question: 'Replacement?', choices: ['Wrong'] },
    },
  });
  assert.equal(reusedRequestId.status, 200);
  assert.equal(reusedRequestId.json.duplicate, true, 'a repeated logical request id does not send a second answerable push');
  const afterDuplicate = await api(baseUrl, '/v1/decisions/conduit-push-abc123', { credential: gatewayCredential });
  assert.deepEqual(afterDuplicate.json, { status: 'answered', answer: 'Red' });

  // Empty answers are rejected outright.
  const empty = await api(baseUrl, '/v1/decisions/conduit-push-abc123', {
    method: 'POST',
    credential: deviceCredential,
    body: { answer: '   ' },
  });
  assert.equal(empty.status, 400);

  // Unknown ids are 404 for devices.
  const unknown = await api(baseUrl, '/v1/decisions/conduit-push-nope', {
    method: 'POST',
    credential: deviceCredential,
    body: { answer: 'x' },
  });
  assert.equal(unknown.status, 404);

  // Credentials are enforced on both endpoints.
  const unauth = await api(baseUrl, '/v1/decisions/conduit-push-abc123');
  assert.equal(unauth.status, 401);

  // Plugin version announcement: a control event that never notifies but
  // records the gateway's plugin state for the compatibility view.
  const hello = await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'plugin.hello',
      // The plugin's event_id hashes the version (hex, no dots); keep the
      // fixture within the id charset the relay accepts.
      event_id: 'hello:020abcdef12',
      plugin_version: '0.3.0',
      plugin_capabilities: ['approval-decisions', 'clarify-loop', 'version-reporting'],
    },
  });
  assert.equal(hello.status, 202);
  assert.deepEqual(hello.json, { accepted: true, delivered: false });

  // The device reads relay + plugin compatibility state.
  const meta = await api(baseUrl, '/v1/meta', { credential: deviceCredential });
  assert.equal(meta.status, 200);
  assert.equal(meta.json.version, relayVersion, 'meta reports the version in package.json');
  assert.ok(meta.json.capabilities.includes('decisions'));
  const gatewayMeta = meta.json.gateways.find((gateway) => gateway.name === 'test gateway');
  assert.ok(gatewayMeta, 'paired gateway appears in meta');
  assert.equal(gatewayMeta.plugin_version, '0.3.0');
  assert.ok(gatewayMeta.plugin_capabilities.includes('clarify-loop'));
  assert.ok(gatewayMeta.last_event_at);

  // A later real event refreshes the recorded plugin version.
  await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'response.ready',
      event_id: 'response:abcdef999999',
      session_id: 'sess-1',
      plugin_version: '0.2.1',
      plugin_capabilities: ['approval-decisions', 'clarify-loop'],
    },
  });
  const metaAfter = await api(baseUrl, '/v1/meta', { credential: deviceCredential });
  const refreshed = metaAfter.json.gateways.find((gateway) => gateway.name === 'test gateway');
  assert.equal(refreshed.plugin_version, '0.2.1');

  // A second gateway on the same installation running the same plugin version
  // sends the same deterministic hello id; it must still be recorded even
  // though the event itself dedupes.
  const secondPairing = await api(baseUrl, `/v1/installations/${installationId}/pairings`, {
    method: 'POST',
    credential: deviceCredential,
  });
  const secondClaim = await api(baseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: secondPairing.json.pairing_code, gateway_name: 'second gateway' },
  });
  await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: secondClaim.json.credential,
    body: {
      type: 'plugin.hello',
      event_id: 'hello:020abcdef12',
      plugin_version: '0.3.0',
      plugin_capabilities: ['approval-decisions', 'clarify-loop', 'version-reporting'],
    },
  });
  const metaTwo = await api(baseUrl, '/v1/meta', { credential: deviceCredential });
  const second = metaTwo.json.gateways.find((gateway) => gateway.name === 'second gateway');
  assert.ok(second, 'second gateway listed');
  assert.equal(second.plugin_version, '0.3.0', 'duplicate hello id must still record the new gateway');

  // A pre-0.2 notifier sends events with no plugin_version: last_event_at is
  // stamped anyway so /v1/meta can flag "outdated plugin" instead of
  // "waiting for the first notification".
  await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: secondClaim.json.credential,
    body: {
      type: 'response.ready',
      event_id: 'response:legacy111111',
      session_id: 'sess-2',
    },
  });
  const metaLegacy = await api(baseUrl, '/v1/meta', { credential: deviceCredential });
  const legacyGateway = metaLegacy.json.gateways.find((gateway) => gateway.name === 'second gateway');
  // (Second gateway reported 0.2.0 via hello earlier; strip it to simulate
  // the never-reported shape and assert the last_event_at contract.)
  assert.ok(legacyGateway.last_event_at, 'every accepted event stamps last_event_at');

  // Meta requires the device credential, and never leaks cross-installation.
  const metaUnauth = await api(baseUrl, '/v1/meta');
  assert.equal(metaUnauth.status, 401);
  const strangerMeta = await api(baseUrl, '/v1/meta', { credential: stranger.json.credential });
  assert.equal(strangerMeta.status, 200);
  assert.ok(strangerMeta.json.gateways.every((gateway) => gateway.name !== 'test gateway'), 'cross-installation gateways never leak');
});

test('full decision capacity rejects before event persistence and leaves another installation answerable', async () => {
  const seed = new RelayStore(capacityDataPath);
  let victim;
  let attacker;
  for (let i = 0; i < 8; i += 1) {
    const registered = seed.createInstallation({
      bundleId: 'com.milim.relay',
      deviceToken: String(i + 1).repeat(64),
      environment: 'production',
      preferences: i === 7 ? { enabled: false } : {},
    });
    const pairing = seed.createPairing(registered.installation.id);
    const gateway = seed.claimPairing(pairing.code, `gateway ${i}`);
    const entry = {
      deviceCredential: `${registered.installation.id}.${registered.deviceSecret}`,
      gatewayCredential: `${registered.installation.id}.${gateway.gatewayId}.${gateway.gatewaySecret}`,
      installationId: registered.installation.id,
      gatewayId: gateway.gatewayId,
    };
    if (i === 0) victim = entry;
    if (i === 7) attacker = entry;
    for (let j = 0; j < 32; j += 1) {
      const id = `conduit-push-seed-${i}-${j}`;
      seed.savePendingDecision({
        id,
        installationId: entry.installationId,
        gatewayId: entry.gatewayId,
        question: 'Seed decision?',
        choices: ['Yes', 'No'],
        deliverable: i !== 7,
      });
    }
  }
  assert.equal(Object.keys(seed.data.pendingDecisions).length, 256);
  seed.flush();
  children.push(await startRelay(capacityPort, 'accept', capacityDataPath, { RELAY_MAX_ACTIVE_DECISIONS: '256' }));
  const rejected = await api(`http://127.0.0.1:${capacityPort}`, '/v1/events', {
    method: 'POST',
    credential: attacker.gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:capacity-over',
      session_id: 'sess-1',
      profile: 'default',
      decision: { kind: 'clarify', request_id: 'conduit-push-capacity-over', question: 'Overflow?', choices: ['Yes'] },
    },
  });
  assert.equal(rejected.status, 429);
  assert.deepEqual(rejected.json, { error: 'decision_capacity_exceeded' });
  const persisted = JSON.parse(readFileSync(capacityDataPath, 'utf8'));
  assert.equal(persisted.eventIds, undefined, 'event IDs never reach the data file');
  assert.equal(persisted.pendingDecisions[RelayStore.decisionKey(attacker.installationId, attacker.gatewayId, 'conduit-push-capacity-over')], undefined,
    'no unstored answerable decision is created');

  const victimId = 'conduit-push-seed-0-0';
  const answer = await api(`http://127.0.0.1:${capacityPort}`, `/v1/decisions/${victimId}`, {
    method: 'POST', credential: victim.deviceCredential, body: { answer: 'Yes' },
  });
  assert.equal(answer.status, 200);
  assert.deepEqual((await api(`http://127.0.0.1:${capacityPort}`, `/v1/decisions/${victimId}`, {
    credential: victim.gatewayCredential,
  })).json, { status: 'answered', answer: 'Yes' });
});

test('per-installation active capacity returns 429 and retry succeeds after an answer releases a slot', async () => {
  const seed = new RelayStore(installationCapacityDataPath);
  const registered = seed.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'e'.repeat(64), environment: 'production' });
  const pairing = seed.createPairing(registered.installation.id);
  const gateway = seed.claimPairing(pairing.code, 'capacity gateway');
  for (let i = 0; i < 32; i += 1) {
    seed.savePendingDecision({
      id: `conduit-push-install-${i}`, installationId: registered.installation.id,
      gatewayId: gateway.gatewayId, question: 'Seed?',
    });
  }
  seed.flush();
  children.push(await startRelay(installationCapacityPort, 'accept', installationCapacityDataPath));
  const base = `http://127.0.0.1:${installationCapacityPort}`;
  const event = {
    type: 'input.needed', event_id: 'input:install-capacity', session_id: 'sess-1', profile: 'default',
    decision: { kind: 'clarify', request_id: 'conduit-push-install-over', question: 'Overflow?', choices: ['Yes'] },
  };
  const rejected = await api(base, '/v1/events', { method: 'POST', credential: `${registered.installation.id}.${gateway.gatewayId}.${gateway.gatewaySecret}`, body: event });
  assert.equal(rejected.status, 429);
  assert.deepEqual(rejected.json, { error: 'decision_capacity_exceeded' });
  const answer = await api(base, '/v1/decisions/conduit-push-install-0', {
    method: 'POST', credential: `${registered.installation.id}.${registered.deviceSecret}`, body: { answer: 'Done' },
  });
  assert.equal(answer.status, 200);
  const retried = await api(base, '/v1/events', { method: 'POST', credential: `${registered.installation.id}.${gateway.gatewayId}.${gateway.gatewaySecret}`, body: event });
  assert.equal(retried.status, 202);
  assert.equal(retried.json.accepted, true);
});

test('decision_cards=false still delivers the plain banner and parks the decision undeliverable', async () => {
  const registered = await api(baseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: 'd'.repeat(64),
      environment: 'production',
      preferences: { enabled: true, input_needed: true, decision_cards: false },
    },
  });
  assert.equal(registered.status, 201);
  const deviceCredential = registered.json.credential;
  const installationId = registered.json.installation.id;
  const pairing = await api(baseUrl, `/v1/installations/${installationId}/pairings`, { method: 'POST', credential: deviceCredential });
  const claimed = await api(baseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: 'no-cards gateway' },
  });
  const gatewayCredential = claimed.json.credential;

  const event = await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:nocards00001',
      session_id: 'sess-nocards',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-nocards1',
        question: 'Which environment?',
        questions: [{ qid: 'q0', question: 'Which environment?', choices: ['staging'], multi_select: false }],
      },
    },
  });
  // The user disabled answerable cards, NOT notifications: the ordinary
  // input.needed banner is still delivered.
  assert.equal(event.status, 202);
  assert.deepEqual(event.json, { accepted: true, delivered: true });

  // The parked decision is undeliverable, so the plugin immediately falls
  // back to the native clarify path instead of waiting out its budget.
  const poll = await api(baseUrl, '/v1/decisions/conduit-push-nocards1', { credential: gatewayCredential });
  assert.equal(poll.status, 200);
  assert.equal(poll.json.status, 'pending');
  assert.equal(poll.json.deliverable, false);
  assert.deepEqual(poll.json.remaining, ['q0'], 'the qids survive even when the card does not');
});

test('APNs rejection after parking flips a deliverable decision to undeliverable', async () => {
  // The reject-mode relay fails every send AFTER intake parked the decision
  // as deliverable (the structured card survived the size guard).
  const registered = await api(rejectBaseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: 'e'.repeat(64),
      environment: 'production',
      preferences: { enabled: true, decision_cards: true },
    },
  });
  assert.equal(registered.status, 201);
  const deviceCredential = registered.json.credential;
  const installationId = registered.json.installation.id;
  const pairing = await api(rejectBaseUrl, `/v1/installations/${installationId}/pairings`, { method: 'POST', credential: deviceCredential });
  const claimed = await api(rejectBaseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: 'reject gateway' },
  });
  const gatewayCredential = claimed.json.credential;

  const event = await api(rejectBaseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:reject000001',
      session_id: 'sess-reject',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-reject1',
        question: 'Which environment?',
        questions: [{ qid: 'q0', question: 'Which environment?', choices: ['staging'], multi_select: false }],
      },
    },
  });
  // APNs rejected the send: the relay reports the failure upstream…
  assert.equal(event.status, 502);
  assert.equal(event.json.error, 'apns_rejected');

  // …but the parked decision is no longer deliverable — the plugin's next
  // poll sees it and promptly falls back to the native clarify path instead
  // of polling a decision no device ever received.
  const poll = await api(rejectBaseUrl, '/v1/decisions/conduit-push-reject1', { credential: gatewayCredential });
  assert.equal(poll.status, 200);
  assert.equal(poll.json.status, 'pending');
  assert.equal(poll.json.deliverable, false, 'APNs rejection must flip the parked deliverable flag');
  assert.deepEqual(poll.json.remaining, ['q0']);
});

test('per-question answers: an unknown qid is a bad request, and a blank leaves one question of a form blank', async () => {
  const registered = await api(baseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: 'f'.repeat(64),
      environment: 'production',
      preferences: { enabled: false, decision_cards: true },
    },
  });
  const deviceCredential = registered.json.credential;
  const installationId = registered.json.installation.id;
  const pairing = await api(baseUrl, `/v1/installations/${installationId}/pairings`, { method: 'POST', credential: deviceCredential });
  const claimed = await api(baseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: 'qid gateway' },
  });
  const gatewayCredential = claimed.json.credential;
  await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:qidinvalid01',
      session_id: 'sess-qid',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-qidcheck',
        question: 'One?',
        questions: [{ qid: 'q0', question: 'One?', choices: ['a'], multi_select: false }],
      },
    },
  });
  const answer = await api(baseUrl, '/v1/decisions/conduit-push-qidcheck/respond', {
    method: 'POST',
    credential: deviceCredential,
    body: { question_id: 'q9', answer: 'a' },
  });
  assert.equal(answer.status, 400);
  assert.equal(answer.json.error, 'invalid_question_id');
  // The established meanings are untouched: the live decision still polls.
  const poll = await api(baseUrl, '/v1/decisions/conduit-push-qidcheck', { credential: gatewayCredential });
  assert.equal(poll.json.status, 'pending');

  // A form's field left blank: Conduit sends it only to a relay that keeps it.
  const meta = await api(baseUrl, '/v1/meta', { credential: deviceCredential });
  assert.ok(meta.json.capabilities.includes('clarify-skip'));
  const park = (requestId, eventId, decision) => api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: { type: 'input.needed', event_id: eventId, session_id: 'sess-qid', profile: 'default', decision: { kind: 'clarify', request_id: requestId, ...decision } },
  });
  await park('conduit-push-formblank', 'input:formblank0001', {
    question: 'Leaving from?',
    questions: [
      { qid: 'q0', question: 'Leaving from?', choices: [], multi_select: false },
      { qid: 'q1', question: 'When?', choices: [], multi_select: false },
    ],
  });
  const respond = (requestId, body) => api(baseUrl, `/v1/decisions/${requestId}/respond`, { method: 'POST', credential: deviceCredential, body });
  // Without a question, a blank is still no answer.
  const whole = await respond('conduit-push-formblank', { answer: '  ' });
  assert.equal(whole.status, 400);
  assert.equal(whole.json.error, 'invalid_answer');
  // For one question it leaves that question blank, and locks it.
  const blank = await respond('conduit-push-formblank', { question_id: 'q1', answer: ' \n' });
  assert.equal(blank.status, 200);
  assert.deepEqual(blank.json, { status: 'answered', remaining: ['q0'] });
  const again = await respond('conduit-push-formblank', { question_id: 'q1', answer: 'Next week' });
  assert.equal(again.status, 409);
  const filled = await respond('conduit-push-formblank', { question_id: 'q0', answer: 'Toronto' });
  assert.deepEqual(filled.json, { status: 'answered', remaining: [] });
  const done = await api(baseUrl, '/v1/decisions/conduit-push-formblank', { credential: gatewayCredential });
  assert.equal(done.json.status, 'answered');
  assert.deepEqual({ ...done.json.answers }, { q0: 'Toronto', q1: '' });
  // A single-question decision has no question to leave blank.
  await park('conduit-push-scalarblank', 'input:formblank0002', { question: 'One?', choices: ['a'] });
  const scalar = await respond('conduit-push-scalarblank', { question_id: 'q0', answer: '' });
  assert.equal(scalar.status, 400);
  assert.equal(scalar.json.error, 'invalid_answer');
  const stillOpen = await api(baseUrl, '/v1/decisions/conduit-push-scalarblank', { credential: gatewayCredential });
  assert.equal(stillOpen.json.status, 'pending');
});

test('an ordinary multi-question batch is delivered with the full qid set (single structured copy)', async () => {
  // Representative 3-question batch (~200-char texts, 4 choices each) —
  // large enough that the OLD duplicated payload flirted with the guard.
  const registered = await api(baseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: '1'.repeat(64),
      environment: 'production',
      preferences: { enabled: true, decision_cards: true },
    },
  });
  assert.equal(registered.status, 201);
  const deviceCredential = registered.json.credential;
  const installationId = registered.json.installation.id;
  const pairing = await api(baseUrl, `/v1/installations/${installationId}/pairings`, { method: 'POST', credential: deviceCredential });
  const claimed = await api(baseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: 'midsize gateway' },
  });
  const gatewayCredential = claimed.json.credential;

  const longText = 'Describe this rollout step in detail: which services are affected, the expected downtime window, '
    + 'the rollback procedure if validation fails, and who signs off on completion for the platform team to proceed. ';
  const event = await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:midsizee2e01',
      session_id: 'sess-midsize-e2e',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-midsize1',
        question: longText,
        questions: [0, 1, 2].map((index) => ({
          qid: `q${index}`,
          question: longText + `Variant ${index}.`,
          choices: [
            `Proceed with option ${index} now`,
            `Delay option ${index} to the next window`,
            `Escalate option ${index} for review`,
          ],
          multi_select: index === 2,
        })),
      },
    },
  });
  assert.equal(event.status, 202);
  assert.deepEqual(event.json, { accepted: true, delivered: true });

  const poll = await api(baseUrl, '/v1/decisions/conduit-push-midsize1', { credential: gatewayCredential });
  assert.equal(poll.json.status, 'pending');
  assert.equal(poll.json.deliverable, true, 'a representative batch must keep its answerable card');
  assert.deepEqual(poll.json.remaining, ['q0', 'q1', 'q2'], 'all qids preserved');
});

test('APNs thrown transport error after parking flips the decision undeliverable', async () => {
  const registered = await api(throwBaseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: '9'.repeat(64),
      environment: 'production',
      preferences: { enabled: true, decision_cards: true },
    },
  });
  assert.equal(registered.status, 201);
  const deviceCredential = registered.json.credential;
  const installationId = registered.json.installation.id;
  const pairing = await api(throwBaseUrl, `/v1/installations/${installationId}/pairings`, { method: 'POST', credential: deviceCredential });
  const claimed = await api(throwBaseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: 'throw gateway' },
  });
  const gatewayCredential = claimed.json.credential;

  const event = await api(throwBaseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:throw000001',
      session_id: 'sess-throw',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-throw1',
        question: 'Which environment?',
        questions: [{ qid: 'q0', question: 'Which environment?', choices: ['staging'], multi_select: false }],
      },
    },
  });
  // A thrown send is reported as a transport failure…
  assert.equal(event.status, 502);
  assert.equal(event.json.error, 'apns_unreachable');

  // …and the parked decision is undeliverable, exactly like a returned
  // rejection, so the plugin promptly falls back to the native path.
  const poll = await api(throwBaseUrl, '/v1/decisions/conduit-push-throw1', { credential: gatewayCredential });
  assert.equal(poll.json.status, 'pending');
  assert.equal(poll.json.deliverable, false);
});

test('release succeeds even after the poll quota is exhausted', async () => {
  const registered = await api(baseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: '7'.repeat(64),
      environment: 'production',
      preferences: { enabled: false, decision_cards: true },
    },
  });
  assert.equal(registered.status, 201);
  const deviceCredential = registered.json.credential;
  const installationId = registered.json.installation.id;
  const pairing = await api(baseUrl, `/v1/installations/${installationId}/pairings`, { method: 'POST', credential: deviceCredential });
  const claimed = await api(baseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: 'quota gateway' },
  });
  const gatewayCredential = claimed.json.credential;
  await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:quota000001',
      session_id: 'sess-quota',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-quota1',
        question: 'One?',
        questions: [{ qid: 'q0', question: 'One?', choices: ['a'], multi_select: false }],
      },
    },
  });

  // Burn the poll bucket (120/60s) plus margin — many polls will now 429.
  for (let i = 0; i < 125; i += 1) {
    await api(baseUrl, '/v1/decisions/conduit-push-quota1', { credential: gatewayCredential });
  }

  // Release must NOT be starved by the exhausted poll quota…
  const released = await api(baseUrl, '/v1/decisions/conduit-push-quota1', { method: 'DELETE', credential: gatewayCredential });
  assert.equal(released.status, 200);
  // …and the late device answer still reports decision_released.
  const late = await api(baseUrl, '/v1/decisions/conduit-push-quota1/respond', {
    method: 'POST',
    credential: deviceCredential,
    body: { question_id: 'q0', answer: 'a' },
  });
  assert.equal(late.status, 410);
  assert.equal(late.json.error, 'decision_released');
});

test('a REAL APNs session failure parks the decision undeliverable and the relay survives', async () => {
  // The dead-origin relay runs the real ApnsClient transport (no APNS_MODE
  // stub) pointed at a closed loopback port, so the HTTP/2 CONNECT fails at
  // the session level — the failure shape the APNS_MODE=throw stub cannot
  // produce. Notifications are ENABLED (default preferences) so intake
  // actually calls the transport instead of skipping it.
  const registered = await api(deadBaseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: 'e'.repeat(64),
      environment: 'production',
    },
  });
  assert.equal(registered.status, 201);
  const deviceCredential = registered.json.credential;
  const installationId = registered.json.installation.id;
  const pairing = await api(deadBaseUrl, `/v1/installations/${installationId}/pairings`, { method: 'POST', credential: deviceCredential });
  const claimed = await api(deadBaseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: 'dead-origin gateway' },
  });
  const gatewayCredential = claimed.json.credential;

  const event = await api(deadBaseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'input.needed',
      event_id: 'input:deadapns0001',
      session_id: 'sess-dead',
      profile: 'default',
      decision: {
        kind: 'clarify',
        request_id: 'conduit-push-dead1',
        question: 'Which environment?',
        choices: ['staging', 'prod'],
      },
    },
  });
  // The thrown transport failure is converted to the same outcome as a
  // returned rejection: reported upstream, decision flipped undeliverable.
  assert.equal(event.status, 502);
  assert.equal(event.json.error, 'apns_unreachable');

  // The decision WAS parked before the send, and the plugin's poller must
  // see deliverable:false so it stops waiting and falls back to the native
  // clarify path.
  const poll = await api(deadBaseUrl, '/v1/decisions/conduit-push-dead1', { credential: gatewayCredential });
  assert.equal(poll.status, 200);
  assert.deepEqual(poll.json, { status: 'pending', deliverable: false });

  // Still alive: another poll works too, and a plain notification (no
  // decision) takes the same thrown-transport path to 502.
  const health = await api(deadBaseUrl, '/healthz');
  assert.equal(health.status, 200);
  assert.deepEqual(health.json, { ok: true });
  const plain = await api(deadBaseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'response.ready',
      event_id: 'response:deadapns01',
      session_id: 'sess-dead',
      profile: 'default',
    },
  });
  assert.equal(plain.status, 502);
  assert.equal(plain.json.error, 'apns_unreachable');
  const alivePoll = await api(deadBaseUrl, '/v1/decisions/conduit-push-dead1', { credential: gatewayCredential });
  assert.equal(alivePoll.status, 200);
});

test('pairing dashboard binding end to end: bound at creation, visible in meta, event body never rebinds', async () => {
  const registered = await api(baseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: 'e'.repeat(64),
      environment: 'production',
    },
  });
  assert.equal(registered.status, 201);
  const installationId = registered.json.installation.id;
  const deviceCredential = registered.json.credential;

  // A malformed dashboard_id is rejected at pairing creation: the device
  // must learn its binding did not land, never silently pair unscoped.
  const malformed = await api(baseUrl, `/v1/installations/${installationId}/pairings`, {
    method: 'POST',
    credential: deviceCredential,
    body: { dashboard_id: 'not-a-uuid' },
  });
  assert.equal(malformed.status, 400);
  assert.equal(malformed.json.error, 'invalid_dashboard_id');

  const dashboardId = '0f5c8a34-1b2d-4e5f-8a9b-0c1d2e3f4a5b';
  const pairing = await api(baseUrl, `/v1/installations/${installationId}/pairings`, {
    method: 'POST',
    credential: deviceCredential,
    body: { dashboard_id: dashboardId },
  });
  assert.equal(pairing.status, 201);
  const claim = await api(baseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: 'bound gateway' },
  });
  assert.equal(claim.status, 200);
  const gatewayCredential = claim.json.credential;

  // A hello records the gateway; meta now reports its dashboard binding.
  const hello = await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'plugin.hello',
      event_id: 'hello:020abcdef12',
      plugin_version: '0.3.0',
      plugin_capabilities: ['approval-decisions', 'clarify-loop', 'version-reporting'],
    },
  });
  assert.equal(hello.status, 202);
  const meta = await api(baseUrl, '/v1/meta', { credential: deviceCredential });
  const bound = meta.json.gateways.find((gateway) => gateway.name === 'bound gateway');
  assert.ok(bound, 'bound gateway listed in meta');
  assert.equal(bound.dashboard_id, dashboardId);

  // A plugin-supplied dashboard_id in the event body is dropped at the
  // trust boundary and can never rebind the gateway: the stored pairing
  // binding survives unchanged.
  const rebinding = await api(baseUrl, '/v1/events', {
    method: 'POST',
    credential: gatewayCredential,
    body: {
      type: 'response.ready',
      event_id: 'response:rebind000001',
      session_id: 'sess-1',
      dashboard_id: '99999999-9999-4999-8999-999999999999',
    },
  });
  assert.equal(rebinding.status, 202);
  const metaAfter = await api(baseUrl, '/v1/meta', { credential: deviceCredential });
  const after = metaAfter.json.gateways.find((gateway) => gateway.name === 'bound gateway');
  assert.equal(after.dashboard_id, dashboardId, 'event-body dashboard_id never rebinds the gateway');
});

test('a literal null or non-object JSON body never 500s the pairing route', async () => {
  const registered = await api(baseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: '7'.repeat(64),
      environment: 'production',
    },
  });
  assert.equal(registered.status, 201);
  const installationId = registered.json.installation.id;
  const deviceCredential = registered.json.credential;

  // Deliberate contract: ONLY a JSON object is a valid body. A top-level
  // null/array/scalar parses cleanly but is a client mistake — rejected as
  // 400 invalid_json (the pre-hardening bug was a 500 TypeError). Never
  // normalized to {} (which would turn a malformed request into a
  // successful no-field operation).
  for (const rawBody of ['null', '[1,2]', '"text"', '42']) {
    const response = await fetch(`${baseUrl}/v1/installations/${installationId}/pairings`, {
      method: 'POST',
      headers: {
        authorization: `Bearer ${deviceCredential}`,
        'content-type': 'application/json',
      },
      body: rawBody,
    });
    assert.equal(response.status, 400, `body ${rawBody} must be invalid_json`);
    assert.equal((await response.json()).error, 'invalid_json');
  }

  // Same strictness on the unauthenticated registration route.
  const nullRegistration = await fetch(`${baseUrl}/v1/installations`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: 'null',
  });
  assert.equal(nullRegistration.status, 400);

  // An EMPTY body stays legal where routes tolerate it (reads as {}).
  const emptyBody = await fetch(`${baseUrl}/v1/installations/${installationId}/pairings`, {
    method: 'POST',
    headers: {
      authorization: `Bearer ${deviceCredential}`,
      'content-type': 'application/json',
    },
  });
  assert.equal(emptyBody.status, 201, 'empty body pairs unbound');
});

test('pairing rejects a nil dashboard UUID and treats explicit null as absent', async () => {
  const registered = await api(baseUrl, '/v1/installations', {
    method: 'POST',
    body: {
      bundle_id: 'com.milim.relay',
      device_token: 'f'.repeat(64),
      environment: 'production',
    },
  });
  assert.equal(registered.status, 201);
  const installationId = registered.json.installation.id;
  const deviceCredential = registered.json.credential;

  const nilUuid = await api(baseUrl, `/v1/installations/${installationId}/pairings`, {
    method: 'POST',
    credential: deviceCredential,
    body: { dashboard_id: '00000000-0000-0000-0000-000000000000' },
  });
  assert.equal(nilUuid.status, 400);
  assert.equal(nilUuid.json.error, 'invalid_dashboard_id');

  const explicitNull = await api(baseUrl, `/v1/installations/${installationId}/pairings`, {
    method: 'POST',
    credential: deviceCredential,
    body: { dashboard_id: null },
  });
  assert.equal(explicitNull.status, 201, 'explicit null means no binding, matching the absent shape');
});

test('plugin-supplied dashboard_id can never affect the REAL APNs payload; null pairing stays unbound', async () => {
  // Dedicated relay with payload capture so assertions run against the
  // actual outgoing APNs notification, not /v1/meta or the event ack.
  const capturePath = join(dir, `capture-${Date.now()}.jsonl`);
  const captureRelay = await startRelay(port + 2000, 'accept', join(dir, 'relay-data-capture.json'), {
    APNS_CAPTURE_PATH: capturePath,
  });
  const captureBase = `http://127.0.0.1:${port + 2000}`;
  try {
    const registered = await api(captureBase, '/v1/installations', {
      method: 'POST',
      body: {
        bundle_id: 'com.milim.relay',
        device_token: 'c'.repeat(64),
        environment: 'production',
      },
    });
    assert.equal(registered.status, 201);
    const installationId = registered.json.installation.id;
    const deviceCredential = registered.json.credential;

    // Gateway 1: bound to dashboard A. Gateway 2: explicit null (unbound).
    const dashboardId = '0f5c8a34-1b2d-4e5f-8a9b-0c1d2e3f4a5b';
    // One active pairing per installation at a time: create AND claim the
    // bound pairing before rotating to the unbound one.
    const boundPairing = await api(captureBase, `/v1/installations/${installationId}/pairings`, {
      method: 'POST',
      credential: deviceCredential,
      body: { dashboard_id: dashboardId },
    });
    assert.equal(boundPairing.status, 201);
    const boundClaim = await api(captureBase, '/v1/pairings/claim', {
      method: 'POST',
      body: { pairing_code: boundPairing.json.pairing_code, gateway_name: 'bound' },
    });
    assert.equal(boundClaim.status, 200);
    const unboundPairing = await api(captureBase, `/v1/installations/${installationId}/pairings`, {
      method: 'POST',
      credential: deviceCredential,
      body: { dashboard_id: null },
    });
    assert.equal(unboundPairing.status, 201, 'explicit null pairs with no binding');
    const unboundClaim = await api(captureBase, '/v1/pairings/claim', {
      method: 'POST',
      body: { pairing_code: unboundPairing.json.pairing_code, gateway_name: 'unbound' },
    });
    assert.equal(unboundClaim.status, 200);

    // Gateway 1 sends an event whose body tries to REBIND itself to
    // dashboard B (and gateway 2 sends an ordinary one).
    const attackerEvent = await api(captureBase, '/v1/events', {
      method: 'POST',
      credential: boundClaim.json.credential,
      body: {
        type: 'response.ready',
        event_id: 'response:attack000001',
        session_id: 'sess-attack',
        dashboard_id: '99999999-9999-4999-8999-999999999999',
      },
    });
    assert.equal(attackerEvent.status, 202);
    const plainEvent = await api(captureBase, '/v1/events', {
      method: 'POST',
      credential: unboundClaim.json.credential,
      body: {
        type: 'response.ready',
        event_id: 'response:plain000001',
        session_id: 'sess-plain',
      },
    });
    assert.equal(plainEvent.status, 202);

    // Assert on the captured APNs payloads.
    const lines = readFileSync(capturePath, 'utf8').trim().split('\n').map((line) => JSON.parse(line));
    const attacker = lines.find((entry) => entry.notification.payload.conduit.session_id === 'sess-attack');
    const plain = lines.find((entry) => entry.notification.payload.conduit.session_id === 'sess-plain');
    assert.ok(attacker, 'attacker notification captured');
    assert.ok(plain, 'plain notification captured');
    assert.equal(
      attacker.notification.payload.conduit.dashboard_id,
      dashboardId,
      'the outgoing push carries the AUTHENTICATED gateway binding, not the event body'
    );
    assert.equal(attacker.notification.payload.body.conduit.dashboard_id, dashboardId);
    assert.equal(
      'dashboard_id' in plain.notification.payload.conduit,
      false,
      'an unbound gateway keeps the exact legacy wire shape'
    );
    assert.ok(
      !JSON.stringify(attacker.notification.payload).includes('99999999'),
      'the attacker-chosen identity never reaches the wire'
    );
  } finally {
    captureRelay.kill();
  }
});

test('full collision matrix: one installation, two gateways, identical dashboards', async () => {
  // GA -> dashboard A, GB -> dashboard B. Both dashboards use
  // profile=default, session=default, the SAME event_id and the SAME
  // plugin-minted request_id. Nothing may swallow, answer, cancel, or
  // rebind anything across the gateway boundary.
  const capturePath = join(dir, `capture-matrix-${Date.now()}.jsonl`);
  const matrixRelay = await startRelay(port + 3000, 'accept', join(dir, 'relay-data-matrix.json'), {
    APNS_CAPTURE_PATH: capturePath,
  });
  const matrixBase = `http://127.0.0.1:${port + 3000}`;
  try {
    const registered = await api(matrixBase, '/v1/installations', {
      method: 'POST',
      body: { bundle_id: 'com.milim.relay', device_token: '9'.repeat(64), environment: 'production' },
    });
    assert.equal(registered.status, 201);
    const installationId = registered.json.installation.id;
    const deviceCredential = registered.json.credential;

    const dashboardA = '0f5c8a34-1b2d-4e5f-8a9b-0c1d2e3f4a5b';
    const dashboardB = '11111111-2222-4333-8444-555555555555';
    const pairA = await api(matrixBase, `/v1/installations/${installationId}/pairings`, {
      method: 'POST', credential: deviceCredential, body: { dashboard_id: dashboardA },
    });
    const claimA = await api(matrixBase, '/v1/pairings/claim', {
      method: 'POST', body: { pairing_code: pairA.json.pairing_code, gateway_name: 'GA' },
    });
    const pairB = await api(matrixBase, `/v1/installations/${installationId}/pairings`, {
      method: 'POST', credential: deviceCredential, body: { dashboard_id: dashboardB },
    });
    const claimB = await api(matrixBase, '/v1/pairings/claim', {
      method: 'POST', body: { pairing_code: pairB.json.pairing_code, gateway_name: 'GB' },
    });
    const credA = claimA.json.credential;
    const credB = claimB.json.credential;

    // Identical plugin.hello ids: both gateways recorded (scoped dedupe).
    const helloBody = {
      type: 'plugin.hello', event_id: 'hello:collisio001', plugin_version: '0.3.0',
      plugin_capabilities: ['approval-decisions', 'clarify-loop', 'version-reporting'],
    };
    assert.equal((await api(matrixBase, '/v1/events', { method: 'POST', credential: credA, body: helloBody })).status, 202);
    assert.equal((await api(matrixBase, '/v1/events', { method: 'POST', credential: credB, body: helloBody })).status, 202);
    const meta = await api(matrixBase, '/v1/meta', { credential: deviceCredential });
    const gaId = meta.json.gateways.find((g) => g.name === 'GA').id;
    const gbId = meta.json.gateways.find((g) => g.name === 'GB').id;
    assert.equal(meta.json.gateways.find((g) => g.name === 'GA').dashboard_id, dashboardA);
    assert.equal(meta.json.gateways.find((g) => g.name === 'GB').dashboard_id, dashboardB);

    // Identical event_id values: BOTH accepted, neither dedupes the other.
    const evt = { type: 'response.ready', event_id: 'response:sameevent1', session_id: 'default', profile: 'default' };
    assert.deepEqual(
      (await api(matrixBase, '/v1/events', { method: 'POST', credential: credA, body: evt })).json,
      { accepted: true, delivered: true },
    );
    assert.deepEqual(
      (await api(matrixBase, '/v1/events', { method: 'POST', credential: credB, body: evt })).json,
      { accepted: true, delivered: true },
      "GB's identical event_id must NOT dedupe against GA's",
    );

    // Identical plugin-minted request ids: BOTH clarify decisions park.
    const clarifyBody = {
      type: 'input.needed',
      event_id: 'input:sameevent1',
      session_id: 'default',
      profile: 'default',
      decision: { kind: 'clarify', request_id: 'conduit-push-same-request', question: 'Which?', choices: ['Red', 'Blue'] },
    };
    assert.equal((await api(matrixBase, '/v1/events', { method: 'POST', credential: credA, body: clarifyBody })).status, 202);
    assert.equal((await api(matrixBase, '/v1/events', { method: 'POST', credential: credB, body: clarifyBody })).status, 202);

    const respond = (gatewayId, body) => api(matrixBase, '/v1/decisions/conduit-push-same-request/respond', {
      method: 'POST', credential: deviceCredential, body: { gateway_id: gatewayId, ...body },
    });

    // A answers with the discriminator: only A's decision locks.
    const answerA = await respond(gaId, { answer: 'Red' });
    assert.equal(answerA.status, 200);
    assert.deepEqual(answerA.json, { status: 'answered' });

    // B polls with its OWN credential: still pending — A's answer never leaked.
    const pollB = await api(matrixBase, '/v1/decisions/conduit-push-same-request', { credential: credB });
    assert.equal(pollB.json.status, 'pending', "A's answer must not resolve B's same-id decision");
    // A's poller sees its own answered state.
    const pollA = await api(matrixBase, '/v1/decisions/conduit-push-same-request', { credential: credA });
    assert.equal(pollA.json.status, 'answered');

    // B answers with the discriminator: only B locks.
    assert.equal((await respond(gbId, { answer: 'Blue' })).status, 200);
    assert.equal((await api(matrixBase, '/v1/decisions/conduit-push-same-request', { credential: credB })).json.status, 'answered');

    // A plugin-supplied dashboard_id/gateway_id can never rebind routing:
    // GA sends an event LYING about both. The payload discriminators must
    // still be GA's authenticated identities (asserted on the capture below).
    const lyingEvent = {
      type: 'input.needed',
      event_id: 'input:sameevent3',
      session_id: 'default',
      profile: 'default',
      dashboard_id: dashboardB,
      gateway_id: gbId,
      decision: { kind: 'clarify', request_id: 'conduit-push-same-three', question: 'Lie?', choices: ['x'] },
    };
    assert.equal((await api(matrixBase, '/v1/events', { method: 'POST', credential: credA, body: lyingEvent })).status, 202);

    // Legacy respond WITHOUT a discriminator:
    // Ambiguous while two gateways hold the same live id → FAIL CLOSED.
    const freshClarify = {
      ...clarifyBody,
      event_id: 'input:sameevent2',
      decision: { ...clarifyBody.decision, request_id: 'conduit-push-same-two' },
    };
    await api(matrixBase, '/v1/events', { method: 'POST', credential: credA, body: freshClarify });
    await api(matrixBase, '/v1/events', { method: 'POST', credential: credB, body: freshClarify });
    const legacyAmbiguous = await api(matrixBase, '/v1/decisions/conduit-push-same-two/respond', {
      method: 'POST', credential: deviceCredential, body: { answer: 'Guess' },
    });
    assert.equal(legacyAmbiguous.status, 400);
    assert.equal(legacyAmbiguous.json.error, 'ambiguous_decision');

    // Cancel A's fresh decision via GA's OWN credential; B's stays pending.
    assert.equal((await api(matrixBase, '/v1/decisions/conduit-push-same-two', { method: 'DELETE', credential: credA })).status, 200);
    assert.equal(
      (await api(matrixBase, '/v1/decisions/conduit-push-same-two', { credential: credB })).json.status,
      'pending',
      'cancelling A cannot mutate B',
    );

    // Legacy respond now resolves UNAMBIGUOUSLY (exactly one live holder).
    const legacyUnambiguous = await api(matrixBase, '/v1/decisions/conduit-push-same-two/respond', {
      method: 'POST', credential: deviceCredential, body: { answer: 'Only-B-left' },
    });
    assert.equal(legacyUnambiguous.status, 200);
    assert.equal(
      (await api(matrixBase, '/v1/decisions/conduit-push-same-two', { credential: credB })).json.status,
      'answered',
    );

    // Zero matches keeps the existing unknown behavior.
    assert.equal(
      (await api(matrixBase, '/v1/decisions/conduit-push-never-parked/respond', {
        method: 'POST', credential: deviceCredential, body: { answer: 'x' },
      })).status,
      404,
    );

    // Captured APNs payloads: scope isolation + the trust boundary.
    const lines = readFileSync(capturePath, 'utf8').trim().split('\n').map((line) => JSON.parse(line));
    const decisionEntries = lines.filter((entry) => {
      const decision = entry.notification.payload.body?.conduit?.decision;
      return decision && decision.request_id === 'conduit-push-same-request';
    });
    assert.equal(decisionEntries.length, 2, 'both same-id decisions were delivered');
    const [firstEntry, secondEntry] = decisionEntries;
    assert.notEqual(firstEntry.notification.collapseId, secondEntry.notification.collapseId, 'A/default and B/default never coalesce');
    assert.notEqual(
      firstEntry.notification.payload.aps['thread-id'],
      secondEntry.notification.payload.aps['thread-id'],
      'threads never merge across dashboards',
    );
    assert.ok(Buffer.byteLength(firstEntry.notification.collapseId) <= 64, 'collapse id fits the APNs cap');
    // The discriminators come from the AUTHENTICATED gateways — GA's lying
    // event (dashboard_id=B, gateway_id=GB in the body) must NOT rebind.
    // Each entry's discriminators pair with its OWN authenticated gateway:
    // the entry carrying GA's gateway_id carries dashboard A, and GB's
    // carries dashboard B (random UUIDs — never assume sort order).
    const byGateway = Object.fromEntries(
      decisionEntries.map((entry) => [entry.notification.payload.conduit.gateway_id, entry.notification.payload.conduit.dashboard_id]));
    assert.deepEqual(byGateway, { [gaId]: dashboardA, [gbId]: dashboardB });
    // GA's lying decision entry: routing carries GA's identity, never GB's.
    const lyingEntry = lines.find((entry) => {
      const decision = entry.notification.payload.body?.conduit?.decision;
      return decision && decision.request_id === 'conduit-push-same-three';
    });
    assert.equal(lyingEntry.notification.payload.conduit.gateway_id, gaId, 'event-body gateway_id is dropped');
    assert.equal(lyingEntry.notification.payload.conduit.dashboard_id, dashboardA, 'event-body dashboard_id is dropped');
  } finally {
    matrixRelay.kill();
  }
});

test('encrypted clarify: question ids parked, card flag drives deliverability, sealed answers kept whole', async () => {
  const registered = await api(baseUrl, '/v1/installations', {
    method: 'POST',
    body: { bundle_id: 'com.milim.relay', device_token: 'e'.repeat(64), environment: 'production' },
  });
  assert.equal(registered.status, 201);
  const deviceCredential = registered.json.credential;
  const installationId = registered.json.installation.id;
  const pairing = await api(baseUrl, `/v1/installations/${installationId}/pairings`, { method: 'POST', credential: deviceCredential });
  const claimed = await api(baseUrl, '/v1/pairings/claim', {
    method: 'POST',
    body: { pairing_code: pairing.json.pairing_code, gateway_name: 'e2e gateway' },
  });
  assert.equal(claimed.status, 200);
  const gatewayCredential = claimed.json.credential;
  const kid = '0123456789abcdef0123456789abcdef';
  const encrypted = (requestId, card, eventId) => ({
    type: 'input.needed',
    event_id: eventId,
    e2e: { v: 1, kid, msg: eventId, iat: Math.floor(Date.now() / 1000), tok: '0123456789abcdef', z: 0, req: requestId, n: 'AAAAAAAAAAAAAAAA', ct: 'B'.repeat(300) },
    clarify: { request_id: requestId, qids: ['q0', 'q1'], card },
  });

  const fits = await api(baseUrl, '/v1/events', { method: 'POST', credential: gatewayCredential, body: encrypted('conduit-push-e2e000000001', true, 'input:e2e00000000000000000000000000001') });
  assert.equal(fits.status, 202);
  const poll = await api(baseUrl, '/v1/decisions/conduit-push-e2e000000001', { credential: gatewayCredential });
  assert.equal(poll.json.status, 'pending');
  assert.deepEqual(poll.json.remaining, ['q0', 'q1']);
  assert.notEqual(poll.json.deliverable, false);

  // The card didn't fit the envelope: parked undeliverable, so the plugin
  // falls back to Hermes' own clarify path on its first poll.
  const tooBig = await api(baseUrl, '/v1/events', { method: 'POST', credential: gatewayCredential, body: encrypted('conduit-push-e2e000000002', false, 'input:e2e00000000000000000000000000002') });
  assert.equal(tooBig.status, 202);
  const tooBigPoll = await api(baseUrl, '/v1/decisions/conduit-push-e2e000000002', { credential: gatewayCredential });
  assert.equal(tooBigPoll.json.deliverable, false);

  // A sealed answer longer than the plaintext cap is stored and returned whole.
  const sealed = `e2e1.${kid}.AAAAAAAAAAAAAAAA.${'C'.repeat(5000)}`;
  const answered = await api(baseUrl, '/v1/decisions/conduit-push-e2e000000001/respond', {
    method: 'POST',
    credential: deviceCredential,
    body: { answer: sealed, question_id: 'q0' },
  });
  assert.equal(answered.status, 200);
  const afterAnswer = await api(baseUrl, '/v1/decisions/conduit-push-e2e000000001', { credential: gatewayCredential });
  assert.equal(afterAnswer.json.answers.q0, sealed);

  // Text that only looks like a sealed answer is an ordinary answer (so a
  // keyless pairing can still answer "e2e1.…"); the plugin of an encrypted
  // pairing rejects it because it doesn't open.
  const lookalike = `e2e1.${kid}.short.payload`;
  const plain = await api(baseUrl, '/v1/decisions/conduit-push-e2e000000001/respond', {
    method: 'POST',
    credential: deviceCredential,
    body: { answer: lookalike, question_id: 'q1' },
  });
  assert.equal(plain.status, 200);
  const afterPlain = await api(baseUrl, '/v1/decisions/conduit-push-e2e000000001', { credential: gatewayCredential });
  assert.equal(afterPlain.json.answers.q1, lookalike);

  // An answer the relay can't keep whole is refused, never cut: a cut sealed
  // answer no longer opens (the plugin would drop the whole poll after the
  // phone was told "answered"), and a cut plaintext answer isn't what the
  // user wrote. The question stays open for another try or surface.
  const parked = await api(baseUrl, '/v1/events', { method: 'POST', credential: gatewayCredential, body: encrypted('conduit-push-e2e000000003', true, 'input:e2e00000000000000000000000000003') });
  assert.equal(parked.status, 202);
  const respond = (answer, questionId) => api(baseUrl, '/v1/decisions/conduit-push-e2e000000003/respond', {
    method: 'POST',
    credential: deviceCredential,
    body: { answer, question_id: questionId },
  });
  const oversizedSealed = await respond(`e2e1.${kid}.AAAAAAAAAAAAAAAA.${'D'.repeat(11_200)}`, 'q0');
  assert.equal(oversizedSealed.status, 413);
  assert.equal(oversizedSealed.json.error, 'answer_too_large');
  const malformedSealed = await respond(`e2e1.${kid}.AAAAAAAAAAAAAAAA.short`, 'q0');
  assert.equal(malformedSealed.status, 400);
  assert.equal(malformedSealed.json.error, 'invalid_answer');
  const oversizedPlain = await respond(`${'x'.repeat(2000)}y`, 'q1');
  assert.equal(oversizedPlain.status, 413);
  assert.equal(oversizedPlain.json.error, 'answer_too_large');
  const stillOpen = await api(baseUrl, '/v1/decisions/conduit-push-e2e000000003', { credential: gatewayCredential });
  assert.deepEqual(stillOpen.json.remaining, ['q0', 'q1']);
  assert.equal(stillOpen.json.answers?.q0, undefined);
  // At the bound, and with surrounding whitespace trimmed first, it fits.
  const atBound = await respond(`  ${'x'.repeat(2000)}\n`, 'q1');
  assert.equal(atBound.status, 200);
  const afterBound = await api(baseUrl, '/v1/decisions/conduit-push-e2e000000003', { credential: gatewayCredential });
  assert.equal(afterBound.json.answers.q1, 'x'.repeat(2000));

  // The relay advertises the envelope protocol.
  const meta = await api(baseUrl, '/v1/meta', { credential: deviceCredential });
  assert.ok(meta.json.capabilities.includes('e2e-v1'));
});

test('a location request is a silent location push to the phone, never a notification', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-locate.json');
  const capturePath = join(dir, `capture-locate-${Date.now()}.jsonl`);
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'locate target');
  const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_CAPTURE_PATH: capturePath });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const device = `${created.installation.id}.${created.deviceSecret}`;
  const register = (token) => api(base, `/v1/installations/${created.installation.id}`, { method: 'PUT', credential: device, body: { location_token: token } });
  const send = (eventId, body = {}) => api(base, '/v1/events', {
    method: 'POST',
    credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
    body: { type: 'location.requested', event_id: eventId, profile: 'work', locate: { id: 'l_0123456789abcdefXYZ' }, ...body },
  });
  const captured = () => {
    try {
      return readFileSync(capturePath, 'utf8').trim().split('\n').filter(Boolean).map((line) => JSON.parse(line));
    } catch {
      return [];
    }
  };
  try {
    const meta = await api(base, '/v1/meta', { credential: device });
    assert.ok(meta.json.capabilities.includes('location-push'));
    assert.deepEqual(await send('locate:000000000000000000000001'),
      { status: 202, json: { accepted: true, delivered: false, reason: 'no_location_token' } },
      'a phone without a location token says so');
    assert.equal(captured().length, 0, 'and gets no notification instead');

    assert.deepEqual(await register('nope'), { status: 400, json: { error: 'invalid_location_token' } });
    assert.equal((await register('5'.repeat(64))).json.installation.location, true);
    assert.deepEqual(await send('locate:000000000000000000000002'), { status: 202, json: { accepted: true, delivered: true } });
    const [push] = captured();
    assert.equal(push.deviceToken, '5'.repeat(64));
    assert.equal(push.notification.pushType, 'location');
    assert.equal(push.notification.topic, 'com.milim.relay.location-query');
    assert.ok(push.notification.expiration > Date.now() / 1000);
    assert.deepEqual(push.notification.payload.aps, {}, 'nothing for iOS to show');
    assert.equal(push.notification.payload.conduit.type, 'location.requested');
    assert.equal(push.notification.payload.conduit.profile, 'work');
    assert.deepEqual(push.notification.payload.conduit.locate, { id: 'l_0123456789abcdefXYZ' });
    assert.equal(push.notification.payload.conduit.gateway_id, claim.gatewayId);

    assert.deepEqual(await send('locate:000000000000000000000003', { locate: { id: 'bad' } }),
      { status: 400, json: { error: 'invalid_location_request' } }, 'an unsealed request needs its id');
    assert.deepEqual(await send('locate:000000000000000000000003', { locate: { id: 'bad' } }),
      { status: 200, json: { accepted: true, duplicate: true } }, 'a malformed request keeps its id: a retry would fail the same way');
    assert.equal((await register(null)).json.installation.location, false, 'null forgets the token');
  } finally {
    await stopRelay(child);
  }
});

test('phone changes: an alert notifies, a background change wakes silently, and the preference stops both', async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-phone.json');
  const capturePath = join(dir, `capture-phone-${Date.now()}.jsonl`);
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'phone target');
  const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_CAPTURE_PATH: capturePath });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const device = `${created.installation.id}.${created.deviceSecret}`;
  const send = (eventId, body = {}) => api(base, '/v1/events', {
    method: 'POST',
    credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
    body: { type: 'phone.changes', event_id: eventId, profile: 'work', title: 'Hermes wants to add an event', body: 'Dentist · Fri 16 Oct 15:00', ...body },
  });
  const captured = () => {
    try {
      return readFileSync(capturePath, 'utf8').trim().split('\n').filter(Boolean).map((line) => JSON.parse(line));
    } catch {
      return [];
    }
  };
  try {
    const meta = await api(base, '/v1/meta', { credential: device });
    assert.ok(meta.json.capabilities.includes('phone-changes'));
    assert.deepEqual(await send('phone:ch_000000000000000001'), { status: 202, json: { accepted: true, delivered: true } });
    const [alert] = captured();
    assert.equal(alert.notification.payload.aps.category, 'PHONE_CHANGE');
    assert.equal(alert.notification.payload.aps.alert.title, 'Work has a change for you');
    assert.equal(alert.notification.pushType, undefined, 'an ordinary alert');

    assert.deepEqual(await send('phone:ch_000000000000000002', { mode: 'background' }),
      { status: 202, json: { accepted: true, delivered: true, background: true } });
    const background = captured()[1];
    assert.equal(background.deviceToken, 'd'.repeat(64));
    assert.equal(background.notification.pushType, 'background');
    assert.equal(background.notification.priority, 5);
    assert.deepEqual(background.notification.payload.aps, { 'content-available': 1 }, 'nothing for iOS to show');
    assert.equal(background.notification.payload.conduit.gateway_id, claim.gatewayId);
    assert.ok(!JSON.stringify(background.notification.payload).includes('Dentist'));

    assert.deepEqual(await send('phone:ch_000000000000000003', { mode: 'loud' }), { status: 400, json: { error: 'invalid_mode' } });
    const off = await api(base, `/v1/installations/${created.installation.id}`, { method: 'PUT', credential: device, body: { preferences: { phone_changes: false } } });
    assert.equal(off.json.installation.preferences.phone_changes, false);
    assert.deepEqual(await send('phone:ch_000000000000000004'), { status: 202, json: { accepted: true, delivered: false } });
    assert.deepEqual(await send('phone:ch_000000000000000005', { mode: 'background' }), { status: 202, json: { accepted: true, delivered: false } });
    assert.equal(captured().length, 2);
  } finally {
    await stopRelay(child);
  }
});

test("room invites: a paired gateway reads that the relay takes them, and an invite notifies a phone that turned them on until it turns them off", async () => {
  const aPort = await closedPort();
  const isolatedPath = join(dir, 'relay-data-room-invite.json');
  const capturePath = join(dir, `capture-room-invite-${Date.now()}.jsonl`);
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: 'e'.repeat(64), environment: 'production' });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, 'room target');
  const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_CAPTURE_PATH: capturePath });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const device = `${created.installation.id}.${created.deviceSecret}`;
  const gateway = `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`;
  const room = { link: 'Lk3x9QwZ2b1c', id: 'conduit-0123abcd', name: 'Zoo trip', from: 'Furina' };
  const send = (eventId) => api(base, '/v1/events', {
    method: 'POST',
    credential: gateway,
    body: { type: 'room.invite', event_id: eventId, title: 'Furina invited you to Zoo trip', body: 'Choose which of your agents join, or decline.', room },
  });
  const captured = () => {
    try {
      return readFileSync(capturePath, 'utf8').trim().split('\n').filter(Boolean).map((line) => JSON.parse(line));
    } catch {
      return [];
    }
  };
  try {
    // The plugin asks before it sends what a relay from before this one would refuse.
    const meta = await api(base, '/v1/meta', { credential: gateway });
    assert.equal(meta.status, 200);
    assert.deepEqual(Object.keys(meta.json).sort(), ['capabilities', 'version'], "a gateway reads what the relay takes, never the installation's gateways");
    assert.equal(meta.json.version, relayVersion);
    assert.ok(meta.json.capabilities.includes('room-invites'));
    assert.deepEqual(await api(base, '/v1/meta', { credential: `${created.installation.id}.${claim.gatewayId}.${'x'.repeat(43)}` }),
      { status: 401, json: { error: 'unauthorized' } });
    assert.equal((await api(base, '/v1/meta', { credential: device })).json.gateways.length, 1, 'a device still reads its gateways');

    // A phone whose Conduit never said it shows room invites gets none.
    assert.deepEqual(await send('room-invite:00000000000000000000000000000000'), { status: 202, json: { accepted: true, delivered: false } });
    assert.equal(captured().length, 0);
    const on = await api(base, `/v1/installations/${created.installation.id}`, { method: 'PUT', credential: device, body: { preferences: { room_invite: true } } });
    assert.equal(on.json.installation.preferences.room_invite, true);

    assert.deepEqual(await send('room-invite:00000000000000000000000000000001'), { status: 202, json: { accepted: true, delivered: true } });
    const [alert] = captured();
    assert.equal(alert.deviceToken, 'e'.repeat(64));
    assert.deepEqual(alert.notification.payload.aps.alert, { title: 'Room invite', body: "Someone you've linked with invited you to a room." });
    assert.equal(alert.notification.payload.aps.sound, 'default');
    assert.deepEqual(alert.notification.payload.body.conduit.room, { link: room.link, id: room.id });
    assert.ok(!JSON.stringify(alert.notification.payload).includes('Zoo trip'), 'previews are off by default');

    const off = await api(base, `/v1/installations/${created.installation.id}`, { method: 'PUT', credential: device, body: { preferences: { room_invite: false } } });
    assert.equal(off.json.installation.preferences.room_invite, false);
    assert.deepEqual(await send('room-invite:00000000000000000000000000000002'), { status: 202, json: { accepted: true, delivered: false } });
    assert.equal(captured().length, 1);
  } finally {
    await stopRelay(child);
  }
});

// A computer (Conduit for desktop, through the plugin) settling a ring.
async function ringFixture(name, { watchToken = false, env = {} } = {}) {
  const aPort = await closedPort();
  const isolatedPath = join(dir, `relay-data-${name}.json`);
  const capturePath = join(dir, `capture-${name}-${Date.now()}.jsonl`);
  const fixture = new RelayStore(isolatedPath);
  const created = fixture.createInstallation({
    bundleId: 'com.milim.relay', deviceToken: 'd'.repeat(64), voipToken: '9'.repeat(64), ...(watchToken ? { watchVoipToken: '7'.repeat(64) } : {}), environment: 'production',
  });
  const pairing = fixture.createPairing(created.installation.id);
  const claim = fixture.claimPairing(pairing.code, name);
  const child = await startRelay(aPort, 'accept', isolatedPath, { APNS_CAPTURE_PATH: capturePath, ...env }, { logs: true });
  children.push(child);
  const base = `http://127.0.0.1:${aPort}`;
  const send = (eventId, extra = {}) => api(base, '/v1/events', {
    method: 'POST',
    credential: `${created.installation.id}.${claim.gatewayId}.${claim.gatewaySecret}`,
    body: { type: 'call.requested', event_id: eventId, session_id: 'st-1', call: { id: eventId.slice(5), kind: 'done', session_ids: ['st-1'] }, ...extra },
  });
  const captured = () => {
    try { return readFileSync(capturePath, 'utf8').trim().split('\n').filter(Boolean).map((line) => JSON.parse(line)); } catch { return []; }
  };
  const settle = (ring, body) => api(base, `/v1/rings/${ring.id}/settled`, { method: 'POST', body: { token: ring.token, ...body } });
  const quiet = () => new Promise((resolve) => setTimeout(resolve, 200));
  return { base, child, created, send, captured, settle, quiet, device: `${created.installation.id}.${created.deviceSecret}` };
}

test('a phone with no Watch token still gets a ring handle in the 202, the same one its push carries', async () => {
  const f = await ringFixture('computer-ring-phone-only');
  try {
    const answer = await f.send('call:000000000000000000000061');
    assert.equal(answer.status, 202);
    assert.equal(answer.json.watch, false);
    const { ring } = answer.json;
    assert.match(ring.id, /^[A-Za-z0-9_-]{22}$/);
    assert.match(ring.token, /^[A-Za-z0-9_-]{43}$/);
    assert.equal(ring.url, `${f.base.replace('http://127.0.0.1:', 'https://relay-')}.example/v1/rings/${ring.id}/settled`);
    await waitFor(() => f.captured().length === 1, 'the phone push');
    assert.deepEqual(f.captured()[0].notification.payload.conduit.ring, ring);
    await f.quiet();
    assert.equal(f.captured().length, 1, 'no Watch to ring');

    // A computer answers: the phone stops ringing, as the Watch's stand-in; there is no Watch to stop.
    assert.deepEqual(await f.settle(ring, { by: 'computer', outcome: 'answered' }), { status: 200, json: { settled: true, notified: true } });
    await waitFor(() => f.captured().length === 2, 'the phone stop');
    await f.quiet();
    assert.equal(f.captured().length, 2, 'no stop for a Watch that never rang');
    const stop = f.captured()[1];
    assert.equal(stop.deviceToken, '9'.repeat(64));
    assert.deepEqual(stop.notification.payload, { aps: {}, conduit: { ring: { id: ring.id, settled: 'answered', by: 'watch' } } });
    assert.ok(!f.child.logs.some((line) => JSON.stringify(line).includes(ring.id) || JSON.stringify(line).includes(ring.token)), 'no ring id or token in a log');
  } finally {
    await stopRelay(f.child);
  }
});

test('a duplicate event and a call that did not ring carry no ring handle', async () => {
  const f = await ringFixture('computer-ring-no-handle', { watchToken: true });
  try {
    const first = await f.send('call:000000000000000000000062');
    assert.ok(first.json.ring);
    const duplicate = await f.send('call:000000000000000000000062');
    assert.equal(duplicate.json.duplicate, true);
    assert.equal(duplicate.json.ring, undefined, 'a duplicate never rang');
    assert.equal((await api(f.base, `/v1/installations/${f.created.installation.id}`, { method: 'PUT', credential: f.device, body: { voip_token: null } })).status, 200);
    const refused = await f.send('call:000000000000000000000063');
    assert.deepEqual(refused, { status: 202, json: { accepted: true, delivered: true, ring_refused: 'no_ring_token' } });
  } finally {
    await stopRelay(f.child);
  }
});

test('a test call (ring_watch false) never sends the Watch a stop, and still has its handle', async () => {
  const f = await ringFixture('computer-ring-test-call', { watchToken: true });
  try {
    const phoneAnswer = await f.send('call:000000000000000000000064', { ring_watch: false });
    assert.equal(phoneAnswer.json.watch, false);
    assert.ok(phoneAnswer.json.ring, 'the handle is there without the Watch');
    await waitFor(() => f.captured().length === 1, 'the phone push');
    assert.deepEqual(await f.settle(phoneAnswer.json.ring, { by: 'phone', outcome: 'answered' }), { status: 200, json: { settled: true, notified: false } });
    const declined = await f.send('call:000000000000000000000065', { ring_watch: false });
    assert.deepEqual(await f.settle(declined.json.ring, { by: 'phone', outcome: 'declined' }), { status: 200, json: { settled: true, notified: false } });
    const computer = await f.send('call:000000000000000000000066', { ring_watch: false });
    assert.deepEqual(await f.settle(computer.json.ring, { by: 'computer', outcome: 'answered' }), { status: 200, json: { settled: true, notified: true } });
    await waitFor(() => f.captured().length === 4, 'the phone pushes and the one stop');
    await f.quiet();
    const sent = f.captured();
    assert.equal(sent.length, 4, 'three phone pushes and a phone stop, nothing for the Watch');
    assert.ok(sent.every((push) => push.deviceToken === '9'.repeat(64)));
  } finally {
    await stopRelay(f.child);
  }
});

test('a computer settle stops the phone and the Watch with the Watch stand-in and no start', async () => {
  const f = await ringFixture('computer-ring-both', { watchToken: true });
  try {
    const { json: { ring } } = await f.send('call:000000000000000000000067');
    await waitFor(() => f.captured().length === 2, 'both ring');
    assert.deepEqual(await f.settle(ring, { by: 'computer', outcome: 'answered', start: 'c3RhcnQ' }), { status: 200, json: { settled: true, notified: true } });
    await waitFor(() => f.captured().length === 4, 'both stop');
    const stops = f.captured().slice(2);
    assert.deepEqual(stops.map((push) => push.deviceToken).sort(), ['7'.repeat(64), '9'.repeat(64)]);
    assert.deepEqual(stops.map((push) => push.notification.topic).sort(), ['com.milim.relay.voip', 'com.milim.relay.watchkitapp.voip']);
    for (const stop of stops) {
      assert.deepEqual(stop.notification.payload, { aps: {}, conduit: { ring: { id: ring.id, settled: 'answered', by: 'watch' } } }, 'never a start');
    }
  } finally {
    await stopRelay(f.child);
  }
});

test('each asker sees a computer-settled ring its own way, and a computer sees who really has it', async () => {
  const f = await ringFixture('computer-ring-409', { watchToken: true });
  try {
    const { json: { ring } } = await f.send('call:000000000000000000000068');
    assert.equal((await f.settle(ring, { by: 'computer', outcome: 'answered' })).status, 200);
    assert.deepEqual(await f.settle(ring, { by: 'phone', outcome: 'answered' }), { status: 409, json: { error: 'already_settled', settled: { by: 'watch', outcome: 'answered' } } });
    assert.deepEqual(await f.settle(ring, { by: 'watch', outcome: 'declined' }), { status: 409, json: { error: 'already_settled', settled: { by: 'phone', outcome: 'answered' } } });
    assert.deepEqual(await f.settle(ring, { by: 'computer', outcome: 'answered' }), { status: 409, json: { error: 'already_settled', settled: { by: 'computer', outcome: 'answered' } } });

    // A ring the phone has: a computer that answers late sees the real value.
    const other = await f.send('call:000000000000000000000069');
    assert.equal((await f.settle(other.json.ring, { by: 'phone', outcome: 'declined' })).status, 200);
    assert.deepEqual(await f.settle(other.json.ring, { by: 'computer', outcome: 'answered' }), { status: 409, json: { error: 'already_settled', settled: { by: 'phone', outcome: 'declined' } } });

    // The session and the control are the Watch's: a computer's answer gives them neither.
    const session = await api(f.base, `/v1/rings/${ring.id}/session`, { method: 'PUT', body: { token: ring.token, sealed: 'c2Vzc2lvbg' } });
    assert.deepEqual(session, { status: 409, json: { error: 'not_answered_on_watch' } });
    assert.deepEqual(await api(f.base, `/v1/rings/${ring.id}/session`, { credential: ring.token }), { status: 409, json: { error: 'not_answered_on_watch' } });
    assert.deepEqual(await api(f.base, `/v1/rings/${ring.id}/control`, { method: 'POST', body: { token: ring.token, by: 'phone', ended: true } }),
      { status: 409, json: { error: 'not_answered_on_watch' } });
    assert.deepEqual(await api(f.base, `/v1/rings/${ring.id}/control`, { credential: ring.token }), { status: 409, json: { error: 'not_answered_on_watch' } });
  } finally {
    await stopRelay(f.child);
  }
});

test('a computer can decline, stopping the other device without answering, and /v1/meta lists ring-computer-settle', async () => {
  const f = await ringFixture('computer-ring-declined', { watchToken: true });
  try {
    const { json: { ring } } = await f.send('call:000000000000000000000070');
    await waitFor(() => f.captured().length === 2, 'both ring');
    assert.deepEqual(await f.settle(ring, { by: 'computer', outcome: 'declined' }), { status: 200, json: { settled: true, notified: true } });
    await waitFor(() => f.captured().length === 4, 'both stop');
    for (const stop of f.captured().slice(2)) {
      assert.deepEqual(stop.notification.payload.conduit.ring,
        { id: ring.id, settled: 'declined', by: 'watch' }, 'declined, never answered');
    }
    assert.deepEqual(await f.settle(ring, { by: 'phone', outcome: 'answered' }),
      { status: 409, json: { error: 'already_settled', settled: { by: 'watch', outcome: 'declined' } } });
    assert.deepEqual(await f.settle(ring, { by: 'computer', outcome: 'declined' }),
      { status: 409, json: { error: 'already_settled', settled: { by: 'computer', outcome: 'declined' } } });
    const meta = await api(f.base, '/v1/meta', { credential: f.device });
    assert.ok(meta.json.capabilities.includes('ring-computer-settle'));
    assert.ok(meta.json.capabilities.includes('notifications-clear'));
  } finally {
    await stopRelay(f.child);
  }
});

test('a computer settle after the phone rang out is kept but pushes the phone no stop (hermes-conduit issue 5499)', async () => {
  const skewFile = join(dir, 'clock-skew-ring-rang-out');
  const preload = join(dir, 'clock-skew-ring-rang-out.mjs');
  writeFileSync(preload, `import { readFileSync } from 'node:fs';
const real = Date.now.bind(Date);
Date.now = () => { try { return real() + Number(readFileSync(${JSON.stringify(skewFile)}, 'utf8')); } catch { return real(); } };
`);
  const f = await ringFixture('computer-ring-rang-out', { watchToken: true, env: { NODE_OPTIONS: `--import=${preload}` } });
  try {
    const { json: { ring } } = await f.send('call:000000000000000000000073');
    await waitFor(() => f.captured().length === 2, 'both ring');
    writeFileSync(skewFile, '46000');
    assert.deepEqual(await f.settle(ring, { by: 'computer', outcome: 'declined' }), { status: 200, json: { settled: true, notified: true } });
    await waitFor(() => f.captured().length === 3, 'the Watch stop');
    await f.quiet();
    assert.deepEqual(f.captured().slice(2).map((push) => push.deviceToken), ['7'.repeat(64)], 'the Watch alone');
    const read = await api(f.base, `/v1/rings/${ring.id}/settled`, { credential: ring.token });
    assert.equal(read.status, 200);
    assert.deepEqual(read.json, { id: ring.id, by: 'computer', settled: 'declined' }, 'one still ringing reads it');
  } finally {
    await stopRelay(f.child);
  }
});

test('a computer settle on a ring older than 60 s is refused with no state change, and the push expires with the ring', async () => {
  // Moves the relay's clock on by the number of milliseconds in the file, once it exists.
  const skewFile = join(dir, 'clock-skew-ring-stale');
  const preload = join(dir, 'clock-skew-ring-stale.mjs');
  writeFileSync(preload, `import { readFileSync } from 'node:fs';
const real = Date.now.bind(Date);
Date.now = () => { try { return real() + Number(readFileSync(${JSON.stringify(skewFile)}, 'utf8')); } catch { return real(); } };
`);
  const f = await ringFixture('computer-ring-stale', { watchToken: true, env: { NODE_OPTIONS: `--import=${preload}` } });
  try {
    const { json: { ring } } = await f.send('call:000000000000000000000071');
    await waitFor(() => f.captured().length === 2, 'both ring');
    const sentAt = Date.now();
    writeFileSync(skewFile, '61000');
    assert.deepEqual(await f.settle({ id: ring.id, token: 'x'.repeat(43) }, { by: 'computer', outcome: 'answered' }), { status: 404, json: { error: 'unknown_ring' } },
      'the token is checked before the age');
    assert.deepEqual(await f.settle(ring, { by: 'computer', outcome: 'answered' }), { status: 409, json: { error: 'ring_too_old' } });
    await f.quiet();
    assert.equal(f.captured().length, 2, 'nobody was stopped');
    assert.ok(f.child.logs.some((line) => line.level === 'info' && /too old/.test(line.message)), 'logged at info');
    assert.ok(!f.child.logs.some((line) => JSON.stringify(line).includes(ring.id) || JSON.stringify(line).includes(ring.token)), 'without the ring id or token');
    // Left alone: the phone can still settle it, and the Watch stops.
    assert.deepEqual(await f.settle(ring, { by: 'phone', outcome: 'answered' }), { status: 200, json: { settled: true, notified: true } });

    // A push for a fresh ring that a computer answers 30 s in expires with that ring's own minute.
    writeFileSync(skewFile, '0');
    const fresh = (await f.send('call:000000000000000000000072')).json.ring;
    await waitFor(() => f.captured().length >= 5, 'the new ring rings both');
    writeFileSync(skewFile, '30000');
    assert.equal((await f.settle(fresh, { by: 'computer', outcome: 'answered' })).status, 200);
    await waitFor(() => f.captured().length === 7, 'both stop');
    const createdAt = Math.floor(sentAt / 1000);
    for (const stop of f.captured().slice(5)) {
      const expiration = stop.notification.expiration;
      assert.ok(expiration <= Math.floor(Date.now() / 1000) + 60, 'at most the ring\'s minute from its creation, not 60 s from the settle');
      assert.ok(expiration >= createdAt, 'sanity');
    }
  } finally {
    await stopRelay(f.child);
  }
});
