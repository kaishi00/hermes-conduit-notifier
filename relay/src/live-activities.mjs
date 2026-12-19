// Lock Screen progress for a running Hermes turn (hermes-conduit #605).
//
// Conduit starts a Live Activity when the user sends a turn and registers its
// ActivityKit push token here under the chat's session ids. The Hermes
// plugin reports the turn's progress for a session id (POST /v1/live-activity),
// and the relay turns it into a `liveactivity` push to that token.
//
// What crosses the relay is coarse on purpose: a phase, a tool category from
// a fixed list, a tool count and a context percentage. iOS renders Live
// Activity payloads itself, so they can't be sealed end to end like
// notifications; the chat's title and anything about the turn's content stay
// on the phone (the activity's static attributes). Nothing here is persisted:
// a restart forgets every registration and the activities go stale on the
// phone (Conduit sets a stale date), which is all that is lost.
//
// A turn can end before the phone has registered its activity: Conduit
// registers a moment after the turn starts, and later still when it was
// suspended right after sending (or the request failed and it tries again
// once it is back on screen). The relay keeps such an end for the chat, and
// a registration whose activity started before it gets the end at once,
// instead of the Lock Screen counting up on a finished turn for hours. An
// activity that started after it (the chat's next turn) is left alone.
//
// A turn sent from another of the user's devices (Conduit for desktop) has
// no activity the phone started, so the plugin's reports for it carry a
// `start` and the relay starts one with the phone's ActivityKit push-to-start
// token (hermes-conduit #3605). Its attributes say nothing the relay may not
// see: the chat's title, the bot's name and where the chat lives ride in
// `sealed`, the plugin's end-to-end envelope, which only the phone (the app
// and its widget extension) opens. The phone then registers the started
// activity's own push token like any other, and the newest state reported
// meanwhile goes to it at once; an end reported meanwhile is kept for it as
// above. A chat gets one started activity per turn: further starts for it are
// only updates until that turn ends.
//
// One phone can pair with several gateways, and the phone's registration
// doesn't say which one runs the chat. The first gateway to report on an
// activity owns it: reports from any other gateway on the same phone are
// answered `tracked: false` and never reach the card (notifier issue 156).
// A gateway's session ids are its own, so a second gateway only reaches a
// card by naming another's session id.

export const LIVE_ACTIVITIES_CAPABILITY = 'live-activities';
// The relay starts a card for a turn sent from another device (#3605).
export const LIVE_ACTIVITY_STARTS_CAPABILITY = 'live-activity-starts';

// An ActivityKit activity runs for at most 8 hours, then iOS ends it.
export const ACTIVITY_TTL_MS = 8 * 60 * 60 * 1000;
// Updates of one activity closer together than this are merged: the latest
// state goes out when the interval is up. Ends go out at once.
export const MIN_UPDATE_INTERVAL_MS = 5_000;
// An activity whose last update is this old shows as stale on the phone.
export const STALE_AFTER_S = 15 * 60;
// A finished turn stays on the Lock Screen this long.
export const DISMISS_AFTER_END_S = 5 * 60;
// An update nobody received within this long isn't worth delivering.
const UPDATE_EXPIRY_S = 5 * 60;

