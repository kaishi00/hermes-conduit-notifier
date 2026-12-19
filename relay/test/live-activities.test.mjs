import { strict as assert } from 'node:assert';
import { test } from 'node:test';

import {
  ATTRIBUTES_TYPE, DISMISS_AFTER_END_S, LiveActivities, STALE_AFTER_S, START_ALERT_BODY_KEY, START_ALERT_TITLE_KEY,
  liveActivityPush, liveActivityStartPush, validateRegistration, validateReport, validateSealed, validateStartToken,
} from '../src/live-activities.mjs';

const TOKEN_A = 'a'.repeat(64);
const TOKEN_B = 'b'.repeat(64);

function harness({ maxActivities = 100, maxPerInstallation = 4, minIntervalMs = 5_000, startTokens = {} } = {}) {
  let clock = 1_000_000;
  const sent = [];
  const results = [];
  const gone = [];
  const activities = new LiveActivities({
    maxActivities,
    maxPerInstallation,
    minIntervalMs,
    now: () => clock,
    startTokenFor: (installationId) => startTokens[installationId] ?? null,
    startTokenGone: (installationId, token) => gone.push({ installationId, token }),
    send: async (token, push) => {
      sent.push({ token, push });
      return results.shift() ?? { ok: true, status: 200, reason: null };
    },
  });
  return { activities, sent, results, gone, advance: (ms) => { clock += ms; } };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

test('a report reaches the activity registered under any of the chat ids', async () => {
  const { activities, sent } = harness();
  activities.register('install-1', TOKEN_A, ['runtime-1', 'stored-1']);
  assert.equal(activities.report('install-1', 'stored-1', { phase: 'tool', tool: 'terminal', tools: 2, context: 41 }), true);
  await settle();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].token, TOKEN_A);
  assert.deepEqual(sent[0].push.payload.aps['content-state'], { phase: 'tool', tools: 2, tool: 'terminal', context: 41 });
  assert.equal(sent[0].push.pushType, 'liveactivity');
  assert.equal(sent[0].push.priority, 5);
});

test('nobody watching: no push, and the host hears it', async () => {
  const { activities, sent } = harness();
  activities.register('install-1', TOKEN_A, ['session-1']);
  assert.equal(activities.report('install-1', 'session-2', { phase: 'thinking', tools: 0 }), false);
  assert.equal(activities.report('install-2', 'session-1', { phase: 'thinking', tools: 0 }), false,
    'another installation never reaches this phone');
  await settle();
  assert.equal(sent.length, 0);
});

test('updates inside the interval are merged and the latest goes out when it is up', async () => {
  const { activities, sent, advance } = harness({ minIntervalMs: 30 });
  activities.register('install-1', TOKEN_A, ['session-1']);
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 });
  await settle();
  activities.report('install-1', 'session-1', { phase: 'tool', tool: 'web', tools: 1 });
  activities.report('install-1', 'session-1', { phase: 'tool', tool: 'files', tools: 2 });
  await settle();
  assert.equal(sent.length, 1);
  advance(30);
  await new Promise((resolve) => setTimeout(resolve, 60));
  assert.equal(sent.length, 2);
  assert.deepEqual(sent[1].push.payload.aps['content-state'], { phase: 'tool', tools: 2, tool: 'files' });
});

test('the end goes out at once, ends the activity and forgets it', async () => {
  const { activities, sent } = harness();
  activities.register('install-1', TOKEN_A, ['session-1']);
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 });
  await settle();
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 3, context: 12 }, 'done'), true);
  await settle();
  assert.equal(sent.length, 2);
  const aps = sent[1].push.payload.aps;
  assert.equal(aps.event, 'end');
  assert.equal(aps['content-state'].phase, 'done');
  assert.equal(aps['content-state'].tools, 3);
  assert.equal(aps['dismissal-date'], aps.timestamp + DISMISS_AFTER_END_S);
  assert.equal(sent[1].push.priority, 10);
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }), false);
  assert.equal(activities.size, 0);
});

