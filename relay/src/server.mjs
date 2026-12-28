import { createHash } from 'node:crypto';
import { createServer } from 'node:http';
import { appendFileSync, chmodSync, mkdirSync, readFileSync, realpathSync, unlinkSync, writeFileSync } from 'node:fs';
import { dirname } from 'node:path';
import { isIP } from 'node:net';
import { pathToFileURL } from 'node:url';
import { ApnsClient } from './apns.mjs';
import { CRASH_REPORTS_CAPABILITY, crashReportRoutes, crashReportsFromEnv } from './crash-reports.mjs';
import { SWEEP_INTERVAL_MS } from './event-ledger.mjs';
import { limitsFromEnv } from './limits.mjs';
import { LIVE_ACTIVITIES_CAPABILITY, LIVE_ACTIVITY_STARTS_CAPABILITY, LiveActivities, validateRegistration, validateReport, validateStartToken, validateToken } from './live-activities.mjs';
import { MAPS_TOKEN_ROUTE, MAPS_TOKENS_CAPABILITY, mapsTokensFromEnv } from './maps-tokens.mjs';
import { RING_CONTROL_ROUTE, RING_CONTROL_WAIT_MAX_MS, RING_PHONE_RINGS_MS, RING_ROUTE, RING_SESSION_MAX_CHARS, RING_SESSION_ROUTE, RING_SESSION_WAIT_MAX_MS, Rings, ringBearer, validControl, validSessionStore, validSettle } from './rings.mjs';
import { normalizeDashboardId, NOTIFICATION_SOUNDS, preferenceDefault, RelayStore, sanitizeBatchQuestions } from './store.mjs';
import { TOKEN_PROOF_CAPABILITY, TokenChallenges, tokenChallengePush, tokenProofModeFromEnv } from './token-proof.mjs';
import { CLOSE_GRANT_CLOSED, WATCH_AUDIO_CAPABILITY, WatchAudioBridges, watchAudioUpgrade } from './watch-audio.mjs';
import { WATCH_TOOLS_CAPABILITY, WatchToolGrants, watchToolRoutes } from './watch-tools.mjs';

// Self-reported relay version/capabilities, surfaced via GET /v1/meta so the
// app can show compatibility state (keep the version in sync with package.json).
const RELAY_CAPABILITIES = ['decisions', 'decision-cards', 'meta', 'e2e-v1', WATCH_TOOLS_CAPABILITY, WATCH_AUDIO_CAPABILITY, 'calls', 'voip-calls', 'watch-calls', 'ring-sessions', 'ring-controls', 'location-push', 'phone-changes', MAPS_TOKENS_CAPABILITY, LIVE_ACTIVITIES_CAPABILITY, LIVE_ACTIVITY_STARTS_CAPABILITY, TOKEN_PROOF_CAPABILITY, 'clarify-skip', 'push-levels', 'room-invites', 'device-gateway-removal', 'feed-reports', 'notification-sounds', 'ring-computer-settle', 'notifications-clear'];
const RELAY_INFO = (() => {
  try {
    const pkg = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));
    return { version: String(pkg.version || 'unknown'), capabilities: [...RELAY_CAPABILITIES] };
  } catch {
    return { version: 'unknown', capabilities: [...RELAY_CAPABILITIES] };
  }
})();

let config;
let store;
let apns;
let limits;
let publicLimits;
let tokenChallengeNetLimits;
let tokenChallengeTokenLimits;
let claimLimits;
let crashReportLimits;
let crashReportReadLimits;
let apnsSend;
let watchTools;
let crashReports;
let watchGrants;
let rings;
let liveActivities;
let mapsTokens;
let tokenChallenges;
// Maps tokens a gateway may fetch an hour (each lasts about 30 minutes).
const MAPS_TOKENS_PER_HOUR = 12;

// APNs hard-caps a notification payload at 4096 bytes; stay under it with
// headroom for JSON escaping and delivery headers, dropping decision content
// (not the notification) when a payload would exceed the bound.
const MAX_NOTIFICATION_BYTES = 3800;
// Hermes session keys (gateway `build_session_key`, custom API ids up to 256
// characters) carry the platform's own ids: Matrix `!room:server` and
// `@user:server`, WhatsApp `…@g.us`, a `main` profile's `agent:main~`. They
// are opaque routing strings, kept whole: one with a control character or
// over this many UTF-8 bytes is dropped, never cut (a cut key names another
// chat, or none). Mirrors the plugin's events.SESSION_KEY_MAX_BYTES; twice
// Hermes' 256-character cap, and small enough that a routing stub carrying
// it twice stays under MAX_NOTIFICATION_BYTES.
export const SESSION_KEY_MAX_BYTES = 512;

// End-to-end encrypted events (#431): the plugin seals the content with a
// key this relay never sees and sends an `e2e` envelope instead. The relay
// routes on the visible fields (type, event id, thread token, clarify
// request id and question ids) and forwards the ciphertext untouched.
// The ciphertext cap leaves room for the alert, routing stub and envelope
// fields inside MAX_NOTIFICATION_BYTES; the plugin keeps under it.
const E2E_MAX_CT_CHARS = 2600;
// Encrypted clarify answers are base64url ciphertext of up to 2,000
// characters of text (up to 4 bytes each in UTF-8).
export const E2E_ANSWER_PREFIX = 'e2e1.';
const E2E_MAX_ANSWER_CHARS = 11_000;
const E2E_ANSWER_PATTERN = new RegExp(`^${E2E_ANSWER_PREFIX.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}[0-9a-f]{32}\\.[A-Za-z0-9_-]{16}\\.[A-Za-z0-9_-]{22,10900}$`);
// The sealed answer's header with a ciphertext of any length: an answer of
// this shape the pattern above refuses is a broken or oversized sealed
// answer, never plaintext.
const E2E_ANSWER_SHAPE = new RegExp(`^${E2E_ANSWER_PREFIX.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}[0-9a-f]{32}\\.[A-Za-z0-9_-]{16}\\.[A-Za-z0-9_-]+$`);
// Plaintext clarify answers, in characters (UTF-16 units) after trimming.
const MAX_ANSWER_CHARS = 2000;
// Stands in for question text the relay can't read, so a parked batch keeps
// its qids (the store sanitizer drops questions without text).
const E2E_QUESTION_PLACEHOLDER = '[encrypted]';

// Hermes calls you (#449): a call request is a notification Conduit shows
// with a Talk action (this category), about one job: `call` names it.
// Kinds: how the job ended, or (asked through Hermes itself) why it calls.
const CALL_CATEGORY = 'HERMES_CALL';
const CALL_KINDS = new Set(['done', 'failed', 'stopped', 'approval', 'question']);
const CALL_WINDOW_MS = 24 * 60 * 60 * 1000;
// A phone that registered a PushKit token gets the call as a VoIP push and
// rings. APNs tries to keep one for a phone that's offline this long, like a
// notification (best effort: it keeps only the newest per app): a phone that
// gets it late (sent_at) shows it as a missed call instead of ringing.
const CALL_RING_TTL_S = 24 * 60 * 60;
// APNs refused the PushKit token itself: the phone gets notifications until
// it registers a new one. The Watch's token isn't forgotten for
// DeviceTokenNotForTopic: its topic is a relay setting (APNS_WATCH_TOPIC)
// that may be wrong, while the phone's was checked against the app when it
// registered.
const VOIP_TOKEN_GONE = new Set(['BadDeviceToken', 'Unregistered', 'DeviceTokenNotForTopic']);
const WATCH_VOIP_TOKEN_GONE = new Set(['BadDeviceToken', 'Unregistered']);
// "Stop ringing, it was answered or declined on the other device" is only
// worth delivering while that device could still be ringing.
const RING_SETTLE_TTL_S = 60;
// Calendar and reminder changes Hermes queued for the phone (phone.changes):
// one that asks is a notification in this category (Conduit opens the change
// card); one the user lets Hermes make without asking is a background push
// that wakes Conduit to apply it. Background pushes are low priority, and
// APNs throttles them anyway; this is the relay's ceiling per phone.
const PHONE_CHANGE_CATEGORY = 'PHONE_CHANGE';
// A chat's reply offers Reply, which opens Conduit at the chat to send the
// words there (hermes-conduit issue 3607). Not a room's: its words would go
// to every agent in the room. A sealed push gets it from Conduit's extension.
const CHAT_REPLY_CATEGORY = 'CHAT_REPLY';
// A reply's body is up to 1000 characters (the plugin's REPLY_BODY_MAX); one
// whose payload outgrows the APNs bound goes with the 500 every push had.
const BODY_MAX = 1000;
const SHORT_BODY = 500;
const PHONE_CHANGE_MODES = new Set(['alert', 'background']);
const PHONE_BACKGROUND_PER_HOUR = 30;
const PHONE_BACKGROUND_TTL_S = 24 * 60 * 60;
// How much a Pulse reply may interrupt: the plugin's level for the push,
// readable beside any envelope like a phone change's mode. It becomes the
// alert's `interruption-level` (passive goes straight to Notification
// Center; time-sensitive breaks through a Focus that allows it, and is
// active for an app without the entitlement) and the `relevance-score` the
// Lock Screen's summary ranks by. A level this relay doesn't know is
// ignored, so the push goes as it always has.
const PUSH_LEVELS = new Map([['passive', 0.2], ['active', 0.5], ['time-sensitive', 0.9]]);
// The pushes that say how a turn or a task ended (#1579). A chat keeps one
// of them on the phone: a failed turn's notice, a finished task and a reply
// replace each other, while an approval, a question or a call keeps its own
// until it's answered. A `slot` (the plugin's hashed scheduled job or
// conduit_notify key) stands in for the chat, so each run of a job
// replaces the last.
const COMPLETION_TYPES = new Set(['response.ready', 'turn.failed', 'background_task.finished']);
const SLOT_PATTERN = /^[0-9a-f]{16}$/;
// An invite to a room from someone you've linked (Linked Rooms): its Link,
// the room's id as the inviting Hermes made it, and, with previews on, the
// room's name and who it's from. The ids mirror the plugin's room_links and
// room_bridge, and the names its room_links.NAME_MAX and room name.
const ROOM_LINK_PATTERN = /^[A-Za-z0-9_-]{1,48}$/;
const ROOM_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
// Content-free notification clears (notifications.clear): routing ids only.
const CLEAR_KINDS = new Set(['completion', 'waiting']);
const CLEAR_REQUEST_ID_PATTERN = /^[A-Za-z0-9_-]{4,128}$/;
const CLEAR_TOKEN_PATTERN = /^[0-9a-f]{16}$/;
const NOTIFICATIONS_CLEAR_PER_HOUR = process.env.RELAY_TEST_SEAMS === '1' && /^\d{1,3}$/.test(process.env.RELAY_TEST_NOTIFICATIONS_CLEAR_PER_HOUR || '')
  ? Number(process.env.RELAY_TEST_NOTIFICATIONS_CLEAR_PER_HOUR)
  : 120;
const NOTIFICATIONS_CLEAR_TTL_S = 300;
const CLEAR_COALESCE_MS = 3000;
const CLEAR_COALESCE_MAX = 4096;
// A turn's reply, failure, background task or approval in a group room its
// host hosts carries the room's id, which opens the room (hermes-conduit#2064).
const ROOM_REPLY_TYPES = new Set(['response.ready', 'turn.failed', 'background_task.finished', 'approval.needed']);
// The pushes that say how much they may interrupt (the plugin's events.LEVEL_KINDS).
const LEVEL_TYPES = new Set(['response.ready', 'feed.report']);
// A feed report's ids (the plugin's feed_store.FEED_ID and REPORT_ID) and severities.
const FEED_ID_PATTERN = /^f_[0-9a-f]{12}$/;
const REPORT_ID_PATTERN = /^r_[0-9a-f]{16}$/;
const FEED_SEVERITIES = new Set(['info', 'warning', 'critical']);
// The pushes about a chat's turn, which can say where the chat lives (place).
const PLACE_TYPES = new Set(['response.ready', 'turn.failed', 'background_task.finished', 'approval.needed', 'input.needed']);
// A location request is only worth answering right away.
const LOCATION_PUSH_TTL_S = 60;
// Locate and maps lookups (conduit_maps) share it; the plugin keeps tighter budgets per kind.
// Test seam: the test suite can lower it to reach the limit quickly.
const LOCATION_PUSH_PER_HOUR = process.env.RELAY_TEST_SEAMS === '1' && /^\d{1,3}$/.test(process.env.RELAY_TEST_LOCATION_PUSHES_PER_HOUR || '')
  ? Number(process.env.RELAY_TEST_LOCATION_PUSHES_PER_HOUR)
  : 60;
// The answers the plugin retries: a send it can try again.
const RETRYABLE_STATUS = (status) => status === 408 || status === 429 || status >= 500;
// Event ids whose push is being sent -> a promise of whether it was kept
// (delivered, or failed in a way a retry can't fix).
const eventsInFlight = new Map();
const LOCATION_TOKEN_GONE = new Set(['BadDeviceToken', 'Unregistered', 'DeviceTokenNotForTopic']);
// Registration proof (token-proof.mjs): how long a pushed challenge stays
// usable, and how often one device token may be challenged (each is a push).
const TOKEN_CHALLENGE_TTL_S = 10 * 60;
const TOKEN_CHALLENGES_PER_TOKEN = 5;
const TOKEN_CHALLENGE_WINDOW_MS = 10 * 60_000;
const TOKEN_CHALLENGES_PER_NETWORK = process.env.RELAY_TEST_SEAMS === '1' && /^\d{1,4}$/.test(process.env.RELAY_TEST_TOKEN_CHALLENGES_PER_NETWORK || '')
  ? Number(process.env.RELAY_TEST_TOKEN_CHALLENGES_PER_NETWORK)
  : 48;
// Past this many buckets, a fail-closed limiter refuses new keys until a sweep
// frees room, while a fail-open pre-auth IP limiter lets new keys pass
// uncounted (mirroring mailbox/src/server.mjs) so an IP flood cannot lock out
// authenticated devices on fresh addresses.
const MAX_LIMIT_BUCKETS = 100_000;
const MAX_PUBLIC_LIMIT_BUCKETS = process.env.RELAY_TEST_SEAMS === '1' && /^\d{1,6}$/.test(process.env.RELAY_TEST_MAX_PUBLIC_LIMIT_BUCKETS || '')
  ? Number(process.env.RELAY_TEST_MAX_PUBLIC_LIMIT_BUCKETS)
  : 100_000;
const DEVICE_TOKEN_REFUSED = new Set(['BadDeviceToken', 'Unregistered', 'DeviceTokenNotForTopic']);

// Conduit dashboard UUIDs (opaque app-generated identity, #148) are
// canonicalized and validated in the store (normalizeDashboardId); the route
// below pre-validates so the device gets a 400 where it is actionable.