export const PHASES = new Set(['thinking', 'tool', 'approval', 'input']);
export const ENDS = new Set(['done', 'failed', 'stopped']);
export const TOOL_CATEGORIES = new Set([
  'tool', 'terminal', 'code', 'files', 'web', 'browser', 'agents', 'memory', 'images', 'audio',
  'planning', 'schedule', 'messages', 'skills', 'connector', 'phone', 'home',
]);
const MAX_SESSION_IDS = 6;
// How long ago a reported end or a registered activity's start may say it
// was, in seconds.
const MAX_AGO_S = ACTIVITY_TTL_MS / 1000;
// Tries at an end push before the activity is given up on.
const END_ATTEMPTS = 3;
const SESSION_ID_PATTERN = /^[A-Za-z0-9:_.\/-]{1,128}$/;
// The ActivityAttributes type a start names: Conduit's HermesTurnAttributes.
export const ATTRIBUTES_TYPE = 'HermesTurnAttributes';
// The alert a start must carry (iOS lights the screen and shows the card).
// Keys of Conduit's Localizable table, so the phone words it in its language
// and nothing about the turn crosses here; no sound.
export const START_ALERT_TITLE_KEY = 'Started from your computer';
export const START_ALERT_BODY_KEY = 'Hermes is working on the message you sent from Conduit for desktop.';
// The plugin's sealed details (e2e.py's envelope); the title is cut short
// before it is sealed, so a few hundred characters always do. The same cap
// as e2e.py MAX_CT_CHARS, so nothing the plugin seals is dropped here.
const MAX_SEALED_CT_CHARS = 2_600;
// APNs rejects Live Activity payloads above 4,096 bytes; keep a safety margin
// and drop `sealed` as fallback if the serialized start payload exceeds it.
export const MAX_START_PAYLOAD_BYTES = 3_800;
const LANGUAGE_PATTERN = /^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,2}$/;
const TOKEN_GONE = new Set(['BadDeviceToken', 'Unregistered', 'DeviceTokenNotForTopic', 'ExpiredToken']);

export class LiveActivities {
  constructor({
    maxActivities, maxPerInstallation, send, now = Date.now, minIntervalMs = MIN_UPDATE_INTERVAL_MS, warn = () => {},
    startTokenFor = () => null, startTokenGone = () => {},
  }) {
    this.maxActivities = maxActivities;
    this.maxPerInstallation = maxPerInstallation;
    this.send = send;
    // The phone's push-to-start token and language ({ token, language }), or
    // null; and what to do when APNs says that token is gone.
    this.startTokenFor = startTokenFor;
    this.startTokenGone = startTokenGone;
    this.now = now;
    this.minIntervalMs = minIntervalMs;
    this.warn = warn;
    // token -> activity; installationId -> Set(token); `${installationId}\n${sessionId}` -> token
    this.activities = new Map();
    this.byInstallation = new Map();
    this.bySession = new Map();
    // `${installationId}\n${sessionId}` -> { state, end, endedAt }: ends
    // reported while no activity of the chat was registered.
    this.unwatchedEnds = new Map();
    // `${installationId}\n${sessionId}` -> { startedAt, state, gatewayId }:
    // activities the relay started whose own token the phone hasn't
    // registered yet.
    this.started = new Map();
  }

  get size() {
    return this.activities.size;
  }

  // The phone started an activity for a chat known under `sessionIds`,
  // `startedAgoS` seconds ago (unknown from an older Conduit).
  register(installationId, token, sessionIds, { startedAgoS } = {}) {
    this.sweep();
    // Another installation's live activity token cannot be stolen or evicted.
    const previous = this.activities.get(token);
    if (previous && previous.installationId !== installationId) {
      this.warn('live activity token already registered elsewhere; left out', {});
      return null;
    }
    // The phone registering the same activity again (a retry, Conduit back
    // on screen) keeps the gateway that owns it.
    const owner = previous?.installationId === installationId ? previous.gatewayId : null;
    // Without a start (an older Conduit's retry), the same card keeps the
    // score it was first given, so it never jumps above a newer turn's.
    const knownScore = previous?.installationId === installationId ? previous.relevanceScore : undefined;
    this.remove(token);
    const activity = {
      token,
      installationId,
      sessionIds: [...new Set(sessionIds)].slice(0, MAX_SESSION_IDS),
      registeredAt: this.now(),
      // Its relevance score: the turn's start in seconds since 1970, as
      // Conduit gives it (the registration stands in for an older Conduit's
      // unknown start), so the newest turn's card sits on top.
      relevanceScore: typeof startedAgoS === 'number'
        ? Math.floor((this.now() - startedAgoS * 1000) / 1000)
        : knownScore ?? Math.floor(this.now() / 1000),
      lastSentAt: 0,
      pending: null,
      timer: null,
      sending: false,
      ending: false,
      endAttempts: 0,
      // The gateway that owns it, once one has reported (see the top).
      gatewayId: owner ?? null,
    };
    const tokens = this.byInstallation.get(installationId) ?? new Set();
    // The oldest goes first: a phone shows only a few at once anyway.
    while (tokens.size >= this.maxPerInstallation) this.remove(tokens.values().next().value);
    while (this.activities.size >= this.maxActivities) this.remove(this.activities.keys().next().value);
    this.activities.set(token, activity);
    tokens.add(token);
    this.byInstallation.set(installationId, tokens);
    // A newer registration for the same chat takes the id over.
    for (const sessionId of activity.sessionIds) this.bySession.set(sessionKey(installationId, sessionId), token);
    this.endIfEnded(activity, startedAgoS);
    this.takeStarted(activity);
    return activity;
  }