test('a token APNs no longer takes is forgotten', async () => {
  const { activities, results } = harness();
  activities.register('install-1', TOKEN_A, ['session-1']);
  results.push({ ok: false, status: 410, reason: 'Unregistered' });
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 });
  await settle();
  await settle();
  assert.equal(activities.size, 0);
});

test('a newer activity for the chat takes it over; old registrations make room', () => {
  const { activities } = harness({ maxPerInstallation: 2 });
  activities.register('install-1', TOKEN_A, ['session-1']);
  activities.register('install-1', TOKEN_B, ['session-1']);
  assert.equal(activities.find('install-1', 'session-1').token, TOKEN_B);
  activities.register('install-1', 'c'.repeat(64), ['session-3']);
  assert.equal(activities.size, 2, 'the oldest went past the per-phone bound');
  assert.equal(activities.find('install-1', 'session-1').token, TOKEN_B);
});

test('only the phone that registered an activity can remove it', () => {
  const { activities } = harness();
  activities.register('install-1', TOKEN_A, ['session-1']);
  assert.equal(activities.unregister('install-2', TOKEN_A), false);
  assert.equal(activities.unregister('install-1', TOKEN_A), true);
  assert.equal(activities.size, 0);
});

test('activities older than eight hours are swept', () => {
  const { activities, advance } = harness();
  activities.register('install-1', TOKEN_A, ['session-1']);
  advance(8 * 60 * 60 * 1000 + 1);
  assert.equal(activities.find('install-1', 'session-1'), undefined);
});

test('the update push is stale after a while; waiting on the user is urgent', () => {
  const update = liveActivityPush({ phase: 'approval', tools: 1 }, undefined, { nowSeconds: 100 });
  assert.equal(update.payload.aps['stale-date'], 100 + STALE_AFTER_S);
  assert.equal(update.payload.aps.event, 'update');
  assert.equal(update.priority, 10);
  assert.deepEqual(update.payload.aps['content-state'], { phase: 'approval', tools: 1 });
  const ended = liveActivityPush({ phase: 'tool', tool: 'web', tools: 1 }, 'failed', { nowSeconds: 100 });
  assert.deepEqual(ended.payload.aps['content-state'], { phase: 'failed', tools: 1, endedAt: 100 });
});

test('every push puts the newest turn on top: the turn start is its relevance score', async () => {
  // iOS puts the first card started on top when scores are equal, so a
  // newer turn sat under older, finished ones (Cao Junyao 2026-12-19).
  const { activities, sent } = harness();
  activities.register('install-1', TOKEN_A, ['session-1'], { startedAgoS: 4 });
  activities.register('install-1', TOKEN_B, ['session-2']);
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 });
  activities.report('install-1', 'session-2', { phase: 'thinking', tools: 0 }, 'done');
  await settle();
  assert.equal(sent[0].push.payload.aps['relevance-score'], 1_000 - 4, 'the start Conduit gave, in seconds');
  assert.equal(sent[1].push.payload.aps['relevance-score'], 1_000, 'an older Conduit: the registration stands in');
  assert.equal(sent[1].push.payload.aps.event, 'end');
  const start = liveActivityStartPush({ phase: 'thinking', tools: 0 }, { sessionId: 's', startedAtSeconds: 10 }, { nowSeconds: 20 });
  assert.equal(start.payload.aps['relevance-score'], 10);
  assert.equal(liveActivityPush({ phase: 'thinking', tools: 0 }, undefined, { nowSeconds: 1 }).payload.aps['relevance-score'], undefined);
});

test('a card registered again without its start keeps the score it was given', async () => {
  const { activities, sent, advance } = harness({ minIntervalMs: 0 });
  activities.register('install-1', TOKEN_A, ['session-1']);
  advance(60_000);
  activities.register('install-1', TOKEN_B, ['session-2']);
  activities.register('install-1', TOKEN_A, ['session-1']);
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 });
  await settle();
  assert.equal(sent.at(-1).token, TOKEN_A);
  assert.equal(sent.at(-1).push.payload.aps['relevance-score'], 1_000, 'still under the newer card (1060)');
});