function main() {
  config = readConfig();
  assertDataDirectoryWritable(config.dataPath);
  store = new RelayStore(config.dataPath, config.storeLimits);
  // Accepting an event sweeps expired IDs; this frees them on a quiet relay.
  // Sweeps throttle themselves, so the timer runs just past that interval.
  setInterval(() => store.events.sweep(), SWEEP_INTERVAL_MS + 1_000).unref();
  apns = new ApnsClient(config);
  mapsTokens = mapsTokensFromEnv(process.env, {
    readFile: readFileSync,
    warn: (message, fields) => console.warn(JSON.stringify({ ...fields, level: 'warn', message })),
  });
  limits = createRateLimiter({ maxBuckets: MAX_LIMIT_BUCKETS, failClosed: true });
  publicLimits = createRateLimiter({ maxBuckets: MAX_PUBLIC_LIMIT_BUCKETS, failClosed: false });
  tokenChallengeNetLimits = createRateLimiter({ maxBuckets: MAX_PUBLIC_LIMIT_BUCKETS, failClosed: true });
  tokenChallengeTokenLimits = createRateLimiter({ maxBuckets: MAX_PUBLIC_LIMIT_BUCKETS, failClosed: true });
  claimLimits = createRateLimiter({ maxBuckets: MAX_PUBLIC_LIMIT_BUCKETS, failClosed: true });
  crashReportLimits = createRateLimiter({ maxBuckets: MAX_PUBLIC_LIMIT_BUCKETS, failClosed: true });
  crashReportReadLimits = createRateLimiter({ maxBuckets: MAX_PUBLIC_LIMIT_BUCKETS, failClosed: true });
  rings = new Rings();
  tokenChallenges = new TokenChallenges({ ttlMs: TOKEN_CHALLENGE_TTL_S * 1000 });
  // A reclaimed slot's installation leaves nothing behind in memory either.
  store.onReclaim = (id) => {
    releaseInstallation(id);
    console.warn(JSON.stringify({ level: 'warn', message: 'relay full: reclaimed the longest-inactive installation', installation_id: id }));
  };
  setInterval(() => tokenChallenges.sweep(), 60_000).unref();
  watchGrants = new WatchToolGrants({
    maxGrants: config.watchLimits.maxGrants,
    maxPerGateway: config.watchLimits.maxGrantsPerGateway,
    ...config.watchWaits,
  });
  const audioBridges = new WatchAudioBridges({
    grants: watchGrants,
    maxBridges: config.watchLimits.maxAudioBridges,
    maxPerGateway: config.watchLimits.maxAudioBridgesPerGateway,
  });
  watchGrants.onClose = (grant) => {
    const bridge = audioBridges.bridges.get(grant.id);
    if (bridge?.grant === grant) audioBridges.end(bridge, CLOSE_GRANT_CLOSED, 'grant_closed');
  };
  setInterval(() => {
    watchGrants.sweep();
    audioBridges.sweep();
  }, 30_000).unref();
  const watchAudio = watchAudioUpgrade({
    bridges: audioBridges,
    grants: watchGrants,
    enforceRateLimit,
    enforcePublicRateLimit,
    authenticateGateway: authenticatedGateway,
    clientAddress,
    socketOptions: config.watchAudioIdleMs ? { idleMs: config.watchAudioIdleMs } : {},
  });
  // Testers' crash and freeze reports (crash-reports.mjs), on a relay
  // with CRASH_REPORTS_TOKEN only.
  const crashReportStore = crashReportsFromEnv(process.env, config.dataPath);
  if (crashReportStore.reports) {
    RELAY_INFO.capabilities.push(CRASH_REPORTS_CAPABILITY);
    setInterval(() => crashReportStore.reports.prune(), 86_400_000).unref();
  }
  crashReports = crashReportRoutes({
    ...crashReportStore,
    readJson,
    enforceRateLimit,
    enforcePublicRateLimit,
    enforceCrashReportLimit: (key, maximum, windowMs) => crashReportLimits(key, maximum, windowMs),
    enforceCrashReportReadLimit: (key, maximum, windowMs) => crashReportReadLimits(key, maximum, windowMs),
    clientAddress,
    clientNetwork,
  });
  watchTools = watchToolRoutes({
    grants: watchGrants,
    readJson,
    enforceRateLimit,
    enforcePublicRateLimit,
    enforceCallBudget: () => enforceRateLimit('watch-call-global', config.budgets.watchCallsPerMinute, 60_000),
    authenticateGateway: authenticatedGateway,
    clientAddress,
    warn: (message, fields) => console.warn(JSON.stringify({ ...fields, level: 'warn', message })),
  });
  // Test seam: APNS_MODE=accept makes every send succeed, reject makes it
  // return a 403 failure, and throw makes it RAISE (a dropped connection) —
  // all without touching the network — so the e2e suite can exercise
  // delivery outcomes, decision parking, and both APNs-failure shapes
  // (returned rejection and thrown transport error) deterministically.
  // Unset = real APNs.
  if (process.env.APNS_MODE === 'accept') {
    const capturePath = process.env.APNS_CAPTURE_PATH;
    // Test seam: APNs refuses VoIP pushes with this reason (410 for
    // Unregistered, like APNs), or `throw` drops the connection for them
    // (calls fall back to the notification). APNS_VOIP_FAILURE_TOPIC limits
    // it to one topic (the Watch's, say).
    const voipFailure = process.env.APNS_VOIP_FAILURE;
    const voipFailureTopic = process.env.APNS_VOIP_FAILURE_TOPIC;
    // Test seam: the first N event pushes that aren't VoIP (not Live
    // Activity updates or token challenges) fail before sends start
    // succeeding, like an APNs blip: the first throws (a dropped
    // connection), the second is refused, and so on alternately.
    const failFirst = process.env.APNS_FAIL_FIRST || '0';
    if (!/^\d{1,3}$/.test(failFirst)) throw new Error('APNS_FAIL_FIRST must be a whole number of sends.');
    let failed = 0;
    // Test seam: every send takes this long, so a copy can arrive mid-send.
    const sendDelay = process.env.APNS_SEND_DELAY_MS || '0';
    if (!/^\d{1,5}$/.test(sendDelay)) throw new Error('APNS_SEND_DELAY_MS must be a whole number of milliseconds.');
    apnsSend = async (deviceToken, notification) => {
      if (Number(sendDelay)) await new Promise((resolve) => setTimeout(resolve, Number(sendDelay)));
      if (failed < Number(failFirst) && notification.payload?.conduit && notification.pushType !== 'voip') {
        failed += 1;
        if (failed % 2) throw new Error('connection dropped');
        return { ok: false, status: 503, reason: 'ServiceUnavailable' };
      }
      if (voipFailure && notification.pushType === 'voip' && (!voipFailureTopic || notification.topic === voipFailureTopic)) {
        if (voipFailure === 'throw') throw new Error('voip connection dropped');
        return { ok: false, status: voipFailure === 'Unregistered' ? 410 : 400, reason: voipFailure };
      }
      // Test seam: when set, every "delivered" notification is recorded so
      // e2e tests can assert on the REAL outgoing APNs payload.
      if (capturePath) {
        // 0o600: the capture contains the device token and full payload, so
        // the test artifact must never be world-readable regardless of umask.
        appendFileSync(capturePath, `${JSON.stringify({ deviceToken, notification })}
`, { mode: 0o600 });
        // mode-on-create does not tighten an EXISTING file; chmod every
        // append so the capture stays private regardless of umask.
        chmodSync(capturePath, 0o600);
      }
      return { ok: true, status: 200, reason: null };
    };
  } else if (process.env.APNS_MODE === 'reject') {
    apnsSend = async () => ({ ok: false, status: 403, reason: 'InvalidProviderToken' });
  } else if (process.env.APNS_MODE === 'throw') {
    apnsSend = async () => {
      throw new Error('connection dropped');
    };
  } else {
    apnsSend = (deviceToken, notification) => apns.send(deviceToken, notification);
  }

  liveActivities = new LiveActivities({
    maxActivities: config.liveActivityLimits.maxActivities,
    maxPerInstallation: config.liveActivityLimits.maxPerInstallation,
    send: (token, push) => apnsSend(token, { ...push, topic: `${config.topic}.push-type.liveactivity` }),
    warn: (message, fields) => console.warn(JSON.stringify({ ...fields, level: 'warn', message })),
    startTokenFor: (installationId) => store.liveActivityStartToken(installationId),
    startTokenGone: (installationId, token) => store.clearLiveActivityStartToken(installationId, token),
  });
  setInterval(() => liveActivities.sweep(), 10 * 60_000).unref();

  const server = createServer(async (request, response) => {
    const startedAt = Date.now();
    try {
      await route(request, response);
    } catch (error) {
      const status = Number(error?.status ?? 500);
      const code = status < 500 && error instanceof Error ? error.message : 'internal_error';
      if (status >= 500) console.error(JSON.stringify({ level: 'error', message: 'request failed', error: error instanceof Error ? error.message : String(error) }));
      sendJson(response, status, { error: code });
    } finally {
      console.log(JSON.stringify({ level: 'info', method: request.method, path: safePath(request.url), status: response.statusCode, duration_ms: Date.now() - startedAt }));
    }
  });
  server.headersTimeout = 20_000;
  server.requestTimeout = 60_000;

  // Live audio for Watch calls (watch-audio.mjs); no other path upgrades.
  server.on('upgrade', (request, socket, head) => {
    let url;
    try {
      url = new URL(request.url ?? '/', config.publicUrl);
    } catch {
      socket.destroy();
      return;
    }
    const handled = watchAudio(request, socket, head, url);
    if (!handled) {
      socket.on('error', () => socket.destroy());
      socket.end('HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n');
    }
    console.log(JSON.stringify({ level: 'info', method: 'UPGRADE', path: safePath(request.url), handled }));
  });

  server.listen(config.port, config.host, () => {
    console.log(JSON.stringify({ level: 'info', message: 'Conduit push relay listening', host: config.host, port: config.port, public_url: config.publicUrl }));
  });

  // Write deferred metadata before exiting, even if open connections keep
  // server.close waiting until the container is killed.
  const shutdown = () => {
    flushStore();
    apns?.close();
    // Upgraded sockets would hold server.close open; both ends reconnect.
    audioBridges.endAll(1001, 'going_away');
    server.close(() => process.exit(0));
  };
  process.on('SIGTERM', shutdown);
  process.on('SIGINT', shutdown);
  process.on('exit', flushStore);
}

function flushStore() {
  try {
    store.flush();
  } catch (error) {
    console.error(JSON.stringify({ level: 'error', message: 'relay save on shutdown failed', error: error instanceof Error ? error.message : String(error) }));
  }
}

// Start the server only when executed directly, so the pure notification
// builders can be unit-tested by importing this module without binding a port.
// Resolve argv[1] through realpath so a symlinked entrypoint still matches
// import.meta.url (which Node resolves to the real file). If an entrypoint
// exists but does not match, say so on stderr — a silent no-op start is the
// worst possible deployment failure mode.
function isEntryPoint() {
  if (!process.argv[1]) return false;
  try {
    return pathToFileURL(realpathSync(process.argv[1])).href === import.meta.url;
  } catch {
    return false;
  }
}
if (isEntryPoint()) {
  main();
} else if (process.argv[1] && !process.env.NODE_TEST_CONTEXT) {
  console.error(JSON.stringify({
    level: 'warn',
    message: 'relay module imported without matching entrypoint; not starting server',
    argv1: process.argv[1],
    module: import.meta.url,
  }));
}