  // The phone registered the activity the relay started for this chat: it
  // gets the newest state reported since (an end kept for it comes first),
  // and belongs to the gateway that asked for the start.
  takeStarted(activity) {
    for (const sessionId of activity.sessionIds) {
      const key = sessionKey(activity.installationId, sessionId);
      const started = this.started.get(key);
      if (!started) continue;
      this.started.delete(key);
      if (activity.pending?.end) continue;
      activity.gatewayId ??= started.gatewayId ?? null;
      activity.pending = { state: started.state };
      this.schedule(activity);
    }
  }

  // The chat's turn ended before this activity was registered: the end goes
  // out now. Only an end after the activity started counts; without its
  // start (an older Conduit) nothing is assumed.
  endIfEnded(activity, startedAgoS) {
    if (typeof startedAgoS !== 'number') return;
    const now = this.now();
    const startedAt = now - startedAgoS * 1000;
    for (const sessionId of activity.sessionIds) {
      const key = sessionKey(activity.installationId, sessionId);
      const ended = this.unwatchedEnds.get(key);
      if (!ended || now - ended.endedAt > ACTIVITY_TTL_MS || ended.endedAt < startedAt) continue;
      this.unwatchedEnds.delete(key);
      activity.gatewayId = ended.gatewayId ?? null;
      activity.pending = { state: ended.state, end: ended.end };
      this.schedule(activity);
      return;
    }
  }

  rememberEnd(key, state, end, endedAt, gatewayId) {
    this.unwatchedEnds.delete(key);
    this.unwatchedEnds.set(key, { state, end, endedAt, gatewayId: gatewayId ?? null });
    const now = this.now();
    for (const [old, ended] of this.unwatchedEnds) {
      // Insertion order: the oldest first.
      if (this.unwatchedEnds.size <= this.maxActivities && now - ended.endedAt <= ACTIVITY_TTL_MS) break;
      this.unwatchedEnds.delete(old);
    }
  }

  // The phone ended the activity (or the token stopped working). Only the
  // installation that registered it may remove it by name.
  unregister(installationId, token) {
    const activity = this.activities.get(token);
    if (!activity || activity.installationId !== installationId) return false;
    this.remove(token);
    return true;
  }

  // The activity for a chat, if `gatewayId` may reach it: one no gateway
  // has reported on yet, or one this gateway owns. Without a gateway id
  // (an in-process caller) the owner isn't checked.
  find(installationId, sessionId, gatewayId) {
    const token = this.bySession.get(sessionKey(installationId, sessionId));
    const activity = token ? this.activities.get(token) : undefined;
    if (!activity) return undefined;
    if (this.now() - activity.registeredAt > ACTIVITY_TTL_MS) {
      this.remove(token);
      return undefined;
    }
    if (!ownedBy(activity, gatewayId)) return undefined;
    return activity;
  }