test('reports carry only known phases, categories and bounded numbers', () => {
  assert.deepEqual(validateReport({ session_id: 's-1', state: { phase: 'tool', tool: 'browser', tools: 4, context: 99 } }),
    { sessionId: 's-1', state: { phase: 'tool', tool: 'browser', tools: 4, context: 99 }, end: undefined });
  assert.deepEqual(validateReport({ session_id: 's-1', state: { phase: 'thinking' }, end: 'stopped' }),
    { sessionId: 's-1', state: { phase: 'thinking', tools: 0 }, end: 'stopped' });
  assert.equal(validateReport({ session_id: 's-1', state: { phase: 'thinking' }, end: 'done', ended_ago: 12.5 }).endedAgoS, 12.5);
  assert.equal(validateReport({ session_id: 's-1', state: { phase: 'thinking' }, end: 'done', ended_ago: 'soon' }).endedAgoS, undefined,
    'an unreadable age is unknown');
  assert.equal(validateReport({ session_id: 's-1', state: { phase: 'thinking' }, end: 'done', ended_ago: -5 }).endedAgoS, 0);
  assert.equal(validateReport({ session_id: 's-1', state: { phase: 'thinking' }, ended_ago: 5 }).endedAgoS, undefined,
    'only an end has an age');
  assert.equal(validateReport({ session_id: 's-1', state: { phase: 'tool', tool: 'rm -rf /' } }), null);
  assert.equal(validateReport({ session_id: 's-1', state: { phase: 'writing a novel' } }), null);
  assert.equal(validateReport({ session_id: 's-1', state: { phase: 'thinking', context: 140 } }), null);
  assert.equal(validateReport({ session_id: 's-1', state: { phase: 'thinking' }, end: 'exploded' }), null);
  assert.equal(validateReport({ session_id: 'has spaces', state: { phase: 'thinking' } }), null);
  assert.equal(validateReport({ state: { phase: 'thinking' } }), null);
  assert.equal(validateReport({ session_id: 's-1', state: { phase: 'thinking', tools: 1.5 } }), null);
});

test('registrations need an activity token and one to six chat ids', () => {
  assert.deepEqual(validateRegistration({ push_token: TOKEN_A.toUpperCase(), session_ids: ['a', 'b'] }),
    { token: TOKEN_A, sessionIds: ['a', 'b'] });
  assert.equal(validateRegistration({ push_token: 'zz', session_ids: ['a'] }), null);
  assert.equal(validateRegistration({ push_token: TOKEN_A, session_ids: [] }), null);
  assert.equal(validateRegistration({ push_token: TOKEN_A, session_ids: ['a', 'b c'] }), null);
  assert.equal(validateRegistration({ push_token: TOKEN_A, session_ids: Array.from({ length: 7 }, (_, i) => `s${i}`) }), null);
  assert.deepEqual(validateRegistration({ push_token: TOKEN_A, session_ids: Array(7).fill('a') }),
    { token: TOKEN_A, sessionIds: ['a'] }, 'repeats count once');
  assert.deepEqual(validateRegistration({ push_token: TOKEN_A, session_ids: ['a'], started_ago: 3.25 }),
    { token: TOKEN_A, sessionIds: ['a'], startedAgoS: 3.25 });
  assert.deepEqual(validateRegistration({ push_token: TOKEN_A, session_ids: ['a'], started_ago: '3' }),
    { token: TOKEN_A, sessionIds: ['a'] }, 'an unreadable start is unknown, not refused');
  assert.equal(validateRegistration({ push_token: TOKEN_A, session_ids: ['a'], started_ago: 1e12 }).startedAgoS, 8 * 60 * 60);
});

