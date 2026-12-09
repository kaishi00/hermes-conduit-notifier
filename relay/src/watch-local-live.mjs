import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';

// Watch-started Local Live calls (hermes-conduit, "Local Live without the
// iPhone"). The Watch dials its Hermes host through this relay on its own:
// one sealed call, one sealed answer, and the call's grant is in the answer.
//
// The device credential is long-lived (a day, refreshed by the iPhone)
// instead of per-call: the Watch must be able to ask without the iPhone
// present. The host registers the device with the relay under its gateway
// credential and keeps only the SHA-256 of the device key here; the call and
// its answer are sealed with the key itself, which the relay never sees.
// The relay is a rendezvous exactly as in watch-tools.mjs: it holds the
// Watch's request while the host's poller picks it up and posts the sealed
// answer back. Nothing here is persisted: a restart drops every device, and
// the Watch falls back to the iPhone path until the iPhone registers again.

export const WATCH_LOCAL_LIVE_CAPABILITY = 'watch-local-live-v1';

// How long a device call waits for its host. The host answers with one
// grant open (its own lookups are quick); a wait this long only means the
// host was too slow or unreachable, and the Watch goes on through the iPhone.
export const CALL_WAIT_MS = 15_000;
// The longest a host poll is held open when no call waits.
export const HOST_POLL_WAIT_MS = 25_000;
// A device whose host hasn't polled for this long has lost its host (a
// Hermes restart drops the plugin's devices): its calls fail at once.
export const HOST_GONE_MS = 40_000;
export const MIN_TTL_S = 600;
export const MAX_TTL_S = 7 * 24 * 3600;
// Calls one device may start (each is a whole call): the iPhone refreshes
// the device well before this runs out.
export const MAX_CALLS_PER_DEVICE = 200;
// Device calls of one installation waiting for an answer at once.
export const MAX_PENDING_PER_DEVICE = 1;
// The sealed call is an engine name and maybe a profile; the answer is the
// call's whole grant. Sizes as in watch-tools.mjs.
export const MAX_CALL_BYTES = 4 * 1024;
export const MAX_CALL_CT_CHARS = Math.ceil(((MAX_CALL_BYTES + 16) * 4) / 3);
export const MAX_RESULT_CT_CHARS = 24_000;

const DEVICE_ID_PATTERN = /^[A-Za-z0-9_-]{22}$/;
const NONCE_PATTERN = /^[A-Za-z0-9_-]{16}$/;
const DEVICE_KEY_PATTERN = /^[A-Za-z0-9_-]{43}$/;
const KEY_HASH_PATTERN = /^[0-9a-f]{64}$/;
// The Watch's device key: 32 random bytes, base64url without padding.
const DEVICE_KEY_BYTES = 32;
const CT_PATTERN = /^[A-Za-z0-9_-]+$/;
const ROUTE = /^\/v1\/watch-local-live\/devices(?:\/([A-Za-z0-9_-]{1,64})(?:\/(calls|results)(?:\/([A-Za-z0-9_-]{1,64}))?)?)?$/;

export class WatchLocalLiveDevices {
  constructor({
    maxDevices,
    maxPerGateway,
    callWaitMs = CALL_WAIT_MS,
    hostPollWaitMs = HOST_POLL_WAIT_MS,
    hostGoneMs = HOST_GONE_MS,
    now = Date.now,
  }) {
    this.maxDevices = maxDevices;
    this.maxPerGateway = maxPerGateway;
    this.callWaitMs = callWaitMs;
    this.hostPollWaitMs = hostPollWaitMs;
    this.hostGoneMs = hostGoneMs;
    this.now = now;
    this.devices = new Map();
  }

  get size() {
    return this.devices.size;
  }