async function route(request, response) {
  const url = new URL(request.url ?? '/', config.publicUrl);
  const client = clientAddress(request);
  // The bare address, which is what a person checks in a browser: it says
  // the relay is up, so a healthy relay doesn't read as down (a 404 there
  // did). Nothing about installations or gateways.
  // HEAD too, which `curl -I` and uptime monitors send.
  if ((request.method === 'GET' || request.method === 'HEAD') && url.pathname === '/') {
    return sendJson(response, 200, { ok: true, service: 'Conduit push relay', version: RELAY_INFO.version, health: '/healthz' });
  }
  if ((request.method === 'GET' || request.method === 'HEAD') && url.pathname === '/healthz') {
    // Still ok when writes fail: a restart would lose what only memory holds.
    return sendJson(response, 200, store.unsavedSince ? { ok: true, unsaved_since: store.unsavedSince } : { ok: true });
  }

  // Registration proof (#142, #146): push a one-time nonce to the device
  // token; the phone sends it back with the registration or token change.
  if (request.method === 'POST' && url.pathname === '/v1/token-challenges') {
    enforcePublicRateLimit(`token-challenge:${client}`, 12, 60_000);
    tokenChallengeNetLimits(`token-challenge-net:${clientNetwork(client)}`, TOKEN_CHALLENGES_PER_NETWORK, 60_000);
    const body = await readJson(request, 4_096);
    const deviceToken = validateDeviceToken(body.device_token);
    if (body.bundle_id !== config.topic) return sendJson(response, 400, { error: 'invalid_topic' });
    if (body.environment !== 'production') return sendJson(response, 400, { error: 'production_only' });
    tokenChallengeTokenLimits(`token-challenge-token:${deviceToken}`, TOKEN_CHALLENGES_PER_TOKEN, TOKEN_CHALLENGE_WINDOW_MS);
    enforceRateLimit('token-challenge-global', config.budgets.tokenChallengesPerMinute, 60_000);
    const nonce = tokenChallenges.issue(deviceToken);
    let result;
    try {
      result = await apnsSend(deviceToken, tokenChallengePush(nonce, { topic: config.topic, ttlSeconds: TOKEN_CHALLENGE_TTL_S }));
    } catch (error) {
      console.error(JSON.stringify({ level: 'error', message: 'apns token challenge send threw', error: error instanceof Error ? error.message : String(error) }));
      tokenChallenges.withdraw(deviceToken, nonce);
      return sendJson(response, 502, { error: 'apns_unreachable' });
    }
    if (!result.ok) {
      if (result.status === 410 || DEVICE_TOKEN_REFUSED.has(result.reason)) {
        tokenChallenges.forget(deviceToken);
        return sendJson(response, 400, { error: 'invalid_device_token' });
      }
      // An earlier challenge the phone already got stays usable.
      tokenChallenges.withdraw(deviceToken, nonce);
      return sendJson(response, 502, { error: 'apns_rejected', reason: result.reason, status: result.status });
    }
    return sendJson(response, 202, { challenge_sent: true, expires_in: TOKEN_CHALLENGE_TTL_S });
  }

  if (request.method === 'POST' && url.pathname === '/v1/installations') {
    enforcePublicRateLimit(`registration:${client}`, 12, 60_000);
    const body = await readJson(request);
    const deviceToken = validateDeviceToken(body.device_token);
    let voipToken = validateVoipToken(body.voip_token) ?? undefined;
    let watchVoipToken = validateWatchVoipToken(body.watch_voip_token) ?? undefined;
    let locationToken = validateLocationToken(body.location_token) ?? undefined;
    if (body.bundle_id !== config.topic) return sendJson(response, 400, { error: 'invalid_topic' });
    if (body.environment !== 'production') return sendJson(response, 400, { error: 'production_only' });
    store.assertInstallationRoom();
    // Proof before budget and reclaiming: only a registration that can
    // succeed may spend the global registration budget or take an inactive
    // installation's slot, and a transient 429 or a failed save never consumes
    // the nonce.
    const proven = proveDeviceToken(deviceToken, body.token_proof);
    enforceRegistrationBudget();
    store.assertInstallationCapacity();
    // A proven phone's earlier installations are its own stale records:
    // their tokens are its own, and they're retired once this one exists.
    const sameDeviceToken = proven ? deviceToken : undefined;
    voipToken = unclaimedToken('voipToken', voipToken, undefined, sameDeviceToken) ?? undefined;
    const askedWatchVoipToken = watchVoipToken;
    watchVoipToken = unclaimedToken('watchVoipToken', watchVoipToken, undefined, sameDeviceToken) ?? undefined;
    const wantedWatchVoipToken = askedWatchVoipToken && !watchVoipToken ? askedWatchVoipToken : undefined;
    locationToken = unclaimedToken('locationToken', locationToken, undefined, sameDeviceToken) ?? undefined;
    const created = store.createInstallation({ bundleId: body.bundle_id, deviceToken, voipToken, watchVoipToken, wantedWatchVoipToken, locationToken, environment: body.environment, preferences: body.preferences });
    // Used up only once the installation is saved (nothing awaits in between),
    // so a failed save leaves the phone its proof for the retry.
    if (proven) tokenChallenges.forget(deviceToken);
    if (proven) retireOtherInstallations(deviceToken, created.installation.id);
    return sendJson(response, 201, {
      installation: created.installation,
      credential: `${created.installation.id}.${created.deviceSecret}`,
      relay_url: config.publicUrl,
    });
  }

  const installationMatch = url.pathname.match(/^\/v1\/installations\/([0-9a-f-]+)$/i);
  if (installationMatch && request.method === 'PUT') {
    const installation = authorize(request, installationMatch[1], 'device');
    if (!installation) return sendJson(response, 401, { error: 'unauthorized' });
    enforceRateLimit(`installation-update:${installation.id}`, 30, 60_000);
    const body = await readJson(request);
    if (!installation.active) return sendJson(response, 401, { error: 'unauthorized' });
    const deviceToken = body.device_token === undefined ? undefined : validateDeviceToken(body.device_token);
    const moving = Boolean(deviceToken && deviceToken !== installation.deviceToken);
    // Other installations for a proven new device token are this phone's
    // stale records, so the PushKit and location tokens they hold are its own.
    // Checked before any proof is spent, so a malformed token doesn't burn it.
    const voipToken = validateVoipToken(body.voip_token);
    const watchVoipToken = validateWatchVoipToken(body.watch_voip_token);
    const locationToken = validateLocationToken(body.location_token);
    const changesFor = (sameDeviceToken) => ({
      deviceToken,
      voipToken: unclaimedToken('voipToken', voipToken, installation.id, sameDeviceToken),
      watchVoipToken: unclaimedToken('watchVoipToken', watchVoipToken, installation.id, sameDeviceToken),
      locationToken: unclaimedToken('locationToken', locationToken, installation.id, sameDeviceToken),
      preferences: body.preferences,
    });
    let changes;
    let proven = false;
    if (moving) {
      // Moving to another device token takes the same proof as registering it,
      // checked before spending the shared device-change budget and consumed
      // only once the move is saved.
      proven = proveDeviceToken(deviceToken, body.token_proof);
      enforceDeviceChangeBudget();
      changes = changesFor(proven ? deviceToken : undefined);
    } else {
      changes = changesFor();
      if (store.wouldUpdateInstallation(installation.id, changes)) enforceDeviceChangeBudget();
    }
    // A Watch token left out is remembered, so the pairing that moves here
    // from the phone holding it brings it along (store.gatewayRevoked).
    if (watchVoipToken !== undefined) {
      store.setWantedWatchVoipToken(installation.id, watchVoipToken && changes.watchVoipToken === undefined ? watchVoipToken : null);
    }
    const updated = store.updateInstallation(installation.id, changes);
    if (proven) tokenChallenges.forget(deviceToken);
    if (proven) retireOtherInstallations(deviceToken, installation.id);
    return sendJson(response, 200, { installation: updated });
  }
  if (installationMatch && request.method === 'DELETE') {
    const installation = authorize(request, installationMatch[1], 'device');
    if (!installation) return sendJson(response, 401, { error: 'unauthorized' });
    enforceRevocationBudget();
    deactivateInstallation(installation.id);
    response.writeHead(204).end();
    return;
  }

  // The phone drops one of its pairings itself (0.28+): a dashboard removed from Conduit stops pushing to it even when its host
  // can't be reached to unpair, or never will be (signed out by then). The
  // host's next push is refused 401, which its plugin already reads as the
  // phone having removed the pairing. Answers 204 for a gateway already
  // gone, so a retry after a lost answer is done too.
  const gatewayMatch = url.pathname.match(/^\/v1\/installations\/([0-9a-f-]+)\/gateways\/([0-9a-f-]+)$/i);
  if (gatewayMatch && request.method === 'DELETE') {
    const installation = authorize(request, gatewayMatch[1], 'device');
    if (!installation) return sendJson(response, 401, { error: 'unauthorized' });
    enforceRateLimit(`gateway-removal:${installation.id}`, 30, 60_000);
    enforceRevocationBudget();
    const gatewayId = gatewayMatch[2].toLowerCase();
    // The Watch's PushKit token stays, as an unpair from the host keeps it.
    if (store.removeGateway(installation.id, gatewayId)) watchGrants.closeOwned(installation.id, gatewayId, 'revoked');
    response.writeHead(204).end();
    return;
  }

  // Lock Screen progress (#605, live-activities.mjs): the phone registers
  // the push token of the Live Activity it started for a chat, and removes
  // it when the activity ends on the phone.
  const activityMatch = url.pathname.match(/^\/v1\/installations\/([0-9a-f-]+)\/live-activities$/i);
  if (activityMatch && (request.method === 'PUT' || request.method === 'DELETE')) {
    enforcePublicRateLimit(`live-activity-ip:${client}`, 120, 60_000);
    const installation = authorize(request, activityMatch[1], 'device');
    if (!installation) return sendJson(response, 401, { error: 'unauthorized' });
    enforceRateLimit(`live-activity-device:${installation.id}`, 60, 60_000);
    const body = await readJson(request, 4_096);
    if (request.method === 'DELETE') {
      const token = validateToken(body);
      if (!token) return sendJson(response, 400, { error: 'invalid_live_activity' });
      liveActivities.unregister(installation.id, token);
      response.writeHead(204).end();
      return;
    }
    const registration = validateRegistration(body);
    if (!registration) return sendJson(response, 400, { error: 'invalid_live_activity' });
    enforceRateLimit('live-activity-registration-global', config.budgets.liveActivityRegistrationsPerMinute, 60_000);
    const registered = liveActivities.register(installation.id, registration.token, registration.sessionIds, { startedAgoS: registration.startedAgoS });
    return sendJson(response, 200, { registered: Boolean(registered) });
  }

  // The phone's push-to-start token (#3605, live-activities.mjs), with which
  // the relay starts a card for a turn sent from another of the user's
  // devices; DELETE when the phone stops wanting those.
  const startTokenMatch = url.pathname.match(/^\/v1\/installations\/([0-9a-f-]+)\/live-activities\/start-token$/i);
  if (startTokenMatch && (request.method === 'PUT' || request.method === 'DELETE')) {
    enforcePublicRateLimit(`live-activity-ip:${client}`, 120, 60_000);
    const installation = authorize(request, startTokenMatch[1], 'device');
    if (!installation) return sendJson(response, 401, { error: 'unauthorized' });
    enforceRateLimit(`live-activity-device:${installation.id}`, 60, 60_000);
    if (request.method === 'DELETE') {
      store.setLiveActivityStartToken(installation.id, null);
      response.writeHead(204).end();
      return;
    }
    const registration = validateStartToken(await readJson(request, 4_096));
    if (!registration) return sendJson(response, 400, { error: 'invalid_live_activity' });
    enforceRateLimit('live-activity-registration-global', config.budgets.liveActivityRegistrationsPerMinute, 60_000);
    if (!unclaimedToken('liveActivityStartToken', registration.token, installation.id)) {
      return sendJson(response, 200, { registered: false });
    }
    store.setLiveActivityStartToken(installation.id, registration.token, registration.language);
    return sendJson(response, 200, { registered: true });
  }

  // The host reports a turn's progress; it goes to the phone only when the
  // phone registered an activity for that chat. `tracked` tells the host
  // whether anyone is watching, so it can stop reporting a turn nobody is.
  if (request.method === 'POST' && url.pathname === '/v1/live-activity') {
    const gateway = authenticatedGateway(request);
    if (!gateway) return sendJson(response, 401, { error: 'unauthorized' });
    enforceRateLimit(`live-activity-host:${gateway.installationId}`, 120, 60_000);
    const report = validateReport(await readJson(request, 8_192));
    if (!report) return sendJson(response, 400, { error: 'invalid_live_activity_report' });
    if (!store.activeInstallation(gateway.installationId)) return sendJson(response, 200, { tracked: false });
    // Only the gateway that owns the chat's activity reaches it (notifier issue 156).
    const watched = liveActivities.find(gateway.installationId, report.sessionId, gateway.gatewayId);
    // A start is a push too, and counts against the same budget.
    if (watched || report.start) enforceRateLimit('live-activity-update-global', config.budgets.liveActivityUpdatesPerMinute, 60_000);
    const tracked = liveActivities.report(gateway.installationId, report.sessionId, report.state, report.end,
      { endedAgoS: report.endedAgoS, gatewayId: gateway.gatewayId, start: report.start });
    return sendJson(response, 200, { tracked });
  }

  // The phone or the Watch answered or declined a call that rings on both
  // (rings.mjs): the ring's token is the credential, so the Watch needs no
  // relay sign-in of its own.
  const ringMatch = url.pathname.match(RING_ROUTE);
  // A lost stop push must not strand a ringing device. Reuse the ring's
  // bearer and return only the settlement, never the session or controls.
  if (ringMatch && request.method === 'GET') {
    enforcePublicRateLimit(`ring-read:${client}`, 150, 60_000);
    const token = ringBearer(request.headers.authorization);
    if (!token) return sendJson(response, 401, { error: 'unauthorized' });
    const ring = rings.find(ringMatch[1], token);
    if (!ring || ring.adopted) return sendJson(response, 404, { error: 'unknown_ring' });
    response.setHeader('Cache-Control', 'no-store');
    if (!ring.settled) { response.writeHead(204); return response.end(); }
    return sendJson(response, 200, {
      id: ring.id, by: ring.settled.by, settled: ring.settled.outcome,
      ...(ring.start && ring.settled.by === 'watch' ? { start: ring.start } : {}),
    });
  }
  if (ringMatch && request.method === 'POST') {
    enforcePublicRateLimit(`ring-settle:${client}`, 30, 60_000);
    const settle = validSettle(ringMatch[1], await readJson(request));
    if (!settle) return sendJson(response, 400, { error: 'invalid_settle' });
    const { ring, settled, stale } = rings.settle(ringMatch[1], settle.token, settle.by, settle.outcome, settle.start);
    if (settled) return sendJson(response, 409, { error: 'already_settled', settled: settledFor(settled, settle.by) });
    if (stale) {
      console.log(JSON.stringify({ level: 'info', message: 'computer ring settle refused: ring too old' }));
      return sendJson(response, 409, { error: 'ring_too_old' });
    }
    if (!ring) return sendJson(response, 404, { error: 'unknown_ring' });
    const installation = store.activeInstallation(ring.installationId);
    // The phone and the Watch stop each other; a computer's answer stops both.
    // The Watch only hears of a ring it was rung with. A phone that has rung
    // out gets no stop (RING_PHONE_RINGS_MS); one the call reached late, still
    // ringing, reads the settle here itself.
    // A Watch's settle always reaches the phone: it starts the Watch's call or
    // tells Hermes of its decline.
    const phoneRangOut = settle.by === 'computer' && Date.now() - ring.createdAt >= RING_PHONE_RINGS_MS;
    const stops = [];
    for (const device of ['phone', 'watch']) {
      if (device === settle.by) continue;
      if (device === 'watch' && !ring.watch) continue;
      if (device === 'phone' && phoneRangOut) continue;
      if (installation?.[device === 'watch' ? 'watchVoipToken' : 'voipToken']) stops.push(device);
    }
    // The device that settled doesn't wait on the other one's push: `notified`
    // says a stop went out, not that APNs took it.
    for (const device of stops) {
      sendVoip(installation, settlePushFor(ring, { topic: device === 'watch' ? config.watchTopic : config.topic }), device).catch((error) => {
        console.error(JSON.stringify({ level: 'error', message: 'ring stop send failed', device, error: error instanceof Error ? error.message : String(error) }));
      });
    }
    return sendJson(response, 200, { settled: true, notified: stops.length > 0 });
  }

  // A call answered on the Watch: the phone stores the call's session for the
  // Watch, which fetches it with the ring's token (rings.mjs). Both sealed.
  const sessionMatch = url.pathname.match(RING_SESSION_ROUTE);
  if (sessionMatch && request.method === 'PUT') {
    enforcePublicRateLimit(`ring-session:${client}`, 30, 60_000);
    const upload = validSessionStore(sessionMatch[1], await readJson(request, RING_SESSION_MAX_CHARS + 1_024));
    if (!upload) return sendJson(response, 400, { error: 'invalid_session' });
    const result = rings.storeSession(sessionMatch[1], upload.token, upload.sealed);
    if (result === 'unknown') return sendJson(response, 404, { error: 'unknown_ring' });
    if (result === 'not_answered') return sendJson(response, 409, { error: 'not_answered_on_watch' });
    return sendJson(response, 200, { stored: true });
  }
  if (sessionMatch && request.method === 'GET') {
    enforcePublicRateLimit(`ring-session-take:${client}`, 60, 60_000);
    const token = ringBearer(request.headers.authorization);
    if (!token) return sendJson(response, 401, { error: 'unauthorized' });
    const waitSeconds = Number(url.searchParams.get('wait') ?? 0);
    const waitMs = Number.isFinite(waitSeconds) ? Math.min(Math.max(waitSeconds, 0) * 1000, RING_SESSION_WAIT_MAX_MS) : 0;
    // A fetch that goes away stops waiting.
    const gone = new AbortController();
    response.on('close', () => gone.abort());
    const taken = await rings.takeSession(sessionMatch[1], token, { waitMs, signal: gone.signal });
    if (taken.status === 'unknown') return sendJson(response, 404, { error: 'unknown_ring' });
    if (taken.status === 'not_answered') return sendJson(response, 409, { error: 'not_answered_on_watch' });
    if (taken.status === 'busy') return sendJson(response, 429, { error: 'too_many_fetches' });
    if (taken.status === 'pending') {
      response.writeHead(204, { 'cache-control': 'no-store' }).end();
      return;
    }
    return sendJson(response, 200, { sealed: taken.sealed });
  }

  // A call the Watch answered that stays on the phone's headset: the two
  // keep its mute and its end here (rings.mjs).
  const controlMatch = url.pathname.match(RING_CONTROL_ROUTE);
  if (controlMatch && request.method === 'POST') {
    enforcePublicRateLimit(`ring-control:${client}`, 60, 60_000);
    const change = validControl(controlMatch[1], await readJson(request));
    if (!change) return sendJson(response, 400, { error: 'invalid_control' });
    const result = rings.setControl(controlMatch[1], change.token, change.by, change);
    if (result === 'unknown') return sendJson(response, 404, { error: 'unknown_ring' });
    if (result === 'not_answered') return sendJson(response, 409, { error: 'not_answered_on_watch' });
    return sendJson(response, 200, result.control);
  }
  if (controlMatch && request.method === 'GET') {
    enforcePublicRateLimit(`ring-control-read:${client}`, 120, 60_000);
    const token = ringBearer(request.headers.authorization);
    if (!token) return sendJson(response, 401, { error: 'unauthorized' });
    const after = Number(url.searchParams.get('after') ?? 0);
    const waitSeconds = Number(url.searchParams.get('wait') ?? 0);
    const waitMs = Number.isFinite(waitSeconds) ? Math.min(Math.max(waitSeconds, 0) * 1000, RING_CONTROL_WAIT_MAX_MS) : 0;
    const gone = new AbortController();
    response.on('close', () => gone.abort());
    const read = await rings.readControl(controlMatch[1], token, { after: Number.isSafeInteger(after) ? after : 0, waitMs, signal: gone.signal });
    if (read.status === 'unknown') return sendJson(response, 404, { error: 'unknown_ring' });
    if (read.status === 'not_answered') return sendJson(response, 409, { error: 'not_answered_on_watch' });
    if (read.status === 'busy') return sendJson(response, 429, { error: 'too_many_fetches' });
    if (read.status === 'pending') {
      response.writeHead(204, { 'cache-control': 'no-store' }).end();
      return;
    }
    return sendJson(response, 200, read.control);
  }

  const pairingMatch = url.pathname.match(/^\/v1\/installations\/([0-9a-f-]+)\/pairings$/i);
  if (pairingMatch && request.method === 'POST') {
    const installation = authorize(request, pairingMatch[1], 'device');
    if (!installation) return sendJson(response, 401, { error: 'unauthorized' });
    enforceRateLimit(`pairing:${installation.id}`, 5, 60_000);
    const body = await readJson(request);
    // Optional dashboard binding (#148): the authenticated device names the
    // saved Conduit dashboard this pairing is for. It is bound NOW, at
    // pairing creation — never per event — so an event can never re-route
    // itself to a different dashboard. Absent (older devices) keeps the
    // pre-dashboard behavior; malformed values are rejected rather than
    // silently dropped so the device learns its binding did not land.
    let dashboardId;
    if (body.dashboard_id !== undefined && body.dashboard_id !== null) {
      // Normalize/validate here so the device gets a 400 where it is
      // actionable; the store re-validates at the persistence boundary.
      try {
        dashboardId = normalizeDashboardId(body.dashboard_id);
      } catch {
        return sendJson(response, 400, { error: 'invalid_dashboard_id' });
      }
    }
    enforceDeviceChangeBudget();
    const pairing = store.createPairing(installation.id, dashboardId);
    return sendJson(response, 201, { pairing_code: pairing.code, expires_at: pairing.expiresAt });
  }

  if (request.method === 'POST' && url.pathname === '/v1/pairings/claim') {
    claimLimits(`claim:${client}`, 20, 60_000);
    const body = await readJson(request);
    if (!store.canClaimPairing(body.pairing_code)) return sendJson(response, 404, { error: 'invalid_or_expired_pairing' });
    enforceDeviceChangeBudget();
    const claimed = store.claimPairing(body.pairing_code, body.gateway_name);
    if (!claimed) return sendJson(response, 404, { error: 'invalid_or_expired_pairing' });
    return sendJson(response, 200, {
      installation_id: claimed.installationId,
      gateway_id: claimed.gatewayId,
      credential: `${claimed.installationId}.${claimed.gatewayId}.${claimed.gatewaySecret}`,
      relay_url: config.publicUrl,
    });
  }

  if (request.method === 'POST' && url.pathname === '/v1/events') {
    const credential = gatewayCredential(request);
    if (!credential) return sendJson(response, 401, { error: 'unauthorized' });
    const authenticated = store.authenticateGateway(credential.installationId, credential.gatewayId, credential.secret);
    if (!authenticated) return sendJson(response, 401, { error: 'unauthorized' });
    const { installation } = authenticated;
    enforceRateLimit(`event:${installation.id}`, 30, 60_000);
    const body = await readJson(request);
    if (!installation.active || !installation.gateways?.[credential.gatewayId]) return sendJson(response, 401, { error: 'unauthorized' });
    const event = validateEvent(body);
    // The event body is NOT a source of dashboard identity: validateEvent
    // whitelists fields, so any plugin-supplied dashboard_id is dropped
    // here. Outgoing routing carries the dashboard binding of the
    // AUTHENTICATED gateway credential (bound at pairing/claim time).
    const duplicateEvent = store.hasAcceptedEvent(installation.id, event.eventId, credential.gatewayId);
    // A copy of an event whose push is still being sent (the plugin timed out
    // waiting and retried) waits for that send: a duplicate answer now would
    // end the plugin's retries even if the send then fails and gives its id
    // back. A failed send is answered as one, so the plugin tries again.
    const inFlightKey = `${installation.id}:${credential.gatewayId}:${event.eventId}`;
    const inFlight = duplicateEvent ? eventsInFlight.get(inFlightKey) : undefined;
    if (inFlight) {
      if (await inFlight) return sendJson(response, 200, { accepted: true, duplicate: true });
      return sendJson(response, 503, { error: 'delivery_failed' });
    }
    // Keep capacity preflight through savePendingDecision synchronous with no
    // await: otherwise requests could interleave after this check and consume
    // the same last slot. A catch after acceptEvent would still consume the ID.
    const clarifyRequestId = event.e2e
      ? event.clarify?.request_id
      : (event.decision?.kind === 'clarify' ? event.decision.request_id : undefined);
    if (!duplicateEvent && clarifyRequestId) {
      try {
        store.assertPendingDecisionCapacity(
          installation.id,
          RelayStore.decisionKey(installation.id, credential.gatewayId, clarifyRequestId),
        );
      } catch (error) {
        if (error?.code === 'decision_capacity_exceeded') {
          return sendJson(response, 429, { error: 'decision_capacity_exceeded' });
        }
        throw error;
      }
    }
    if (duplicateEvent && !event.pluginVersion) return sendJson(response, 200, { accepted: true, duplicate: true });
    enforceEventBudget();
    // The ceiling counts every new call request that gets this far, delivered
    // or not (paused, previews off, no device), and each retry of one that
    // failed: a host past it is misbehaving.
    if (!duplicateEvent && event.type === 'call.requested') enforceCallCeiling(installation.id);
    // Plugin version recording runs BEFORE the dedupe return: a second
    // gateway on the same installation running the same plugin version sends
    // the same deterministic plugin.hello id, and it must still be recorded.
    // Re-recording identical state is idempotent, unlike pending decisions.
    if (event.pluginVersion) {
      store.recordGatewayPlugin(installation.id, credential.gatewayId, {
        version: event.pluginVersion,
        capabilities: event.pluginCapabilities,
      });
    }
    // On the non-clarify path there must be no await from here until
    // eventsInFlight.set below: a copy arriving in between would see the id
    // taken with no send to wait for, and be told duplicate before the
    // send's outcome is known.
    if (!store.acceptEvent(installation.id, event.eventId, credential.gatewayId)) return sendJson(response, 200, { accepted: true, duplicate: true });
    // Control event: version announcement only, never a notification.
    if (event.type === 'plugin.hello') return sendJson(response, 202, { accepted: true, delivered: false });
    const { gateway } = authenticated;
    // A clarify decision carries a plugin-minted request id; park it so the
    // device can answer by id and the gateway can poll for the answer while
    // its middleware blocks the tool call. Saved after the dedupe check so a
    // re-delivered event can never overwrite (and wipe the answer of) the
    // already-parked decision.
    //
    // Two independent concepts must not be conflated:
    //
    //   notification_delivery  — did the user get the (plain or card-bearing)
    //                            input.needed banner? Governed by the
    //                            ordinary input.needed preference.
    //   relay_decision_deliverability (`deliverable`) — does the delivered
    //                            payload contain an ANSWERABLE structured
    //                            card? Governed by decision_cards preference
    //                            and the APNs size guard.
    //
    // The final notification is built first and `deliverable` is taken from
    // what survived into the APNs payload. A decision whose card was stripped
    // (preference or size guard) still sends the plain banner and is parked
    // undeliverable, so the plugin stops relay-polling and falls back to
    // Hermes' native clarify path — it never suppresses the ordinary
    // notification.
    let parkedDecisionId = null;
    if (clarifyRequestId) {
      parkedDecisionId = clarifyRequestId;
      const deliverableBase = shouldDeliver(installation.preferences, event.type);
      const notification = deliverableBase
        ? notificationFor(event, installation.preferences, gateway)
        : null;
      // The rich body copy is the canonical payload the iOS path reads, and
      // (since the top-level copy became a routing stub) the only place the
      // structured decision lives. An encrypted card is deliverable when the
      // plugin fit it in the envelope, the device wants cards, and the
      // envelope survived the size guard.
      const decisionDeliverable = event.e2e
        ? Boolean(notification?.payload?.conduit_e2e) && event.clarify.card && installation.preferences.decision_cards !== false
        : notification?.payload?.body?.conduit?.decision != null;
      // An encrypted decision parks only what routing needs: its question
      // ids, never question text or choices.
      const alertRouting = {
        ...(event.sessionId ? { sessionId: event.sessionId } : {}),
        ...(event.chat ? { chat: event.chat } : {}),
        ...(event.room?.id ? { room: event.room.id } : {}),
        ...(event.e2e?.tok ? { e2eTok: event.e2e.tok } : {}),
      };
      const saved = store.savePendingDecision(event.e2e
        ? {
            id: parkedDecisionId,
            installationId: installation.id,
            gatewayId: credential.gatewayId,
            question: E2E_QUESTION_PLACEHOLDER,
            choices: [],
            questions: event.clarify.qids.map((qid) => ({ qid, question: E2E_QUESTION_PLACEHOLDER, choices: [] })),
            deliverable: decisionDeliverable,
            ...alertRouting,
          }
        : {
            id: parkedDecisionId,
            installationId: installation.id,
            gatewayId: credential.gatewayId,
            question: event.decision.question,
            choices: event.decision.choices,
            questions: event.decision.questions,
            deliverable: decisionDeliverable,
            ...alertRouting,
          });
      if (!saved) return sendJson(response, 200, { accepted: true, duplicate: true });
      if (!notification) return sendJson(response, 202, { accepted: true, delivered: false });
      let result;
      // The token this push went to: the device can register a new one meanwhile.
      const sentToken = installation.deviceToken;
      if (!sentToken || !installation.active) {
        store.markPendingDecisionUndeliverable(installation.id, credential.gatewayId, parkedDecisionId);
        return sendJson(response, 401, { error: 'unauthorized' });
      }
      try {
        result = await apnsSend(sentToken, notification);
      } catch (error) {
        // A THROWN transport failure (dropped connection, DNS, TLS) is the
        // same outcome as a returned rejection: no device received the
        // answerable card, so the parked decision must flip to undeliverable
        // and the failure must still be reported upstream.
        store.markPendingDecisionUndeliverable(installation.id, credential.gatewayId, parkedDecisionId);
        console.error(JSON.stringify({ level: 'error', message: 'apns send threw', error: error instanceof Error ? error.message : String(error) }));
        return sendJson(response, 502, { error: 'apns_unreachable' });
      }
      if (result.status === 410 || result.reason === 'BadDeviceToken' || result.reason === 'Unregistered') deactivateInstallationForToken(installation, sentToken);
      if (!result.ok) {
        // The answerable card never reached the device: flip the parked
        // decision to undeliverable so the plugin's next poll falls back to
        // the native clarify path instead of waiting out the budget.
        store.markPendingDecisionUndeliverable(installation.id, credential.gatewayId, parkedDecisionId);
        return sendJson(response, 502, { error: 'apns_rejected', reason: result.reason, status: result.status });
      }
      return sendJson(response, 202, { accepted: true, delivered: true });
    }
    // The id was taken before the send so a second copy arriving meanwhile
    // stays a duplicate. A push that then fails (APNs refused or unreachable,
    // an hourly limit) gives the id back: the plugin retries with the same
    // id, and that retry must send rather than be told it was a duplicate.
    // A clarify decision keeps its id, because a retry can't re-park it and
    // its undeliverable flag already sends the plugin to Hermes' own path.
    // One edge stays open by design: a send APNs took whose answer was lost
    // (a timeout) can show twice on the phone. Delivering twice beats never.
    // Only a failure a retry can fix gives the id back: a request the relay
    // calls malformed (400) would fail the same way, so it keeps deduping.
    let settle;
    eventsInFlight.set(inFlightKey, new Promise((resolve) => { settle = resolve; }));
    let released = true;
    let thrownStatus = null;
    try {
      await deliverEvent(response, installation, event, gateway);
      released = RETRYABLE_STATUS(response.statusCode);
    } catch (error) {
      thrownStatus = Number(error?.status ?? 500);
      throw error;
    } finally {
      // Waiting copies are settled first so nothing below can strand them;
      // they resume only after this block, by which time the id is free.
      eventsInFlight.delete(inFlightKey);
      settle(!released);
      if (released) store.releaseEvent(installation.id, event.eventId, credential.gatewayId);
      if (released) console.warn(JSON.stringify({ level: 'warn', message: 'event push failed, id released for a retry', type: event.type, event_id: event.eventId, status: response.headersSent ? response.statusCode : thrownStatus, thrown: thrownStatus !== null }));
    }
    return;
  }

  // ── Clarify answer loop ──────────────────────────────────────────────
  // The device answer route is /v1/decisions/{id}/respond (the iOS client's
  // contract); the bare /v1/decisions/{id} POST path is kept as a
  // backward-compatible alias. Both run the same handler.
  const decisionMatch = url.pathname.match(/^\/v1\/decisions\/([A-Za-z0-9_-]{4,128})(\/respond)?$/);
  if (decisionMatch && request.method === 'POST') {
    // The device that received the push answers by the plugin-minted id.
    // Authenticate and rate-limit before reading the body: this endpoint is
    // publicly reachable, and unauthenticated request bodies must never be
    // parsed (matches the pre-auth posture of /v1/pairings/claim).
    const id = decisionMatch[1];
    enforcePublicRateLimit(`decision-respond-ip:${client}`, 60, 60_000);
    const credential = bearerCredential(request);
    if (!credential) return sendJson(response, 401, { error: 'unauthorized' });
    const installation = store.authenticate(credential.id, credential.secret, 'device');
    if (!installation) return sendJson(response, 401, { error: 'unauthorized' });
    enforceRateLimit(`decision-respond:${installation.id}`, 30, 60_000);
    const body = await readJson(request);
    // question_id scopes the answer to ONE question of a batch decision
    // (first-answer-wins per qid, other qids stay open); its absence keeps
    // the legacy whole-decision shape for single-question cards.
    const questionId = cleanText(body.question_id, 40);
    // A blank answer leaves one question of a batch blank, as a form field
    // the user didn't fill (Hermes reads it as skipped): only for a
    // question, never for a whole decision. The relay can't tell a form
    // from other batches and doesn't try: which questions may be left
    // blank is Conduit's to say (ClarifyActivity.isForm), and a blank
    // anywhere else still reads as skipped.
    const answer = validAnswer(body.answer, { blank: Boolean(questionId) });
    // gateway_id is the relay decision-routing discriminator: two gateways
    // on one installation can park SAME-id decisions, so the device names
    // the gateway it is answering (the id comes from the push's routing
    // payload, which the relay stamped from the AUTHENTICATED gateway —
    // never from the plugin event body). Omitting it takes the legacy
    // resolution path for pre-discriminator clients.
    let result;
    let respondedGatewayId;
    const responseGatewayId = cleanIdentifier(body.gateway_id, 80);
    if (responseGatewayId) {
      respondedGatewayId = responseGatewayId;
      if (store.wouldRespondPendingDecision(installation.id, responseGatewayId, id, questionId, answer)) enforceDecisionBudget();
      result = store.respondPendingDecision(installation.id, responseGatewayId, id, answer, questionId);
    } else {
      // Legacy: resolve {installation, request id} without a discriminator.
      const legacy = store.resolveLegacyRespond(installation.id, id);
      if (legacy.resolution === 'unique') {
        respondedGatewayId = legacy.gatewayId;
        if (store.wouldRespondPendingDecision(installation.id, legacy.gatewayId, id, questionId, answer)) enforceDecisionBudget();
        result = store.respondPendingDecision(installation.id, legacy.gatewayId, id, answer, questionId);
      } else if (legacy.resolution === 'ambiguous') {
        return sendJson(response, 400, { error: 'ambiguous_decision' });
      } else if (legacy.resolution === 'released') {
        return sendJson(response, 410, { error: 'decision_released' });
      } else if (legacy.resolution === 'already_answered') {
        return sendJson(response, 409, { error: 'already_answered' });
      } else {
        result = { outcome: 'unknown' };
      }
    }
    if (result.outcome === 'unknown') return sendJson(response, 404, { error: 'unknown_decision' });
    // Distinct from 404: the decision is live but the sender addressed a qid
    // it does not contain — the request is malformed, not the decision gone.
    if (result.outcome === 'invalid_question') return sendJson(response, 400, { error: 'invalid_question_id' });
    // A blank answer for a decision that isn't a batch: nothing to leave blank.
    if (result.outcome === 'invalid_answer') return sendJson(response, 400, { error: 'invalid_answer' });
    // Distinct device-facing outcomes: a duplicate qid settles only that
    // question as answered elsewhere (409), while a RELEASED decision means
    // Hermes resolved through another surface and the whole pushed card must
    // be torn down (410). Collapsing them would either strand open qids or
    // clear a card that still has answerable questions.
    if (result.outcome === 'released') return sendJson(response, 410, { error: 'decision_released' });
    if (result.outcome === 'already_answered') return sendJson(response, 409, { error: 'already_answered' });
    if (result.outcome === 'answered'
        && (result.remaining === undefined || (Array.isArray(result.remaining) && result.remaining.length === 0))) {
      const routing = store.pendingDecisionRouting(installation.id, respondedGatewayId, id);
      queueDecisionClear(installation.id, respondedGatewayId, id, routing);
    }
    const payload = { status: 'answered' };
    if (Array.isArray(result.remaining)) payload.remaining = result.remaining;
    return sendJson(response, 200, payload);
  }
  if (decisionMatch && decisionMatch[2] === undefined && request.method === 'GET') {
    // The gateway polls for the answer while its clarify middleware blocks.
    const credential = gatewayCredential(request);
    if (!credential || !store.authenticateGateway(credential.installationId, credential.gatewayId, credential.secret)) return sendJson(response, 401, { error: 'unauthorized' });
    enforceRateLimit(`decision-poll:${credential.gatewayId}`, 120, 60_000);
    const status = store.pendingDecisionStatus(credential.installationId, credential.gatewayId, decisionMatch[1]);
    return sendJson(response, 200, status);
  }
  if (decisionMatch && decisionMatch[2] === undefined && request.method === 'DELETE') {
    // The plugin releases a parked decision when the original clarify path
    // won the race or its poll budget fell back to it: a late device answer
    // must then be rejected (410 decision_released) instead of parking a
    // result nobody reads.
    const credential = gatewayCredential(request);
    if (!credential || !store.authenticateGateway(credential.installationId, credential.gatewayId, credential.secret)) return sendJson(response, 401, { error: 'unauthorized' });
    // Release has its OWN bucket: heavy clarify polling must never be able
    // to starve the DELETE that cleans up when the native path wins.
    enforceRateLimit(`decision-cancel:${credential.gatewayId}`, 30, 60_000);
    const beforeCancel = store.pendingDecisionStatus(credential.installationId, credential.gatewayId, decisionMatch[1]);
    if (beforeCancel.status === 'pending') enforceDecisionBudget();
    const outcome = store.cancelPendingDecision(credential.installationId, credential.gatewayId, decisionMatch[1]);
    if (outcome === 'unknown') return sendJson(response, 404, { error: 'unknown_decision' });
    // Diagnostic distinction only (same 200, Conduit never parses this
    // body): an already-completed decision was never released — it was
    // answered or completed on its own — and gateway logs should be able to
    // tell that apart from a live release.
    if (outcome === 'answered') return sendJson(response, 200, { status: 'already_completed' });
    const routing = store.pendingDecisionRouting(credential.installationId, credential.gatewayId, decisionMatch[1]);
    queueDecisionClear(credential.installationId, credential.gatewayId, decisionMatch[1], routing);
    return sendJson(response, 200, { status: 'cancelled' });
  }

  // An Apple Maps access token for a paired host (conduit_maps' host
  // engine): the host calls Apple Maps itself, so no lookup passes here.
  if (request.method === 'POST' && url.pathname === MAPS_TOKEN_ROUTE) {
    const credential = gatewayCredential(request);
    if (!credential || !store.authenticateGateway(credential.installationId, credential.gatewayId, credential.secret)) return sendJson(response, 401, { error: 'unauthorized' });
    if (!mapsTokens) return sendJson(response, 404, { error: 'maps_unavailable' });
    enforceRateLimit(`maps-token:${credential.gatewayId}`, MAPS_TOKENS_PER_HOUR, 60 * 60_000);
    let issued;
    try {
      issued = await mapsTokens.accessToken();
    } catch (error) {
      console.error(JSON.stringify({ level: 'error', message: 'maps token exchange failed', error: error instanceof Error ? error.message : String(error) }));
      return sendJson(response, error?.status === 429 ? 429 : 502, { error: 'maps_token_failed' });
    }
    return sendJson(response, 200, { access_token: issued.token, expires_in: issued.expiresIn });
  }

  if (request.method === 'DELETE' && url.pathname === '/v1/gateways/current') {
    const credential = gatewayCredential(request);
    if (!credential || !store.authenticateGateway(credential.installationId, credential.gatewayId, credential.secret)) return sendJson(response, 401, { error: 'unauthorized' });
    enforceRevocationBudget();
    store.removeGateway(credential.installationId, credential.gatewayId);
    watchGrants.closeOwned(credential.installationId, credential.gatewayId, 'revoked');
    // A host that paired this profile with another phone names it, so the
    // Watch's ring can follow the pairing there (a new iPhone, same Watch).
    const replacedBy = url.searchParams.get('replaced_by');
    const watch = store.gatewayRevoked(credential.installationId, /^[0-9a-f-]{36}$/i.test(replacedBy ?? '') ? replacedBy.toLowerCase() : null);
    if (watch) console.log(JSON.stringify({ level: 'info', message: `watch voip token ${watch} with a revoked pairing` }));
    response.writeHead(204).end();
    return;
  }

  // Compatibility view for Settings > Notifications: the relay's own
  // version/capabilities plus each paired gateway's last-seen plugin state.
  // Devices authenticate with their installation credential; older relays
  // without this endpoint simply 404 and the app renders an unknown state.
  if (request.method === 'GET' && url.pathname === '/v1/meta') {
    enforcePublicRateLimit(`meta-ip:${client}`, 60, 60_000);
    // A paired gateway (plugin) reads what this relay takes before it sends
    // an event a relay from before it would refuse: only the version and
    // capabilities, never the installation's gateways. Relays before 0.21
    // answer it 401.
    const gateway = gatewayCredential(request);
    if (gateway) {
      if (!store.authenticateGateway(gateway.installationId, gateway.gatewayId, gateway.secret)) return sendJson(response, 401, { error: 'unauthorized' });
      enforceRateLimit(`meta-gateway:${gateway.installationId}:${gateway.gatewayId}`, 30, 60_000);
      return sendJson(response, 200, { version: RELAY_INFO.version, capabilities: RELAY_INFO.capabilities });
    }
    const credential = bearerCredential(request);
    if (!credential) return sendJson(response, 401, { error: 'unauthorized' });
    const installation = store.authenticate(credential.id, credential.secret, 'device');
    if (!installation) return sendJson(response, 401, { error: 'unauthorized' });
    enforceRateLimit(`meta:${installation.id}`, 30, 60_000);
    const gateways = Object.values(installation.gateways ?? {}).map((gateway) => ({
      id: gateway.id,
      name: gateway.name,
      plugin_version: gateway.pluginVersion,
      plugin_capabilities: gateway.pluginCapabilities ?? [],
      last_event_at: gateway.lastEventAt,
      dashboard_id: gateway.dashboardId,
    }));
    return sendJson(response, 200, {
      version: RELAY_INFO.version,
      capabilities: RELAY_INFO.capabilities,
      gateways,
    });
  }

  // Wrist-down tools for a Watch call: a sealed rendezvous between the
  // Watch and its host (watch-tools.mjs).
  if (await watchTools(request, response, url)) return;

  if (await crashReports(request, response, url, sendJson)) return;

  sendJson(response, 404, { error: 'not_found' });
}