test('an end waits for the update in flight, so it never lands first', async () => {
  let release;
  const sent = [];
  const activities = new LiveActivities({
    maxActivities: 10,
    maxPerInstallation: 4,
    send: (token, push) => {
      sent.push(push.payload.aps.event);
      if (sent.length === 1) return new Promise((resolve) => { release = () => resolve({ ok: true }); });
      return { ok: true };
    },
  });
  activities.register('install-1', TOKEN_A, ['session-1']);
  activities.report('install-1', 'session-1', { phase: 'tool', tool: 'web', tools: 1 });
  await settle();
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 1 }, 'done');
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 1 });
  await settle();
  assert.deepEqual(sent, ['update']);
  release();
  await settle();
  await settle();
  assert.deepEqual(sent, ['update', 'end'], 'nothing after the end overtakes it');
  assert.equal(activities.size, 0);
});

test('an end APNs did not take is tried again before the activity is dropped', async () => {
  const { activities, sent, results } = harness({ minIntervalMs: 10 });
  activities.register('install-1', TOKEN_A, ['session-1']);
  results.push({ ok: false, status: 500, reason: 'InternalServerError' });
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, 'failed');
  await settle();
  assert.equal(sent.length, 1);
  assert.equal(activities.size, 1, 'kept until the end is delivered');
  await new Promise((resolve) => setTimeout(resolve, 30));
  await settle();
  assert.equal(sent.length, 2);
  assert.equal(sent[1].push.payload.aps.event, 'end');
  assert.equal(activities.size, 0);
});

test('a removed installation takes its activities with it', () => {
  const { activities } = harness();
  activities.register('install-1', TOKEN_A, ['session-1']);
  activities.register('install-2', TOKEN_B, ['session-1']);
  activities.removeInstallation('install-1');
  assert.equal(activities.find('install-1', 'session-1'), undefined);
  assert.ok(activities.find('install-2', 'session-1'));
});

test('a send that settles after its token was registered again leaves the new registration alone', async () => {
  let release;
  const sent = [];
  const activities = new LiveActivities({
    maxActivities: 10,
    maxPerInstallation: 4,
    minIntervalMs: 10,
    send: (token, push) => {
      sent.push(push.payload.aps.event);
      if (sent.length === 1) return new Promise((resolve) => { release = () => resolve({ ok: false, status: 500, reason: 'InternalServerError' }); });
      return { ok: true };
    },
  });
  activities.register('install-1', TOKEN_A, ['session-1']);
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, 'done');
  await settle();
  activities.register('install-1', TOKEN_A, ['session-2']);
  release();
  await settle();
  await new Promise((resolve) => setTimeout(resolve, 30));
  assert.deepEqual(sent, ['end'], 'the old end is not sent again to the new registration');
  assert.ok(activities.find('install-1', 'session-2'));
});

test('a turn that ended before its activity was registered ends it once registered', async () => {
  const { activities, sent, advance } = harness();
  assert.equal(activities.report('install-1', 'stored-1', { phase: 'thinking', tools: 2, context: 30 }, 'done', { endedAgoS: 0 }), false);
  advance(20_000);
  // Started 25 s ago, before the end 20 s ago: the same turn.
  activities.register('install-1', TOKEN_A, ['runtime-1', 'stored-1'], { startedAgoS: 25 });
  await settle();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].push.payload.aps.event, 'end');
  assert.deepEqual(sent[0].push.payload.aps['content-state'], { phase: 'done', tools: 2, context: 30, endedAt: sent[0].push.payload.aps.timestamp });
  assert.equal(activities.size, 0, 'ended and forgotten');
  activities.register('install-1', TOKEN_B, ['stored-1'], { startedAgoS: 60 });
  await settle();
  assert.equal(sent.length, 1, 'an end is used once');
});

test("an end never reaches the chat's next turn", async () => {
  const { activities, sent, advance } = harness();
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, 'done', { endedAgoS: 0 });
  advance(10_000);
  // Started 4 s ago, after the end: the next turn.
  activities.register('install-1', TOKEN_A, ['session-1'], { startedAgoS: 4 });
  await settle();
  assert.equal(sent.length, 0);
  assert.equal(activities.size, 1);

  // An end sent late says when the turn ended.
  activities.unregister('install-1', TOKEN_A);
  activities.report('install-1', 'session-2', { phase: 'thinking', tools: 0 }, 'done', { endedAgoS: 30 });
  activities.register('install-1', TOKEN_B, ['session-2'], { startedAgoS: 10 });
  await settle();
  assert.equal(sent.length, 0, 'started after the end, though the end arrived first');
});