  // The host registers one device: a Watch it means to answer. Re-registering
  // the same id replaces it (a refreshed device, or a lost track after a
  // host restart) without taking a new slot.
  create({ installationId, gatewayId, deviceId, keyHash, ttlS, maxCalls }) {
    this.sweep();
    const existing = this.devices.get(deviceId);
    if (existing) {
      // A refreshed device: same id, new key and expiry; its polls go on.
      this.close(existing, 'replaced', { keepWaiters: false });
    }
    const owned = [...this.devices.values()]
      .filter((device) => device.installationId === installationId && device.gatewayId === gatewayId);
    while (owned.length >= this.maxPerGateway) {
      const oldest = owned.shift();
      this.close(oldest, 'replaced', { keepWaiters: false });
    }
    if (this.devices.size >= this.maxDevices) throw httpError(503, 'watch_device_capacity');
    const now = this.now();
    const device = {
      id: deviceId,
      installationId,
      gatewayId,
      keyHash: Buffer.from(keyHash, 'hex'),
      createdAt: now,
      expiresAt: now + ttlS * 1000,
      maxCalls,
      calls: 0,
      seen: new Set(),
      queue: [],
      waiting: new Map(),
      hostWaiter: null,
      hostSeenAt: now,
    };
    this.devices.set(deviceId, device);
    return device;
  }

  live(id) {
    const device = this.devices.get(id);
    if (!device) return undefined;
    if (device.expiresAt <= this.now()) {
      this.close(device, 'expired', { keepWaiters: false });
      return undefined;
    }
    return device;
  }

  owned(id, installationId, gatewayId) {
    const device = this.live(id);
    return device && device.installationId === installationId && device.gatewayId === gatewayId ? device : undefined;
  }

  // The Watch's bearer is its device key, base64url; only its SHA-256 is
  // kept, taken over the raw 32 bytes as the plugin takes it.
  authorizedWatch(id, bearer) {
    if (!DEVICE_KEY_PATTERN.test(bearer ?? '')) return undefined;
    const device = this.live(id);
    if (!device) return undefined;
    const raw = Buffer.from(bearer, 'base64url');
    if (raw.length !== DEVICE_KEY_BYTES) return undefined;
    const presented = createHash('sha256').update(raw).digest();
    return timingSafeEqual(presented, device.keyHash) ? device : undefined;
  }

  close(device, reason, { keepWaiters = false } = {}) {
    if (!this.devices.delete(device.id)) return;
    if (!keepWaiters) {
      for (const entry of device.waiting.values()) {
        clearTimeout(entry.timer);
        sendJson(entry.response, 410, { error: 'device_closed', reason });
      }
      device.waiting.clear();
      device.queue = [];
      if (device.hostWaiter) {
        clearTimeout(device.hostWaiter.timer);
        sendJson(device.hostWaiter.response, 410, { error: 'device_closed', reason });
        device.hostWaiter = null;
      }
    }
  }

  // A revoked installation or gateway loses its devices at once: a device
  // key, or a call waiting when the revocation came, would otherwise
  // outlive the credential until the device expires.
  closeOwned(installationId, gatewayId, reason) {
    for (const device of [...this.devices.values()]) {
      if (device.installationId !== installationId) continue;
      if (gatewayId === undefined || device.gatewayId === gatewayId) this.close(device, reason, { keepWaiters: false });
    }
  }

  sweep() {
    const now = this.now();
    for (const device of [...this.devices.values()]) {
      if (device.expiresAt <= now) this.close(device, 'expired', { keepWaiters: false });
    }
  }

  // The host's long poll: answers at once with any waiting calls, otherwise
  // when one arrives or after `waitMs`.
  poll(device, response, waitMs) {
    device.hostSeenAt = this.now();
    if (device.hostWaiter) {
      const previous = device.hostWaiter;
      device.hostWaiter = null;
      clearTimeout(previous.timer);
      sendJson(previous.response, 200, { calls: [] });
    }
    if (device.queue.length) {
      sendJson(response, 200, { calls: device.queue.splice(0) });
      return;
    }
    const waiter = { response, timer: null };
    waiter.timer = setTimeout(() => {
      if (device.hostWaiter !== waiter) return;
      device.hostWaiter = null;
      device.hostSeenAt = this.now();
      sendJson(response, 200, { calls: [] });
    }, Math.min(waitMs, this.hostPollWaitMs));
    response.on('close', () => {
      clearTimeout(waiter.timer);
      if (device.hostWaiter === waiter) device.hostWaiter = null;
    });
    device.hostWaiter = waiter;
  }