// True when `proof` is the nonce last pushed to `deviceToken`. Without one,
// a relay in `optional` mode (the rollout window for phones that predate
// token proof) still accepts the token unproven; `required` refuses it so
// the phone asks for a challenge. A wrong or expired proof always fails. The
// nonce stays until the caller saves what it proved (tokenChallenges.forget).
function proveDeviceToken(deviceToken, proof) {
  if (proof === undefined || proof === null) {
    if (config.tokenProof === 'required') throw httpError(403, 'token_proof_required');
    return false;
  }
  if (!tokenChallenges.verify(deviceToken, proof, { consume: false })) throw httpError(403, 'token_proof_invalid');
  return true;
}

// The same phone's earlier installations for a token it just proved, with
// their Live Activities.
function retireOtherInstallations(deviceToken, exceptId) {
  for (const id of store.retireOtherInstallationsWithDeviceToken(deviceToken, exceptId)) releaseInstallation(id);
}

// A deactivated installation's credentials stop authenticating, and what
// they already hold open ends with them.
function deactivateInstallation(id) {
  store.deactivateInstallation(id);
  releaseInstallation(id);
}

// A refused device token deactivates an installation only if it still owns
// the token the refused push was sent to: one the phone registered while
// the push was in flight stays, along with the activation and everything it
// holds open.
function deactivateInstallationForToken(installation, sentToken) {
  if (!store.deactivateInstallationForToken(installation.id, sentToken)) return;
  releaseInstallation(installation.id);
}

// Its Live Activities, and its Watch grants with their waiting calls, host
// polls and audio bridges.
function releaseInstallation(id) {
  liveActivities?.removeInstallation(id);
  watchGrants?.closeOwned(id, undefined, 'revoked');
}

// A PushKit or location token another active installation registered is
// left out: it can't be proven like the device token, and taking it would
// let a leaked token ring or locate someone else's phone (#146). Records for
// `sameDeviceToken` (the proven phone's own) don't count. Left out means
// unchanged: an update keeps the token it had.
function unclaimedToken(field, token, exceptId, sameDeviceToken) {
  if (!token) return token;
  if (!store.activeInstallationWithToken(field, token, exceptId, sameDeviceToken)) return token;
  console.warn(JSON.stringify({ level: 'warn', message: 'push token already registered elsewhere; left out', field }));
  return undefined;
}

// The authenticated gateway's ids, or null.
function authenticatedGateway(request) {
  const credential = gatewayCredential(request);
  if (!credential || !store.authenticateGateway(credential.installationId, credential.gatewayId, credential.secret)) return null;
  return { installationId: credential.installationId, gatewayId: credential.gatewayId };
}

function authorize(request, id, scope) {
  const credential = bearerCredential(request);
  if (!credential || credential.id !== id) return null;
  return store.authenticate(id, credential.secret, scope);
}

function bearerCredential(request) {
  const match = String(request.headers.authorization ?? '').match(/^Bearer\s+([0-9a-f-]+)\.([A-Za-z0-9_-]+)$/i);
  return match ? { id: match[1], secret: match[2] } : null;
}

function gatewayCredential(request) {
  const match = String(request.headers.authorization ?? '').match(/^Bearer\s+([0-9a-f-]+)\.([0-9a-f-]+)\.([A-Za-z0-9_-]+)$/i);
  return match ? { installationId: match[1], gatewayId: match[2], secret: match[3] } : null;
}

