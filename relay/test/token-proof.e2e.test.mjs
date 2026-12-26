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

// Registration proof (#142, #146) through a real relay process: a phone
// registers, or moves to a new device token, only with the nonce the relay
// pushed to that token, and can't take another phone's PushKit token.

const dir = mkdtempSync(join(tmpdir(), 'conduit-relay-proof-'));
const dataPath = join(dir, 'relay-data.json');
const capturePath = join(dir, 'apns-capture.jsonl');
const keyPath = join(dir, 'key.pem');
const { privateKey } = generateKeyPairSync('ec', { namedCurve: 'P-256' });
writeFileSync(keyPath, privateKey.export({ type: 'sec1', format: 'pem' }));

const VICTIM_TOKEN = '1'.repeat(64);
const VICTIM_VOIP = '2'.repeat(64);
let child;
let base;
let victim;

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

// Each request comes from its own address, so only the per-token limits
// meet across tests.
let address = 0;

async function api(path, { method = 'GET', body, credential, headers = {}, ip } = {}) {
  address += 1;
  const response = await fetch(`${base}${path}`, {
    method,
    headers: {
      'x-forwarded-for': ip ?? `10.0.${address >> 8}.${address & 255}`,
      ...(body !== undefined ? { 'content-type': 'application/json' } : {}),
      ...(credential ? { authorization: `Bearer ${credential}` } : {}),
      ...headers,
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

const registration = (deviceToken, extra = {}) => ({ bundle_id: 'com.milim.relay', environment: 'production', device_token: deviceToken, ...extra });

// Asks for a challenge and returns the nonce pushed to the token.
async function challenge(deviceToken) {
  const before = captured().length;
  const asked = await api('/v1/token-challenges', { method: 'POST', body: registration(deviceToken) });
  assert.equal(asked.status, 202);
  const pushes = captured().slice(before);
  assert.equal(pushes.length, 1);
  assert.equal(pushes[0].deviceToken, deviceToken);
  return pushes[0].notification.payload.conduit_token_challenge;
}

async function registerProven(deviceToken, extra = {}) {
  const proof = await challenge(deviceToken);
  return api('/v1/installations', { method: 'POST', body: registration(deviceToken, { token_proof: proof, ...extra }) });
}

before(async () => {
  // A phone registered before token proof, with a PushKit token.
  const fixture = new RelayStore(dataPath);
  const created = fixture.createInstallation({ bundleId: 'com.milim.relay', deviceToken: VICTIM_TOKEN, voipToken: VICTIM_VOIP, environment: 'production' });
  victim = { id: created.installation.id, credential: `${created.installation.id}.${created.deviceSecret}` };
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
      APNS_MODE: 'accept',
      APNS_CAPTURE_PATH: capturePath,
      RELAY_TOKEN_PROOF: '',
      RELAY_TEST_SEAMS: '1',
      TRUST_PROXY: '1',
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

test('the relay says it checks token proof', async () => {
  const meta = await api('/v1/meta', { credential: victim.credential });
  assert.equal(meta.status, 200);
  assert.ok(meta.json.capabilities.includes('token-proof'));
});

test('registering without a proof is refused by default, so a leaked token gains nothing', async () => {
  const leaked = await api('/v1/installations', { method: 'POST', body: registration(VICTIM_TOKEN) });
  assert.equal(leaked.status, 403);
  assert.equal(leaked.json.error, 'token_proof_required');
});

test('the challenge is a silent push carrying a one-time nonce', async () => {
  const token = '3'.repeat(64);
  const before = captured().length;
  await challenge(token);
  const push = captured()[before].notification;
  assert.equal(push.pushType, 'background');
  assert.equal(push.priority, 5);
  assert.equal(push.topic, 'com.milim.relay');
  assert.deepEqual(Object.keys(push.payload).sort(), ['aps', 'conduit_token_challenge']);
  assert.deepEqual(push.payload.aps, { 'content-available': 1 });

  const wrong = await api('/v1/installations', { method: 'POST', body: registration(token, { token_proof: 'A'.repeat(43) }) });
  assert.equal(wrong.status, 403);
  assert.equal(wrong.json.error, 'token_proof_invalid');
});

test('a proven phone registers once per nonce', async () => {
  const token = '4'.repeat(64);
  const proof = await challenge(token);
  const registered = await api('/v1/installations', { method: 'POST', body: registration(token, { token_proof: proof }) });
  assert.equal(registered.status, 201);
  assert.ok(registered.json.credential);
  const replayed = await api('/v1/installations', { method: 'POST', body: registration(token, { token_proof: proof }) });
  assert.equal(replayed.status, 403);
  assert.equal(replayed.json.error, 'token_proof_invalid');
});

test('a nonce proves only the token it was pushed to', async () => {
  const proof = await challenge('5'.repeat(64));
  const elsewhere = await api('/v1/installations', { method: 'POST', body: registration(VICTIM_TOKEN, { token_proof: proof }) });
  assert.equal(elsewhere.status, 403);
  assert.equal(elsewhere.json.error, 'token_proof_invalid');
});

test('an installation moves to a new device token only with its proof; keeping its token needs none', async () => {
  const own = '6'.repeat(64);
  const registered = await registerProven(own);
  const credential = registered.json.credential;
  const id = registered.json.installation.id;

  const same = await api(`/v1/installations/${id}`, { method: 'PUT', credential, body: { device_token: own, preferences: { show_previews: true } } });
  assert.equal(same.status, 200);

  const hijack = await api(`/v1/installations/${id}`, { method: 'PUT', credential, body: { device_token: VICTIM_TOKEN } });
  assert.equal(hijack.status, 403);
  assert.equal(hijack.json.error, 'token_proof_required');

  const next = '7'.repeat(64);
  const proof = await challenge(next);
  const moved = await api(`/v1/installations/${id}`, { method: 'PUT', credential, body: { device_token: next, token_proof: proof } });
  assert.equal(moved.status, 200);
});

test('installations from before token proof keep working', async () => {
  const update = await api(`/v1/installations/${victim.id}`, { method: 'PUT', credential: victim.credential, body: { device_token: VICTIM_TOKEN, preferences: { show_previews: false } } });
  assert.equal(update.status, 200);
  assert.equal(update.json.installation.voip, true);
});

test("another phone's PushKit token is left out, on registering and on updating", async () => {
  const registered = await registerProven('8'.repeat(64), { voip_token: VICTIM_VOIP });
  assert.equal(registered.status, 201);
  assert.equal(registered.json.installation.voip, false);

  const { id } = registered.json.installation;
  const update = await api(`/v1/installations/${id}`, { method: 'PUT', credential: registered.json.credential, body: { voip_token: VICTIM_VOIP } });
  assert.equal(update.status, 200);
  assert.equal(update.json.installation.voip, false);

  // An update naming it keeps the PushKit token the phone already had.
  const own = await registerProven('d'.repeat(64), { voip_token: 'e'.repeat(64) });
  const kept = await api(`/v1/installations/${own.json.installation.id}`, { method: 'PUT', credential: own.json.credential, body: { voip_token: VICTIM_VOIP } });
  assert.equal(kept.json.installation.voip, true);

  // The phone that holds it still rings.
  const victimMeta = await api(`/v1/installations/${victim.id}`, { method: 'PUT', credential: victim.credential, body: {} });
  assert.equal(victimMeta.json.installation.voip, true);
});

test('a proven registration retires the same phone\'s earlier installation and takes back its PushKit token', async () => {
  const token = '9'.repeat(64);
  const voip = 'a'.repeat(64);
  const first = await registerProven(token, { voip_token: voip });
  assert.equal(first.json.installation.voip, true);

  // The app lost its credential (say, a restore) and registers again.
  const second = await registerProven(token, { voip_token: voip });
  assert.equal(second.status, 201);
  assert.equal(second.json.installation.voip, true);

  const stale = await api('/v1/meta', { credential: first.json.credential });
  assert.equal(stale.status, 401);
});

test('challenges for one token are rate limited', async () => {
  const token = 'b'.repeat(64);
  for (let index = 0; index < 5; index += 1) {
    assert.equal((await api('/v1/token-challenges', { method: 'POST', body: registration(token) })).status, 202);
  }
  const flooded = await api('/v1/token-challenges', { method: 'POST', body: registration(token) });
  assert.equal(flooded.status, 429);
});

test('challenges check the app and token shape before pushing', async () => {
  const before = captured().length;
  assert.equal((await api('/v1/token-challenges', { method: 'POST', body: { ...registration('c'.repeat(64)), bundle_id: 'com.example.other' } })).status, 400);
  assert.equal((await api('/v1/token-challenges', { method: 'POST', body: registration('not-a-token') })).status, 400);
  assert.equal(captured().length, before);
});

test("moving to a proven token takes back the PushKit token the phone's stale installation held", async () => {
  // The phone registered once with token T and PushKit token V, then (say,
  // after a restore) registered again with another token, and now moves
  // that installation back to T.
  const token = 'f'.repeat(64);
  const voip = '0'.repeat(63) + '1';
  const stale = await registerProven(token, { voip_token: voip });
  assert.equal(stale.json.installation.voip, true);
  const current = await registerProven('0'.repeat(63) + '2');
  const proof = await challenge(token);
  const moved = await api(`/v1/installations/${current.json.installation.id}`, {
    method: 'PUT', credential: current.json.credential, body: { device_token: token, token_proof: proof, voip_token: voip },
  });
  assert.equal(moved.status, 200);
  assert.equal(moved.json.installation.voip, true);
  assert.equal((await api('/v1/meta', { credential: stale.json.credential })).status, 401, 'the stale one is retired');
});

test('a move with a malformed PushKit token is refused without spending its proof', async () => {
  const registered = await registerProven('c'.repeat(63) + 'd');
  const { id } = registered.json.installation;
  const next = 'c'.repeat(63) + 'e';
  const proof = await challenge(next);
  const bad = await api(`/v1/installations/${id}`, { method: 'PUT', credential: registered.json.credential, body: { device_token: next, token_proof: proof, voip_token: 'nope' } });
  assert.equal(bad.status, 400);
  const moved = await api(`/v1/installations/${id}`, { method: 'PUT', credential: registered.json.credential, body: { device_token: next, token_proof: proof } });
  assert.equal(moved.status, 200);
});

// A Watch moves to a new iPhone with its PushKit token. The old phone's
// installation still holds it, so the new one can't just take it (#146);
// it follows the pairing that the host moves to the new phone.
async function pair(installation) {
  const minted = await api(`/v1/installations/${installation.id}/pairings`, { method: 'POST', credential: installation.credential, body: {} });
  assert.equal(minted.status, 201);
  const claimed = await api('/v1/pairings/claim', { method: 'POST', body: { pairing_code: minted.json.pairing_code, gateway_name: 'Hermes' } });
  assert.equal(claimed.status, 200);
  return claimed.json.credential;
}

async function phone(deviceToken, extra) {
  const registered = await registerProven(deviceToken, extra);
  assert.equal(registered.status, 201);
  return { id: registered.json.installation.id, credential: registered.json.credential, installation: registered.json.installation };
}

const current = async (installation) => (await api(`/v1/installations/${installation.id}`, { method: 'PUT', credential: installation.credential, body: {} })).json.installation;
const revoke = (gateway, query = '') => api(`/v1/gateways/current${query}`, { method: 'DELETE', credential: gateway });

test("a re-pair moves the Watch's ring from the old phone to the new one that asked for it", async () => {
  const watch = '5a'.repeat(32);
  const old = await phone('5b'.repeat(32), { watch_voip_token: watch });
  assert.equal(old.installation.watch_voip, true);
  const gateway = await pair(old);
  await pair(old); // another profile still paired with the old phone

  const moved = await phone('5c'.repeat(32), { watch_voip_token: watch });
  assert.equal(moved.installation.watch_voip, false, 'still the old phone\'s');
  assert.equal(moved.installation.watch_voip_elsewhere, true);
  await pair(moved);

  assert.equal((await revoke(gateway, `?replaced_by=${moved.id}`)).status, 204);
  const now = await current(moved);
  assert.equal(now.watch_voip, true);
  assert.equal(now.watch_voip_elsewhere, undefined);
  assert.equal((await current(old)).watch_voip, false);
});

test('a re-pair to a phone that never asked for the Watch leaves it where it is', async () => {
  const watch = '6a'.repeat(32);
  const old = await phone('6b'.repeat(32), { watch_voip_token: watch });
  const gateway = await pair(old);
  await pair(old);
  const other = await phone('6c'.repeat(32));
  await pair(other);
  assert.equal((await revoke(gateway, `?replaced_by=${other.id}`)).status, 204);
  assert.equal((await current(other)).watch_voip, false);
  assert.equal((await current(old)).watch_voip, true, 'the old phone has another pairing and keeps its Watch');
});

test("an old phone the pairing moved away from lets the Watch go, and the phone that wants it takes it next", async () => {
  const watch = '7a'.repeat(32);
  const old = await phone('7b'.repeat(32), { watch_voip_token: watch });
  const gateway = await pair(old);
  // The new phone hadn't heard from the Watch yet when it was paired.
  const moved = await phone('7c'.repeat(32));
  await pair(moved);
  assert.equal((await revoke(gateway, `?replaced_by=${moved.id}`)).status, 204);
  assert.equal((await current(old)).watch_voip, false);
  assert.equal((await current(moved)).watch_voip, false, 'it never asked');
  const update = await api(`/v1/installations/${moved.id}`, { method: 'PUT', credential: moved.credential, body: { watch_voip_token: watch } });
  assert.equal(update.json.installation.watch_voip, true);
});

test('unpairing keeps the Watch, so pairing the same phone again rings it', async () => {
  const watch = '8a'.repeat(32);
  const own = await phone('8b'.repeat(32), { watch_voip_token: watch });
  const gateway = await pair(own);
  assert.equal((await revoke(gateway)).status, 204);
  await pair(own);
  assert.equal((await current(own)).watch_voip, true);
});

test('a phone drops one of its own pairings: the host is refused, the others still push, the Watch stays', async () => {
  const own = await phone('9b'.repeat(32), { watch_voip_token: '9a'.repeat(32) });
  const removed = await pair(own);
  const kept = await pair(own);
  const gatewayId = removed.split('.')[1];
  const other = await phone('9c'.repeat(32));
  const drop = (installation, id = gatewayId) => api(`/v1/installations/${installation.id}/gateways/${id}`, { method: 'DELETE', credential: installation.credential });

  // Only the phone that holds the pairing can drop it.
  assert.equal((await drop(other)).status, 204, 'another phone drops nothing of its own');
  assert.equal((await api(`/v1/installations/${own.id}/gateways/${gatewayId}`, { method: 'DELETE', credential: other.credential })).status, 401);
  assert.equal((await api('/v1/meta', { credential: removed })).status, 200, 'still paired');

  assert.equal((await drop(own)).status, 204);
  assert.equal((await api('/v1/meta', { credential: removed })).status, 401, 'the host is refused from now on');
  assert.equal((await api('/v1/meta', { credential: kept })).status, 200, 'its other pairing still works');
  const meta = await api('/v1/meta', { credential: own.credential });
  assert.ok(meta.json.capabilities.includes('device-gateway-removal'));
  assert.deepEqual(meta.json.gateways.map((gateway) => gateway.id), [kept.split('.')[1]]);
  assert.equal((await drop(own)).status, 204, 'a retry after a lost answer is done too');
  assert.equal((await current(own)).watch_voip, true, 'the Watch still rings, as after an unpair');
});

test('bogus-proof registrations and token moves do not exhaust global budgets, per-network challenges are capped, and public bucket floods cannot fail-closed authenticated traffic', async () => {
  const isolatedDir = mkdtempSync(join(tmpdir(), 'conduit-relay-dos-'));
  const isolatedData = join(isolatedDir, 'relay-data.json');
  const isolatedCapture = join(isolatedDir, 'apns-capture.jsonl');
  const port = await freePort();
  const isolatedBase = `http://127.0.0.1:${port}`;
  const seeded = new RelayStore(isolatedData);
  const seededInst = seeded.createInstallation({ bundleId: 'com.milim.relay', deviceToken: '11'.repeat(32), environment: 'production' });
  const seededDevice = `${seededInst.installation.id}.${seededInst.deviceSecret}`;
  const seededClaim = seeded.claimPairing(seeded.createPairing(seededInst.installation.id).code, 'dos-host');
  const seededGateway = `${seededInst.installation.id}.${seededClaim.gatewayId}.${seededClaim.gatewaySecret}`;

  const isolatedChild = spawn(process.execPath, ['src/server.mjs'], {
    cwd: fileURLToPath(new URL('..', import.meta.url)),
    env: {
      ...process.env,
      HOST: '127.0.0.1',
      PORT: String(port),
      PUBLIC_URL: `https://relay-dos-${port}.example`,
      DATA_PATH: isolatedData,
      APNS_KEY_PATH: keyPath,
      APNS_KEY_ID: 'AAAAAAAAAA',
      APNS_TEAM_ID: 'BBBBBBBBBB',
      APNS_TOPIC: 'com.milim.relay',
      APNS_MODE: 'accept',
      APNS_CAPTURE_PATH: isolatedCapture,
      RELAY_TOKEN_PROOF: 'required',
      RELAY_REGISTRATIONS_PER_MINUTE: '2',
      RELAY_DEVICE_CHANGES_PER_MINUTE: '2',
      RELAY_TEST_TOKEN_CHALLENGES_PER_NETWORK: '3',
      RELAY_TEST_MAX_PUBLIC_LIMIT_BUCKETS: '30',
      RELAY_TEST_SEAMS: '1',
      TRUST_PROXY: '1',
    },
    stdio: 'ignore',
  });
  const call = async (path, { method = 'GET', body, credential, ip } = {}) => {
    const response = await fetch(`${isolatedBase}${path}`, {
      method,
      headers: {
        'x-forwarded-for': ip,
        ...(body !== undefined ? { 'content-type': 'application/json' } : {}),
        ...(credential ? { authorization: `Bearer ${credential}` } : {}),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    return { status: response.status, json: await response.json().catch(() => null) };
  };
  try {
    const deadline = Date.now() + 10_000;
    for (;;) {
      try {
        if ((await fetch(`${isolatedBase}/healthz`)).ok) break;
      } catch {}
      if (Date.now() > deadline) throw new Error('isolated relay did not start');
      await new Promise((resolve) => setTimeout(resolve, 50));
    }

    // 1. Bogus-proof POST /v1/installations must NOT exhaust global registration budget (2/min).
    for (let i = 1; i <= 5; i += 1) {
      const bogus = await call('/v1/installations', {
        method: 'POST',
        ip: `192.0.2.${i}`,
        body: registration(`${i.toString(16).padStart(2, '0').repeat(32)}`, { token_proof: 'A'.repeat(43) }),
      });
      assert.equal(bogus.status, 403);
      assert.equal(bogus.json.error, 'token_proof_invalid');
    }
    // Two legitimate proven registrations spend the 2/min registration budget; a third
    // proven registration hits 429 WITHOUT burning its one-time proof nonce.
    const proveAndGetNonce = async (tok, ip) => {
      const asked = await call('/v1/token-challenges', { method: 'POST', ip, body: registration(tok) });
      assert.equal(asked.status, 202);
      const lines = readFileSync(isolatedCapture, 'utf8').split('\n').filter(Boolean).map((line) => JSON.parse(line));
      return lines.at(-1).notification.payload.conduit_token_challenge;
    };
    const realToken1 = '42'.repeat(32);
    const nonce1 = await proveAndGetNonce(realToken1, '198.51.100.1');
    assert.equal((await call('/v1/installations', {
      method: 'POST', ip: '198.51.100.1', body: registration(realToken1, { token_proof: nonce1 }),
    })).status, 201, 'bogus proofs did not exhaust global registration budget');

    const realToken2 = '43'.repeat(32);
    const nonce2 = await proveAndGetNonce(realToken2, '198.51.100.2');
    assert.equal((await call('/v1/installations', {
      method: 'POST', ip: '198.51.100.2', body: registration(realToken2, { token_proof: nonce2 }),
    })).status, 201);

    const realToken3 = '44'.repeat(32);
    const nonce3 = await proveAndGetNonce(realToken3, '198.51.100.3');
    const rateLimited1 = await call('/v1/installations', {
      method: 'POST', ip: '198.51.100.3', body: registration(realToken3, { token_proof: nonce3 }),
    });
    assert.equal(rateLimited1.status, 429);
    // Repeating with the same nonce STILL returns 429 (not 403 token_proof_invalid), proving the nonce was not consumed.
    const rateLimited2 = await call('/v1/installations', {
      method: 'POST', ip: '198.51.100.3', body: registration(realToken3, { token_proof: nonce3 }),
    });
    assert.equal(rateLimited2.status, 429, 'transient 429 must not consume a valid token proof');

    // 2. Bogus-proof PUT /v1/installations/:id moving device_token must NOT exhaust device-change budget (2/min).
    for (let i = 1; i <= 4; i += 1) {
      const bogusMove = await call(`/v1/installations/${seededInst.installation.id}`, {
        method: 'PUT',
        ip: '198.51.100.4',
        credential: seededDevice,
        body: { device_token: `${(0x80 + i).toString(16).repeat(32)}`, token_proof: 'B'.repeat(43) },
      });
      assert.equal(bogusMove.status, 403);
    }
    const legitUpdate = await call(`/v1/installations/${seededInst.installation.id}`, {
      method: 'PUT',
      ip: '198.51.100.4',
      credential: seededDevice,
      body: { preferences: { show_previews: true } },
    });
    assert.equal(legitUpdate.status, 200, 'bogus moves did not exhaust global device-change budget');
    // A proven move that meets a spent device-change budget keeps its proof: the
    // same nonce is answered 429 again, never 403 token_proof_invalid.
    let moveStatus = 200;
    let movedTo;
    let moveNonce;
    for (let i = 1; i <= 4 && moveStatus === 200; i += 1) {
      movedTo = `${(0x60 + i).toString(16).repeat(32)}`;
      moveNonce = await proveAndGetNonce(movedTo, `198.18.${i}.1`);
      moveStatus = (await call(`/v1/installations/${seededInst.installation.id}`, {
        method: 'PUT', ip: '198.51.100.4', credential: seededDevice,
        body: { device_token: movedTo, token_proof: moveNonce },
      })).status;
    }
    assert.equal(moveStatus, 429, 'proven moves reach the device-change budget');
    const movedAgain = await call(`/v1/installations/${seededInst.installation.id}`, {
      method: 'PUT', ip: '198.51.100.4', credential: seededDevice,
      body: { device_token: movedTo, token_proof: moveNonce },
    });
    assert.equal(movedAgain.status, 429, 'a 429 must not consume a move\'s token proof');

    // 3. Per-network (/24 IPv4 and /48 IPv6) rate limiting on POST /v1/token-challenges (capped at 3/min).
    for (let i = 1; i <= 3; i += 1) {
      const res = await call('/v1/token-challenges', {
        method: 'POST', ip: `203.0.113.${i}`, body: registration(`${(0xa0 + i).toString(16).repeat(32)}`),
      });
      assert.equal(res.status, 202);
    }
    const ipv4Blocked = await call('/v1/token-challenges', {
      method: 'POST', ip: '203.0.113.99', body: registration('aa'.repeat(32)),
    });
    assert.equal(ipv4Blocked.status, 429, 'same IPv4 /24 is rate limited across distinct hosts');

    for (let i = 1; i <= 3; i += 1) {
      const res = await call('/v1/token-challenges', {
        method: 'POST', ip: `2001:db8:cafe:${i}::1`, body: registration(`${(0xb0 + i).toString(16).repeat(32)}`),
      });
      assert.equal(res.status, 202);
    }
    const ipv6Blocked = await call('/v1/token-challenges', {
      method: 'POST', ip: '2001:db8:cafe:ffff::9', body: registration('bb'.repeat(32)),
    });
    assert.equal(ipv6Blocked.status, 429, 'same IPv6 /48 is rate limited across distinct subnets');

    // 4. Unauthenticated IP flood saturating publicLimits (cap 30) must NOT fail-closed authenticated traffic,
    // AND must NOT bypass isolated security-critical limiters (token-challenge-net).
    for (let i = 1; i <= 45; i += 1) {
      await call('/v1/installations', {
        method: 'POST', ip: `10.${i}.0.1`, body: registration('cc'.repeat(32)),
      });
    }
    const event = await call('/v1/events', {
      method: 'POST',
      ip: '10.99.0.1',
      credential: seededGateway,
      body: { event_id: 'evt:after-public-bucket-flood', type: 'plugin.hello' },
    });
    assert.equal(event.status, 202, 'authenticated event succeeds even when publicLimits map is full');
    const meta = await call('/v1/meta', {
      method: 'GET',
      ip: '10.99.0.2',
      credential: seededDevice,
    });
    assert.equal(meta.status, 200, 'authenticated meta from a fresh IP succeeds when publicLimits map is full');
    // Isolated tokenChallengeNetLimits still enforces per-network cap on a brand-new /24 even after publicLimits is saturated.
    for (let i = 1; i <= 3; i += 1) {
      assert.equal((await call('/v1/token-challenges', {
        method: 'POST', ip: `198.18.0.${i}`, body: registration(`${(0xd0 + i).toString(16).repeat(32)}`),
      })).status, 202);
    }
    assert.equal((await call('/v1/token-challenges', {
      method: 'POST', ip: '198.18.0.99', body: registration('dd'.repeat(32)),
    })).status, 429, 'isolated per-network limiter still enforces after publicLimits saturation');
  } finally {
    if (isolatedChild.exitCode === null) {
      isolatedChild.kill('SIGTERM');
      await new Promise((resolve) => isolatedChild.once('exit', resolve));
    }
    rmSync(isolatedDir, { recursive: true, force: true });
  }
});