  // A device call: queued for the host, answered when the host posts the
  // result, or 504 after callWaitMs.
  call(device, response, { rid, n, ct }) {
    if (device.seen.has(rid)) return sendJson(response, 409, { error: 'duplicate_call' });
    if (device.calls >= device.maxCalls) return sendJson(response, 429, { error: 'device_exhausted' });
    if (device.waiting.size >= MAX_PENDING_PER_DEVICE) return sendJson(response, 429, { error: 'too_many_calls' });
    if (!device.hostWaiter && this.now() - device.hostSeenAt > this.hostGoneMs) {
      return sendJson(response, 503, { error: 'host_offline' });
    }
    device.seen.add(rid);
    device.calls += 1;
    const entry = { response, timer: null };
    const drop = () => {
      if (device.waiting.get(rid) !== entry) return;
      device.waiting.delete(rid);
      device.queue = device.queue.filter((queued) => queued.rid !== rid);
    };
    entry.timer = setTimeout(() => {
      drop();
      sendJson(response, 504, { error: 'host_timeout' });
    }, this.callWaitMs);
    response.on('close', () => {
      clearTimeout(entry.timer);
      drop();
    });
    device.waiting.set(rid, entry);
    device.queue.push({ rid, n, ct });
    if (device.hostWaiter) {
      const waiter = device.hostWaiter;
      device.hostWaiter = null;
      clearTimeout(waiter.timer);
      device.hostSeenAt = this.now();
      sendJson(waiter.response, 200, { calls: device.queue.splice(0) });
    }
  }

  // The host's sealed answer to one call.
  result(device, rid, { n, ct }) {
    const entry = device.waiting.get(rid);
    if (!entry) return false;
    device.waiting.delete(rid);
    clearTimeout(entry.timer);
    sendJson(entry.response, 200, { n, ct });
    return true;
  }
}