// `gateway` is the AUTHENTICATED gateway record (relay/store.mjs). Its
// dashboardId — bound at pairing/claim time — is the only source of the
// outgoing dashboard identity; the event body is never consulted (#148).
function notificationFor(event, preferences, gateway = undefined) {
  // load()/claimPairing guarantee a valid canonical binding or its
  // absence; nullish coalescing keeps an empty-string persisted value from
  // being silently conflated with "unbound" once validation guarantees hold.
  const dashboardId = gateway?.dashboardId ?? undefined;
  // The authenticated gateway's relay id — the discriminator a device
  // echoes back when answering a parked decision. Derived from the
  // authenticated gateway record, never from the plugin event body.
  const gatewayId = gateway?.id || undefined;
  // Notification-scope token: same gateway + seed → same token (existing
  // collapse semantics retained); a DIFFERENT gateway with an identical
  // session id → a different token, so identical dashboards never coalesce
  // each other's notifications. Hashed and bounded — a raw concatenation of
  // type + UUID + session could exceed APNs' 64-byte collapse-id cap.
  const scopeToken = (seed) =>
    gatewayId ? createHash('sha256').update(`${gatewayId}:${seed}`).digest('hex').slice(0, 16) : undefined;
  if (event.e2e) return encryptedNotificationFor(event, preferences, { gatewayId, dashboardId, scopeToken });
  const generic = genericCopy(event.type, profileName(event));
  // What threads and replaces this push on the phone: its slot, else its chat.
  // A chat's pushes thread and replace each other by its first session,
  // which a compression's continuation names as `chat` (hermes-conduit#3607).
  // A feed's reports thread by the feed.
  const threadSeed = event.slot ? `slot:${event.slot}`
    : event.type === 'feed.report' && event.feed ? `feed:${event.feed.id}` : (event.chat ?? event.sessionId);
  // Chat names (#1415) joins the chat's title to the generic one, as
  // Conduit's NotificationCopy.chatNames does, over the generic body: none
  // of Hermes' words, and never the plugin's own title, which may quote a
  // tool's prompt.
  const title = preferences.show_previews && event.title ? event.title
    : preferences.show_chat_names && chatTitle(event) ? chatNamesTitle(generic.title, event)
      : generic.title;
  // Keep previews private by default, while still making notifications from
  // different profiles and sessions distinguishable in Notification Center.
  const body = preferences.show_previews && event.body ? event.body : notificationContext(generic.body, event, namesBot(event.type));
  // With the reply as the body, the profile moves to the subtitle, as
  // Conduit's own copy shows it.
  // A call's title names its bot ("Cortana wants to talk", issue 2540); an
  // older plugin's "Hermes wants to talk" keeps the subtitle.
  const callNamesBot = event.type === 'call.requested' && String(title).startsWith(`${profileName(event)} `);
  // The chat's place (its job, workstream or project) leads it, unless the
  // title already says it, as Conduit's own copy does.
  const subtitle = preferences.show_previews && event.body && !callNamesBot
    ? [placeLine(event, title), profileLine(event, title)].filter(Boolean).join(' · ') : '';
  const completion = event.type === 'response.ready' || event.type === 'background_task.finished';
  // Approval, clarify and call pushes wait on the user, so they chime by
  // default: `!== false` keeps installations whose stored preferences predate
  // attention_sound on that default. completion_sound keeps its original
  // truthy test, so its behavior for any stored shape is unchanged.
  // turn.failed is deliberately excluded: it reports, it doesn't wait on the user.
  const attention = waitsOnUser(event.type);
  // A passive push (a quiet conduit_notify update) never makes a sound.
  const sound = event.level !== 'passive'
    && ((completion && preferences.completion_sound) || (attention && preferences.attention_sound !== false)
      || event.type === 'feed.report');
  // `decision` carries structured approval card content so Conduit can render
  // an answerable card from the push payload alone — the one-shot gateway
  // stream event is missed while the app is backgrounded. It has its own
  // dedicated `decision_cards` preference (default on, independent of
  // show_previews): previews only control banner text, while this controls
  // functional answerability, and the audience running approval gates is
  // exactly who the cards are for. `!== false` keeps legacy installations
  // (whose stored preferences predate the key) on the default.
  const decision = preferences.decision_cards !== false
    ? validateDecision(event.decision, event.type)
    : undefined;
  const routing = {
    type: event.type,
    session_id: event.sessionId,
    ...(event.storedSessionId ? { stored_session_id: event.storedSessionId } : {}),
    profile: event.profile,
    ...(event.profileName ? { profile_name: event.profileName } : {}),
    gateway: event.gateway,
    ...(gatewayId ? { gateway_id: gatewayId } : {}),
    ...(dashboardId ? { dashboard_id: dashboardId } : {}),
  };
  // body.conduit is the canonical rich payload the iOS notification path
  // reads (expo-notifications exposes the APNs `body` value as the
  // notification's data, so a tap can recover session/profile after a cold
  // start — and this is where the structured decision lives). The top-level
  // `conduit` copy stays ROUTING-ONLY for raw-APNs consumers: duplicating
  // the structured decision there once doubled the decision's byte cost and
  // pushed ordinary multi-question batches over the size guard.
  // The job's title is chat content: like the banner text, it rides only
  // with previews on (Conduit falls back to the chat's own title).
  const call = event.type === 'call.requested' && event.call
    ? (preferences.show_previews ? event.call : (({ title: _title, reason: _reason, ...rest }) => rest)(event.call))
    : undefined;
  // A room invite's room and who it's from are chat content too.
  // The room a turn's push opens is only an id: routing.
  const room = event.type === 'room.invite' && event.room
    ? (preferences.show_previews ? event.room : { link: event.room.link, id: event.room.id })
    : event.room && ROOM_REPLY_TYPES.has(event.type) ? event.room : undefined;
  // A feed report's feed name and severity are content; its ids route.
  const feed = event.type === 'feed.report' && event.feed
    ? (preferences.show_previews ? event.feed : { id: event.feed.id, report: event.feed.report })
    : undefined;
  const bodyConduit = { ...routing, ...(decision ? { decision } : {}), ...(call ? { call } : {}), ...(room ? { room } : {}),
    ...(feed ? { feed } : {}) };
  const aps = {
    alert: { title, ...(subtitle ? { subtitle } : {}), body },
    ...(sound ? { sound: apsSound(preferences) } : {}),
    ...(event.type === 'call.requested' ? { category: CALL_CATEGORY } : {}),
    ...(event.type === 'phone.changes' ? { category: PHONE_CHANGE_CATEGORY } : {}),
    ...(event.type === 'response.ready' ? { 'content-available': 1 } : {}),
    ...(event.type === 'response.ready' && event.sessionId && !room ? { category: CHAT_REPLY_CATEGORY } : {}),
    ...levelAps(event),
    // A turn's reply, failure or task from a group room runs through
    // Conduit's notification service extension, as a sealed one does, so
    // the room keeps one notification across its bots (hermes-conduit#2064):
    // each bot pairs on its own, so no collapse id here spans them. An
    // approval keeps its own.
    ...(room && ROOM_REPLY_TYPES.has(event.type) && event.type !== 'approval.needed' ? { 'mutable-content': 1 } : {}),
    // Thread grouping is gateway-scoped: two dashboards both using session
    // "default" must never share a Notification Center thread. Gateway-less
    // callers (direct/test use) keep the legacy raw-session shape. A slot
    // threads in place of the chat.
    'thread-id': gatewayId
      ? (threadSeed ? scopeToken(threadSeed) : scopeToken('hermes'))
      : (threadSeed ?? 'hermes'),
  };
  let payload = { aps, body: { conduit: bodyConduit }, conduit: routing };
  // APNs caps the notification payload at 4 KB and rejects anything larger.
  // With a single structured copy, the guard now measures the real cost of
  // one decision plus routing and alert copy; a payload that still exceeds
  // the budget degrades to the routing stub instead of losing the whole
  // notification. The headroom under the 4096 cap absorbs per-request APNs
  // headers and JSON escaping.
  if ((decision || call || room) && Buffer.byteLength(JSON.stringify(payload)) > MAX_NOTIFICATION_BYTES) {
    // A turn's room is only an id, routing as the sealed fallback keeps it
    // (e2e.seal_event), so its tap still opens the room.
    const replyRoom = room && ROOM_REPLY_TYPES.has(event.type) ? { room } : {};
    payload = { aps, body: { conduit: { ...routing, ...replyRoom } }, conduit: routing };
  }
  if (Buffer.byteLength(JSON.stringify(payload)) > MAX_NOTIFICATION_BYTES && [...aps.alert.body].length > SHORT_BODY) {
    aps.alert.body = [...aps.alert.body].slice(0, SHORT_BODY).join('');
  }
  // Still over (a wide body beside the longest routing): the generic line, never a push APNs refuses.
  if (Buffer.byteLength(JSON.stringify(payload)) > MAX_NOTIFICATION_BYTES) {
    aps.alert.body = notificationContext(generic.body, event, namesBot(event.type));
  }
  // Collapse key: same gateway + session + type collapses (repeat alerts
  // for one conversation replace each other) without ever colliding with
  // another gateway's identical session; ~41 bytes worst case, under the
  // 64-byte APNs cap. Events without a session collapse by event id.
  // The no-session path is scoped too: two gateways with identical
  // event_id values (the dedupe key now differs per gateway) must not
  // produce the same APNs collapse id. Gateway-LESS callers (direct/test
  // use of the pure builder) keep the exact pre-scoping shapes.
  // A feed's reports share its thread, but each is a notification of its own.
  const collapseSeed = event.type === 'feed.report' ? undefined : threadSeed;
  const collapseId = gatewayId
    ? (collapseSeed
        ? `${collapseKind(event.type)}:${scopeToken(collapseSeed)}`
        : `${event.type}:${scopeToken(event.eventId)}`)
    : (collapseSeed ? `${collapseKind(event.type)}:${collapseSeed}` : event.eventId);
  const threadId = gatewayId
    ? (threadSeed ? scopeToken(threadSeed) : scopeToken('hermes'))
    : (threadSeed ?? 'hermes');
  return {
    collapseId,
    payload,
    threadId,
  };
}

// A call request as a VoIP push (#449): the phone's PushKit callback reports
// it to CallKit at once, so it carries what the notification carries (the
// sealed envelope or the plaintext call) without an alert, plus when it was
// sent, so a phone that gets it late shows a missed call instead. null when
// it would ring with no chat to open (no call, or a sealed envelope too big
// to carry): the notification goes instead. No collapse id: the event ledger
// and the call ceiling already stop a call from ringing twice.
function callPushFor(event, preferences, gateway, { topic, ring, nowSeconds = Math.floor(Date.now() / 1000) }) {
  const { payload } = notificationFor(event, preferences, gateway);
  const { aps: _aps, ...rest } = payload;
  if (event.e2e ? !rest.conduit_e2e : !rest.body.conduit.call) return null;
  // `ring`: the ring every device that rings shares (the phone's own, always).
  const stamp = (routing) => ({ ...routing, sent_at: nowSeconds, ...(ring ? { ring } : {}) });
  return {
    // An empty aps, as Apple's VoIP examples carry: nothing for iOS to show.
    payload: { aps: {}, ...rest, body: { conduit: stamp(rest.body.conduit) }, conduit: stamp(rest.conduit) },
    pushType: 'voip',
    topic: `${topic}.voip`,
    expiration: nowSeconds + CALL_RING_TTL_S,
  };
}

// The other device's "stop ringing": the ring and how it was settled, outside
// any sealed envelope, with the Watch's sealed start when it answered.
// Short-lived, so a device that was offline never rings for it later.
// A computer's answer shows as the Watch's (the devices know no computer),
// with no start, and is only worth delivering while the ring could still ring.
function settlePushFor(ring, { topic, nowSeconds = Math.floor(Date.now() / 1000) }) {
  const { settled } = ring;
  const computer = settled.by === 'computer';
  return {
    payload: { aps: {}, conduit: { ring: { id: ring.id, settled: settled.outcome, by: computer ? 'watch' : settled.by, ...(!computer && ring.start ? { start: ring.start } : {}) } } },
    pushType: 'voip',
    topic: `${topic}.voip`,
    expiration: computer && Number.isFinite(ring.createdAt)
      ? Math.min(nowSeconds + RING_SETTLE_TTL_S, Math.floor(ring.createdAt / 1000) + RING_SETTLE_TTL_S)
      : nowSeconds + RING_SETTLE_TTL_S,
  };
}

// How a settled ring reads to the device asking: a computer's answer is the
// Watch's to the phone and the phone's to the Watch (neither knows a
// computer); the computer sees the real value.
function settledFor(settled, asker) {
  if (settled.by !== 'computer' || asker === 'computer') return settled;
  return { ...settled, by: asker === 'phone' ? 'watch' : 'phone' };
}

// Whether the call rang on the phone (APNs took the VoIP push): `{ rang:
// true }`, else `{ rang: false, refused }` with why it didn't: Apple's reason
// (BadDeviceToken for a development build's token), `no_ring_token` when the
// phone gave no PushKit token, `no_call` when the push couldn't carry the
// call, `apns_unreachable`. A paired Watch with its own PushKit token rings
// too, with the same ring, unless the call says not to (`ringWatch`); whether
// it did never changes how the phone's call goes, nor holds up the answer.
// The ring is made for every call the phone rings for, and comes back as
// `ring` (id, token, url) for the plugin to settle if a computer answers.
async function ring(installation, event, gateway) {
  if (!installation.voipToken) return { rang: false, refused: 'no_ring_token' };
  // Every call that rings the phone gets a ring, a Watch token or not: the
  // plugin settles it for a computer that answers.
  const watch = Boolean(installation.watchVoipToken) && event.ringWatch !== false;
  const created = rings.create(installation.id, { watch });
  // Where any device settles it: the Watch has no relay address of its own.
  const shared = { ...created, url: `${config.publicUrl}/v1/rings/${created.id}/settled` };
  const push = callPushFor(event, installation.preferences, gateway, { topic: config.topic, ring: shared });
  const sent = push ? await sendVoipResult(installation, push, 'phone') : { ok: false, reason: 'no_call' };
  if (!sent.ok) {
    rings.forget(created.id);
    return { rang: false, refused: sent.reason };
  }
  if (watch) {
    // A refusal logs its own warning; a push Apple took is logged too, so
    // an operator can tell a Watch that wasn't rung from one that didn't ring.
    sendVoip(installation, { ...push, topic: `${config.watchTopic}.voip` }, 'watch').then((sent) => {
      if (sent) console.log(JSON.stringify({ level: 'info', message: 'watch voip sent', device: 'watch' }));
    }, (error) => {
      console.error(JSON.stringify({ level: 'error', message: 'watch voip send failed', device: 'watch', error: error instanceof Error ? error.message : String(error) }));
    });
  }
  return { rang: true, ring: shared };
}

// An accepted event that isn't a clarify decision, sent to the phone. Every
// outcome is written to `response`, or thrown as a refusal (an hourly
// limit). The caller keeps the event id for a 2xx or a 4xx a retry can't
// fix, and gives it back for a throw, 408, 429 or 5xx.
async function deliverEvent(response, installation, event, gateway) {
  // A content-free clear: a silent background push, never paused by
  // notification preferences (it is cleanup, not an alert).
  if (event.type === 'notifications.clear') return deliverNotificationsClear(response, installation, event, gateway);
  // A fresh location for Hermes: a silent location push the phone's
  // extension answers straight to its host. Never a visible notification,
  // and never paused by notification preferences (the user controls it in
  // Conduit's location settings).
  if (event.type === 'location.requested') return sendLocationRequest(response, installation, event, gateway);
  if (!shouldDeliver(installation.preferences, event.type)) return sendJson(response, 202, { accepted: true, delivered: false });
  // A change Hermes may make without asking: wake Conduit silently, never
  // a visible notification.
  if (event.type === 'phone.changes' && event.mode === 'background') return sendPhoneBackground(response, installation, event, gateway);
  // A phone that can ring gets the call as a VoIP push; anything that stops
  // it ringing sends the usual notification below instead.
  // `watch`: the paired Watch is rung too (read before its push can clear
  // a refused token). Hosts log where a call rang.
  const watch = Boolean(installation.watchVoipToken) && event.ringWatch !== false;
  // Why a call didn't ring, in the answer (the plugin's log, Settings' test
  // call): the notification that goes instead says nothing of it.
  let ringRefused;
  if (event.type === 'call.requested') {
    const rang = await ring(installation, event, gateway);
    if (rang.rang) return sendJson(response, 202, { accepted: true, delivered: true, rang: true, watch, ring: rang.ring });
    ringRefused = rang.refused;
  }
  const refusedField = ringRefused ? { ring_refused: ringRefused } : {};
  const notification = notificationFor(event, installation.preferences, gateway);
  let result;
  // The token this push went to: the device can register a new one meanwhile.
  const sentToken = installation.deviceToken;
  if (!sentToken || !installation.active) return sendJson(response, 401, { error: 'unauthorized' });
  try {
    result = await apnsSend(sentToken, notification);
  } catch (error) {
    // Same contract as the decision path: a THROWN transport failure is
    // reported upstream, never left to surface as a 500. There is no
    // parked decision on this path, so there is nothing to flip.
    console.error(JSON.stringify({ level: 'error', message: 'apns send threw', error: error instanceof Error ? error.message : String(error) }));
    return sendJson(response, 502, { error: 'apns_unreachable', ...refusedField });
  }
  if (result.status === 410 || result.reason === 'BadDeviceToken' || result.reason === 'Unregistered') deactivateInstallationForToken(installation, sentToken);
  if (!result.ok) return sendJson(response, 502, { error: 'apns_rejected', reason: result.reason, status: result.status, ...refusedField });
  return sendJson(response, 202, { accepted: true, delivered: true, ...refusedField });
}

// True when APNs took a VoIP push for the phone's or the Watch's PushKit
// token. A refused token is forgotten; any other failure leaves it for the
// next call.
async function sendVoip(installation, push, device) {
  return (await sendVoipResult(installation, push, device)).ok;
}