test('the next turn running clears an unwatched end; an older Conduit gets nothing assumed', async () => {
  const { activities, sent } = harness();
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, 'done', { endedAgoS: 0 });
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 });
  activities.register('install-1', TOKEN_A, ['session-1'], { startedAgoS: 600 });
  await settle();
  assert.equal(sent.length, 0);

  activities.report('install-1', 'session-2', { phase: 'thinking', tools: 0 }, 'done', { endedAgoS: 0 });
  activities.register('install-1', TOKEN_B, ['session-2']);
  await settle();
  assert.equal(sent.length, 0, 'no start, no end');
  activities.report('install-2', 'session-3', { phase: 'thinking', tools: 0 }, 'failed', { endedAgoS: 0 });
  activities.report('install-1', 'session-4', { phase: 'thinking', tools: 0 }, 'done');
  activities.register('install-1', 'd'.repeat(64), ['session-4'], { startedAgoS: 600 });
  await settle();
  assert.equal(sent.length, 0, "an older plugin's end, which doesn't say when the turn ended, is not kept");
  activities.register('install-1', 'c'.repeat(64), ['session-3'], { startedAgoS: 600 });
  await settle();
  assert.equal(sent.length, 0, "another installation's end never reaches this phone");
});

test('unwatched ends are kept for the life of an activity, and bounded', async () => {
  const { activities, sent, advance } = harness({ maxActivities: 2 });
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, 'done', { endedAgoS: 0 });
  advance(8 * 60 * 60 * 1000 + 1);
  activities.register('install-1', TOKEN_A, ['session-1'], { startedAgoS: 9 * 60 * 60 });
  await settle();
  assert.equal(sent.length, 0, 'too old');
  for (const id of ['s-1', 's-2', 's-3']) activities.report('install-1', id, { phase: 'thinking', tools: 0 }, 'done', { endedAgoS: 0 });
  assert.equal(activities.unwatchedEnds.size, 2);
  assert.equal(activities.unwatchedEnds.has('install-1\ns-1'), false, 'the oldest went');
  activities.removeInstallation('install-1');
  assert.equal(activities.unwatchedEnds.size, 0);
});

test('the sweep drops every expired unwatched end, whatever order they came in', () => {
  const { activities, advance } = harness();
  activities.report('install-1', 'fresh', { phase: 'thinking', tools: 0 }, 'done', { endedAgoS: 0 });
  // Sent late: it ended almost eight hours ago.
  activities.report('install-1', 'late', { phase: 'thinking', tools: 0 }, 'done', { endedAgoS: 8 * 60 * 60 - 1 });
  advance(2_000);
  activities.sweep();
  assert.deepEqual([...activities.unwatchedEnds.keys()], ['install-1\nfresh']);
});

test('the first gateway to report owns the card; another on the same phone is told nobody watches', async () => {
  const { activities, sent } = harness({ minIntervalMs: 0 });
  activities.register('install-1', TOKEN_A, ['session-1']);
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { gatewayId: 'gw-a' }), true);
  await settle();
  assert.equal(activities.report('install-1', 'session-1', { phase: 'tool', tool: 'web', tools: 1 }, 'done', { gatewayId: 'gw-b', endedAgoS: 0 }), false);
  assert.equal(activities.find('install-1', 'session-1', 'gw-b'), undefined);
  assert.ok(activities.find('install-1', 'session-1', 'gw-a'));
  await settle();
  assert.equal(sent.length, 1, 'the other gateway reached nothing');
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 1 }, 'done', { gatewayId: 'gw-a', endedAgoS: 0 }), true);
  await settle();
  assert.equal(sent.length, 2);
  assert.equal(sent[1].push.payload.aps.event, 'end');
});