  // A progress report from the host; an end may come `endedAgoS` seconds
  // after the turn ended (a retry). Returns whether the phone is watching.
  // Only an end that says when the turn ended is kept for a late
  // registration: an older plugin's, retried, could look newer than the
  // chat's next turn.
  // A report from a gateway that doesn't own the chat's activity is answered
  // as unwatched and leaves the activity, and an end kept for it, alone.
  // A report with `start` (a turn sent from another device) starts an
  // activity when the phone has none for the chat (see the top).
  report(installationId, sessionId, state, end, { endedAgoS, gatewayId, start } = {}) {
    const key = sessionKey(installationId, sessionId);
    const activity = this.find(installationId, sessionId, gatewayId);
    if (!activity) {
      // Another gateway's card: nothing of it is touched.
      if (this.bySession.has(key)) return false;
      let started = this.liveStart(key);
      // A start the phone never registered within the push's expiry (it was
      // out of reach, so APNs dropped it) is forgotten: the report is
      // answered as unwatched, and the plugin's next one asks again.
      if (started && !end && this.now() - started.sentAt > UPDATE_EXPIRY_S * 1000
          && ownedBy(started, gatewayId)) {
        this.started.delete(key);
        started = undefined;
      }
      if (started) {
        if (!ownedBy(started, gatewayId)) return false;
        if (!end) {
          started.state = state;
          return true;
        }
        // Its end is kept below for the token the phone hasn't sent yet.
        this.started.delete(key);
      } else if (start && !end && this.startActivity(installationId, sessionId, state, start, gatewayId)) {
        return true;
      }
      const kept = this.unwatchedEnds.get(key);
      if (kept && !ownedBy(kept, gatewayId)) return false;
      // Kept for an activity registered late. A report without an end is
      // the chat's next turn, which the older end mustn't reach.
      if (end && endedAgoS !== undefined) this.rememberEnd(key, state, end, this.now() - endedAgoS * 1000, gatewayId);
      else this.unwatchedEnds.delete(key);
      return false;
    }
    if (gatewayId && !activity.gatewayId) activity.gatewayId = gatewayId;
    this.unwatchedEnds.delete(key);
    // Once the end is on its way, nothing after it may overtake it.
    if (activity.ending || activity.pending?.end) return true;
    activity.pending = { state, end };
    this.schedule(activity);
    return true;
  }

  // The chat's activity the relay started, while the phone could still
  // register it.
  liveStart(key) {
    const started = this.started.get(key);
    if (!started) return undefined;
    if (this.now() - started.startedAt > ACTIVITY_TTL_MS) {
      this.started.delete(key);
      return undefined;
    }
    return started;
  }

  // Starts the chat's activity with the phone's push-to-start token; false
  // when the phone gave none.
  startActivity(installationId, sessionId, state, start, gatewayId) {
    const startToken = this.startTokenFor(installationId);
    if (!startToken?.token) return false;
    const now = this.now();
    const startedAt = now - (start.startedAgoS ?? 0) * 1000;
    const key = sessionKey(installationId, sessionId);
    this.started.delete(key);
    this.started.set(key, { startedAt, sentAt: now, state, gatewayId: gatewayId ?? null });
    for (const [old, kept] of this.started) {
      // Insertion order: the oldest first.
      if (this.started.size <= this.maxActivities && now - kept.startedAt <= ACTIVITY_TTL_MS) break;
      this.started.delete(old);
    }
    const push = liveActivityStartPush(state, {
      sessionId, sealed: start.sealed, startedAtSeconds: Math.floor(startedAt / 1000), language: startToken.language,
    }, { nowSeconds: Math.floor(now / 1000) });
    Promise.resolve()
      .then(() => this.send(startToken.token, push))
      .then((result) => {
        if (!result || result.ok) return;
        this.warn('live activity start refused', { status: result.status, reason: result.reason });
        // Nothing to register: later reports may try again.
        if (this.started.get(key)?.startedAt === startedAt) this.started.delete(key);
        if (result.status === 410 || TOKEN_GONE.has(result.reason)) this.startTokenGone(installationId, startToken.token);
      })
      .catch((error) => {
        this.warn('live activity start failed', { error: error instanceof Error ? error.message : String(error) });
        if (this.started.get(key)?.startedAt === startedAt) this.started.delete(key);
      });
    return true;
  }

  schedule(activity) {
    if (activity.pending?.end) {
      clearTimeout(activity.timer);
      activity.timer = null;
      // An end waits for the update in flight (it settles and reschedules),
      // so APNs never gets the end before the last update.
      this.flush(activity);
      return;
    }
    // The send in flight schedules the rest when it settles.
    if (activity.sending || activity.timer) return;
    const wait = activity.lastSentAt + this.minIntervalMs - this.now();
    if (wait <= 0) {
      this.flush(activity);
      return;
    }
    activity.timer = setTimeout(() => {
      activity.timer = null;
      this.flush(activity);
    }, wait);
    activity.timer.unref?.();
  }