// sendVoip's outcome with why it failed: `{ ok, reason }`, reason being
// Apple's, `no_ring_token` or `apns_unreachable`.
async function sendVoipResult(installation, push, device) {
  const field = device === 'watch' ? 'watchVoipToken' : 'voipToken';
  // The token this push went to: the device can register a new one meanwhile.
  const token = installation[field];
  if (!token) return { ok: false, reason: 'no_ring_token' };
  let result;
  try {
    result = await apnsSend(token, push);
  } catch (error) {
    console.error(JSON.stringify({ level: 'error', message: 'apns voip send threw', device, error: error instanceof Error ? error.message : String(error) }));
    return { ok: false, reason: 'apns_unreachable' };
  }
  if (result.ok) return { ok: true };
  console.warn(JSON.stringify({ level: 'warn', message: 'apns voip send refused', device, status: result.status, reason: result.reason }));
  if (result.reason === 'DeviceTokenNotForTopic') {
    // Every phone would lose its token this way if the `.voip` topic were
    // wrong for the app, and no Watch would ring: say so where an operator
    // looks.
    const setting = device === 'watch' ? 'APNS_WATCH_TOPIC' : 'APNS_TOPIC';
    console.warn(JSON.stringify({ level: 'warn', message: `apns voip topic refused, check ${setting}`, topic: push.topic }));
  }
  if (result.reason === 'TopicDisallowed') {
    // The signing key may not push to this app at all: a topic-specific
    // .p8 key that lists the iPhone app but not the Watch app, which has
    // its own bundle id. The token is fine, so it stays.
    console.warn(JSON.stringify({ level: 'warn', message: 'apns key not allowed for this topic: use a team-scoped key, or add the bundle id to the key', device, topic: push.topic }));
  }
  if (result.status === 410 || (device === 'watch' ? WATCH_VOIP_TOKEN_GONE : VOIP_TOKEN_GONE).has(result.reason)) {
    try {
      if (device === 'watch') store.clearWatchVoipToken(installation.id, token);
      else store.clearVoipToken(installation.id, token);
    } catch (error) {
      // The call still goes; the next refused call clears it.
      console.error(JSON.stringify({ level: 'error', message: 'voip token clear failed', device, error: error instanceof Error ? error.message : String(error) }));
    }
  }
  return { ok: false, reason: typeof result.reason === 'string' && result.reason ? result.reason : `status_${result.status}` };
}

// A location request as a location push (Apple's Location Push Service
// Extension): the sealed envelope (or, unsealed, the request id and profile)
// and the routing the phone needs to pick the host. No alert, short-lived.
function locationPushFor(event, gateway, { topic, nowSeconds = Math.floor(Date.now() / 1000) }) {
  const routing = {
    type: event.type,
    ...(event.e2e ? { e2e: 1 } : { profile: event.profile, ...(event.locate ? { locate: event.locate } : {}), ...(event.maps ? { maps: event.maps } : {}) }),
    ...(gateway?.id ? { gateway_id: gateway.id } : {}),
    ...(gateway?.dashboardId ? { dashboard_id: gateway.dashboardId } : {}),
  };
  const payload = { aps: {}, ...(event.e2e ? { conduit_e2e: event.e2e } : {}), conduit: routing };
  if (!event.e2e && !event.locate && !event.maps) return null;
  if (Buffer.byteLength(JSON.stringify(payload)) > MAX_NOTIFICATION_BYTES) return null;
  return { payload, pushType: 'location', topic: `${topic}.location-query`, expiration: nowSeconds + LOCATION_PUSH_TTL_S };
}

async function sendLocationRequest(response, installation, event, gateway) {
  const token = installation.locationToken;
  if (!token) return sendJson(response, 202, { accepted: true, delivered: false, reason: 'no_location_token' });
  // The plugin keeps its own budget; this is the relay's ceiling per phone.
  enforceRateLimit(`location:${installation.id}`, LOCATION_PUSH_PER_HOUR, 60 * 60_000);
  const push = locationPushFor(event, gateway, { topic: config.topic });
  if (!push) return sendJson(response, 400, { error: 'invalid_location_request' });
  let result;
  try {
    result = await apnsSend(token, push);
  } catch (error) {
    console.error(JSON.stringify({ level: 'error', message: 'apns location send threw', error: error instanceof Error ? error.message : String(error) }));
    return sendJson(response, 502, { error: 'apns_unreachable' });
  }
  if (result.ok) return sendJson(response, 202, { accepted: true, delivered: true });
  console.warn(JSON.stringify({ level: 'warn', message: 'apns location send refused', status: result.status, reason: result.reason }));
  if (result.status === 410 || LOCATION_TOKEN_GONE.has(result.reason)) {
    try {
      store.clearLocationToken(installation.id, token);
    } catch (error) {
      console.error(JSON.stringify({ level: 'error', message: 'location token clear failed', error: error instanceof Error ? error.message : String(error) }));
    }
    return sendJson(response, 202, { accepted: true, delivered: false, reason: 'no_location_token' });
  }
  return sendJson(response, 502, { error: 'apns_rejected', reason: result.reason, status: result.status });
}

// A notifications.clear as silent background pushes: only the content-free
// routing clear (kind, thread, ids) beside the authenticated gateway's ids.
// E2E pairings send the same keyed thread token sealed alerts carry; the
// relay scopes it by gateway exactly like encryptedNotificationFor does.
// A clear with many long session ids is partitioned into chunks, each push
// staying under MAX_NOTIFICATION_BYTES; every chunk keeps the thread computed
// from the whole clear's seed and the same kind/chat/slot/request/room.
function clearPushesFor(event, gateway = undefined,
  { topic, nowSeconds = Math.floor(Date.now() / 1000), maxBytes = MAX_NOTIFICATION_BYTES } = {}) {
  const clear = event.clear ?? {};
  const gatewayId = gateway?.id || undefined;
  const scopeToken = (seed) => (gatewayId
    ? createHash('sha256').update(`${gatewayId}:${seed}`).digest('hex').slice(0, 16)
    : seed);
  const sessionIds = Array.isArray(clear.session_ids) ? clear.session_ids : [];
  const seed = clear.token || (clear.slot ? `slot:${clear.slot}`
    : (clear.chat || sessionIds[0] || clear.request_id || clear.room || event.eventId || event.event_id || ''));
  const thread = scopeToken(seed);
  const expiration = nowSeconds + NOTIFICATIONS_CLEAR_TTL_S;
  const pushFor = (ids) => ({
    payload: {
      aps: { 'content-available': 1 },
      conduit: {
        type: 'notifications.clear',
        ...(gatewayId ? { gateway_id: gatewayId } : {}),
        ...(gateway?.dashboardId ? { dashboard_id: gateway.dashboardId } : {}),
        clear: {
          kind: clear.kind || 'completion',
          thread,
          session_ids: ids,
          ...(clear.chat ? { chat: clear.chat } : {}),
          ...(clear.slot ? { slot: clear.slot } : {}),
          ...(clear.request_id ? { request_id: clear.request_id } : {}),
          ...(clear.room ? { room: clear.room } : {}),
        },
      },
    },
    pushType: 'background',
    priority: 5,
    topic,
    expiration,
  });
  if (!sessionIds.length) return [pushFor([])];
  const chunks = [];
  let current = [];
  for (const sessionId of sessionIds) {
    const candidate = [...current, sessionId];
    const candidateBytes = Buffer.byteLength(JSON.stringify(pushFor(candidate).payload));
    if (current.length && candidateBytes > maxBytes) {
      chunks.push(current);
      current = [sessionId];
    } else {
      current = candidate;
    }
  }
  if (current.length) chunks.push(current);
  // A single session id is bounded by relay validation (512 bytes), so every
  // chunk fits.
  return chunks.map(pushFor);
}

function clearPushFor(event, gateway = undefined, options = {}) {
  return clearPushesFor(event, gateway, options)[0];
}

// Clears coalesce per installation and gateway on (kind, thread, request_id)
// within 3 s, and the map is pruned as entries age out and capped. A send in
// flight is tracked separately so a concurrent duplicate waits for none of it:
// it gets the coalesced 202 (delivered: true) while the first is still
// awaiting APNs, and the key is cleared on failure so a later retry sends.
// That 202 means no second push was needed, not that APNs already accepted the
// first: if the in-flight send then fails, the duplicate was still told
// delivered; the phone's foreground reconcile or a later clear recovers it.
const notificationsClearSeen = new Map();
const notificationsClearPending = new Set();

function notificationsClearCoalesced(key, now) {
  for (const [seenKey, at] of notificationsClearSeen) {
    if (now - at >= CLEAR_COALESCE_MS) notificationsClearSeen.delete(seenKey);
  }
  while (notificationsClearSeen.size > CLEAR_COALESCE_MAX) {
    notificationsClearSeen.delete(notificationsClearSeen.keys().next().value);
  }
  const at = notificationsClearSeen.get(key);
  return at !== undefined && now - at < CLEAR_COALESCE_MS;
}

function noteNotificationsClear(key, now) {
  notificationsClearSeen.delete(key);
  notificationsClearSeen.set(key, now);
  while (notificationsClearSeen.size > CLEAR_COALESCE_MAX) {
    notificationsClearSeen.delete(notificationsClearSeen.keys().next().value);
  }
}

// One logical clear's coalesce/pending key. A waiting clear names its clarify
// request id, so the relay's settle clear and the plugin's own waiting clear
// (possibly with a different session/chat/token or chunking) share it and
// produce one background push and spend one hourly unit; clears without a
// request id coalesce on their scoped thread.
function notificationsClearKey(installationId, clear, gatewayId = '') {
  // The gateway scopes one installation's pairings: two gateways can mint the
  // same request id, and their alerts thread under different gateway tokens.
  // The clear's own thread also stays in the key: a pre-upgrade parked
  // decision's relay clear threads by request id while the plugin's clear
  // carries the alert's thread, so those two must not swallow each other.
  const scope = `${installationId}|${gatewayId}|${clear.kind}`
  return clear.request_id
    ? `${scope}|request:${clear.request_id}|${clear.thread ?? ''}`
    : `${scope}|thread:${clear.thread ?? ''}`;
}

// Shared sender for plugin events and decision-settle clears. Coalescing and
// the hourly limit apply once to the logical clear, not once per chunk.
async function sendNotificationsClearPush(installation, event, gateway) {
  const pushes = clearPushesFor(event, gateway, { topic: config.topic });
  const clear = pushes[0].payload.conduit.clear;
  // The token these pushes go to: the device can register a new one meanwhile.
  const sentToken = installation.deviceToken;
  if (!sentToken || !installation.active) return { status: 401, body: { error: 'unauthorized' } };
  const now = Date.now();
  const key = notificationsClearKey(installation.id, clear, pushes[0].payload.conduit.gateway_id ?? '');
  if (notificationsClearCoalesced(key, now) || notificationsClearPending.has(key)) {
    return { status: 202, body: { accepted: true, delivered: true, background: true, coalesced: true } };
  }
  enforceRateLimit(`notifications-clear:${installation.id}`, NOTIFICATIONS_CLEAR_PER_HOUR, 60 * 60_000);
  notificationsClearPending.add(key);
  try {
    for (const push of pushes) {
      let result;
      try {
        result = await apnsSend(sentToken, push);
      } catch (error) {
        console.error(JSON.stringify({ level: 'error', message: 'apns clear send threw', error: error instanceof Error ? error.message : String(error) }));
        return { status: 502, body: { error: 'apns_unreachable' } };
      }
      // Chunk progress is not recorded: if a later chunk fails after earlier
      // ones were accepted, the coalesce key is not noted and a retry sends the
      // earlier chunks again (idempotent clears, under the same rate limit).
      if (result.status === 410 || result.reason === 'BadDeviceToken' || result.reason === 'Unregistered') {
        deactivateInstallationForToken(installation, sentToken);
      }
      if (!result.ok) {
        return { status: 502, body: { error: 'apns_rejected', reason: result.reason, status: result.status } };
      }
    }
    noteNotificationsClear(key, Date.now());
    return { status: 202, body: { accepted: true, delivered: true, background: true } };
  } finally {
    notificationsClearPending.delete(key);
  }
}

async function deliverNotificationsClear(response, installation, event, gateway) {
  const { status, body } = await sendNotificationsClearPush(installation, event, gateway);
  return sendJson(response, status, body);
}

// A parked clarify decision settled: the relay sends that installation's
// waiting clear with the decision id as the request id, off the response path.
function queueDecisionClear(installationId, gatewayId, requestId, routing = {}) {
  try {
    const installation = store.activeInstallation(installationId);
    if (!installation) return;
    const dashboardId = installation.gateways?.[gatewayId]?.dashboardId;
    const gateway = { id: gatewayId, ...(dashboardId ? { dashboardId } : {}) };
    const clear = {
      kind: 'waiting',
      session_ids: routing.sessionId ? [routing.sessionId] : [],
      request_id: requestId,
      ...(routing.chat ? { chat: routing.chat } : {}),
      ...(routing.room ? { room: routing.room } : {}),
      ...(routing.e2eTok ? { token: routing.e2eTok } : {}),
    };
    const event = { eventId: '', type: 'notifications.clear', clear };
    sendNotificationsClearPush(installation, event, gateway).then((result) => {
      if (result.status < 200 || result.status >= 300) {
        console.error(JSON.stringify({
          level: 'error', message: 'decision clear push failed', status: result.status,
          reason: result.body?.reason ?? result.body?.error ?? null,
        }));
      }
    }).catch((error) => {
      console.error(JSON.stringify({ level: 'error', message: 'decision clear push failed', error: error instanceof Error ? error.message : String(error) }));
    });
  } catch (error) {
    console.error(JSON.stringify({ level: 'error', message: 'decision clear push failed', error: error instanceof Error ? error.message : String(error) }));
  }
}

// A calendar change Hermes may make without asking, as a background push:
// Conduit wakes, runs its sealed exchange with its host and applies it, then
// posts its own notification with Undo. Nothing for iOS to show; the sealed
// envelope (or, unsealed, the profile) and the routing the phone needs to
// pick the host. Low priority, as APNs requires for background pushes.
function phoneBackgroundPushFor(event, gateway, { topic, nowSeconds = Math.floor(Date.now() / 1000) }) {
  const routing = {
    type: event.type,
    ...(gateway?.id ? { gateway_id: gateway.id } : {}),
    ...(gateway?.dashboardId ? { dashboard_id: gateway.dashboardId } : {}),
    ...(!event.e2e && event.profile ? { profile: event.profile } : {}),
  };
  let payload = { aps: { 'content-available': 1 }, conduit: routing, ...(event.e2e ? { conduit_e2e: event.e2e } : {}) };
  // The phone pulls the change from its host either way: an envelope that
  // won't fit is dropped, never truncated.
  if (Buffer.byteLength(JSON.stringify(payload)) > MAX_NOTIFICATION_BYTES) payload = { aps: { 'content-available': 1 }, conduit: routing };
  return { payload, pushType: 'background', priority: 5, topic, expiration: nowSeconds + PHONE_BACKGROUND_TTL_S };
}

async function sendPhoneBackground(response, installation, event, gateway) {
  enforceRateLimit(`phone-background:${installation.id}`, PHONE_BACKGROUND_PER_HOUR, 60 * 60_000);
  const push = phoneBackgroundPushFor(event, gateway, { topic: config.topic });
  let result;
  // The token this push went to: the device can register a new one meanwhile.
  const sentToken = installation.deviceToken;
  if (!sentToken || !installation.active) return sendJson(response, 401, { error: 'unauthorized' });
  try {
    result = await apnsSend(sentToken, push);
  } catch (error) {
    console.error(JSON.stringify({ level: 'error', message: 'apns background send threw', error: error instanceof Error ? error.message : String(error) }));
    return sendJson(response, 502, { error: 'apns_unreachable' });
  }
  if (result.status === 410 || result.reason === 'BadDeviceToken' || result.reason === 'Unregistered') deactivateInstallationForToken(installation, sentToken);
  if (!result.ok) return sendJson(response, 502, { error: 'apns_rejected', reason: result.reason, status: result.status });
  return sendJson(response, 202, { accepted: true, delivered: true, background: true });
}

// An end-to-end encrypted event: the relay can't read the content, so the
// alert is the generic copy for the type (no profile or session context),
// `mutable-content` lets Conduit's Notification Service Extension decrypt
// and replace it on the phone, and the envelope rides along untouched.
// Threading and collapsing use the plugin's keyed thread token, scoped by
// gateway like the plaintext path.
function encryptedNotificationFor(event, preferences, { gatewayId, dashboardId, scopeToken }) {
  const generic = genericCopy(event.type);
  const completion = event.type === 'response.ready' || event.type === 'background_task.finished';
  const attention = waitsOnUser(event.type);
  const sound = event.level !== 'passive'
    && ((completion && preferences.completion_sound) || (attention && preferences.attention_sound !== false)
      || event.type === 'feed.report');
  const threadId = scopeToken(event.e2e.tok) ?? event.e2e.tok;
  const routing = {
    type: event.type,
    e2e: 1,
    ...(gatewayId ? { gateway_id: gatewayId } : {}),
    ...(dashboardId ? { dashboard_id: dashboardId } : {}),
  };
  const aps = {
    alert: { title: generic.title, body: generic.body },
    ...(sound ? { sound: apsSound(preferences) } : {}),
    ...(event.type === 'call.requested' ? { category: CALL_CATEGORY } : {}),
    ...(event.type === 'phone.changes' ? { category: PHONE_CHANGE_CATEGORY } : {}),
    ...levelAps(event),
    ...(event.type === 'response.ready' ? { 'content-available': 1 } : {}),
    'mutable-content': 1,
    'thread-id': threadId,
  };
  let payload = { aps, conduit_e2e: event.e2e, body: { conduit: routing }, conduit: routing };
  // Last guard: an envelope that would push the payload past APNs' cap is
  // dropped, never truncated. The phone shows the generic alert and a
  // clarify card is parked undeliverable.
  if (Buffer.byteLength(JSON.stringify(payload)) > MAX_NOTIFICATION_BYTES) {
    const { 'mutable-content': _unused, ...plainAps } = aps;
    payload = { aps: plainAps, body: { conduit: routing }, conduit: routing };
  }
  // A feed's reports thread by the feed (the envelope's token), each its own notification.
  const collapseId = event.type === 'feed.report'
    ? `${event.type}:${scopeToken(event.eventId) ?? event.eventId}`.slice(0, 64)
    : `${collapseKind(event.type)}:${threadId}`;
  return { collapseId, payload, threadId };
}

// The kind part of a push's collapse id: the pushes that end a turn share one.
function collapseKind(type) {
  return COMPLETION_TYPES.has(type) ? 'done' : type;
}

// The sound file a push that makes a sound names: the one picked in
// Conduit's Settings > Notifications, which Conduit ships in its bundle, or
// iOS's own. A Conduit without the file plays iOS's own.
function apsSound(preferences) {
  const name = preferences.notification_sound;
  return name !== 'default' && NOTIFICATION_SOUNDS.includes(name) ? `notification-${name}.wav` : 'default';
}

// The alert's level and its Lock Screen relevance (PUSH_LEVELS), for an
// event that gives one.
function levelAps(event) {
  return event.level ? { 'interruption-level': event.level, 'relevance-score': PUSH_LEVELS.get(event.level) } : {};
}