test('an end kept before the card registered binds the card to its gateway, and another gateway can not replace it', async () => {
  const { activities, sent } = harness({ minIntervalMs: 0 });
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 2 }, 'done', { gatewayId: 'gw-a', endedAgoS: 0 }), false);
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { gatewayId: 'gw-b' }), false,
    "another gateway's report leaves the kept end alone");
  const activity = activities.register('install-1', TOKEN_A, ['session-1'], { startedAgoS: 60 });
  await settle();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].push.payload.aps.event, 'end');
  assert.equal(activity.gatewayId, 'gw-a');
});

test('the phone registering the same activity again keeps its owner', async () => {
  const { activities } = harness({ minIntervalMs: 0 });
  activities.register('install-1', TOKEN_A, ['session-1']);
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { gatewayId: 'gw-a' }), true);
  activities.register('install-1', TOKEN_A, ['session-1']);
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { gatewayId: 'gw-b' }), false);
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 1 }, undefined, { gatewayId: 'gw-a' }), true);
});

const START_TOKEN = 'c'.repeat(64);
const SEALED = {
  v: 1, kid: '0'.repeat(32), msg: 'live:' + '1'.repeat(32), iat: 1_700_000_000, tok: '2'.repeat(16), z: 0, req: '',
  n: 'AAAAAAAAAAAAAAAA', ct: 'B'.repeat(40),
};

test('a turn sent from another device starts its card with the phone\'s push-to-start token', async () => {
  const { activities, sent } = harness({ startTokens: { 'install-1': { token: START_TOKEN, language: 'pt-BR' } } });
  const start = { sealed: SEALED, startedAgoS: 3 };
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { start, gatewayId: 'gw-1' }), true);
  await settle();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].token, START_TOKEN);
  const { aps } = sent[0].push.payload;
  assert.equal(aps.event, 'start');
  assert.equal(aps['attributes-type'], ATTRIBUTES_TYPE);
  assert.equal(aps['input-push-token'], 1);
  assert.deepEqual(aps.alert, { title: { 'loc-key': START_ALERT_TITLE_KEY }, body: { 'loc-key': START_ALERT_BODY_KEY } });
  assert.equal(aps.alert.sound, undefined, 'a start makes no sound');
  assert.deepEqual(aps.attributes, {
    chatTitle: '', startedAt: 1_000 - 3, language: 'pt-BR', link: 'conduit://session/session-1',
    sessionIDs: ['session-1'], sealed: SEALED,
  });
  assert.deepEqual(aps['content-state'], { phase: 'thinking', tools: 0 });
  assert.equal(sent[0].push.priority, 10);

  // Further reports of the turn are updates kept for the card's own token.
  assert.equal(activities.report('install-1', 'session-1', { phase: 'tool', tool: 'web', tools: 1 }, undefined, { start, gatewayId: 'gw-1' }), true);
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 1 }, undefined, { gatewayId: 'gw-2' }), false,
    'another gateway never reaches the started card');
  await settle();
  assert.equal(sent.length, 1, 'one start per turn');

  // The phone registers the started card's token: the newest state goes to it.
  activities.register('install-1', TOKEN_A, ['session-1'], { startedAgoS: 5 });
  await settle();
  assert.equal(sent.length, 2);
  assert.equal(sent[1].token, TOKEN_A);
  assert.equal(sent[1].push.payload.aps.event, 'update');
  assert.deepEqual(sent[1].push.payload.aps['content-state'], { phase: 'tool', tools: 1, tool: 'web' });
  assert.equal(activities.find('install-1', 'session-1', 'gw-2'), undefined, 'it belongs to the gateway that started it');
});

test('a start needs the phone\'s push-to-start token; without one the report is unwatched as before', async () => {
  const { activities, sent } = harness();
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { start: { startedAgoS: 0 } }), false);
  await settle();
  assert.equal(sent.length, 0);
});