  flush(activity) {
    // A registration that replaced this one (same token) isn't ours to send.
    if (!activity.pending || this.activities.get(activity.token) !== activity) return;
    // The send in flight reschedules the rest when it settles.
    if (activity.sending) return;
    const { state, end } = activity.pending;
    activity.pending = null;
    activity.lastSentAt = this.now();
    activity.sending = true;
    if (end) activity.ending = true;
    const push = liveActivityPush(state, end, { nowSeconds: Math.floor(this.now() / 1000), relevanceScore: activity.relevanceScore });
    let delivered = false;
    let gone = false;
    Promise.resolve()
      .then(() => this.send(activity.token, push))
      .then((result) => {
        if (result && !result.ok) {
          this.warn('live activity push refused', { status: result.status, reason: result.reason });
          gone = result.status === 410 || TOKEN_GONE.has(result.reason);
        } else {
          delivered = true;
        }
      })
      .catch((error) => this.warn('live activity push failed', { error: error instanceof Error ? error.message : String(error) }))
      .finally(() => {
        activity.sending = false;
        // Re-registered under the same token meanwhile: the new
        // registration is left alone.
        if (this.activities.get(activity.token) !== activity) return;
        if (gone) {
          this.remove(activity.token);
          return;
        }
        if (end) {
          // The end is kept until APNs took it: a failed one is tried again
          // a few times before the activity's stale date has to do.
          activity.endAttempts = (activity.endAttempts ?? 0) + 1;
          if (delivered || activity.endAttempts >= END_ATTEMPTS) {
            this.remove(activity.token);
            return;
          }
          activity.pending = { state, end };
          activity.timer = setTimeout(() => {
            activity.timer = null;
            this.flush(activity);
          }, this.minIntervalMs);
          activity.timer.unref?.();
          return;
        }
        if (activity.pending) this.schedule(activity);
      });
  }

  remove(token) {
    const activity = this.activities.get(token);
    if (!activity) return;
    clearTimeout(activity.timer);
    activity.timer = null;
    this.activities.delete(token);
    const tokens = this.byInstallation.get(activity.installationId);
    tokens?.delete(token);
    if (tokens && tokens.size === 0) this.byInstallation.delete(activity.installationId);
    for (const sessionId of activity.sessionIds) {
      const key = sessionKey(activity.installationId, sessionId);
      if (this.bySession.get(key) === token) this.bySession.delete(key);
    }
  }

  removeInstallation(installationId) {
    for (const token of [...(this.byInstallation.get(installationId) ?? [])]) this.remove(token);
    for (const map of [this.unwatchedEnds, this.started]) {
      for (const key of [...map.keys()]) {
        if (key.startsWith(`${installationId}\n`)) map.delete(key);
      }
    }
  }

  sweep() {
    const now = this.now();
    // Not in end order (an end sent late is kept as of when it ended), so
    // every one is looked at; there are at most maxActivities.
    for (const [key, ended] of this.unwatchedEnds) {
      if (now - ended.endedAt > ACTIVITY_TTL_MS) this.unwatchedEnds.delete(key);
    }
    for (const [key, started] of this.started) {
      if (now - started.startedAt > ACTIVITY_TTL_MS) this.started.delete(key);
    }
    for (const [token, activity] of this.activities) {
      // Insertion order is registration order: the first live one ends the sweep.
      if (now - activity.registeredAt <= ACTIVITY_TTL_MS) break;
      this.remove(token);
    }
  }
}

function sessionKey(installationId, sessionId) {
  return `${installationId}\n${sessionId}`;
}

// Whether `gatewayId` may act on an activity or a kept end: nobody owns it
// yet, it's this gateway's, or the caller named no gateway.
function ownedBy(owned, gatewayId) {
  return !gatewayId || !owned.gatewayId || owned.gatewayId === gatewayId;
}