// `named`: the copy already names the bot ("Tap to talk to Cortana."), so
// the profile isn't said again.
function notificationContext(message, event, named = false) {
  const profile = named ? '' : profileName(event);
  const sessionId = String(event.sessionId ?? '').trim();
  const details = [profile && `Profile: ${profile}`, sessionId && `Session: ${shortSessionId(sessionId)}`].filter(Boolean);
  return details.length ? `${message}\n${details.join(' · ')}` : message;
}

function chatNamesTitle(genericTitle, event) {
  return event.type === 'response.ready' ? chatTitle(event) : `${genericTitle} · ${chatTitle(event)}`;
}

// The chat's title with where it lives (`place`: its scheduled job, the work
// a Bot Chat's answer is about, its project), as Conduit's
// NotificationCopy.chatTitle writes it: "Conduit · Fix the login bug"; the
// place alone for a chat titled only by its bot or with no title yet, and
// the chat's title alone when it already starts with the place (a run
// Hermes titled "Daily digest · Nov 29 08:00").
function chatTitle(event) {
  const chat = String(event.sessionTitle || '').trim();
  const place = String(event.place || '').trim();
  if (!place) return chat;
  if (!chat || chat.toLowerCase() === profileName(event).toLowerCase()) return place;
  return chat.toLowerCase().startsWith(place.toLowerCase()) ? chat : `${place} · ${chat}`;
}

// The place for a Full previews subtitle: nothing when the title says it.
function placeLine(event, title) {
  const place = String(event.place || '').trim();
  return place && !String(title || '').toLowerCase().includes(place.toLowerCase()) ? place : '';
}

// Which profile a push came from, as Conduit's NotificationCopy.profileLine
// says it: the bot's name, else the id capitalized, nothing for an unnamed default
// profile or when the title already ends with it (a Bot Chat's).
function profileLine(event, title) {
  const unnamedDefault = !profileGivenName(event) && String(event.profile || '').trim().toLowerCase() === 'default';
  const name = unnamedDefault ? '' : profileName(event);
  const shown = String(title || '').trim().toLowerCase();
  const lower = name.toLowerCase();
  if (!name || shown === lower || shown.endsWith(` · ${lower}`)) return '';
  return name;
}

// A profile as Conduit names it: its bot's name, else its id capitalized, and
// Hermes for the main one. A name that is only the id names it no more than
// the id.
function profileName(event) {
  const id = String(event.profile || '').trim();
  if (profileGivenName(event)) return profileGivenName(event);
  return id.toLowerCase() === 'default' ? 'Hermes' : id.slice(0, 1).toUpperCase() + id.slice(1);
}

function profileGivenName(event) {
  const named = String(event.profileName || '').trim();
  return named === String(event.profile || '').trim() ? '' : named;
}

function shortSessionId(sessionId) {
  return sessionId.length > 10 ? `…${sessionId.slice(-8)}` : sessionId;
}

function waitsOnUser(type) {
  return type === 'approval.needed' || type === 'input.needed' || type === 'call.requested' || type === 'phone.changes'
    || type === 'room.invite';
}

// `name`: the bot the push is from (profileName), so a call says "Cortana
// wants to talk" (issue 2540). A sealed push's is Hermes: the relay can't
// read it, and Conduit writes the copy over it on the phone.
function genericCopy(type, name = 'Hermes') {
  if (type === 'call.requested') return { title: `${name} wants to talk`, body: `Tap to talk to ${name}.` };
  if (type === 'phone.changes') return { title: `${name} has a change for you`, body: 'Tap to review it in Conduit.' };
  if (type === 'room.invite') return { title: 'Room invite', body: "Someone you've linked with invited you to a room." };
  if (type === 'feed.report') return { title: 'New report', body: 'One of your Inbox feeds has a new report.' };
  if (type === 'approval.needed') return { title: 'Approval needed', body: `${name} is waiting for your approval.` };
  if (type === 'input.needed') return { title: 'Input needed', body: `${name} needs your response before it can continue.` };
  if (type === 'turn.failed') return { title: 'Turn failed', body: 'A Hermes turn could not be completed.' };
  if (type === 'background_task.finished') return { title: 'Background task finished', body: 'A delegated task has finished.' };
  return { title: 'Response ready', body: `${name} has finished responding.` };
}

// Whether a type's generic copy names the bot, in its title or its body.
function namesBot(type) {
  const a = genericCopy(type, 'A');
  const b = genericCopy(type, 'B');
  return a.title !== b.title || a.body !== b.body;
}

// A kind the phone's preferences don't name yet (stored before it existed)
// takes its default, so one that's off until Conduit turns it on stays off.
function shouldDeliver(preferences, type) {
  if (!preferences.enabled) return false;
  const key = type.replace('.', '_');
  return (preferences[key] ?? preferenceDefault(key)) !== false;
}

function validateEvent(body) {
  const types = new Set(['approval.needed', 'input.needed', 'response.ready', 'turn.failed', 'background_task.finished', 'call.requested', 'location.requested', 'phone.changes', 'room.invite', 'feed.report', 'plugin.hello', 'notifications.clear']);
  if (!types.has(body.type)) throw httpError(400, 'invalid_event_type');
  const eventId = String(body.event_id ?? '');
  if (!/^[A-Za-z0-9:_-]{8,128}$/.test(eventId)) throw httpError(400, 'invalid_event_id');
  if (body.type === 'notifications.clear') {
    // Content-free and never sealed: validate the clear alone and ignore any
    // envelope or content fields beside it.
    const clear = validateClear(body.clear);
    const profile = cleanText(body.profile, 80);
    return {
      eventId,
      type: body.type,
      ...(profile ? { profile } : {}),
      pluginVersion: cleanIdentifier(body.plugin_version, 40),
      pluginCapabilities: validCapabilities(body.plugin_capabilities),
      clear,
    };
  }
  // How to wake the phone for a calendar change: plaintext routing beside
  // any envelope, alert unless said otherwise.
  const mode = body.type === 'phone.changes' ? validatePhoneMode(body.mode) : undefined;
  // How much a reply may interrupt (PUSH_LEVELS), readable beside any
  // envelope too.
  const level = LEVEL_TYPES.has(body.type) ? validatePushLevel(body.level) : undefined;
  // A call the Apple Watch isn't rung for (Settings' test call), readable
  // beside any envelope.
  const ringWatch = body.type === 'call.requested' && body.ring_watch === false ? false : undefined;
  if (body.e2e !== undefined && body.e2e !== null) {
    // An encrypted event carries no readable content: any plaintext content
    // fields beside the envelope are ignored, never forwarded.
    const e2e = validateEnvelope(body.e2e, eventId);
    return {
      eventId,
      type: body.type,
      pluginVersion: cleanIdentifier(body.plugin_version, 40),
      pluginCapabilities: validCapabilities(body.plugin_capabilities),
      e2e,
      ...(mode ? { mode } : {}),
      ...(level ? { level } : {}),
      ...(ringWatch === false ? { ringWatch } : {}),
      // The clarify request id the relay parks must be the one the
      // ciphertext is bound to (the envelope's `req`).
      clarify: body.type === 'input.needed' && e2e.req
        ? validateClarifyRouting(body.clarify, e2e.req)
        : undefined,
    };
  }
  const sessionId = cleanSessionKey(body.session_id);
  const chat = sessionId ? cleanSessionKey(body.chat) : undefined;
  const storedSessionId = sessionId ? cleanSessionKey(body.stored_session_id) : undefined;
  return {
    eventId,
    type: body.type,
    title: cleanText(body.title, 120),
    body: cleanPoints(body.body, BODY_MAX),
    sessionId,
    // The chat's first session, when compression moved it on (the plugin's
    // events.chat_root): routing only, for threading.
    ...(chat ? { chat } : {}),
    // The session a tap opens, when session_id is Hermes' routing key
    // (an approval's; notifier issue 2076).
    ...(storedSessionId ? { storedSessionId } : {}),
    profile: cleanText(body.profile, 80),
    // The bot's name as Conduit's Bots list shows it, when Hermes gave it one.
    profileName: cleanText(body.profile_name, 64),
    // The chat's title, for Chat names (#1415).
    sessionTitle: cleanText(body.session_title, 120),
    // Where the chat lives (the plugin's push_place), for Chat names too.
    ...(PLACE_TYPES.has(body.type) && cleanText(body.place, 60) ? { place: cleanText(body.place, 60) } : {}),
    gateway: cleanIdentifier(body.gateway, 80),
    pluginVersion: cleanIdentifier(body.plugin_version, 40),
    pluginCapabilities: validCapabilities(body.plugin_capabilities),
    decision: validateDecision(body.decision, body.type),
    call: body.type === 'call.requested' ? validateCall(body.call) : undefined,
    locate: body.type === 'location.requested' ? validateLocate(body.locate) : undefined,
    maps: body.type === 'location.requested' ? validateMaps(body.maps) : undefined,
    room: body.type === 'room.invite' ? validateRoom(body.room)
      : ROOM_REPLY_TYPES.has(body.type) ? validateReplyRoom(body.room) : undefined,
    feed: body.type === 'feed.report' ? validateFeed(body.feed) : undefined,
    ...(mode ? { mode } : {}),
    ...(level ? { level } : {}),
    ...(ringWatch === false ? { ringWatch } : {}),
    // A sealed event folds its slot into the envelope's thread token instead.
    ...(COMPLETION_TYPES.has(body.type) && typeof body.slot === 'string' && SLOT_PATTERN.test(body.slot)
      ? { slot: body.slot } : {}),
  };
}

// A notifications.clear's routing fields, mirroring the plugin's
// notifications_clear.validate: content-free, bounded, and refused without
// any identifier to clear by. Any e2e envelope or content fields are ignored.
function validateClear(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw httpError(400, 'invalid_clear');
  const kind = value.kind === undefined || value.kind === null ? 'completion' : value.kind;
  if (!CLEAR_KINDS.has(kind)) throw httpError(400, 'invalid_clear');
  const rawIds = value.session_ids === undefined || value.session_ids === null ? [] : value.session_ids;
  if (!Array.isArray(rawIds) || rawIds.length > 16) throw httpError(400, 'invalid_clear');
  const sessionIds = [];
  for (const item of rawIds) {
    const sessionId = cleanSessionKey(item);
    if (!sessionId) throw httpError(400, 'invalid_clear');
    if (!sessionIds.includes(sessionId)) sessionIds.push(sessionId);
  }
  let chat;
  if (value.chat !== undefined && value.chat !== null && value.chat !== '') {
    chat = cleanSessionKey(value.chat);
    if (!chat) throw httpError(400, 'invalid_clear');
  }
  let slot;
  if (value.slot !== undefined && value.slot !== null && value.slot !== '') {
    if (typeof value.slot !== 'string' || !SLOT_PATTERN.test(value.slot)) throw httpError(400, 'invalid_clear');
    slot = value.slot;
  }
  let requestId;
  if (value.request_id !== undefined && value.request_id !== null && value.request_id !== '') {
    if (typeof value.request_id !== 'string' || !CLEAR_REQUEST_ID_PATTERN.test(value.request_id)) throw httpError(400, 'invalid_clear');
    requestId = value.request_id;
  }
  let room;
  if (value.room !== undefined && value.room !== null && value.room !== '') {
    if (typeof value.room !== 'string' || !ROOM_ID_PATTERN.test(value.room)) throw httpError(400, 'invalid_clear');
    room = value.room;
  }
  let token;
  if (value.token !== undefined && value.token !== null && value.token !== '') {
    if (typeof value.token !== 'string' || !CLEAR_TOKEN_PATTERN.test(value.token)) throw httpError(400, 'invalid_clear');
    token = value.token;
  }
  if (!sessionIds.length && !chat && !slot && !requestId && !room) throw httpError(400, 'invalid_clear');
  return {
    kind,
    session_ids: sessionIds,
    ...(chat ? { chat } : {}),
    ...(slot ? { slot } : {}),
    ...(requestId ? { request_id: requestId } : {}),
    ...(room ? { room } : {}),
    ...(token ? { token } : {}),
  };
}

function validatePhoneMode(value) {
  if (value === undefined || value === null) return 'alert';
  if (!PHONE_CHANGE_MODES.has(value)) throw httpError(400, 'invalid_mode');
  return value;
}

// A level this relay doesn't know is ignored, never refused: a newer plugin
// may send one it can't set yet.
function validatePushLevel(value) {
  return typeof value === 'string' && PUSH_LEVELS.has(value) ? value : undefined;
}

// A location request's id, mirroring the plugin's events.push_event.
function validateLocate(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  return typeof value.id === 'string' && /^l_[A-Za-z0-9_-]{16,64}$/.test(value.id) ? { id: value.id } : undefined;
}

// A maps lookup's id (conduit_maps): the phone fetches the lookup from its
// host with it. Routing only, like a locate id.
function validateMaps(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  return typeof value.id === 'string' && /^m_[A-Za-z0-9_-]{16,64}$/.test(value.id) ? { id: value.id } : undefined;
}

// A feed report's feed, mirroring the plugin's events.sanitize_feed: its
// feed's and report's ids, else none (the notification still shows), and
// the feed's name and the report's severity when they're good.
function validateFeed(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  if (typeof value.id !== 'string' || !FEED_ID_PATTERN.test(value.id)) return undefined;
  if (typeof value.report !== 'string' || !REPORT_ID_PATTERN.test(value.report)) return undefined;
  const name = cleanText(value.name, 60);
  const severity = FEED_SEVERITIES.has(value.severity) ? value.severity : undefined;
  return { id: value.id, report: value.report, ...(name ? { name } : {}), ...(severity ? { severity } : {}) };
}

// The room an invite is for (Linked Rooms), mirroring the plugin's
// events.sanitize_room: its Link and id, else none (the notification still
// shows), and its name and who it's from when they're text.
function validateRoom(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  if (typeof value.link !== 'string' || !ROOM_LINK_PATTERN.test(value.link)) return undefined;
  if (typeof value.id !== 'string' || !ROOM_ID_PATTERN.test(value.id)) return undefined;
  const name = cleanText(value.name, 120);
  const from = cleanText(value.from, 64);
  return { link: value.link, id: value.id, ...(name ? { name } : {}), ...(from ? { from } : {}) };
}

// The group room a turn's push came from, when its host hosts it
// (hermes-conduit#2064), mirroring the plugin's events.room_reply_id: its
// id alone, which opens the room. A malformed one is dropped and the
// notification opens the turn's chat.
function validateReplyRoom(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  return typeof value.id === 'string' && ROOM_ID_PATTERN.test(value.id) ? { id: value.id } : undefined;
}

// The job a call request is about (#449), mirroring the plugin's
// sanitize_call. A malformed one is dropped: the notification still opens
// the event's session.
function validateCall(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  if (typeof value.id !== 'string' || !/^[A-Za-z0-9_-]{8,64}$/.test(value.id) || !CALL_KINDS.has(value.kind)) return undefined;
  if (!Array.isArray(value.session_ids)) return undefined;
  const sessionIds = [];
  for (const item of value.session_ids) {
    // Like the plugin (events.sanitize_call): one malformed id drops the call.
    const sessionId = cleanSessionKey(item);
    if (!sessionId) return undefined;
    if (!sessionIds.includes(sessionId)) sessionIds.push(sessionId);
  }
  // A call with no session has no chat to open; the plugin never sends one.
  if (!sessionIds.length) return undefined;
  const title = cleanText(value.title, 120);
  const reason = cleanText(value.reason, 200);
  // A scheduled job's run placed it: its chat takes no messages, so Conduit runs the call's requests in a new chat
  // (hermes-conduit issue 4376).
  const scheduled = value.scheduled === true ? { scheduled: true } : {};
  return { id: value.id, kind: value.kind, session_ids: sessionIds.slice(0, 4), ...(title ? { title } : {}), ...(reason ? { reason } : {}), ...scheduled };
}

function validCapabilities(value) {
  return Array.isArray(value)
    ? value.map((capability) => cleanIdentifier(capability, 40)).filter((capability) => capability !== undefined).slice(0, 16)
    : [];
}

// The `e2e` envelope is forwarded byte for byte, so it is validated
// strictly: only the known fields, each in its exact wire shape. A
// malformed envelope is a 400, never a fallback to plaintext.
// Defense in depth against replaying a captured envelope after the event-id
// ledger forgot it: the phone rejects anything older than 24 hours (or more
// than an hour ahead) itself; the relay refuses the same, with an extra hour
// of slack on the age. Ahead it takes exactly the phone's hour: an envelope
// further ahead is one the phone would only show as the generic banner, with
// nothing to open, so it's refused as e2e_clock_ahead and the plugin seals it
// again by the relay's clock, which this answer's Date header gives it (#524).
// Conduit's NotificationE2E.maxClockSkew is the same hour.
export const E2E_MAX_AGE_S = 25 * 60 * 60;
export const E2E_MAX_FUTURE_S = 60 * 60;

export function validateEnvelope(value, eventId, nowSeconds = Math.floor(Date.now() / 1000)) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw httpError(400, 'invalid_e2e');
  const { v, kid, msg, iat, tok, z, req, n, ct } = value;
  const valid = v === 1
    && typeof kid === 'string' && /^[0-9a-f]{32}$/.test(kid)
    && msg === eventId
    && Number.isSafeInteger(iat) && iat >= nowSeconds - E2E_MAX_AGE_S
    && typeof tok === 'string' && /^[0-9a-f]{16}$/.test(tok)
    && (z === 0 || z === 1)
    && typeof req === 'string' && /^([A-Za-z0-9_-]{4,128})?$/.test(req)
    && typeof n === 'string' && /^[A-Za-z0-9_-]{16}$/.test(n)
    && typeof ct === 'string' && /^[A-Za-z0-9_-]{22,}$/.test(ct) && ct.length <= E2E_MAX_CT_CHARS;
  if (!valid) throw httpError(400, 'invalid_e2e');
  if (iat > nowSeconds + E2E_MAX_FUTURE_S) throw httpError(400, 'e2e_clock_ahead');
  return { v, kid, msg, iat, tok, z, req, n, ct };
}