// Routes under /v1/watch-local-live/. Returns false for any other path.
export function watchLocalLiveRoutes({
  devices,
  readJson,
  enforceRateLimit,
  enforceCallBudget,
  authenticateGateway,
  clientAddress,
  warn = () => {},
}) {
  return async function route(request, response, url) {
    const match = url.pathname.match(ROUTE);
    if (!match) return false;
    const [, id, kind, rid] = match;
    const client = clientAddress(request);

    if (!id && !kind && request.method === 'POST') {
      // The host registers a device for one Watch.
      const gateway = authenticateGateway(request);
      if (!gateway) return answered(response, 401, { error: 'unauthorized' });
      enforceRateLimit(`watch-device:${gateway.gatewayId}`, 12, 60_000);
      const body = await readJson(request);
      const ttlS = body.ttl_s;
      const maxCalls = body.max_calls;
      if (typeof body.device_id !== 'string' || !DEVICE_ID_PATTERN.test(body.device_id)
        || typeof body.device_key_sha256 !== 'string' || !KEY_HASH_PATTERN.test(body.device_key_sha256)
        || !Number.isSafeInteger(ttlS) || ttlS < MIN_TTL_S || ttlS > MAX_TTL_S
        || (maxCalls !== undefined && (!Number.isSafeInteger(maxCalls) || maxCalls < 1 || maxCalls > MAX_CALLS_PER_DEVICE))) {
        return answered(response, 400, { error: 'invalid_device' });
      }
      let device;
      try {
        device = devices.create({
          installationId: gateway.installationId,
          gatewayId: gateway.gatewayId,
          deviceId: body.device_id,
          keyHash: body.device_key_sha256,
          ttlS,
          maxCalls: maxCalls ?? MAX_CALLS_PER_DEVICE,
        });
      } catch (error) {
        if (error?.status !== 503 || error.message !== 'watch_device_capacity') throw error;
        warn('watch devices at capacity', { devices: devices.size });
        return answered(response, 503, { error: 'watch_device_capacity' });
      }
      return answered(response, 201, {
        device_id: device.id,
        expires_at: new Date(device.expiresAt).toISOString(),
        call_wait_ms: devices.callWaitMs,
      });
    }

    if (!id || !DEVICE_ID_PATTERN.test(id)) return answered(response, 404, { error: 'not_found' });

    if (kind === 'calls' && !rid && request.method === 'POST') {
      // A device call. Authenticated and rate-limited before the body is
      // read: this route is public.
      enforceRateLimit(`watch-device-call-ip:${client}`, 60, 60_000);
      const device = devices.authorizedWatch(id, bearerToken(request));
      if (!device) return answered(response, 401, { error: 'unauthorized' });
      enforceRateLimit(`watch-device-call:${device.id}`, 20, 60_000);
      enforceCallBudget();
      const body = await readJson(request);
      const sealed = validSealed(body, MAX_CALL_CT_CHARS);
      if (!sealed || typeof body.rid !== 'string' || !DEVICE_ID_PATTERN.test(body.rid)) {
        return answered(response, 400, { error: 'invalid_call' });
      }
      if (!devices.live(id)) return answered(response, 410, { error: 'device_closed' });
      devices.call(device, response, { rid: body.rid, ...sealed });
      return true;
    }

    if (kind === 'calls' && !rid && request.method === 'GET') {
      const gateway = authenticateGateway(request);
      if (!gateway) return answered(response, 401, { error: 'unauthorized' });
      const device = devices.owned(id, gateway.installationId, gateway.gatewayId);
      if (!device) return answered(response, 410, { error: 'device_closed' });
      enforceRateLimit(`watch-device-poll:${device.id}`, 240, 60_000);
      const raw = url.searchParams.get('wait_ms');
      const requested = raw === null || raw.trim() === '' ? NaN : Number(raw);
      devices.poll(device, response, Number.isFinite(requested) && requested >= 0 ? requested : devices.hostPollWaitMs);
      return true;
    }

    if (kind === 'results' && rid && request.method === 'POST') {
      const gateway = authenticateGateway(request);
      if (!gateway) return answered(response, 401, { error: 'unauthorized' });
      const device = devices.owned(id, gateway.installationId, gateway.gatewayId);
      if (!device) return answered(response, 410, { error: 'device_closed' });
      enforceRateLimit(`watch-device-result:${device.id}`, 60, 60_000);
      const body = await readJson(request);
      const sealed = validSealed(body, MAX_RESULT_CT_CHARS);
      if (!sealed || !DEVICE_ID_PATTERN.test(rid)) return answered(response, 400, { error: 'invalid_result' });
      if (!devices.result(device, rid, sealed)) return answered(response, 404, { error: 'unknown_call' });
      return answered(response, 200, { status: 'delivered' });
    }

    if (!kind && request.method === 'DELETE') {
      // Either end can retire the device: the host when it re-registers or
      // the user turns the feature off, the Watch when its call ends. Every
      // DELETE gets the same 204, so a wrong key reads as gone.
      const gateway = authenticateGateway(request);
      let device;
      if (gateway) {
        device = devices.owned(id, gateway.installationId, gateway.gatewayId);
      } else {
        enforceRateLimit(`watch-device-call-ip:${client}`, 60, 60_000);
        device = devices.authorizedWatch(id, bearerToken(request));
      }
      if (device) devices.close(device, gateway ? 'host' : 'watch', { keepWaiters: false });
      response.writeHead(204).end();
      return true;
    }

    return answered(response, 404, { error: 'not_found' });
  };
}

function answered(response, status, body) {
  sendJson(response, status, body);
  return true;
}

function bearerToken(request) {
  const match = String(request.headers.authorization ?? '').match(/^Bearer\s+(\S+)$/i);
  return match ? match[1] : undefined;
}

function validSealed(body, maxCtChars) {
  const { n, ct } = body ?? {};
  if (typeof n !== 'string' || !NONCE_PATTERN.test(n)) return undefined;
  if (typeof ct !== 'string' || ct.length < 22 || ct.length > maxCtChars || !CT_PATTERN.test(ct)) return undefined;
  return { n, ct };
}

function sendJson(response, status, body) {
  if (response.headersSent || response.writableEnded || response.destroyed) return;
  const encoded = JSON.stringify(body);
  response.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'content-length': Buffer.byteLength(encoded), 'cache-control': 'no-store', 'x-content-type-options': 'nosniff' });
  response.end(encoded);
}

function httpError(status, code) {
  const error = new Error(code);
  error.status = status;
  return error;
}