// The APNs request for one update or end. `content-state` must decode as
// Conduit's HermesTurnAttributes.ContentState: keep the keys in step.
// `relevanceScore` is the card's place on the Lock Screen, highest on top:
// iOS puts the first card started on top when scores are equal, so every
// push carries the turn's start (seconds since 1970), as Conduit does.
export function liveActivityPush(state, end, { topic = undefined, nowSeconds = Math.floor(Date.now() / 1000), relevanceScore = undefined } = {}) {
  const contentState = {
    phase: end ?? state.phase,
    tools: state.tools ?? 0,
    ...(state.tool && !end ? { tool: state.tool } : {}),
    ...(state.context !== undefined ? { context: state.context } : {}),
    ...(end ? { endedAt: nowSeconds } : {}),
  };
  const aps = end
    ? { timestamp: nowSeconds, event: 'end', 'content-state': contentState, 'dismissal-date': nowSeconds + DISMISS_AFTER_END_S }
    : { timestamp: nowSeconds, event: 'update', 'content-state': contentState, 'stale-date': nowSeconds + STALE_AFTER_S };
  if (Number.isFinite(relevanceScore)) aps['relevance-score'] = relevanceScore;
  // Waiting on the user and the end are worth showing right away; the rest
  // rides APNs' low priority, which doesn't count against the app's budget.
  const urgent = Boolean(end) || state.phase === 'approval' || state.phase === 'input';
  return {
    payload: { aps },
    pushType: 'liveactivity',
    ...(topic ? { topic } : {}),
    priority: urgent ? 10 : 5,
    expiration: nowSeconds + (end ? DISMISS_AFTER_END_S : UPDATE_EXPIRY_S),
  };
}

// The APNs request that starts a turn's activity on the phone (iOS 18's
// `input-push-token`: the phone then has the activity's own token to
// register). `attributes` must decode as Conduit's HermesTurnAttributes:
// keep the keys in step. The title is blank and the link names only the
// session id, which the relay sees anyway; Conduit reads the rest from
// `sealed`.
export function liveActivityStartPush(state, { sessionId, sealed, startedAtSeconds, language }, { nowSeconds = Math.floor(Date.now() / 1000) } = {}) {
  const contentState = {
    phase: state.phase,
    tools: state.tools ?? 0,
    ...(state.tool ? { tool: state.tool } : {}),
    ...(state.context !== undefined ? { context: state.context } : {}),
  };
  const attributes = {
    chatTitle: '',
    // Seconds since 1970, as `timestamp`; Conduit reads either epoch.
    startedAt: startedAtSeconds,
    language: language ?? '',
    link: `conduit://session/${encodeURIComponent(sessionId)}`,
    sessionIDs: [sessionId],
    ...(sealed ? { sealed } : {}),
  };
  const payload = {
    aps: {
      timestamp: nowSeconds,
      event: 'start',
      'content-state': contentState,
      'stale-date': nowSeconds + STALE_AFTER_S,
      // The newest turn's card on top, as liveActivityPush's.
      'relevance-score': startedAtSeconds,
      'attributes-type': ATTRIBUTES_TYPE,
      attributes,
      'input-push-token': 1,
      alert: { title: { 'loc-key': START_ALERT_TITLE_KEY }, body: { 'loc-key': START_ALERT_BODY_KEY } },
    },
  };
  if (attributes.sealed && Buffer.byteLength(JSON.stringify(payload)) > MAX_START_PAYLOAD_BYTES) {
    delete attributes.sealed;
  }
  return {
    payload,
    pushType: 'liveactivity',
    priority: 10,
    expiration: nowSeconds + UPDATE_EXPIRY_S,
  };
}