test('a card the phone started itself is updated, never started again', async () => {
  const { activities, sent } = harness({ startTokens: { 'install-1': { token: START_TOKEN } } });
  activities.register('install-1', TOKEN_A, ['session-1']);
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { start: { startedAgoS: 0 } }), true);
  await settle();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].token, TOKEN_A);
  assert.equal(sent[0].push.payload.aps.event, 'update');
});

test('a turn that ends before the phone registers the started card ends it once registered', async () => {
  const { activities, sent } = harness({ startTokens: { 'install-1': { token: START_TOKEN } } });
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { start: { startedAgoS: 0 } });
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 2 }, 'done', { endedAgoS: 0 });
  await settle();
  activities.register('install-1', TOKEN_A, ['session-1'], { startedAgoS: 4 });
  await settle();
  assert.equal(sent.length, 2);
  assert.equal(sent[1].push.payload.aps.event, 'end');
  assert.equal(sent[1].push.payload.aps['content-state'].phase, 'done');

  // The chat's next turn starts a card of its own.
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { start: { startedAgoS: 0 } });
  await settle();
  assert.equal(sent.at(-1).push.payload.aps.event, 'start');
});

test('a start APNs refuses is forgotten, and a gone token is dropped', async () => {
  const { activities, sent, results, gone } = harness({ startTokens: { 'install-1': { token: START_TOKEN } } });
  results.push({ ok: false, status: 410, reason: 'Unregistered' });
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { start: { startedAgoS: 0 } });
  await settle();
  await settle();
  assert.deepEqual(gone, [{ installationId: 'install-1', token: START_TOKEN }]);
  assert.equal(activities.started.size, 0);
  // A later report of the turn may try again.
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { start: { startedAgoS: 0 } });
  await settle();
  assert.equal(sent.length, 2);
});

test('a start the phone never registered within its expiry is asked for again', async () => {
  const { activities, sent, advance } = harness({ startTokens: { 'install-1': { token: START_TOKEN } } });
  const start = { startedAgoS: 0 };
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { start, gatewayId: 'gw-1' });
  advance(4 * 60 * 1000);
  assert.equal(activities.report('install-1', 'session-1', { phase: 'tool', tool: 'web', tools: 1 }, undefined, { gatewayId: 'gw-1' }), true,
    'within the push\'s expiry the card may still register');
  advance(2 * 60 * 1000);
  assert.equal(activities.report('install-1', 'session-1', { phase: 'tool', tool: 'web', tools: 1 }, undefined, { gatewayId: 'gw-1' }), false,
    'past it the plugin hears nobody watches, so it asks again');
  assert.equal(activities.report('install-1', 'session-1', { phase: 'thinking', tools: 1 }, undefined, { start, gatewayId: 'gw-1' }), true);
  await settle();
  assert.deepEqual(sent.map((s) => s.push.payload.aps.event), ['start', 'start']);
});

test('started cards the phone never registered are swept with the installation and after eight hours', () => {
  const { activities, advance } = harness({ startTokens: { 'install-1': { token: START_TOKEN }, 'install-2': { token: START_TOKEN } } });
  activities.report('install-1', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { start: { startedAgoS: 0 } });
  activities.report('install-2', 'session-1', { phase: 'thinking', tools: 0 }, undefined, { start: { startedAgoS: 0 } });
  activities.removeInstallation('install-2');
  assert.equal(activities.started.size, 1);
  advance(8 * 60 * 60 * 1000 + 1);
  activities.sweep();
  assert.equal(activities.started.size, 0);
});