// Routing metadata for an encrypted clarify: the plugin-minted request id,
// the gateway's question ids (empty for a single question) and whether the
// card fit the envelope. Malformed metadata parks nothing. qids and card are
// routing hints only: a relay that alters them can at most make a question
// unanswerable, since each sealed answer is bound to its request and qid.
function validateClarifyRouting(value, boundRequestId) {
  if (!value || typeof value !== 'object') return undefined;
  if (value.request_id !== boundRequestId) throw httpError(400, 'invalid_e2e');
  const requestId = boundRequestId;
  const qids = [];
  for (const qid of Array.isArray(value.qids) ? value.qids : []) {
    if (typeof qid !== 'string' || !/^[A-Za-z0-9_-]{1,40}$/.test(qid)) continue;
    if (['__proto__', 'constructor', 'prototype'].includes(qid) || qids.includes(qid)) continue;
    qids.push(qid);
  }
  return { request_id: requestId, qids: qids.slice(0, 8), card: value.card !== false };
}

// Mirror the plugin's decision sanitization at the relay trust boundary.
// Two contracts, each bound to its event type:
// - approval: session-keyed, answered via the gateway's approval.respond;
//   choices whitelisted to the gateway's approval vocabulary.
// - clarify: keyed by a plugin-minted request id (the gateway's own clarify
//   id is unreachable to plugins), answered via this relay's /v1/decisions
//   endpoints. Choices are model-generated labels, so they are bounded but
//   deliberately not vocabulary-whitelisted.
// Anything malformed degrades to undefined and the notification ships as a
// routing stub.
function validateDecision(value, eventType) {
  if (!value || typeof value !== 'object') return undefined;
  const kind = cleanText(value.kind, 40);
  if (kind === 'approval' && eventType === 'approval.needed') {
    const sessionKey = cleanSessionKey(value.session_key);
    const description = cleanText(value.description, 500);
    if (!sessionKey || !description) return undefined;
    const allowed = new Set(['once', 'session', 'always', 'deny']);
    const choices = [...new Set(
      (Array.isArray(value.choices) ? value.choices : [])
        .map((choice) => cleanText(choice, 80))
        .filter((choice) => allowed.has(choice)),
    )];
    if (!choices.length) return undefined;
    // Its notification may Deny it through the host (hermes-conduit issue
    // 3548): routing, not content. A command never rides in plaintext.
    return { kind: 'approval', session_key: sessionKey, description, choices,
      ...(value.push_answers === true ? { push_answers: true } : {}) };
  }
  if (kind === 'clarify' && eventType === 'input.needed') {
    const requestId = typeof value.request_id === 'string' && /^[A-Za-z0-9_-]{4,128}$/.test(value.request_id)
      ? value.request_id
      : undefined;
    const question = cleanText(value.question, 500);
    if (!requestId || !question) return undefined;
    const choices = (Array.isArray(value.choices) ? value.choices : [])
      .map((choice) => cleanText(choice, 80))
      .filter((choice) => choice !== undefined)
      .slice(0, 8);
    // Batch decisions (plugin 0.3+) carry the FULL question set. It MUST
    // survive this boundary through the same shared sanitizer the
    // pending-decision store uses — dropping it here would silently reduce
    // every pushed batch to its collapsed first question. Deduplication and
    // bounds are inside the shared sanitizer.
    const questions = sanitizeBatchQuestions(value.questions);
    return {
      kind: 'clarify',
      request_id: requestId,
      question,
      ...(choices.length ? { choices } : {}),
      ...(questions.length ? { questions } : {}),
    };
  }
  return undefined;
}

function validateDeviceToken(value) {
  return validatedToken(value, 'invalid_device_token');
}

// A PushKit token: undefined when absent, null to clear it.
function validateVoipToken(value) {
  if (value === undefined || value === null) return value;
  return validatedToken(value, 'invalid_voip_token');
}

// The phone's location push token (startMonitoringLocationPushes), the same way.
function validateLocationToken(value) {
  if (value === undefined || value === null) return value;
  return validatedToken(value, 'invalid_location_token');
}

// The paired Watch's PushKit token, the same way.
function validateWatchVoipToken(value) {
  if (value === undefined || value === null) return value;
  return validatedToken(value, 'invalid_watch_voip_token');
}

function validatedToken(value, error) {
  const token = String(value ?? '').replace(/[<>\s]/g, '').toLowerCase();
  if (!/^[0-9a-f]{64,200}$/.test(token)) throw httpError(400, error);
  return token;
}

// A clarify answer, kept whole or refused, never cut: a cut sealed answer
// no longer opens, and a cut plaintext one isn't what the user wrote.
// - An encrypted answer is opaque base64url, kept whole (never trimmed) and
//   only for the strict wire shape. One with the sealed header that is too
//   long is `413 answer_too_large`; one whose ciphertext is too short to
//   hold its tag is `400 invalid_answer`.
// - Anything else, including plaintext that merely starts like one, is an
//   ordinary answer (the plugin of an encrypted pairing rejects it): control
//   characters become spaces and it is trimmed; over MAX_ANSWER_CHARS it is
//   `413 answer_too_large`. Empty once trimmed, it is `400 invalid_answer`,
//   unless `blank` allows it: one question of a batch left blank.
function validAnswer(value, { blank = false } = {}) {
  if (typeof value !== 'string') throw httpError(400, 'invalid_answer');
  if (E2E_ANSWER_SHAPE.test(value)) {
    if (E2E_ANSWER_PATTERN.test(value) && value.length <= E2E_MAX_ANSWER_CHARS) return value;
    // Only the ciphertext's length can fail the pattern here.
    const tooShort = value.length - value.lastIndexOf('.') - 1 < 22;
    throw tooShort ? httpError(400, 'invalid_answer') : httpError(413, 'answer_too_large');
  }
  const answer = value.replace(/[\u0000-\u001f]/g, ' ').trim();
  if (!answer) {
    if (blank) return '';
    throw httpError(400, 'invalid_answer');
  }
  if (answer.length > MAX_ANSWER_CHARS) throw httpError(413, 'answer_too_large');
  return answer;
}

function cleanText(value, max) {
  return typeof value === 'string' ? value.replace(/[\u0000-\u001f]/g, ' ').trim().slice(0, max) || undefined : undefined;
}

// cleanText counted in characters (code points), as the plugin counts a body,
// so a cut never splits an emoji's surrogate pair.
function cleanPoints(value, max) {
  return typeof value === 'string' ? [...value.replace(/[\u0000-\u001f]/g, ' ').trim()].slice(0, max).join('') || undefined : undefined;
}

function cleanIdentifier(value, max) {
  return typeof value === 'string' && /^[A-Za-z0-9:_.\/-]+$/.test(value) ? value.slice(0, max) : undefined;
}

// A session key, whole, or undefined (see SESSION_KEY_MAX_BYTES).
function cleanSessionKey(value) {
  return typeof value === 'string' && value && value.isWellFormed() && !/[\u0000-\u001f\u007f]/.test(value)
    && Buffer.byteLength(value) <= SESSION_KEY_MAX_BYTES ? value : undefined;
}

function readJson(request, maxChars = 32_768) {
  return new Promise((resolve, reject) => {
    let data = '';
    request.setEncoding('utf8');
    request.on('data', (chunk) => {
      data += chunk;
      if (data.length > maxChars) { reject(httpError(413, 'payload_too_large')); request.destroy(); }
    });
    request.on('end', () => {
      if (!data) { resolve({}); return; }
      let parsed;
      try { parsed = JSON.parse(data); } catch { reject(httpError(400, 'invalid_json')); return; }
      // Deliberate contract: every route reads named fields, so ONLY a JSON
      // object is a valid body. A top-level null/array/string/number is a
      // client mistake — rejected as invalid_json rather than silently
      // normalized to {} (which would turn a malformed request into a
      // successful no-field operation).
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        reject(httpError(400, 'invalid_json'));
        return;
      }
      resolve(parsed);
    });
    request.on('error', reject);
  });
}

function sendJson(response, status, body) {
  if (response.headersSent) return;
  const encoded = JSON.stringify(body);
  response.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'content-length': Buffer.byteLength(encoded), 'cache-control': 'no-store', 'x-content-type-options': 'nosniff' });
  response.end(encoded);
}

function createRateLimiter({ maxBuckets, failClosed }) {
  const buckets = new Map();
  let lastSweepAt = 0;
  return function limit(key, maximum, windowMs) {
    const now = Date.now();
    const full = buckets.size >= maxBuckets;
    if ((full || buckets.size > 10_000) && now - lastSweepAt > (full ? 5_000 : 30_000)) {
      lastSweepAt = now;
      for (const [limitKey, entry] of buckets) {
        if (entry.resetAt <= now) buckets.delete(limitKey);
      }
    }
    const value = buckets.get(key);
    if (!value || value.resetAt <= now) {
      if (!value && buckets.size >= maxBuckets) {
        if (!failClosed) return;
        const fullError = httpError(429, 'rate_limited');
        fullError.limitsFull = true;
        throw fullError;
      }
      buckets.set(key, { count: 1, resetAt: now + windowMs });
      return;
    }
    value.count += 1;
    if (value.count > maximum) throw httpError(429, 'rate_limited');
  };
}

function enforceRateLimit(key, maximum, windowMs) {
  limits(key, maximum, windowMs);
}

function enforcePublicRateLimit(key, maximum, windowMs) {
  publicLimits(key, maximum, windowMs);
}

// Process-wide admission budgets reserve capacity for each class of action,
// so a flood of one kind cannot starve the others. Sizes live in limits.mjs.
function enforceRegistrationBudget() {
  enforceRateLimit('registration-global', config.budgets.registrationsPerMinute, 60_000);
}

function enforceEventBudget() {
  enforceRateLimit('event-global', config.budgets.eventsPerMinute, 60_000);
}

function enforceDeviceChangeBudget() {
  enforceRateLimit('device-change-global', config.budgets.deviceChangesPerMinute, 60_000);
}

function enforceDecisionBudget() {
  enforceRateLimit('decision-global', config.budgets.decisionActionsPerMinute, 60_000);
}

// Each host holds its user to their own call limits; this backstops one that
// doesn't, per installation over 24 hours.
function enforceCallCeiling(installationId) {
  try {
    enforceRateLimit(`call:${installationId}`, config.callLimits.callsPerInstallationPerDay, CALL_WINDOW_MS);
  } catch (error) {
    if (error?.status === 429 && !error.limitsFull) throw httpError(429, 'call_limit');
    throw error;
  }
}

function enforceRevocationBudget() {
  enforceRateLimit('revocation-global', config.budgets.revocationsPerMinute, 60_000);
}

function clientAddress(request) {
  // Only the entries the trusted proxies appended count: earlier ones are
  // whatever the client sent, so taking the first would let anyone pick
  // their own rate-limit bucket.
  if (config.proxyHops > 0) {
    const forwarded = String(request.headers['x-forwarded-for'] ?? '').split(',').map((entry) => entry.trim());
    const address = forwarded.length >= config.proxyHops ? forwarded[forwarded.length - config.proxyHops] : '';
    if (isIP(address)) return address;
  }
  return request.socket.remoteAddress ?? 'unknown';
}

// The network a public challenge burst is counted against: one IPv6 host
// commonly holds a /64 or /48 and an IPv4 /24 is one hosting block, so
// counting each address alone lets one party spread token challenges across
// addresses (mirroring mailbox/src/server.mjs registrationNetwork).
export function clientNetwork(address) {
  const bare = String(address).replace(/%.*$/, '');
  if (isIP(bare) === 4) return `${bare.split('.').slice(0, 3).join('.')}.0/24`;
  if (isIP(bare) !== 6) return bare;
  const hex = bare.toLowerCase().replace(/(\d+)\.(\d+)\.(\d+)\.(\d+)$/,
    (_, a, b, c, d) => `${((a << 8) | b).toString(16)}:${((c << 8) | d).toString(16)}`);
  const [head, tail] = hex.split('::');
  const groups = (part) => (part ? part.split(':') : []);
  const full = tail === undefined ? groups(head)
    : [...groups(head), ...Array(8 - groups(head).length - groups(tail).length).fill('0'), ...groups(tail)];
  const values = full.map((group) => parseInt(group, 16));
  if (values.slice(0, 5).every((value) => value === 0) && values[5] === 0xffff) {
    return `${values[6] >> 8}.${values[6] & 0xff}.${values[7] >> 8}.0/24`;
  }
  return `${values.slice(0, 3).map((value) => value.toString(16)).join(':')}::/48`;
}

function httpError(status, code) {
  const error = new Error(code);
  error.status = status;
  return error;
}

// Parameterize per-resource identifiers so access logs leave out installation,
// gateway, ring, decision, watch-grant, call, and crash-report IDs.
export function safePath(value, baseUrl = config?.publicUrl ?? 'https://relay.invalid') {
  try {
    return new URL(value ?? '/', baseUrl).pathname
      .replace(/^\/v1\/rings\/[^/]+/, '/v1/rings/:id')
      .replace(/^\/v1\/installations\/[^/]+\/gateways\/[^/]+/, '/v1/installations/:id/gateways/:id')
      .replace(/^\/v1\/installations\/[^/]+/, '/v1/installations/:id')
      .replace(/^\/v1\/decisions\/[^/]+/, '/v1/decisions/:id')
      .replace(/^\/v1\/watch-tools\/grants\/[^/]+\/(calls|results)\/[^/]+/, '/v1/watch-tools/grants/:id/$1/:id')
      .replace(/^\/v1\/watch-tools\/grants\/[^/]+/, '/v1/watch-tools/grants/:id')
      .replace(/^\/v1\/watch-audio\/[^/]+/, '/v1/watch-audio/:id')
      .replace(/^\/v1\/crash-reports\/[^/]+/, '/v1/crash-reports/:id');
  } catch {
    return '/invalid';
  }
}

function readConfig() {
  const required = ['PUBLIC_URL', 'DATA_PATH', 'APNS_KEY_PATH', 'APNS_KEY_ID', 'APNS_TEAM_ID', 'APNS_TOPIC'];
  for (const name of required) if (!process.env[name]) throw new Error(`${name} is required.`);
  const publicUrl = new URL(process.env.PUBLIC_URL);
  if (publicUrl.protocol !== 'https:') throw new Error('PUBLIC_URL must use HTTPS.');
  // The APNs test seams fake delivery (and the capture writes every payload
  // to disk), so a relay refuses to start with them unless the test suite
  // says it's a test.
  const seams = ['APNS_MODE', 'APNS_CAPTURE_PATH', 'APNS_VOIP_FAILURE', 'APNS_FAIL_FIRST', 'APNS_SEND_DELAY_MS'].filter((name) => process.env[name]);
  if (seams.length && process.env.RELAY_TEST_SEAMS !== '1') {
    throw new Error(`${seams.join(', ')} ${seams.length > 1 ? 'are test settings' : 'is a test setting'}; unset it for a real relay.`);
  }
  const proxyHops = process.env.TRUST_PROXY && /^\d{1,2}$/.test(process.env.TRUST_PROXY) ? Number(process.env.TRUST_PROXY) : process.env.TRUST_PROXY ? NaN : 0;
  if (!Number.isInteger(proxyHops) || proxyHops > 10) {
    throw new Error('TRUST_PROXY must be the number of reverse proxies in front of the relay (0 to 10).');
  }
  let apnsOrigin;
  if (process.env.APNS_ORIGIN !== undefined) {
    // Fail at boot, not on the first real send: a mistyped origin would
    // otherwise silently turn every push into a 502 until someone notices.
    apnsOrigin = new URL(process.env.APNS_ORIGIN);
    if (apnsOrigin.protocol !== 'https:') throw new Error('APNS_ORIGIN must use HTTPS.');
  }
  return {
    host: process.env.HOST || '127.0.0.1',
    port: Number(process.env.PORT || 9120),
    publicUrl: publicUrl.toString().replace(/\/$/, ''),
    dataPath: process.env.DATA_PATH,
    keyPath: process.env.APNS_KEY_PATH,
    keyId: process.env.APNS_KEY_ID,
    teamId: process.env.APNS_TEAM_ID,
    topic: process.env.APNS_TOPIC,
    // The Apple Watch app's bundle id, whose `.voip` topic rings the Watch.
    watchTopic: process.env.APNS_WATCH_TOPIC || `${process.env.APNS_TOPIC}.watchkitapp`,
    // Optional origin override (default: production APNs). Test seam for the
    // REAL transport: pointing it at a closed port exercises the actual
    // ClientHttp2Session failure path end to end, which the APNS_MODE seams
    // (they bypass ApnsClient entirely) cannot.
    origin: apnsOrigin,
    // How many reverse proxies sit in front of the relay; each appends the
    // address it saw to X-Forwarded-For.
    proxyHops,
    // Test seams: shorter Watch tool waits, so the e2e suite can run the
    // timeouts. Unset in production.
    watchWaits: {
      ...optionalMilliseconds('WATCH_CALL_WAIT_MS', 'callWaitMs'),
      ...optionalMilliseconds('WATCH_HOST_POLL_WAIT_MS', 'hostPollWaitMs'),
      ...optionalMilliseconds('WATCH_HOST_GONE_MS', 'hostGoneMs'),
    },
    // Test seam: a shorter idle cut for live Watch audio.
    ...optionalMilliseconds('WATCH_AUDIO_IDLE_MS', 'watchAudioIdleMs'),
    // `required` (default) or `optional` while phones without token proof
    // still need to register (token-proof.mjs).
    tokenProof: tokenProofModeFromEnv(process.env),
    ...limitsFromEnv(process.env),
  };
}

// Loading the store only reads, so a data directory the relay can't write
// would pass /healthz and fail the first registration instead. A Compose bind
// mount Docker created itself is root's, while the image runs as node.
function assertDataDirectoryWritable(dataPath) {
  const directory = dirname(dataPath);
  const probe = `${dataPath}.${process.pid}.probe`;
  try {
    mkdirSync(directory, { recursive: true, mode: 0o700 });
    writeFileSync(probe, '', { flag: 'wx', mode: 0o600 });
    unlinkSync(probe);
  } catch (error) {
    const uid = process.getuid?.();
    throw new Error(`DATA_PATH directory ${directory} is not writable${uid === undefined ? '' : ` by uid ${uid}`} (${error?.code ?? error}). `
      + 'With the Compose file, create it owned by the image\'s node user first: mkdir -p data && sudo chown 1000:1000 data');
  }
}

function optionalMilliseconds(name, key) {
  const raw = process.env[name];
  if (raw === undefined || raw.trim() === '') return {};
  const value = Number(raw.trim());
  if (!Number.isSafeInteger(value) || value <= 0) throw new Error(`${name} must be a positive integer.`);
  return { [key]: value };
}

export { callPushFor, clearPushFor, clearPushesFor, locationPushFor, notificationFor, phoneBackgroundPushFor, settlePushFor, shouldDeliver, validateClear, validateEvent, validateDecision };