// The plugin's sealed card details: its e2e envelope's fields, checked for
// shape only (the phone opens it), or null.
export function validateSealed(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const { v, kid, msg, iat, tok, z, req, n, ct } = value;
  if (v !== 1 || typeof kid !== 'string' || !/^[0-9a-f]{32}$/.test(kid)) return null;
  if (typeof msg !== 'string' || !/^[A-Za-z0-9:_-]{1,80}$/.test(msg)) return null;
  if (!Number.isSafeInteger(iat) || iat <= 0) return null;
  if (typeof tok !== 'string' || !/^[0-9a-f]{16}$/.test(tok)) return null;
  if (z !== 0 && z !== 1) return null;
  if (req !== '') return null;
  if (typeof n !== 'string' || !/^[A-Za-z0-9_-]{16}$/.test(n)) return null;
  if (typeof ct !== 'string' || !/^[A-Za-z0-9_-]{22,}$/.test(ct) || ct.length > MAX_SEALED_CT_CHARS) return null;
  return { v, kid, msg, iat, tok, z, req, n, ct };
}

// The body of the phone's push-to-start registration, or null.
export function validateStartToken(body) {
  const token = validateToken(body);
  if (!token) return null;
  const raw = body?.language;
  const language = typeof raw === 'string' && LANGUAGE_PATTERN.test(raw) ? raw : null;
  return { token, language };
}

// The body of POST /v1/live-activity, or null when malformed.
export function validateReport(body) {
  const sessionId = typeof body?.session_id === 'string' && SESSION_ID_PATTERN.test(body.session_id) ? body.session_id : null;
  const raw = body?.state;
  if (!sessionId || !raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const end = body.end === undefined || body.end === null ? undefined : (ENDS.has(body.end) ? body.end : null);
  if (end === null) return null;
  // How long ago the turn ended (plugin 0.100.0 on); unreadable is unknown.
  const endedAgoS = secondsAgo(body.ended_ago);
  if (!PHASES.has(raw.phase)) return null;
  const tools = raw.tools === undefined || raw.tools === null ? 0 : boundedInteger(raw.tools, 0, 10_000);
  if (tools === undefined) return null;
  const state = { phase: raw.phase, tools };
  if (raw.tool !== undefined && raw.tool !== null) {
    if (!TOOL_CATEGORIES.has(raw.tool)) return null;
    state.tool = raw.tool;
  }
  if (raw.context !== undefined && raw.context !== null) {
    const context = boundedInteger(raw.context, 0, 100);
    if (context === undefined) return null;
    state.context = context;
  }
  // A turn sent from another device (plugin 0.251 on): the relay may start
  // its activity. A start that doesn't read is left out, not refused: the
  // report still updates a card the phone started itself.
  let start;
  if (!end && body.start && typeof body.start === 'object' && !Array.isArray(body.start)) {
    const sealed = body.start.sealed === undefined || body.start.sealed === null ? undefined : validateSealed(body.start.sealed);
    if (sealed !== null) start = { ...(sealed ? { sealed } : {}), startedAgoS: secondsAgo(body.start.started_ago) ?? 0 };
  }
  return { sessionId, state, end, ...(end && endedAgoS !== undefined ? { endedAgoS } : {}), ...(start ? { start } : {}) };
}

// The body of the phone's registration: its activity token and the chat's
// session ids (runtime, stored, lineage), or null when malformed.
export function validateRegistration(body) {
  const token = String(body?.push_token ?? '').replace(/[<>\s]/g, '').toLowerCase();
  if (!/^[0-9a-f]{64,400}$/.test(token)) return null;
  if (!Array.isArray(body.session_ids)) return null;
  if (!body.session_ids.every((id) => typeof id === 'string' && SESSION_ID_PATTERN.test(id))) return null;
  const sessionIds = [...new Set(body.session_ids)];
  if (sessionIds.length === 0 || sessionIds.length > MAX_SESSION_IDS) return null;
  // How long ago the activity started; unknown from an older Conduit.
  const startedAgoS = secondsAgo(body.started_ago);
  return { token, sessionIds, ...(startedAgoS !== undefined ? { startedAgoS } : {}) };
}

function secondsAgo(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return undefined;
  return Math.min(Math.max(value, 0), MAX_AGO_S);
}

export function validateToken(body) {
  const token = String(body?.push_token ?? '').replace(/[<>\s]/g, '').toLowerCase();
  return /^[0-9a-f]{64,400}$/.test(token) ? token : null;
}

function boundedInteger(value, min, max) {
  return Number.isInteger(value) && value >= min && value <= max ? value : undefined;
}