test('reports read a start only with a well-formed sealed envelope, and never on an end', () => {
  const base = { session_id: 'session-1', state: { phase: 'thinking', tools: 0 } };
  assert.deepEqual(validateReport({ ...base, start: { sealed: SEALED, started_ago: 2.5 } }).start, { sealed: SEALED, startedAgoS: 2.5 });
  assert.deepEqual(validateReport({ ...base, start: {} }).start, { startedAgoS: 0 });
  assert.equal(validateReport({ ...base, start: { sealed: { ...SEALED, kid: 'nope' } } }).start, undefined);
  assert.equal(validateReport({ ...base, end: 'done', start: { sealed: SEALED } }).start, undefined);
  // e2e.py's MAX_CT_CHARS: the longest the plugin seals is kept, one more is not.
  const longest = { ...SEALED, ct: 'B'.repeat(2_600) };
  assert.deepEqual(validateReport({ ...base, start: { sealed: longest } }).start.sealed, longest);
  assert.equal(validateSealed({ ...SEALED, ct: 'B'.repeat(2_601) }), null);
  assert.equal(validateSealed({ ...SEALED, req: 'x' }), null);
  assert.equal(validateSealed({ ...SEALED, extra: 'dropped' }).extra, undefined);
});

test('push-to-start registrations need a token; an unreadable language is left out', () => {
  assert.deepEqual(validateStartToken({ push_token: START_TOKEN, language: 'zh-Hant' }), { token: START_TOKEN, language: 'zh-Hant' });
  assert.deepEqual(validateStartToken({ push_token: START_TOKEN, language: '../x' }), { token: START_TOKEN, language: null });
  assert.equal(validateStartToken({ push_token: 'xyz' }), null);
});

test('the start push names only the session id the relay already sees', () => {
  const push = liveActivityStartPush({ phase: 'tool', tool: 'files', tools: 2, context: 7 },
    { sessionId: 'a/b', startedAtSeconds: 10 }, { nowSeconds: 20 });
  assert.equal(push.payload.aps.attributes.link, 'conduit://session/a%2Fb');
  assert.equal(push.payload.aps.attributes.sealed, undefined);
  assert.equal(push.payload.aps.attributes.language, '');
  assert.equal(push.payload.aps['stale-date'], 20 + STALE_AFTER_S);
  assert.deepEqual(push.payload.aps['content-state'], { phase: 'tool', tools: 2, tool: 'files', context: 7 });
});

test('the start push drops sealed details if the serialized APNs payload exceeds 3800 bytes', () => {
  const normal = liveActivityStartPush(
    { phase: 'thinking', tools: 0 },
    { sessionId: 'session-1', sealed: SEALED, startedAtSeconds: 10, language: 'en' },
    { nowSeconds: 20 },
  );
  assert.deepEqual(normal.payload.aps.attributes.sealed, SEALED);
  assert.ok(Buffer.byteLength(JSON.stringify(normal.payload)) <= 3800);

  const oversized = liveActivityStartPush(
    { phase: 'thinking', tools: 0 },
    { sessionId: 'session-1', sealed: { ...SEALED, ct: 'A'.repeat(3_500) }, startedAtSeconds: 10, language: 'en' },
    { nowSeconds: 20 },
  );
  assert.equal(oversized.payload.aps.attributes.sealed, undefined, 'oversized sealed envelope is dropped as fallback');
  assert.ok(Buffer.byteLength(JSON.stringify(oversized.payload)) <= 3800);
  assert.equal(oversized.payload.aps.attributes.link, 'conduit://session/session-1');
});

test('another installation cannot hijack or evict an active live activity token', async () => {
  const { activities, sent } = harness();
  const original = activities.register('install-1', TOKEN_A, ['session-1']);
  assert.ok(original);

  const hijacked = activities.register('install-2', TOKEN_A, ['attacker-session']);
  assert.equal(hijacked, null, 'cross-installation registration of an active token is refused');
  assert.equal(activities.find('install-2', 'attacker-session'), undefined);
  assert.equal(activities.find('install-1', 'session-1')?.token, TOKEN_A, 'original owner keeps its activity');

  assert.equal(activities.report('install-2', 'attacker-session', { phase: 'thinking', tools: 0 }), false);
  assert.equal(activities.report('install-1', 'session-1', { phase: 'tool', tool: 'web', tools: 1 }), true);
  await settle();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].token, TOKEN_A);
  assert.deepEqual(sent[0].push.payload.aps['content-state'], { phase: 'tool', tools: 1, tool: 'web' });
});
